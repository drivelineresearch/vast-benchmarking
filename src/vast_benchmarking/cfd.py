"""Fixed-work OpenFOAM CPU profiles. No production cases or CUDA dependencies."""

from __future__ import annotations

import hashlib
import math
import os
import re
import selectors
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from .models import Metric

CFD_PROFILES = {"cfd-14": 14, "cfd-32": 32}
PROFILES = ("smoke", "standard", "cpu", *CFD_PROFILES)
CASE = Path(__file__).with_name("cavity")
CELLS = 1_000_000
STEPS = 12
WARMUP = 2
NONFINITE = re.compile(r"\b(?:nan|inf(?:inity)?)\b", re.I)


def throughput_name(ranks: int) -> str:
    return f"cfd.pimple2406.cavity_v1.r{ranks}.steps_per_hour"


def physical_cores(root: Path = Path("/sys/devices/system/cpu")) -> int:
    """Count distinct physical cores within this process's allowed CPUs."""
    if not hasattr(os, "sched_getaffinity"):
        raise ValueError("CFD requires Linux CPU affinity and topology")
    cores = set()
    for cpu in os.sched_getaffinity(0):
        topology = root / f"cpu{cpu}" / "topology"
        socket = int((topology / "physical_package_id").read_text())
        core = int((topology / "core_id").read_text())
        if min(socket, core) < 0:
            raise ValueError("Unknown CPU topology")
        cores.add((socket, core))
    return len(cores)


def case_hash() -> str:
    digest = hashlib.sha256()
    for path in sorted(CASE.glob("*/*")):
        if path.is_file():
            digest.update(str(path.relative_to(CASE)).encode() + b"\0" + path.read_bytes())
    return digest.hexdigest()


def _execute(command: list[str], cwd: Path, deadline: float) -> tuple[str, list[float]]:
    """Timestamp flushed step boundaries on the worker's monotonic clock."""
    if time.monotonic() >= deadline:
        raise TimeoutError(f"No time left for {command[0]}")
    process = subprocess.Popen(
        command,
        cwd=cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={**os.environ, "OMP_NUM_THREADS": "1", "FOAM_SIGFPE": "true"},
    )
    assert process.stdout is not None
    log = bytearray()
    stamps: list[float] = []
    with process.stdout, selectors.DefaultSelector() as selector:
        selector.register(process.stdout, selectors.EVENT_READ)
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise TimeoutError(f"{command[0]} exceeded the CFD deadline")
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                now = time.monotonic()
                start = log.rfind(b"\n") + 1
                log.extend(chunk)
                for line in log[start:].split(b"\n")[:-1]:
                    if line.startswith(b"ExecutionTime ="):
                        stamps.append(now)
                    if NONFINITE.search(line.decode(errors="replace")):
                        raise ValueError(f"Non-finite output from {command[0]}")
            process.wait(timeout=max(0, deadline - time.monotonic()))
        finally:
            # Give mpirun time to terminate its local ranks before removing the case.
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
    text = log.decode(errors="replace")
    if process.returncode or not re.search(r"^End\s*$", text, re.M):
        raise ValueError(f"{command[0]} failed ({process.returncode}): {text[-1200:]}")
    return text, stamps


def _solver_metric(log: str, stamps: list[float], ranks: int) -> Metric:
    build = re.search(r"^Build\s*:\s*(.*\bOPENFOAM=2406\b.*)$", log, re.M)
    if not build or not re.search(r"^Arch\s*:.*label=32;scalar=64", log, re.M):
        raise ValueError("Expected OpenFOAM v2406 with 32-bit labels and double precision")
    if not re.search(rf"^nProcs\s*:\s*{ranks}\s*$", log, re.M):
        raise ValueError(f"Expected {ranks} MPI ranks")
    steps = [float(t) for t in re.findall(r"^Time = (\S+)", log, re.M)]
    if (
        steps != [i / 1000 for i in range(1, STEPS + 1)]
        or len(stamps) != STEPS
        or log.count("Solving for p,") != STEPS * 8
        or NONFINITE.search(log)
    ):
        raise ValueError("Incomplete or invalid PIMPLE step sequence")
    intervals = [stamps[i] - stamps[i - 1] for i in range(WARMUP, STEPS)]
    if not all(math.isfinite(t) and t > 0 for t in intervals):
        raise ValueError("Invalid or buffered solver timestamps")
    return Metric(
        throughput_name(ranks),
        3600 * len(intervals) / sum(intervals),
        "steps/h",
        "cfd",
        metadata={
            "build": build[1],
            "ranks": ranks,
            "cells": CELLS,
            "case_sha256": case_hash(),
            "warmup_steps": WARMUP,
            "step_seconds": intervals,
        },
    )


def run_cfd(
    profile: str, system: dict[str, Any], disk_dir: str, deadline: float
) -> tuple[list[Metric], list[str]]:
    ranks = CFD_PROFILES[profile]
    metrics: list[Metric] = []
    try:
        system["cpu_physical_allowed"] = physical_cores()
        if ranks > min(system["cpu_physical_allowed"], system["cpu_effective"]):
            raise ValueError(f"{ranks} ranks exceed available physical cores or CPU quota")
        for command in ("blockMesh", "decomposePar", "mpirun", "pimpleFoam"):
            if not shutil.which(command):
                raise ValueError(f"Missing {command}. Load OpenFOAM v2406 and Open MPI first.")
        with tempfile.TemporaryDirectory(dir=disk_dir, prefix="vast-cfd-") as temp:
            case = shutil.copytree(CASE, Path(temp) / "case")
            (case / "system/decomposeParDict").write_text(
                "FoamFile { version 2.0; format ascii; class dictionary; "
                "object decomposeParDict; }\n"
                f"numberOfSubdomains {ranks};\nmethod scotch;\n"
            )
            for tool in ("blockMesh", "decomposePar"):
                start = time.monotonic()
                log, _ = _execute([tool], case, deadline)
                if tool == "blockMesh" and not re.search(rf"\bnCells:\s+{CELLS}\b", log):
                    raise ValueError("Unexpected mesh size")
                metrics.append(
                    Metric(
                        f"cfd.{tool}_seconds",
                        time.monotonic() - start,
                        "s",
                        "cfd",
                        higher_is_better=False,
                    )
                )
            mpi = ["mpirun", "--bind-to", "none", "-np", str(ranks)]
            if os.geteuid() == 0:
                mpi.append("--allow-run-as-root")
            log, stamps = _execute([*mpi, "pimpleFoam", "-parallel"], case, deadline)
            metrics.append(_solver_metric(log, stamps, ranks))
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return metrics, [f"OpenFOAM: {exc}"]
    return metrics, []
