"""Matched OpenFOAM trials, isolated from the synthetic cavity rankings."""

from __future__ import annotations

import csv
import io
import json
import math
import re
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import median
from typing import Any

from .inventory import OBSERVED, SIZES, public_specs

PHASES = ("decompose", "potential", "pimple", "reconstruct")
STATES = {
    "waiting": "Waiting for an offer",
    "unknown": "Offer check failed",
    "starting": "Starting up",
    "check": "Checking the mesh",
    "inputs": "Checking inputs",
    "decompose": "Partitioning the mesh",
    "potential": "Initializing flow",
    "pimple": "Solving",
    "reconstruct": "Reconstructing fields",
    "checking": "Checking results",
    "complete": "Complete",
    "stopped": "Stopped",
    "unavailable": "No rental",
}
RANKS = (14, 32)


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("Invalid baseball campaign data")


def _number(value: Any, *, allow_zero: bool = False) -> float:
    _require(type(value) in (float, int) and math.isfinite(value))
    _require(value >= 0 if allow_zero else value > 0)
    return float(value)


def _time(value: str) -> str:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    _require(dt.utcoffset() is not None and dt.utcoffset().total_seconds() == 0)
    return dt.isoformat(timespec="seconds")


def _case(src: dict) -> dict:
    _require(src["case"] == "wsu_4S_backspin" and src["ranks"] == list(RANKS))
    _require(src["model"] == "kOmegaSSTLM" and src["solver"] == "OpenFOAM 2406.260127")
    _require(bool(re.fullmatch("[a-f0-9]{40}", src["revision"])))
    keys = "cells inflow rpm dt degrees turns end steps tu_pct"
    for key in keys.split():
        _number(src[key])
    _require(type(src["steps"]) is int and type(src["cells"]) is int)
    _require(math.isclose(src["steps"] * src["dt"], src["end"], rel_tol=1e-6))
    _require(math.isclose(src["turns"] * 360, src["steps"] * src["degrees"]))
    _require(math.isclose(src["turns"], src["rpm"] * src["end"] / 60))
    hashes = ("mesh_sha256", "inputs_sha256", "generator_sha256")
    splits = {str(n): src["decomposition"][str(n)] for n in RANKS}
    for digest in [*splits.values(), *(src[k] for k in hashes)]:
        _require(bool(re.fullmatch("[a-f0-9]{64}", digest)))
    names = ["case", "ranks", "revision", "solver", "model", *keys.split(), *hashes]
    return {**{k: src[k] for k in names}, "decomposition": splits}


def _trial(raw: dict, case: dict, rate: float) -> dict:
    """Check every completed case independently before any rank comparison."""
    n, pair = raw["rank"], raw["pair"]
    _require(type(n) is int and n in RANKS and type(pair) is int and 1 <= pair <= 3)
    _require(raw["inputs_sha256"] == case["inputs_sha256"])
    _require(raw["decomposition_sha256"] == case["decomposition"][str(n)])
    _require(raw["steps"] == raw["forces"] == case["steps"])
    _require(raw["pressure_solves"] == 8 * case["steps"])
    _require(math.isclose(_number(raw["end"]), case["end"], rel_tol=5.1e-6))
    _require(raw["checked"] is True and raw["solver"] == case["solver"])
    _require(set(raw["phases"]) == set(PHASES))
    phases = {k: _number(raw["phases"][k]) for k in PHASES}
    seconds = sum(phases.values())
    _require(math.isclose(seconds, _number(raw["seconds"]), abs_tol=1e-6))
    _require(abs(phases["pimple"] - _number(raw["foam_clock"])) < max(15, 0.03 * phases["pimple"]))
    start, end = _time(raw["start"]), _time(raw["finished"])
    wall = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    _require(wall.total_seconds() + 1 >= seconds)
    return {
        "rank": n,
        "pair": pair,
        "start": start,
        "finished": end,
        "seconds": seconds,
        "phases": phases,
        "cost": rate * seconds / 3600,
    }


def _paired_sign(wins: int, losses: int) -> dict | None:
    """Exact two-sided sign test and equal-tailed interval for P(32 beats 14)."""
    n = wins + losses
    if not n:
        return None

    def tail(k: int, p: float) -> float:
        return sum(math.comb(n, i) * p**i * (1 - p) ** (n - i) for i in range(k, n + 1))

    def lower(k: int) -> float:
        if k == 0:
            return 0.0
        lo, hi = 0.0, 1.0
        for _ in range(52):
            mid = (lo + hi) / 2
            if tail(k, mid) < 0.025:
                lo = mid
            else:
                hi = mid
        return (lo + hi) / 2

    return {
        "faster_32": wins,
        "non_ties": n,
        "probability_ci95": [lower(wins), 1 - lower(losses)],
        "sign_test_p": min(1.0, 2 * tail(max(wins, losses), 0.5)),
    }


def _host(src: dict, case: dict, cap: float) -> dict:
    mid, state = src["machine_id"], src["state"]
    _require(type(mid) is int and mid > 0 and state in STATES)
    rate = src.get("hourly_rate")
    if rate is not None:
        _require(_number(rate) <= cap)
    specs = public_specs(src.get("specs", {}))
    _require(specs.get("machine_id", mid) == mid)
    capacity = {
        k: v
        for k, v in src.get("capacity", {}).items()
        if k in (*OBSERVED.values(), *SIZES.values()) and isinstance(v, (str, int, float))
    }
    live = {}
    if src.get("rank") in RANKS and state in (*PHASES, "inputs"):
        live["rank"] = src["rank"]
        live["pair"] = int(_number(src["pair"]))
        if state == "pimple":
            step = src["step"]
            _require(type(step) is int and 0 <= step <= case["steps"])
            live["step"] = step
    setup_charge = _number(src.get("failed_setup", 0), allow_zero=True)
    charge = src.get("charge")
    if charge is not None:
        _number(charge, allow_zero=True)
    billed_at = _time(src["billed_at"]) if src.get("billed_at") else None
    final_charge = (
        charge is not None
        and state in {"complete", "stopped"}
        and src.get("final_charge", True) is True
    )
    trials = []
    for raw in src["runs"]:
        try:
            _require(rate is not None and _number(capacity["cpu_effective"]) >= max(RANKS))
            trials.append(_trial(raw, case, rate))
        except (ValueError, KeyError, TypeError, OverflowError, AttributeError):
            continue
    # A duplicate measurement is ambiguous. Do not silently choose a winner.
    counts = Counter((r["pair"], r["rank"]) for r in trials)
    trials = [r for r in trials if counts[r["pair"], r["rank"]] == 1]
    complete = {t["pair"] for t in trials if all(counts[t["pair"], n] == 1 for n in RANKS)}
    for trial in trials:
        trial["paired"] = trial["pair"] in complete
    times_by_pair = {(t["pair"], t["rank"]): t["seconds"] for t in trials}
    differences = [times_by_pair[p, 14] - times_by_pair[p, 32] for p in complete]
    results = []
    if complete:
        for n in RANKS:
            group = [r for r in trials if r["paired"] and r["rank"] == n]
            times = [r["seconds"] for r in group]
            seconds = median(times)
            results.append(
                {
                    "machine_id": mid,
                    "rank": n,
                    "seconds": seconds,
                    "min": min(times),
                    "max": max(times),
                    "cost": seconds * rate / 3600,
                    "solver": median(r["phases"]["pimple"] for r in group),
                    "samples": len(group),
                }
            )
    excluded = len(src["runs"]) - len(trials)
    if state == "complete" and (not complete or excluded or len(trials) != 2 * len(complete)):
        state = "stopped"
    return {
        "machine_id": mid,
        "state": state,
        "label": STATES[state],
        "hourly_rate": rate,
        "charge": charge,
        "failed_setup": setup_charge,
        "billed_at": billed_at,
        "final_charge": final_charge,
        "capacity": capacity,
        "specs": specs,
        "progress": live,
        "trials": sorted(trials, key=lambda r: r["start"]),
        "excluded": excluded,
        "pairs": len(complete),
        "results": results,
        "paired_sign": _paired_sign(
            sum(d > 0 for d in differences), sum(d < 0 for d in differences)
        ),
        "speedup": results[0]["seconds"] / results[1]["seconds"] if results else None,
    }


def _compare_hosts(hosts: list[dict]) -> list[dict]:
    """Compare the two rentals at each rank count with a complete pair on both."""
    if len(hosts) != 2 or not all(h["pairs"] for h in hosts):
        return []
    comparisons = []
    for left, right in zip(hosts[0]["results"], hosts[1]["results"], strict=True):
        _require(left["rank"] == right["rank"])
        fast, slow = sorted((left, right), key=lambda r: r["seconds"])
        low, high = sorted((left, right), key=lambda r: r["cost"])
        seconds = slow["seconds"] - fast["seconds"]
        cost = high["cost"] - low["cost"]
        comparisons.append(
            {
                "rank": left["rank"],
                "faster": fast["machine_id"] if seconds else None,
                "seconds_saved": seconds,
                "cheaper": low["machine_id"] if cost else None,
                "usd_saved": cost,
            }
        )
    return comparisons


def baseball_report(db: str) -> dict:
    raw = json.loads(Path(db).with_suffix(".baseball.json").read_text())
    _require(raw["schema"] == "baseball.v1")
    case = _case(raw["case"])
    cap, budget = _number(raw["rate_cap"]), _number(raw["budget"])
    hosts = [_host(h, case, cap) for h in raw["hosts"]]
    _require(len(hosts) >= 1 and len({h["machine_id"] for h in hosts}) == len(hosts))
    results = [r for host in hosts for r in host["results"]]
    pending = any(h["state"] not in ("complete", "unavailable", "stopped") for h in hosts)
    posted = sum(h["charge"] for h in hosts if h["charge"] is not None)
    failed_setup = sum(h["failed_setup"] for h in hosts)
    posted += failed_setup
    settled = not pending and all(h["final_charge"] or h["state"] == "unavailable" for h in hosts)
    previous = _number(raw["prior_vast"], allow_zero=True)
    model = _number(raw["model_estimate"], allow_zero=True)
    return {
        "schema": raw["schema"],
        "checked": _time(raw["checked"]),
        "case": case,
        "rate_cap": cap,
        "budget": budget,
        "hosts": hosts,
        "by_rank": _compare_hosts(hosts),
        "trials": sum(len(h["trials"]) for h in hosts),
        "pending": pending,
        "settled": settled,
        "prior_vast": previous,
        "model_estimate": model,
        "posted": posted,
        "failed_setup": failed_setup,
        "total": previous + posted + model if settled else None,
        "fastest": min(results, key=lambda r: r["seconds"])
        if all(h["pairs"] for h in hosts)
        else None,
        "cheapest": min(results, key=lambda r: r["cost"])
        if all(h["pairs"] for h in hosts)
        else None,
        "longest": max((r["seconds"] for r in results), default=None),
    }


def trials_csv(report: dict) -> str:
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(
        [
            "machine_id",
            "pair",
            "mpi_ranks",
            "paired",
            "start_utc",
            "end_utc",
            "hourly_usd",
            "effective_vcpu",
            *(f"{key}_s" for key in PHASES),
            "case_s",
            "estimated_case_usd",
            "case",
            "steps",
            "cells",
            "model",
            "solver",
            "revision",
            "inputs_sha256",
            "mesh_sha256",
            "decomposition_sha256",
        ]
    )
    case = report["case"]
    for host in report["hosts"]:
        for row in host["trials"]:
            writer.writerow(
                [
                    host["machine_id"],
                    row["pair"],
                    row["rank"],
                    row["paired"],
                    row["start"],
                    row["finished"],
                    host["hourly_rate"],
                    host["capacity"]["cpu_effective"],
                    *(row["phases"][key] for key in PHASES),
                    row["seconds"],
                    row["cost"],
                    case["case"],
                    case["steps"],
                    case["cells"],
                    case["model"],
                    case["solver"],
                    case["revision"],
                    case["inputs_sha256"],
                    case["mesh_sha256"],
                    case["decomposition"][str(row["rank"])],
                ]
            )
    return stream.getvalue()
