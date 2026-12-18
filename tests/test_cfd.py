from __future__ import annotations

import sys
import tarfile
import time
from copy import deepcopy

import pytest

from vast_benchmarking import batch_runner, cfd, cli, runner, system_info, vast_runner
from vast_benchmarking.scoring import relative_scores
from vast_benchmarking.storage import ingest_json, save_result
from vast_benchmarking.web import create_app


def solver_log(ranks=14):
    return (
        f"Build : synthetic OPENFOAM=2406\nArch : LSB;label=32;scalar=64\nnProcs : {ranks}\n"
        + "".join(
            f"Time = {i / 1000}\n" + "GAMG: Solving for p,\n" * 8 + "ExecutionTime = 1 s\n"
            for i in range(1, 13)
        )
        + "End\n"
    )


def test_core_count_respects_affinity_smt_and_socket(tmp_path, monkeypatch):
    for cpu, socket, core in [(1, 0, 3), (2, 0, 3), (3, 1, 3), (4, 1, 4)]:
        folder = tmp_path / f"cpu{cpu}/topology"
        folder.mkdir(parents=True)
        (folder / "physical_package_id").write_text(str(socket))
        (folder / "core_id").write_text(str(core))
    monkeypatch.setattr(cfd.os, "sched_getaffinity", lambda _: {1, 2, 3})
    assert cfd.physical_cores(tmp_path) == 2


def test_nested_v2_quota(tmp_path):
    (tmp_path / "slice/task").mkdir(parents=True)
    membership = tmp_path / "membership"
    membership.write_text("0::/slice/task\n")
    (tmp_path / "cpu.max").write_text("3200000 100000")
    (tmp_path / "slice/cpu.max").write_text("1399000 100000")
    (tmp_path / "slice/task/cpu.max").write_text("max 100000")
    assert system_info._v2_quota(tmp_path, membership) == 13.99


@pytest.mark.parametrize("cores,quota", [(13, 28), (32, 13.99)])
def test_capacity_shortfall_stops_before_mesh(tmp_path, monkeypatch, cores, quota):
    monkeypatch.setattr(cfd, "physical_cores", lambda: cores)
    metrics, errors = cfd.run_cfd("cfd-14", {"cpu_effective": quota}, str(tmp_path), 0)
    assert not metrics and "exceed" in errors[0]
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "before,after",
    [
        ("2406", "2312"),
        ("scalar=64", "scalar=32"),
        ("nProcs : 14", "nProcs : 12"),
        ("Time = 0.012", ""),
        ("Solving for p,", ""),
        ("1 s", "nan s"),
    ],
)
def test_invalid_solver_output(before, after):
    with pytest.raises(ValueError):
        cfd._solver_metric(solver_log().replace(before, after), list(range(12)), 14)


def test_worker_timeout_nonfinite_and_truncation(tmp_path):
    with pytest.raises(TimeoutError):
        cfd._execute(
            [sys.executable, "-c", "import time; time.sleep(10)"], tmp_path, time.monotonic() + 0.1
        )
    with pytest.raises(ValueError, match="Non-finite"):
        cfd._execute(
            [sys.executable, "-c", "print('residual = -Inf')"], tmp_path, time.monotonic() + 5
        )
    with pytest.raises(ValueError, match="failed"):
        cfd._execute([sys.executable, "-c", "print('incomplete')"], tmp_path, time.monotonic() + 5)


def test_cfd_profile_integration(tmp_path, monkeypatch, sample_result):
    monkeypatch.setattr(
        runner, "collect_system_info", lambda *a, **kw: {"cpu_effective": 32.5, "gpus": []}
    )
    monkeypatch.setattr(cfd, "physical_cores", lambda: 32)
    monkeypatch.setattr(cfd.shutil, "which", lambda cmd: cmd)

    def execute(cmd, case, deadline):
        assert case.parent.parent == tmp_path
        if cmd[0] == "blockMesh":
            return "nCells: 1000000", []
        if cmd[0] == "decomposePar":
            assert "method scotch;" in (case / "system/decomposeParDict").read_text()
            return "", []
        assert cmd[-2:] == ["pimpleFoam", "-parallel"]
        ranks = int(cmd[cmd.index("-np") + 1])
        return solver_log(ranks), [0, 100, *range(101, 111)]

    monkeypatch.setattr(cfd, "_execute", execute)
    db = tmp_path / "db.sqlite"
    save_result(db, sample_result)
    for profile in ("cfd-32", "cfd-14", "cfd-14"):
        run = runner.run_benchmark(
            profile=profile, disk_dir=str(tmp_path), db_path=str(db), vast=sample_result.vast
        )
        assert run.status == "complete"
        assert run.metrics[-1].value == 3600
        assert not list(tmp_path.glob("vast-cfd-*"))
    bad = deepcopy(run)
    bad.run_id = "bad-hash"
    bad.metrics[-1].metadata["case_sha256"] = "different"
    artifact = tmp_path / "bad.json"
    artifact.write_text(bad.to_json())
    assert ingest_json(db, artifact).status == "partial"
    client = create_app(str(db)).test_client()
    payload = client.get("/api/runs").get_json()
    assert payload["summary"]["complete_count"] == 3
    assert payload["summary"]["excluded_count"] == 2
    boards = payload["leaderboards"]
    assert len(boards["gpu_cv"]["rows"]) == 1
    assert len(boards["cfd-32"]["rows"]) == 1
    rows = boards["cfd-14"]["rows"]
    assert len(rows) == 1 and rows[0]["run_id"] == run.run_id
    assert rows[0]["value_per_dollar"] == 7200
    assert b"7.20k steps/$" in client.get("/?metric=cfd-14").data
    assert b"Case SHA-256" in client.get(f"/runs/{run.run_id}").data
    assert relative_scores([sample_result.to_dict()])[0]["relative_score"] == 100


def test_cfd_rental_profile_and_archive(tmp_path):
    args = ["--profile", "cfd-32"]
    assert cli.build_parser().parse_args(["run", *args]).profile == "cfd-32"
    batch = batch_runner.build_parser().parse_args(["--manifest", "unused", *args])
    cmd = batch_runner._child_command(
        batch, {"offer_id": 1, "category": "cfd", "label": "sample", "hourly_rate": 1.0}
    )
    offer = vast_runner.build_parser().parse_args(cmd[3:])
    with pytest.raises(RuntimeError, match="OpenFOAM"):
        vast_runner.check_worker_image(offer.profile, offer.image)
    assert "torch" not in vast_runner._worker_probe(True)
    assert "torch.cuda" in vast_runner._worker_probe(False)
    (tmp_path / ".env").write_text("private")
    case = tmp_path / "src/vast_benchmarking/cavity/0/U"
    case.parent.mkdir(parents=True)
    case.write_text("sample")
    archive = vast_runner._project_archive(tmp_path)
    try:
        with tarfile.open(archive) as contents:
            assert contents.getnames() == ["src/vast_benchmarking/cavity/0/U"]
    finally:
        archive.unlink()
