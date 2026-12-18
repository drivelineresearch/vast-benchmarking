"""One inventory record per rental, joining only measurements from the same allocation."""

from __future__ import annotations

import csv
import io
from typing import Any

from .cfd import CFD_PROFILES, throughput_name
from .scoring import LEADERBOARD_METRICS, metric_map

# Public hardware fields only. Do not export raw provider responses or access information.
LISTED = {
    "GPU model": "gpu_name",
    "GPU count": "num_gpus",
    "VRAM per GPU (MiB)": "gpu_ram",
    "Total VRAM (MiB)": "gpu_total_ram",
    "GPU architecture": "gpu_arch",
    "Compute capability code": "compute_cap",
    "AVX support flag": "has_avx",
    "GPU fraction": "gpu_frac",
    "Host type code": "hosting_type",
    "Storage ($/GB-month)": "storage_cost",
    "GPU memory (GB/s)": "gpu_mem_bw",
    "Power limit (W)": "gpu_max_power",
    "PCIe generation": "pci_gen",
    "PCIe lanes": "gpu_lanes",
    "PCIe (GB/s)": "pcie_bw",
    "NVLink (GB/s)": "bw_nvlink",
    "CUDA ceiling": "cuda_max_good",
    "Driver": "driver_version",
    "Total TFLOP/s": "total_flops",
    "DLPerf": "dlperf",
    "CPU model": "cpu_name",
    "CPU architecture": "cpu_arch",
    "CPU clock (GHz)": "cpu_ghz",
    "Host threads": "cpu_cores",
    "Offered vCPU": "cpu_cores_effective",
    "RAM (MiB)": "cpu_ram",
    "Motherboard": "mobo_name",
    "Drive": "disk_name",
    "Available disk (GB)": "disk_space",
    "Disk (MB/s)": "disk_bw",
    "Download (Mb/s)": "inet_down",
    "Upload (Mb/s)": "inet_up",
    "Download ($/GB)": "inet_down_cost",
    "Upload ($/GB)": "inet_up_cost",
    "Compute ($/h)": "dph_base",
    "Disk ($/h)": "storage_total_cost",
    "Total ($/h)": "dph_total",
    "Adjusted ($/h)": "dph_total_adj",
    "Host OS": "os_version",
}
OBSERVED = {
    "CPU": "cpu_model",
    "Architecture": "architecture",
    "Platform": "platform",
    "Visible threads": "cpu_logical_visible",
    "Affinity threads": "cpu_affinity_count",
    "CPU quota": "cpu_quota_cores",
    "Effective vCPU": "cpu_effective",
    "Physical cores in affinity": "cpu_physical_allowed",
    "Sockets": "cpu_sockets_allowed",
    "NUMA nodes": "numa_nodes_allowed",
    "Visible L3 (KiB)": "l3_visible_kib",
    "Linux kernel": "kernel",
    "Python": "python_version",
    "NumPy": "numpy_version",
    "PyTorch": "torch_version",
    "CUDA runtime": "torch_cuda_version",
}
SIZES = {
    "Visible RAM (GiB)": "memory_total_bytes",
    "Available RAM (GiB)": "memory_available_bytes",
    "RAM limit (GiB)": "memory_limit_bytes",
    "Usable RAM (GiB)": "memory_effective_bytes",
    "Disk size (GiB)": "disk_total_bytes",
    "Disk free (GiB)": "disk_free_bytes",
}


def public_specs(offer: dict[str, Any]) -> dict[str, Any]:
    """Export only values used by the inventory, excluding provider access details."""
    fields = set(LISTED.values()) | {"machine_id", "verification", "reliability", "geolocation"}
    return {k: v for k, v in offer.items() if k in fields and isinstance(v, (int, float, str))}


def machine_key(run: dict[str, Any]) -> str:
    return str(run.get("instance_id") or run["run_id"])


def inventory(runs: list[dict[str, Any]], attempts: list[dict[str, Any]]) -> dict[str, dict]:
    records = {}
    for attempt in attempts:
        key = str(attempt.get("instance_id") or f"offer-{attempt['offer_id']}")
        records[key] = {**attempt, "runs": [], "results": {}}
    for run in runs:
        vast = run["vast"]
        key = machine_key(run)
        record = records.setdefault(
            key,
            {
                "machine_id": run["machine_id"],
                "instance_id": run["instance_id"],
                "offer_id": run["offer_id"],
                "location": vast.get("geolocation"),
                "pool": vast.get("pool"),
                "hourly_rate": run.get("hourly_rate"),
                "runs": [],
                "results": {},
            },
        )
        record["runs"].append(run)
        if run["status"] == "complete":
            for name, value in metric_map(run["metrics"]).items():
                record["results"].setdefault(name, value)
    for record in records.values():
        _describe(record)
    return records


def _describe(record: dict[str, Any]) -> None:
    runs = record["runs"]
    general = [r for r in runs if r["profile"] not in CFD_PROFILES]
    main = next((r for r in general if r["status"] == "complete"), next(iter(general or runs), {}))
    vast = main.get("vast", {})
    system = main.get("system") or record.get("capacity") or {}
    listing = vast.get("specs") or record.get("specs") or {}
    gpu_run = next(
        (r for r in general if r["status"] == "complete" and r["system"].get("gpus")),
        main,
    )
    devices = gpu_run.get("system", {}).get("gpus") or []
    gpu_model = listing.get("gpu_name") or vast.get("listed_gpu_name")
    count = listing.get("num_gpus") or vast.get("listed_num_gpus")
    gpu = f"{count}× {gpu_model}" if count and gpu_model else None
    rate = record.get("hourly_rate")
    reliability = listing.get("reliability", vast.get("reliability"))
    record.update(
        gpu=gpu_run.get("gpu_summary") if devices else gpu,
        cpu=system.get("cpu_model") or listing.get("cpu_name"),
        effective=system.get("cpu_effective"),
        ram=system.get("memory_effective_bytes", system.get("memory_total_bytes")),
        verification=listing.get("verification") or main.get("verification"),
        reliability=round(reliability * 100, 2) if reliability is not None else None,
        run_id=main.get("run_id"),
        location=(record.get("location") or "").strip(" ,") or "Unknown",
    )
    limits = [g.get("power_limit_w") for g in devices]
    record["min_watts"] = record["max_watts"] = None
    if limits and all(isinstance(w, (float, int)) for w in limits):
        record.update(min_watts=min(limits), max_watts=max(limits))
    charges = record.get("charges", {})
    effective = record["effective"]
    summary = {
        "Machine": record.get("machine_id"),
        "Region": record["location"],
        "Rate ($/h)": rate,
        "Rate source": record.get("rate_source"),
        "Per GPU ($/h)": rate / count if rate and count else None,
        "Per effective vCPU ($/h)": rate / effective if rate and effective else None,
        "Charged ($)": record.get("cost"),
        "Compute charge ($)": charges.get("gpu"),
        "Disk charge ($)": charges.get("disk"),
        "Download charge ($)": charges.get("bwd"),
        "Upload charge ($)": charges.get("bwu"),
        "Pool": record.get("pool"),
        "Outcome": record.get("outcome") or main.get("status"),
        "Provider status": record["verification"],
        "Reliability (%)": record["reliability"],
        "Allocated disk (GB)": vast.get("disk_gb") or record.get("disk_gb"),
        "Offer": record.get("offer_id"),
        "Instance": record.get("instance_id"),
        "Started (UTC)": record.get("started_at") or main.get("started_at"),
        "Closed (UTC)": record.get("ended_at"),
    }
    software = {
        "Image": vast.get("image") or record.get("image"),
        "Benchmark version": main.get("benchmark_version"),
        "Worker SHA-256": vast.get("worker_sha256"),
        "GPU timer": gpu_run.get("config", {}).get("cuda_timing"),
    }
    measured = {label: system.get(key) for label, key in OBSERVED.items()}
    for label, key in SIZES.items():
        measured[label] = round(system[key] / 1024**3, 2) if system.get(key) is not None else None
    listed = {label: listing.get(key) for label, key in LISTED.items()}
    values = record["results"]
    units = {
        "gpu_cv": "images/s",
        "gpu_compute": "TFLOP/s",
        **dict.fromkeys(CFD_PROFILES, "steps/h"),
    }
    performance = {
        f"{label} ({units.get(key, 'GB/s')})": values.get(name)
        for key, (name, label) in LEADERBOARD_METRICS.items()
    }
    for label, name in {
        "Read (GB/s)": "disk.sequential_read_gbps",
        "Memory fill (GB/s)": "memory.fill_gbps",
        "Memory scale (GB/s)": "memory.scale_gbps",
        "Single thread matmul (GFLOP/s)": "cpu.torch_matmul_single_gflops",
        "Multicore matmul (GFLOP/s)": "cpu.torch_matmul_multi_gflops",
        "Single GPU vision (images/s)": "gpu.single.cv_images_per_sec",
        "Single GPU FP16 (TFLOP/s)": "gpu.single.gemm_heavy_tflops",
        "Light FP16 (TFLOP/s)": "gpu.concurrent.gemm_light_tflops_total",
        "Medium FP16 (TFLOP/s)": "gpu.concurrent.gemm_medium_tflops_total",
        "Average GPU power (W)": "gpu.power_avg_watts",
        "Peak GPU temperature (°C)": "gpu.temperature_max_c",
        "Average GPU load (%)": "gpu.utilization_avg_pct",
        "GPU vision scaling (%)": "gpu.concurrent.cv_scaling_efficiency_pct",
        "FP16 scaling (%)": "gpu.concurrent.gemm_scaling_efficiency_pct",
        "Host to GPU (GB/s)": "gpu.host_to_device_gbps_total",
        "GPU to host (GB/s)": "gpu.device_to_host_gbps_total",
        "GPU copy (GB/s)": "gpu.device_copy_gbps_total",
        "Peak GPU memory (MiB)": "gpu.memory_used_max_mib",
    }.items():
        performance[label] = values.get(name)
    for field, label in {
        "name": "GPU model",
        "memory_mib": "VRAM (MiB)",
        "power_limit_w": "Power limit (W)",
        "pcie_gen_max": "Max PCIe generation",
        "pcie_width_max": "Max PCIe width",
        "max_sm_mhz": "Max SM clock (MHz)",
        "max_memory_mhz": "Max memory clock (MHz)",
        "driver_version": "GPU driver",
        "pci_bus_id": "PCI bus",
    }.items():
        entries = [str(d.get(field, "?")) for d in devices]
        measured[label] = ", ".join(entries) if entries and set(entries) != {"?"} else None
    cards = sorted(gpu_run.get("gpu_results", []), key=lambda d: d.get("device_index", 0))
    for field, label in {
        "compute_capability": "GPU compute capability",
        "total_memory_bytes": "CUDA memory per card (bytes)",
    }.items():
        entries = [str(d.get(field, "?")) for d in cards]
        measured[label] = ", ".join(entries) if entries and set(entries) != {"?"} else None
    per_card = {}
    for field, label in {
        "device_index": "CUDA index",
        "cv_images_per_sec": "Vision (images/s)",
        "light": "Light FP16 (TFLOP/s)",
        "medium": "Medium FP16 (TFLOP/s)",
        "heavy": "Heavy FP16 (TFLOP/s)",
        "device_copy_gbps": "Copy (GB/s)",
        "host_to_device_gbps": "To GPU (GB/s)",
        "device_to_host_gbps": "To CPU (GB/s)",
        "peak_allocated_bytes": "Peak allocation (bytes)",
    }.items():
        entries = [
            card.get(field, (card.get("gemm_tflops") or {}).get(field))
            for card in cards
            if gpu_run["status"] == "complete"
        ]
        per_card[label] = (
            ", ".join("?" if x is None else str(round(x, 3)) for x in entries)
            if any(x is not None for x in entries)
            else None
        )
    cv = values.get(LEADERBOARD_METRICS["gpu_cv"][0])
    fp16 = values.get(LEADERBOARD_METRICS["gpu_compute"][0])
    performance["Mean images/s per GPU"] = cv / len(devices) if devices and cv else None
    performance["Mean TFLOP/s per GPU"] = fp16 / len(devices) if devices and fp16 else None
    performance["Images/$"] = cv * 3600 / rate if rate and cv else None
    solver = {}
    for profile, ranks in CFD_PROFILES.items():
        speed = values.get(throughput_name(ranks))
        performance[f"Steps/$ at {ranks} ranks"] = speed / rate if speed and rate else None
        run = next((r for r in runs if r["profile"] == profile and r["status"] == "complete"), {})
        metrics = {m["name"]: m for m in run.get("metrics", [])}
        meta = metrics.get(throughput_name(ranks), {}).get("metadata") or {}
        samples = meta.get("step_seconds") or []
        solver.update(
            {
                f"{ranks} ranks · blockMesh (s)": metrics.get("cfd.blockMesh_seconds", {}).get(
                    "value"
                ),
                f"{ranks} ranks · decomposePar (s)": metrics.get(
                    "cfd.decomposePar_seconds", {}
                ).get("value"),
                f"{ranks} ranks · fastest step (s)": min(samples, default=None),
                f"{ranks} ranks · slowest step (s)": max(samples, default=None),
                f"{ranks} ranks · timed steps": len(samples) if samples else None,
                f"{ranks} ranks · warmup steps": meta.get("warmup_steps"),
                f"{ranks} ranks · cells": meta.get("cells"),
                f"{ranks} ranks · build": meta.get("build"),
                f"{ranks} ranks · case SHA-256": meta.get("case_sha256"),
            }
        )
    r14, r32 = (values.get(throughput_name(n)) for n in (14, 32))
    performance["32 / 14 throughput"] = round(r32 / r14, 3) if r14 and r32 else None
    record["scale"] = performance["32 / 14 throughput"]
    record["groups"] = {
        "Rental": summary,
        "Benchmark results": performance,
        "Measured": measured,
        "Vast listing": listed,
        "Per GPU": per_card,
        "OpenFOAM": solver,
        "Software": software,
    }


def _cell(value: Any) -> Any:
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def inventory_csv(records: dict[str, dict]) -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(
        [
            f"{title} / {key}"
            for title, group in next(iter(records.values()), {"groups": {}})["groups"].items()
            for key in group
        ]
    )
    for record in records.values():
        writer.writerow([_cell(v) for group in record["groups"].values() for v in group.values()])
    return stream.getvalue()
