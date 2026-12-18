from __future__ import annotations

import csv
import io
import json
from copy import deepcopy

import pytest

from vast_benchmarking import runner, system_info
from vast_benchmarking.inventory import inventory
from vast_benchmarking.models import Metric
from vast_benchmarking.storage import list_runs, record_rental_event, save_result
from vast_benchmarking.validation import benchmark_status
from vast_benchmarking.web import create_app


def test_cpu_profile_is_independent_of_cuda(monkeypatch, tmp_path, sample_result):
    def collect(path, *, cpu_only):
        assert cpu_only
        return {"cpu_effective": 137.75, "gpus": []}

    def forbidden(*args):
        pytest.fail("CPU profile must never start a GPU phase")

    def fake(category):
        return lambda *args: ([m for m in sample_result.metrics if m.category == category], [])

    monkeypatch.setattr(runner, "collect_system_info", collect)
    monkeypatch.setattr(runner, "run_gpu_benchmarks", forbidden)
    for category in ("cpu", "memory", "disk"):
        monkeypatch.setattr(runner, f"run_{category}_benchmarks", fake(category))
    result = runner.run_benchmark(profile="cpu", disk_dir=str(tmp_path))
    assert result.status == "complete"
    assert not result.gpu_results and "cuda_timing" not in result.config
    assert result.config["cpu_worker_limit"] == 0
    status, issues = benchmark_status(
        profile="cpu",
        system=result.system,
        metrics=sample_result.metrics,
        gpu_results=[],
        elapsed_seconds=2,
        max_seconds=90,
    )
    assert status == "partial" and "CPU-only" in issues[0]


def test_memory_limits_across_cgroups(tmp_path):
    (tmp_path / "parent/child").mkdir(parents=True)
    member = tmp_path / "membership"
    member.write_text("0::/parent/child\n")
    (tmp_path / "memory.max").write_text("max")
    (tmp_path / "parent/memory.max").write_text("4321")
    (tmp_path / "parent/child/memory.max").write_text("5566")
    assert system_info._memory_limit(tmp_path, member) == 4321
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory/memory.limit_in_bytes").write_text("9223372036854771712")
    assert system_info._memory_limit(tmp_path, member) == 4321


def test_campaign_scope_specs_and_failures(tmp_path, sample_result):
    db = tmp_path / "sample.sqlite"
    old = deepcopy(sample_result)
    old.run_id = "previous"
    old.vast.update(instance_id=23, hourly_rate=6.0)
    save_result(db, old)
    sample_result.vast.update(campaign="synthetic", pool="gpu", geolocation="Nevada, US")
    sample_result.system.update(memory_effective_bytes=4 * 1024**3, cpu_effective=137.75)
    save_result(db, sample_result)
    attempt = dict(
        machine_id=456,
        instance_id=789,
        offer_id=123,
        pool="gpu",
        hourly_rate=0.5,
        cost=0.04,
        charges={"disk": 0.001},
        location="Nevada, US",
        outcome="Complete",
        specs={"cpu_cores_effective": 144, "gpu_name": "card", "num_gpus": 2},
    )
    failed = dict(
        machine_id=991,
        instance_id=321,
        offer_id=919,
        pool="cpu",
        hourly_rate=0.75,
        cost=None,
        location="London, GB",
        outcome="Startup deadline",
        specs={"cpu_name": "=formula()", "public_ipaddr": "private"},
    )
    campaign = {
        "id": "synthetic",
        "title": "Synthetic test",
        "cost": 0.04,
        "budget": 20,
        "checked": "2026-01-01T00:00:00Z",
        "rented": 2,
        "max_machines": 30,
        "active": 0,
        "rate_cap": 2,
        "missing_charges": 1,
        "attempts": [attempt, failed],
    }
    db.with_suffix(".campaign.json").write_text(json.dumps(campaign))
    record_rental_event(
        db,
        recorded_at=old.started_at,
        action="created",
        instance_id=23,
        offer_id=123,
        hourly_rate=6.0,
        account_credit=846.49,
        estimated_cost=0.0,
        details={},
    )
    client = create_app(str(db)).test_client()
    response = client.get("/api/runs?scope=latest")
    assert "private" not in response.text and "846.49" not in response.text
    latest = response.get_json()
    assert len(latest["all_runs"]) == 1 and len(latest["inventory"]) == 2
    assert latest["summary"]["machine_count"] == 1
    assert "minimum_credit" not in latest["rentals"]
    assert latest["inventory"]["789"]["groups"]["Rental"]["Disk charge ($)"] == 0.001
    assert latest["inventory"]["789"]["groups"]["Measured"]["Effective vCPU"] == 137.75
    assert latest["inventory"]["789"]["groups"]["Measured"]["Usable RAM (GiB)"] == 4
    assert latest["inventory"]["321"]["results"] == {}
    assert latest["inventory"]["321"]["effective"] is None
    assert latest["leaderboards"]["gpu_cv"]["value_leader"]["hourly_rate"] == 0.5
    assert len(client.get("/api/runs").get_json()["all_runs"]) == 2
    assert client.get("/api/runs?scope=archive").get_json()["all_runs"][0]["run_id"] == "previous"
    assert "Startup deadline" in client.get("/").text
    assert "6.000/h" not in client.get("/").text
    assert "6.000/h" in client.get("/?scope=archive").text
    assert "No complete results" in client.get("/?pool=cpu").text
    assert b"Machine #456" in client.get("/?region=na&pool=gpu").data
    csv_file = client.get("/inventory.csv")
    assert "attachment" in csv_file.headers["Content-Disposition"]
    assert "private" not in csv_file.text and "846.49" not in csv_file.text
    entries = list(csv.DictReader(io.StringIO(csv_file.text)))
    assert len(entries) == 2
    assert entries[0]["Vast listing / Offered vCPU"] == "144"
    assert entries[0]["Benchmark results / Images/$"] == "17280000.0"
    assert entries[1]["Vast listing / CPU model"] == "'=formula()"
    assert entries[1]["Rental / Charged ($)"] == ""
    assert entries[1]["Benchmark results / GPU CV throughput (images/s)"] == ""
    prefix = {"X-Forwarded-Prefix": "/bench"}
    for url in ("/", "/compare?rental=321&rental=789", "/runs/" + sample_result.run_id):
        response = client.get(url, headers=prefix)
        assert response.status_code == 200
        assert 'href="/bench/' in response.text
    for url in (
        "/compare",
        "/compare?rental=23",
        "/?scope=unknown",
        "/?region=zz",
        "/?pool=nope",
        "/?metric=unknown",
    ):
        assert client.get(url).status_code == 400


def test_compare_limit_and_pareto_ties(tmp_path, sample_result):
    db = tmp_path / "test.sqlite"
    for i, (speed, rate) in enumerate([(4, 1), (3, 1), (4, 2), (2, 0.25), (6, None)]):
        sample_result.run_id = str(i)
        sample_result.vast.update(machine_id=i + 1, instance_id=i + 10, hourly_rate=rate)
        sample_result.metrics[0].value = speed
        save_result(db, sample_result)
    client = create_app(str(db)).test_client()
    keys = "/compare?rental=10&rental=11&rental=12&rental=13"
    assert client.get(keys).status_code == 200
    assert client.get(keys + "&rental=14").status_code == 400
    board = client.get("/api/runs").get_json()["leaderboards"]["gpu_cv"]
    assert board["value_leader"]["machine_id"] == 4
    assert [r["machine_id"] for r in board["rows"] if r.get("frontier")] == [1, 4]
    assert board["rows"][0]["value_per_dollar"] is None


def test_only_scale_matching_rental_and_complete_measurements(tmp_path, sample_result):
    db = tmp_path / "test.sqlite"
    for instance, ranks, status in ((8, 14, "complete"), (9, 32, "complete"), (8, 32, "partial")):
        sample_result.run_id = f"{instance}-{ranks}"
        sample_result.profile = f"cfd-{ranks}"
        sample_result.vast["instance_id"] = instance
        sample_result.status = status
        sample_result.metrics = [
            Metric(f"cfd.pimple2406.cavity_v1.r{ranks}.steps_per_hour", ranks, "steps/h", "cfd")
        ]
        save_result(db, sample_result)
    before = inventory(list_runs(db), [])
    assert before["8"]["scale"] is None and before["9"]["scale"] is None
    sample_result.status = "complete"
    save_result(db, sample_result)
    after = inventory(list_runs(db), [])
    assert after["8"]["scale"] == round(32 / 14, 3)
    assert after["9"]["scale"] is None


def test_provider_metadata_keeps_specs_without_access_details():
    from vast_benchmarking.inventory import public_specs

    published = {
        "gpu_name": "Example",
        "cpu_name": "Sample",
        "gpu_ram": 16384,
        "verification": "verified",
    }
    assert (
        public_specs(
            {
                **published,
                "ssh_host": "host",
                "hostname": "host",
                "public_ipaddr": "private",
                "env": "entry",
                "disk_name": {"nested": "ignored"},
            }
        )
        == published
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_invalid_cpu_rate_stops_run_before_next_phase(monkeypatch, sample_result, bad):
    sample_result.metrics[0].value = bad
    monkeypatch.setattr(runner, "collect_system_info", lambda *a, **kw: {})
    monkeypatch.setattr(runner, "run_cpu_benchmarks", lambda cfg: (sample_result.metrics, []))
    monkeypatch.setattr(runner, "run_memory_benchmarks", lambda cfg: pytest.fail("continued"))
    with pytest.raises(ValueError, match="Non-finite benchmark metric during cpu"):
        runner.run_benchmark(profile="cpu")
    with pytest.raises(ValueError):
        sample_result.to_json()


def test_inventory_uses_latest_complete_run_and_device_order(sample_result, tmp_path):
    db = tmp_path / "bench.sqlite"
    sample_result.gpu_results = [
        {"device_index": 1, "cv_images_per_sec": 1201, "gemm_tflops": {"heavy": 45}},
        {"device_index": 0, "cv_images_per_sec": 1199, "gemm_tflops": {"heavy": 35}},
    ]
    save_result(db, sample_result)
    sample_result.run_id = "unfinished"
    sample_result.status = "partial"
    sample_result.finished_at = "2026-08-22T12:03:00+00:00"
    sample_result.gpu_results = sample_result.gpu_results[:1]
    save_result(db, sample_result)
    record = inventory(list_runs(db), [])["789"]
    assert record["run_id"] != "unfinished"
    assert record["groups"]["Per GPU"]["Vision (images/s)"] == "1199, 1201"
    assert record["groups"]["Per GPU"]["Heavy FP16 (TFLOP/s)"] == "35, 45"
    assert record["groups"]["Benchmark results"]["Mean images/s per GPU"] == 1200
    assert record["groups"]["OpenFOAM"]["14 ranks · cells"] is None
    client = create_app(str(db)).test_client()
    assert b"Per GPU" in client.get("/compare?rental=789").data
    assert b">OpenFOAM<" not in client.get("/compare?rental=789").data
