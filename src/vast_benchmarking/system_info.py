from __future__ import annotations

import math
import os
import platform
import shutil
import socket
import subprocess
from pathlib import Path
from typing import Any


def _read_meminfo() -> dict[str, int]:
    values: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, raw = line.split(":", 1)
            values[key] = int(raw.strip().split()[0]) * 1024
    except (OSError, ValueError):
        pass
    return values


def cpu_affinity_count() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:
        return os.cpu_count() or 1


def _parse_cpu_max(raw: str) -> float | None:
    parts = raw.split()
    if len(parts) != 2 or parts[0] == "max":
        return None
    try:
        quota, period = (float(part) for part in parts)
    except ValueError:
        return None
    return quota / period if quota > 0 and period > 0 else None


def _v2_paths(root: Path, membership: Path) -> list[Path]:
    # A systemd slice may impose a tighter quota than the cgroup mount root.
    directory = root
    try:
        for entry in membership.read_text().splitlines():
            if entry.startswith("0::/"):
                relative = Path(entry[4:])
                if not relative.is_absolute() and ".." not in relative.parts:
                    directory = root / relative
                break
    except OSError:
        pass
    paths = [directory]
    while directory != root:
        directory = directory.parent
        paths.append(directory)
    return paths


def _v2_quota(root: Path, membership: Path) -> float | None:
    quotas = []
    for directory in _v2_paths(root, membership):
        try:
            quota = _parse_cpu_max((directory / "cpu.max").read_text())
            if quota is not None:
                quotas.append(quota)
        except OSError:
            pass
    return min(quotas, default=None)


def _memory_limit(root: Path, membership: Path) -> int | None:
    files = [path / "memory.max" for path in _v2_paths(root, membership)]
    files.append(root / "memory/memory.limit_in_bytes")
    limits = []
    for path in files:
        try:
            value = int(path.read_text())
            if 0 < value < 2**60:  # v1 also exposes an effectively unlimited sentinel
                limits.append(value)
        except (ValueError, OSError):
            continue
    return min(limits, default=None)


def _cpu_topology() -> dict[str, Any]:
    if not hasattr(os, "sched_getaffinity"):
        return {}
    cores = set()
    sockets = set()
    nodes = set()
    caches = {}
    try:
        for cpu in os.sched_getaffinity(0):
            folder = Path(f"/sys/devices/system/cpu/cpu{cpu}")
            package = int((folder / "topology/physical_package_id").read_text())
            core = int((folder / "topology/core_id").read_text())
            if min(package, core) < 0:
                return {}
            sockets.add(package)
            cores.add((package, core))
            nodes.update(p.name for p in folder.glob("node[0-9]*"))
            cache = folder / "cache/index3"
            if cache.is_dir() and (cache / "level").read_text().strip() == "3":
                shared = (cache / "shared_cpu_list").read_text().strip()
                kib = (cache / "size").read_text().strip()
                if kib.endswith("K"):
                    caches[shared] = int(kib[:-1])
    except (ValueError, OSError):
        return {}
    return {
        "cpu_physical_allowed": len(cores),
        "cpu_sockets_allowed": len(sockets),
        "numa_nodes_allowed": len(nodes) or None,
        "l3_visible_kib": sum(caches.values()) if caches else None,
    }


def cpu_quota_cores() -> float | None:
    quota = _v2_quota(Path("/sys/fs/cgroup"), Path("/proc/self/cgroup"))
    if quota is not None:
        return quota
    try:
        quota = float(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text())
        period = float(Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text())
        if quota > 0 and period > 0:
            return quota / period
    except (OSError, ValueError):
        pass
    return None


def effective_cpu_capacity() -> float:
    affinity = float(cpu_affinity_count())
    quota = cpu_quota_cores()
    return min(affinity, quota) if quota is not None else affinity


def effective_cpu_count() -> int:
    return max(1, math.ceil(effective_cpu_capacity()))


def cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text(errors="replace").splitlines():
            if line.lower().startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or "Unknown CPU"


def _nvidia_summary() -> list[dict[str, Any]]:
    if not shutil.which("nvidia-smi"):
        return []
    fields = "index,name,uuid,memory.total,driver_version,pci.bus_id"
    try:
        completed = subprocess.run(
            [
                "nvidia-smi",
                f"--query-gpu={fields}",
                "--format=csv,noheader,nounits",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return []

    devices: list[dict[str, Any]] = []
    for line in completed.stdout.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 6:
            continue
        devices.append(
            {
                "index": int(parts[0]),
                "name": parts[1],
                "uuid": parts[2],
                "memory_mib": int(parts[3]),
                "driver_version": parts[4],
                "pci_bus_id": parts[5],
            }
        )
    # Optional fields vary by driver. A failed query must not erase device coverage.
    try:
        extra = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,power.limit,pcie.link.gen.max,"
                "pcie.link.width.max,clocks.max.sm,clocks.max.memory",
                "--format=csv,noheader,nounits",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=8,
        )
        by_index = {device["index"]: device for device in devices}
        fields = ("power_limit_w", "pcie_gen_max", "pcie_width_max", "max_sm_mhz", "max_memory_mhz")
        for line in extra.stdout.splitlines():
            index, *values = line.split(",")
            for name, raw in zip(fields, values, strict=True):
                try:
                    number = float(raw)
                    if math.isfinite(number):
                        by_index[int(index)][name] = number
                except ValueError:
                    continue
    except (OSError, KeyError, ValueError, subprocess.SubprocessError):
        pass
    return devices


def collect_system_info(disk_dir: str, *, cpu_only: bool = False) -> dict[str, Any]:
    meminfo = _read_meminfo()
    disk = os.statvfs(disk_dir)
    limit = _memory_limit(Path("/sys/fs/cgroup"), Path("/proc/self/cgroup"))
    info: dict[str, Any] = {
        **_cpu_topology(),
        "architecture": platform.machine(),
        "memory_limit_bytes": limit,
        "memory_effective_bytes": min(
            (size for size in (limit, meminfo.get("MemTotal")) if size), default=None
        ),
        "hostname": socket.gethostname(),
        "platform": platform.platform(),
        "kernel": platform.release(),
        "python_version": platform.python_version(),
        "cpu_model": cpu_model(),
        "cpu_logical_visible": os.cpu_count() or 1,
        "cpu_affinity_count": cpu_affinity_count(),
        "cpu_quota_cores": cpu_quota_cores(),
        "cpu_effective": effective_cpu_capacity(),
        "memory_total_bytes": meminfo.get("MemTotal"),
        "memory_available_bytes": meminfo.get("MemAvailable"),
        "disk_path": str(Path(disk_dir).resolve()),
        "disk_total_bytes": disk.f_blocks * disk.f_frsize,
        "disk_free_bytes": disk.f_bavail * disk.f_frsize,
        "gpus": [] if cpu_only else _nvidia_summary(),
    }
    try:
        import numpy

        info["numpy_version"] = numpy.__version__
    except ImportError:
        info["numpy_version"] = None
    if cpu_only:
        return info
    try:
        import torch

        info.update(
            {
                "torch_version": torch.__version__,
                "torch_cuda_version": torch.version.cuda,
                "torch_cuda_available": torch.cuda.is_available(),
            }
        )
    except ImportError:
        info.update(
            {
                "torch_version": None,
                "torch_cuda_version": None,
                "torch_cuda_available": False,
            }
        )
    return info
