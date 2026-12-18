from __future__ import annotations

import json
import math
import time
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import __version__
from .benchmarks import (
    BenchmarkConfig,
    run_cpu_benchmarks,
    run_disk_benchmarks,
    run_gpu_benchmarks,
    run_memory_benchmarks,
)
from .cfd import CFD_PROFILES, run_cfd
from .models import BenchmarkResult, Metric
from .storage import save_result
from .system_info import collect_system_info
from .validation import benchmark_status


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def run_benchmark(
    *,
    profile: str = "standard",
    label: str = "",
    disk_dir: str = "/tmp",
    max_seconds: int | None = None,
    db_path: str | None = None,
    output_path: str | None = None,
    vast: dict[str, Any] | None = None,
) -> BenchmarkResult:
    cfd = profile in CFD_PROFILES
    config = None if cfd else BenchmarkConfig.for_profile(profile)
    if max_seconds is not None:
        if max_seconds < 30 or max_seconds > 600:
            raise ValueError("max_seconds must be between 30 and 600")
        if config:
            config = replace(config, max_seconds=max_seconds)
    budget = config.max_seconds if config else (max_seconds or 540)

    started_wall = _utc_now()
    started = time.monotonic()
    deadline = started + budget
    metrics: list[Metric] = []
    errors: list[str] = []
    gpu_results: list[dict[str, Any]] = []
    system = collect_system_info(disk_dir, cpu_only=cfd or profile == "cpu")

    def phase(name: str, action: Any, minimum_remaining: float = 15.0) -> Any:
        remaining = deadline - time.monotonic()
        if remaining < minimum_remaining:
            errors.append(f"Skipped {name}: only {remaining:.1f}s remained in wall-clock budget")
            return None
        print(
            json.dumps(
                {"phase": name, "status": "started", "remaining_seconds": round(remaining, 1)}
            ),
            flush=True,
        )
        phase_started = time.monotonic()
        value = action()
        if any(not math.isfinite(metric.value) for metric in value[0]):
            raise ValueError(f"Non-finite benchmark metric during {name}")
        print(
            json.dumps(
                {
                    "phase": name,
                    "status": "finished",
                    "duration_seconds": round(time.monotonic() - phase_started, 2),
                }
            ),
            flush=True,
        )
        return value

    if config is None:
        output = phase("openfoam", lambda: run_cfd(profile, system, disk_dir, deadline - 4))
        if output:
            metrics, errors = output
    else:
        cpu_output = phase("cpu", lambda: run_cpu_benchmarks(config), 30.0)
        if cpu_output:
            phase_metrics, phase_errors = cpu_output
            metrics.extend(phase_metrics)
            errors.extend(phase_errors)

        memory_output = phase("memory", lambda: run_memory_benchmarks(config), 20.0)
        if memory_output:
            phase_metrics, phase_errors = memory_output
            metrics.extend(phase_metrics)
            errors.extend(phase_errors)

        disk_output = phase("disk", lambda: run_disk_benchmarks(config, disk_dir), 20.0)
        if disk_output:
            phase_metrics, phase_errors = disk_output
            metrics.extend(phase_metrics)
            errors.extend(phase_errors)

        gpu_output = None
        if profile != "cpu":
            gpu_output = phase("gpu", lambda: run_gpu_benchmarks(config), 45.0)
        if gpu_output:
            phase_metrics, gpu_results, phase_errors = gpu_output
            metrics.extend(phase_metrics)
            errors.extend(phase_errors)

    elapsed = time.monotonic() - started
    status, validation_errors = benchmark_status(
        system=system,
        metrics=metrics,
        gpu_results=gpu_results,
        elapsed_seconds=elapsed,
        max_seconds=budget,
        profile=profile,
    )
    errors.extend(error for error in validation_errors if error not in errors)
    result = BenchmarkResult(
        run_id=str(uuid.uuid4()),
        started_at=started_wall,
        finished_at=_utc_now(),
        duration_seconds=elapsed,
        status=status,
        profile=profile,
        benchmark_version=__version__,
        label=label or system.get("hostname") or "benchmark",
        system=system,
        config=config.to_dict()
        if config
        else {"profile": profile, "max_seconds": budget, "ranks": CFD_PROFILES[profile]},
        metrics=metrics,
        gpu_results=gpu_results,
        errors=errors,
        vast=vast or {},
    )
    if profile in {"standard", "smoke"}:
        result.config["cuda_timing"] = "two-batches-of-16"
    if output_path:
        output = Path(output_path)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(result.to_json() + "\n")
    if db_path:
        save_result(db_path, result)
    return result
