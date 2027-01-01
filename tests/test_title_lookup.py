"""Tests for iTunes title lookup batching and cache behavior."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import requests
from aw_core.models import Event

import aw_import_screentime.__main__ as mod


class FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code}", response=self)


def _events(*bundle_ids):
    return [
        Event(
            timestamp=datetime(2024, 1, 1, tzinfo=timezone.utc),
            duration=timedelta(seconds=1),
            data={"app": b},
        )
        for b in bundle_ids
    ]


def _install_fake_session(monkeypatch, handler):
    calls = []

    class FakeSession:
        def get(self, url, *, params=None, timeout=None):
            calls.append({"url": url, "params": dict(params or {}), "timeout": timeout})
            return handler(dict(params or {}), len(calls))

    monkeypatch.setattr(mod, "_session", FakeSession())
    monkeypatch.setattr(mod, "_BUNDLE_TITLE_POS", {})
    monkeypatch.setattr(mod, "_TITLE_MISS", set())
    return calls


def _ids(call):
    return call["params"]["bundleId"].split(",")


def test_empty_input_does_not_call_network(monkeypatch):
    calls = _install_fake_session(
        monkeypatch, lambda params, n: FakeResp(200, {"resultCount": 0, "results": []})
    )

    mod.enrich_events_with_titles([], storefronts=["us"])

    assert calls == []


def test_batch_partial_and_out_of_order_maps_by_bundle_id(monkeypatch):
    def handler(params, n):
        assert params["country"] == "us"
        assert sorted(_ids({"params": params})) == ["com.a", "com.b", "com.c"]
        return FakeResp(
            200,
            {
                "resultCount": 2,
                "results": [
                    {"bundleId": "com.c", "trackName": "C App"},
                    {"bundleId": "com.a", "trackName": "A App"},
                ],
            },
        )

    calls = _install_fake_session(monkeypatch, handler)
    events = _events("com.a", "com.b", "com.c")

    mod.enrich_events_with_titles(events, storefronts=["us"])

    assert events[0].data["title"] == "A App"
    assert "title" not in events[1].data
    assert events[2].data["title"] == "C App"
    assert len(calls) == 1


def test_bundle_id_case_may_differ_in_the_response(monkeypatch):
    _install_fake_session(
        monkeypatch,
        lambda params, n: FakeResp(
            200, {"results": [{"bundleId": "com.burbn.instagram", "trackName": "Instagram"}]}
        ),
    )
    events = _events("com.burbn.Instagram")

    mod.enrich_events_with_titles(events, storefronts=["us"])

    assert events[0].data["title"] == "Instagram"


def test_unknown_id_not_found_is_remembered(monkeypatch):
    def handler(params, n):
        return FakeResp(200, {"resultCount": 0, "results": []})

    calls = _install_fake_session(monkeypatch, handler)

    mod.enrich_events_with_titles(_events("com.unknown"), storefronts=["us"])
    mod.enrich_events_with_titles(_events("com.unknown"), storefronts=["us"])

    assert len(calls) == 1
    assert calls[0]["params"] == {"bundleId": "com.unknown", "country": "us"}


def test_batch_error_falls_back_to_single_lookup(monkeypatch):
    def handler(params, n):
        ids = _ids({"params": params})
        if n == 1:
            assert sorted(ids) == ["com.a", "com.b"]
            raise requests.ConnectionError("boom")
        assert len(ids) == 1
        bid = ids[0]
        names = {"com.a": "A App", "com.b": "B App"}
        return FakeResp(
            200, {"resultCount": 1, "results": [{"bundleId": bid, "trackName": names[bid]}]}
        )

    calls = _install_fake_session(monkeypatch, handler)
    events = _events("com.a", "com.b")

    mod.enrich_events_with_titles(events, storefronts=["us"])

    assert [e.data["title"] for e in events] == ["A App", "B App"]
    assert len(_ids(calls[0])) == 2
    assert len(calls) == 3


def test_429_does_not_multiply_requests(monkeypatch):
    def handler(params, n):
        return FakeResp(429, {})

    calls = _install_fake_session(monkeypatch, handler)
    events = _events("com.a", "com.b", "com.c")

    mod.enrich_events_with_titles(events, storefronts=["us"])

    assert all("title" not in e.data for e in events)
    assert len(calls) == 1
    assert sorted(_ids(calls[0])) == ["com.a", "com.b", "com.c"]


def test_country_precedence_keeps_first_storefront(monkeypatch):
    def handler(params, n):
        country = params["country"]
        ids = sorted(_ids({"params": params}))
        if country == "sk":
            assert ids == ["com.a", "com.b"]
            return FakeResp(
                200,
                {"resultCount": 1, "results": [{"bundleId": "com.a", "trackName": "A SK"}]},
            )
        if country == "us":
            # com.a resolved in sk; com.b missing in sk (remembered) so only com.b asked in us
            assert ids == ["com.b"]
            return FakeResp(
                200,
                {"resultCount": 1, "results": [{"bundleId": "com.b", "trackName": "B US"}]},
            )
        raise AssertionError(f"unexpected {country} {ids}")

    calls = _install_fake_session(monkeypatch, handler)
    events = _events("com.a", "com.b")

    mod.enrich_events_with_titles(events, storefronts=["sk", "us"])

    assert events[0].data["title"] == "A SK"
    assert events[1].data["title"] == "B US"
    us_calls = [c for c in calls if c["params"]["country"] == "us"]
    assert len(us_calls) == 1
    assert _ids(us_calls[0]) == ["com.b"]


def test_429_during_single_fallback_stops(monkeypatch):
    def handler(params, n):
        if n == 1:
            raise requests.ConnectionError("boom")
        return FakeResp(429, {})

    calls = _install_fake_session(monkeypatch, handler)
    events = _events("com.a", "com.b", "com.c")

    mod.enrich_events_with_titles(events, storefronts=["us"])

    assert all("title" not in e.data for e in events)
    # 1 failed batch + 1 single that got 429, then stop
    assert len(calls) == 2
    assert len(_ids(calls[1])) == 1


def _found(params):
    return FakeResp(
        200,
        {"results": [{"bundleId": b, "trackName": f"Title {b}"} for b in _ids({"params": params})]},
    )


def test_many_apps_are_split_into_batches(monkeypatch):
    calls = _install_fake_session(monkeypatch, lambda params, n: _found(params))
    ids = [f"com.app{i}" for i in range(41)]
    events = _events(*ids)

    mod.enrich_events_with_titles(events, storefronts=["us"])

    assert [len(_ids(c)) for c in calls] == [20, 20, 1]
    assert sorted(b for c in calls for b in _ids(c)) == sorted(ids)
    assert [e.data["title"] for e in events] == [f"Title {b}" for b in ids]


def test_429_in_a_later_batch_keeps_earlier_titles(monkeypatch):
    calls = _install_fake_session(
        monkeypatch, lambda params, n: _found(params) if n == 1 else FakeResp(429, {})
    )
    events = _events(*(f"com.app{i}" for i in range(41)))

    mod.enrich_events_with_titles(events, storefronts=["us"])

    assert len(calls) == 2
    assert {e.data["app"] for e in events if "title" in e.data} == set(_ids(calls[0]))
