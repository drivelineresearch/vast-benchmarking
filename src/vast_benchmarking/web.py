from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from flask import Flask, Response, abort, jsonify, render_template, request
from werkzeug.middleware.proxy_fix import ProxyFix

from .baseball import baseball_report, trials_csv
from .cfd import CFD_PROFILES
from .inventory import OBSERVED, SIZES, inventory, inventory_csv, machine_key, public_specs
from .scoring import LEADERBOARD_METRICS, metric_leaderboard
from .storage import (
    list_machine_annotations,
    list_runs,
    rental_summary,
)


def _compact_number(value: float) -> str:
    """Format dense dashboard values without hiding useful precision."""
    magnitude = abs(value)
    if magnitude >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if magnitude >= 1_000:
        return f"{value / 1_000:.2f}k"
    return f"{value:.2f}"


def _campaign(db_path: str) -> dict[str, Any]:
    path = Path(db_path).with_suffix(".campaign.json")
    if not path.is_file():
        return {}
    # Only public fields from the optional rental summary may reach the JSON endpoint.
    raw = json.loads(path.read_text())
    fields = (
        "id",
        "title",
        "checked",
        "cost",
        "budget",
        "rate_cap",
        "max_machines",
        "rented",
        "active",
        "missing_charges",
    )
    campaign = {name: raw[name] for name in fields}
    attempt_keys = (
        "machine_id",
        "offer_id",
        "instance_id",
        "pool",
        "hourly_rate",
        "location",
        "disk_gb",
        "image",
        "rate_source",
        "started_at",
        "ended_at",
        "cost",
        "outcome",
        "profiles",
    )
    attempts = []
    for entry in raw["attempts"]:
        row = {name: entry[name] for name in attempt_keys if name in entry}
        row["specs"] = public_specs(entry.get("specs", {}))
        for group, keys in (
            ("charges", ("gpu", "disk", "bwd", "bwu")),
            ("capacity", (*OBSERVED.values(), *SIZES.values())),
        ):
            values = entry.get(group, {})
            row[group] = {k: values[k] for k in keys if k in values}
        attempts.append(row)
    return {**campaign, "attempts": attempts}


def _dashboard_data(
    db_path: str, scope: str = "all", pool: str = "all", region: str = "all"
) -> dict[str, Any]:
    campaign = _campaign(db_path)
    all_runs = list_runs(db_path)
    if campaign and scope != "all":
        all_runs = [
            run
            for run in all_runs
            if (run["vast"].get("campaign") == campaign["id"]) == (scope == "latest")
        ]
    attempts = campaign.get("attempts", []) if scope != "archive" else []
    records = inventory(all_runs, attempts)
    annotations = list_machine_annotations(db_path)
    if campaign and scope == "latest":
        annotations = []
    annotations_by_machine = {item["machine_id"]: item for item in annotations}
    for run in all_runs:
        current = campaign and run["vast"].get("campaign") == campaign["id"]
        run["annotation"] = None if current else annotations_by_machine.get(run.get("machine_id"))
        if "specs" in run["vast"]:
            run["vast"]["specs"] = public_specs(run["vast"]["specs"])
        for gpu in run["system"].get("gpus", []):
            gpu.pop("uuid", None)
        run["rental_key"] = machine_key(run)
    runs: list[dict[str, Any]] = []
    # list_runs is newest first. A CPU-only run can replace CPU measurements
    # while the most recent complete GPU measurement still comes from an older run.
    seen: set[tuple[Any, str]] = set()
    for run in all_runs:
        if campaign and scope == "all" and run["vast"].get("campaign") != campaign["id"]:
            run["leaderboard_state"] = "archive"
            continue
        if run.get("status") != "complete":
            run["leaderboard_state"] = "partial"
            continue
        machine = run.get("machine_id") or run["run_id"]
        profile = run["profile"]
        measured = {m["name"] for m in run["metrics"]}
        ranked = []
        for key, (name, _) in LEADERBOARD_METRICS.items():
            if profile != key and (profile in CFD_PROFILES or key in CFD_PROFILES):
                continue
            if name in measured and (machine, key) not in seen:
                ranked.append(key)
                seen.add((machine, key))
        run["ranked_metrics"] = ranked
        if not ranked:
            run["leaderboard_state"] = "superseded"
            continue
        run["leaderboard_state"] = "accepted"
        runs.append(run)
    leaderboards: dict[str, dict[str, Any]] = {}
    by_run = {run["run_id"]: run for run in runs}

    def selected(run: dict) -> bool:
        record = records[run["rental_key"]]
        if pool != "all" and record.get("pool") != pool:
            return False
        return region == "all" or record["location"].split(",")[-1].strip() in {"US", "CA", "MX"}

    filtered = [run for run in runs if selected(run)]
    for key, (metric_name, label) in LEADERBOARD_METRICS.items():
        candidates = [run for run in filtered if key in run["ranked_metrics"]]
        rows = metric_leaderboard(candidates, metric_name, limit=max(len(runs), 6))
        top_value = max((row["value"] for row in rows), default=0)
        for row in rows:
            row["rental_key"] = by_run[row["run_id"]]["rental_key"]
            row["performance_percent"] = row["value"] / top_value * 100 if top_value else 0
            hourly_rate = row["hourly_rate"] or 0
            row["value_per_dollar"] = row["value"] / hourly_rate if hourly_rate > 0 else None
        top_value_per_dollar = max(
            (row["value_per_dollar"] or 0 for row in rows),
            default=0,
        )
        for row in rows:
            row["value_per_dollar_percent"] = (
                (row["value_per_dollar"] or 0) / top_value_per_dollar * 100
                if top_value_per_dollar
                else 0
            )
            row["value_per_dollar_display"] = (
                _compact_number(row["value_per_dollar"])
                if row["value_per_dollar"] is not None
                else "Unavailable"
            )
        value_leader = max(
            (row for row in rows if row["value_per_dollar"] is not None),
            key=lambda row: row["value_per_dollar"],
            default=None,
        )
        priced = [row for row in rows if row["value_per_dollar"] is not None]
        for row in priced:
            row["frontier"] = not any(
                alt["hourly_rate"] <= row["hourly_rate"]
                and alt["value"] >= row["value"]
                and (alt["hourly_rate"] < row["hourly_rate"] or alt["value"] > row["value"])
                for alt in priced
            )
        leaderboards[key] = {
            "priced": len(priced),
            "max_rate": max((r["hourly_rate"] for r in priced), default=None),
            "value_leader": value_leader,
            "title": label,
            "is_cfd": key in CFD_PROFILES,
            "metric": metric_name,
            "rows": rows,
            "top_value": top_value,
            "top_value_per_dollar": top_value_per_dollar,
            "display_limit": len(rows),
            "candidate_count": len(rows),
        }
    # Open the first populated category, including on a CFD-only dashboard.
    leaderboards = dict(sorted(leaderboards.items(), key=lambda item: not item[1]["rows"]))
    complete = len(runs)
    total_gpu_count = sum(
        int(run.get("system", {}).get("gpus") and len(run["system"]["gpus"]) or 0) for run in runs
    )
    totals = rental_summary(db_path)
    return {
        "region": region,
        "pool": pool,
        "campaign": campaign if scope != "archive" else {},
        "scope": scope,
        "has_campaign": bool(campaign),
        "inventory": records,
        "runs": runs,
        "all_runs": all_runs,
        "machine_annotations": annotations,
        "leaderboards": leaderboards,
        "summary": {
            "run_count": len(all_runs),
            "complete_count": complete,
            "excluded_count": len(all_runs) - complete,
            "gpu_count": total_gpu_count,
            "machine_count": len({run.get("machine_id") for run in runs if run.get("machine_id")}),
        },
        "rentals": {k: totals[k] for k in ("event_count", "estimated_cost")},
    }


def create_app(db_path: str) -> Flask:
    app = Flask(__name__)
    # Production Gunicorn listens on loopback. Only the local reverse proxy can reach
    # it, which is why these forwarded headers are trusted.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)
    app.config["BENCHMARK_DB"] = str(Path(db_path).resolve())

    @app.context_processor
    def brand_assets() -> dict[str, bool]:
        folder = Path(app.static_folder) / "brand"
        return {
            "branded": (folder / "driveline-baseball_logo_full_orange_transparent.png").is_file(),
            "has_baseball": Path(app.config["BENCHMARK_DB"])
            .with_suffix(".baseball.json")
            .is_file(),
        }

    def selection(default: str = "latest") -> dict[str, Any]:
        scope = request.args.get("scope", default)
        if scope not in {"latest", "archive", "all"}:
            abort(400)
        pool = request.args.get("pool", "all")
        region = request.args.get("region", "all")
        if pool not in {"all", "cpu", "gpu"} or region not in {"all", "na"}:
            abort(400)
        return _dashboard_data(app.config["BENCHMARK_DB"], scope, pool, region)

    @app.get("/")
    def index() -> str:
        data = selection()
        keys = data["leaderboards"]
        metric = request.args.get("metric", next(iter(keys)))
        if metric not in keys:
            abort(400)
        return render_template("index.html", metric=metric, board=keys[metric], **data)

    def baseball_data() -> dict:
        try:
            return baseball_report(app.config["BENCHMARK_DB"])
        except FileNotFoundError:
            abort(404)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            app.logger.exception("Invalid baseball campaign")
            abort(503)

    @app.get("/baseball")
    def baseball() -> str:
        report = baseball_data()
        machines = {host["machine_id"] for host in report["hosts"]}
        earlier = [
            a["instance_id"]
            for a in _campaign(app.config["BENCHMARK_DB"]).get("attempts", [])
            if a["machine_id"] in machines and a.get("instance_id")
        ]
        return render_template("baseball.html", report=report, scope="latest", earlier=earlier)

    @app.get("/api/baseball")
    def baseball_api() -> Any:
        return jsonify(baseball_data())

    @app.get("/baseball.csv")
    def baseball_csv() -> Response:
        return Response(
            trials_csv(baseball_data()),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=baseball-trials.csv"},
        )

    @app.get("/inventory.csv")
    def download_inventory() -> Response:
        return Response(
            inventory_csv(selection()["inventory"]),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=vast-inventory.csv"},
        )

    @app.get("/compare")
    def compare() -> str:
        data = selection()
        keys = list(dict.fromkeys(request.args.getlist("rental")))
        if not 1 <= len(keys) <= 4 or any(k not in data["inventory"] for k in keys):
            abort(400)
        return render_template(
            "compare.html", records=[data["inventory"][k] for k in keys], scope=data["scope"]
        )

    @app.get("/runs/<run_id>")
    def run_detail(run_id: str) -> str:
        data = _dashboard_data(app.config["BENCHMARK_DB"])
        run = next((r for r in data["all_runs"] if r["run_id"] == run_id), None)
        if run is None:
            abort(404)
        categories: dict[str, list[dict[str, Any]]] = {}
        for metric in run["metrics"]:
            categories.setdefault(metric["category"], []).append(metric)
        record = data["inventory"][machine_key(run)]
        scope = (
            "archive"
            if data["campaign"] and run["vast"].get("campaign") != data["campaign"]["id"]
            else "latest"
        )
        return render_template(
            "run.html",
            run=run,
            categories=categories,
            annotation=run["annotation"],
            record=record,
            scope=scope,
        )

    @app.get("/api/runs")
    def api_runs() -> Any:
        data = selection("all")
        # Records link to the canonical runs, without duplicating every result.
        for record in data["inventory"].values():
            record["run_ids"] = [run["run_id"] for run in record.pop("runs")]
        return jsonify(data)

    @app.get("/healthz")
    def healthz() -> Any:
        return jsonify({"ok": True})

    return app
