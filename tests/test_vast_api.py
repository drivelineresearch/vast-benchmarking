from __future__ import annotations

import io
import urllib.error

import pytest

from vast_benchmarking.vast_api import VastAPIError, VastClient


@pytest.mark.parametrize("status", [429, 503])
def test_request_retries_rate_limit(monkeypatch, status) -> None:
    client = VastClient("unused")
    attempts = 0

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self) -> bytes:
            return b'{"success": true}'

    def urlopen(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise urllib.error.HTTPError(
                "https://example.invalid",
                status,
                "Too Many Requests",
                {"Retry-After": "0"},
                io.BytesIO(b"rate limited"),
            )
        return Response()

    monkeypatch.setattr("vast_benchmarking.vast_api.urllib.request.urlopen", urlopen)
    monkeypatch.setattr("vast_benchmarking.vast_api.time.sleep", lambda _seconds: None)

    assert client.request("GET", "test") == {"success": True}
    assert attempts == 3


def test_request_does_not_replay_rate_limited_instance_creation(monkeypatch) -> None:
    client = VastClient("unused")
    attempts = 0

    def urlopen(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        raise urllib.error.HTTPError(
            "https://example.invalid",
            429,
            "Too Many Requests",
            {},
            io.BytesIO(b"rate limited"),
        )

    monkeypatch.setattr("vast_benchmarking.vast_api.urllib.request.urlopen", urlopen)

    with pytest.raises(VastAPIError, match="returned 429"):
        client.request("PUT", "asks/123/", {"image": "example"})
    assert attempts == 1


def test_missing_instances_is_not_a_cleanup_receipt(monkeypatch):
    client = VastClient("unused")
    for sample in ({}, {"instances": None}, {"instances": [{}]}, {"instances": "invalid"}):
        monkeypatch.setattr(client, "request", lambda *args, result=sample: result)
        with pytest.raises(VastAPIError, match="instance list"):
            client.instances()
    monkeypatch.setattr(client, "request", lambda *args: {"instances": []})
    assert client.instances() == []


def test_exact_offer_request_includes_disk(monkeypatch):
    client = VastClient("unused")
    calls = []

    def capture(query):
        calls.append(query)
        return [{"id": 123, "dph_total": 0.3}]

    monkeypatch.setattr(client, "search_offers", capture)
    assert client.offer(123, disk_gb=68)["id"] == 123
    assert calls[0]["allocated_storage"] == 68


@pytest.mark.parametrize("invalid", [0, -1, float("nan"), float("inf")])
def test_invalid_spend_and_ambiguous_prices_fail_closed(invalid):
    from vast_benchmarking.vast_api import check_limits, offer_rate

    with pytest.raises(VastAPIError):
        check_limits(invalid, 2, 12, 32)
    with pytest.raises(VastAPIError):
        check_limits(20, invalid, 12, 32)
    with pytest.raises(VastAPIError):
        offer_rate({"dph_total": 1, "dph_total_adj": invalid})
    assert offer_rate({"dph_total": 2.04, "dph_total_adj": 1.99}) == 2.04
    assert offer_rate({"dph_total": 1, "search": {"totalHour": 1.25}}) == 1.25
