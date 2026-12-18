"""Synthetic, short cases only. No rental, provider account or external solver."""

from __future__ import annotations

import csv
import io
import json
from copy import deepcopy

import pytest

from vast_benchmarking.baseball import baseball_report, trials_csv
from vast_benchmarking.storage import save_result
from vast_benchmarking.web import create_app


def fixture_data():
    case = {
        "case": "wsu_4S_backspin",
        "solver": "OpenFOAM 2406.260127",
        "ranks": [14, 32],
        "model": "kOmegaSSTLM",
        "cells": 1234,
        "inflow": 30.4,
        "rpm": 1500,
        "dt": 0.001,
        "degrees": 9,
        "turns": 0.25,
        "end": 0.01,
        "steps": 10,
        "tu_pct": 0.06,
        "revision": "a" * 40,
        "inputs_sha256": "b" * 64,
        "generator_sha256": "c" * 64,
        "mesh_sha256": "d" * 64,
        "decomposition": {"14": "1" * 64, "32": "2" * 64},
        "private_key": "LEAK",
    }
    doc = {
        "schema": "baseball.v1",
        "checked": "2026-01-03T12:00:00+00:00",
        "case": case,
        "budget": 10,
        "rate_cap": 2,
        "prior_vast": 1.2,
        "model_estimate": 0.05,
        "hosts": [],
        "api_key": "LEAK",
    }
    for mid, price in ((1, 0.5), (2, 1.5)):
        runs = []
        for pair, seconds in enumerate((500, 400, 800), 1):
            for i, n in enumerate((32, 14) if pair % 2 else (14, 32)):
                solve = seconds / (mid * (2 if n == 32 else 1))
                start = f"2026-01-02T{2 * pair + i:02d}"
                runs.append(
                    {
                        "pair": pair,
                        "rank": n,
                        "solver": case["solver"],
                        "inputs_sha256": case["inputs_sha256"],
                        "decomposition_sha256": case["decomposition"][str(n)],
                        "steps": 10,
                        "forces": 10,
                        "end": 0.01,
                        "pressure_solves": 80,
                        "checked": True,
                        "foam_clock": solve,
                        "phases": {
                            "decompose": 5,
                            "potential": 4,
                            "pimple": solve,
                            "reconstruct": 1,
                        },
                        "seconds": solve + 10,
                        "start": start + ":00:00Z",
                        "finished": start + ":15:00Z",
                        "path": "LEAK",
                    }
                )
        doc["hosts"].append(
            {
                "machine_id": mid,
                "state": "complete",
                "hourly_rate": price,
                "charge": 0.9 * mid,
                "capacity": {"cpu_effective": 35.5, "hostname": "LEAK"},
                "specs": {"machine_id": mid, "cpu_name": "Synthetic CPU", "public_ipaddr": "LEAK"},
                "runs": runs,
            }
        )
    return doc


def save(db, doc):
    db.with_suffix(".baseball.json").write_text(json.dumps(doc))


def test_comparison_cost_and_raw_trials(tmp_path):
    db = tmp_path / "sample.sqlite"
    save(db, fixture_data())
    report = baseball_report(db)
    assert report["settled"]
    assert report["total"] == pytest.approx(3.95)
    assert report["fastest"]["machine_id"] == 2
    assert report["cheapest"]["machine_id"] == 1
    assert report["fastest"]["seconds"] == 135
    assert report["cheapest"]["cost"] == pytest.approx(260 * 0.5 / 3600)
    assert [r["rank"] for r in report["by_rank"]] == [14, 32]
    for gap, first, second in zip(
        report["by_rank"], report["hosts"][0]["results"], report["hosts"][1]["results"], strict=True
    ):
        assert gap["faster"] == second["machine_id"]
        assert gap["cheaper"] == first["machine_id"]
        assert gap["seconds_saved"] == first["seconds"] - second["seconds"]
        assert gap["usd_saved"] == pytest.approx(second["cost"] - first["cost"])
    assert report["hosts"][0]["speedup"] == pytest.approx(510 / 260)
    assert report["hosts"][1]["results"][0]["min"] == 210
    assert report["hosts"][1]["results"][0]["max"] == 410
    assert "LEAK" not in json.dumps(report)
    csv_data = list(csv.DictReader(io.StringIO(trials_csv(report))))
    assert len(csv_data) == 12
    assert float(csv_data[0]["estimated_case_usd"]) == pytest.approx(260 * 0.5 / 3600)
    assert csv_data[0]["mpi_ranks"] == "32"


@pytest.mark.parametrize(
    "bad",
    [
        {"checked": False},
        {"finished": "2026-01-02T02:00:10Z"},
        {"pair": 4},
        {"rank": 28},
        {"steps": 1},
        {"forces": 9},
        {"end": 0.008},
        {"pressure_solves": 20},
        {"seconds": -1},
        {"seconds": float("nan")},
        {"seconds": float("inf")},
        {"foam_clock": 1},
        {"inputs_sha256": "e" * 64},
        {"decomposition_sha256": "1" * 64},
        {"solver": "Different"},
        {"phases": {"pimple": 250}},
    ],
)
def test_incomplete_or_mixed_trials_do_not_count(tmp_path, bad):
    db = tmp_path / "sample.sqlite"
    doc = fixture_data()
    host = doc["hosts"][0]
    host["runs"] = host["runs"][:2]
    host["runs"][0].update(bad)
    save(db, doc)
    report = baseball_report(db)
    host = report["hosts"][0]
    assert host["pairs"] == 0
    assert host["excluded"] == 1
    assert len(host["trials"]) == 1 and not host["trials"][0]["paired"]
    assert not host["results"]
    assert not report["fastest"] and not report["cheapest"]
    assert not report["by_rank"]


def test_machine_gaps_handle_ties_and_host_order(tmp_path):
    db = tmp_path / "sample.sqlite"
    doc = fixture_data()
    save(db, doc)
    baseline = baseball_report(db)["by_rank"]
    doc["hosts"].reverse()
    save(db, doc)
    assert baseball_report(db)["by_rank"] == baseline
    a, b = doc["hosts"]
    b.update(hourly_rate=a["hourly_rate"], runs=deepcopy(a["runs"]))
    save(db, doc)
    for row in baseball_report(db)["by_rank"]:
        assert row["faster"] is row["cheaper"] is None
        assert row["seconds_saved"] == row["usd_saved"] == 0


def test_no_duplicates_or_partial_pairs_in_median(tmp_path):
    db = tmp_path / "sample.sqlite"
    doc = fixture_data()
    host = doc["hosts"][0]
    host["runs"].pop()
    host["runs"].append(deepcopy(host["runs"][0]))
    save(db, doc)
    x = baseball_report(db)["hosts"][0]
    assert x["pairs"] == 1
    assert x["excluded"] == 2
    assert x["results"][0]["seconds"] == 410


@pytest.mark.parametrize("prefix", ["", "/testing/bench"])
def test_case_routes_and_snapshot_states(tmp_path, sample_result, prefix):
    db = tmp_path / "data.sqlite"
    save_result(db, sample_result)
    client = create_app(str(db)).test_client()
    assert client.get("/baseball").status_code == 404
    assert b"Baseball CFD" not in client.get("/").data
    doc = fixture_data()
    save(db, doc)
    forward = {"X-Forwarded-Prefix": prefix}
    page = client.get("/baseball", headers=forward)
    assert page.status_code == 200
    assert f'href="{prefix}/baseball.csv"' in page.text
    assert f'href="{prefix}/baseball"' in client.get("/", headers=forward).text
    assert "LEAK" not in page.text
    assert "#2 ran 4m 10s faster" in page.text
    assert "#1 cost $0.038 less" in page.text
    assert client.get("/api/baseball").json["trials"] == 12
    assert "LEAK" not in client.get("/api/baseball").text
    assert client.get("/baseball.csv").mimetype == "text/csv"
    assert client.get("/api/runs").json["summary"]["machine_count"] == 1
    doc["hosts"][0].update(state="pimple", rank=32, step=7, pair=1, charge=None, runs=[])
    doc["hosts"][1] = {"machine_id": 2, "state": "waiting", "runs": []}
    save(db, doc)
    page = client.get("/baseball")
    assert "7 of 10 steps" in page.text and "Waiting for an offer" in page.text
    assert "Lowest case cost" not in page.text
    assert "Machine differences" not in page.text
    assert client.get("/api/baseball").json["total"] is None
    doc["hosts"][0]["hourly_rate"] = 2.001
    save(db, doc)
    assert client.get("/api/baseball").status_code == 503
    assert client.get("/").status_code == 200


def test_exact_rank_check_excludes_ties(tmp_path):
    doc = fixture_data()
    db = tmp_path / "trials.sqlite"
    save(db, doc)
    sign = baseball_report(db)["hosts"][0]["paired_sign"]
    assert sign["probability_ci95"] == pytest.approx([0.025 ** (1 / 3), 1.0])
    assert sign["sign_test_p"] == 0.25
    for host in doc["hosts"]:
        for raw in host["runs"]:
            raw["seconds"] = 310
            raw["foam_clock"] = 300
            raw["phases"]["pimple"] = 300
    save(db, doc)
    assert baseball_report(db)["hosts"][0]["paired_sign"] is None


def test_setup_failures_affect_budget_only(tmp_path):
    db = tmp_path / "baseball.sqlite"
    doc = fixture_data()
    save(db, doc)
    clean = baseball_report(db)
    doc["hosts"][0]["failed_setup"] = 0.15
    save(db, doc)
    actual = baseball_report(db)
    assert actual["cheapest"] == clean["cheapest"]
    assert actual["posted"] == pytest.approx(clean["posted"] + 0.15)
    assert actual["total"] == pytest.approx(clean["total"] + 0.15)
    assert actual["hosts"][0]["charge"] == clean["hosts"][0]["charge"]


def test_billing_can_lag_solver_or_cover_active_rental(tmp_path):
    doc = fixture_data()
    db = tmp_path / "baseball.sqlite"
    current = doc["hosts"][0]
    current.update(billed_at=doc["checked"], final_charge=False, failed_setup=0.05)
    for state in ("pimple", "complete"):
        current["state"] = state
        save(db, doc)
        report = baseball_report(db)
        assert report["total"] is None and not report["settled"]
        assert report["posted"] == pytest.approx(2.75)
        assert report["hosts"][0]["billed_at"] == doc["checked"]
    current["final_charge"] = True
    save(db, doc)
    assert baseball_report(db)["settled"]
