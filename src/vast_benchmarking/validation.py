from __future__ import annotations

import math
import re
from typing import Any

from .cfd import CELLS, CFD_PROFILES, STEPS, WARMUP, case_hash, throughput_name
from .models import Metric


def gpu_concurrency_issue(system: dict[str, Any], gpu_results: list[dict[str, Any]]) -> str | None:
    """Return a blocking issue when not every visible GPU reported a concurrent result."""
    gpus = system.get("gpus") or []
    if not gpus:
        return None

    expected_indices = {int(gpu.get("index", index)) for index, gpu in enumerate(gpus)}
    returned_indices = {
        int(result["device_index"])
        for result in gpu_results
        if result.get("device_index") is not None
    }
    if len(expected_indices) != len(gpus) or len(returned_indices) != len(gpu_results):
        return "GPU concurrency invalid: duplicate or missing device index"
    if returned_indices == expected_indices:
        return None
    missing = sorted(expected_indices - returned_indices)
    suffix = f"; missing device indices {missing}" if missing else ""
    return (
        "GPU concurrency incomplete: "
        f"{len(returned_indices)}/{len(expected_indices)} visible devices returned{suffix}"
    )


def _cfd_valid(metrics: list[Metric], system: dict[str, Any], ranks: int) -> bool:
    expected = {"cfd.blockMesh_seconds", "cfd.decomposePar_seconds", throughput_name(ranks)}
    if len(metrics) != len(expected) or {m.name for m in metrics} != expected:
        return False
    if any(m.category != "cfd" or not math.isfinite(m.value) or m.value <= 0 for m in metrics):
        return False
    score = next(m for m in metrics if m.name == throughput_name(ranks))
    data = score.metadata
    try:
        samples = data["step_seconds"]
        return (
            data["ranks"] == ranks
            and ranks <= system["cpu_physical_allowed"]
            and ranks <= system["cpu_effective"]
            and data["cells"] == CELLS
            and data["case_sha256"] == case_hash()
            and re.search(r"\bOPENFOAM=2406\b", data["build"]) is not None
            and data["warmup_steps"] == WARMUP
            and isinstance(samples, list)
            and len(samples) == STEPS - WARMUP
            and all(math.isfinite(t) and t > 0 for t in samples)
            and score.unit == "steps/h"
            and math.isclose(score.value, 3600 * len(samples) / sum(samples))
        )
    except (KeyError, TypeError, OverflowError):
        return False


def benchmark_status(
    *,
    system: dict[str, Any],
    metrics: list[Metric],
    gpu_results: list[dict[str, Any]],
    elapsed_seconds: float,
    max_seconds: float,
    profile: str = "standard",
) -> tuple[str, list[str]]:
    issues: list[str] = []
    if profile in CFD_PROFILES:
        if gpu_results or not _cfd_valid(metrics, system, CFD_PROFILES[profile]):
            issues.append(f"Missing or invalid OpenFOAM result for {profile}")
    else:
        if any(not math.isfinite(metric.value) for metric in metrics):
            issues.append("Non-finite benchmark metric")
        categories = {metric.category for metric in metrics}
        required = {"cpu", "memory", "disk"}
        if profile == "cpu" and (gpu_results or "gpu" in categories):
            issues.append("CPU-only run contains GPU data")
        if system.get("torch_cuda_available") or system.get("gpus"):
            required.add("gpu")

        missing_categories = sorted(required - categories)
        if missing_categories:
            issues.append(f"Missing required benchmark categories: {', '.join(missing_categories)}")
        gpu_issue = gpu_concurrency_issue(system, gpu_results)
        if gpu_issue:
            issues.append(gpu_issue)
    if not (math.isfinite(max_seconds) and 0 <= elapsed_seconds <= max_seconds):
        issues.append(f"Wall-clock budget exceeded: {elapsed_seconds:.1f}s > {max_seconds:.1f}s")
    return ("complete" if not issues else "partial", issues)
