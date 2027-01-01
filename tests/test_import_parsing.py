"""Reading Biome files into intervals: deleted, undated, misordered and unreadable data."""

import json
import os
import struct
import zlib
from pathlib import Path

import pytest
from typer.testing import CliRunner

import aw_import_screentime.__main__ as mod

BASE_CF = 780_000_000.0  # 2025-09
WRITTEN, DELETED = 1, 3


def pb(bundle, cf=None, fg=True):
    ev = mod.AppInFocusEventPb()
    ev.bundle_id = bundle
    ev.in_foreground = 1 if fg else 0
    if cf is not None:
        ev.cf_absolute_time = cf
    return ev


def write_segb(path: Path, events, *, mtime, state=WRITTEN):
    """Write a minimal SEGB v2 file."""
    body = trailer = b""
    for event in events:
        payload = event.SerializeToString()
        body += struct.pack("<Ii", zlib.crc32(payload), 0) + payload
        trailer += struct.pack("<2id", len(body), state, BASE_CF)
        body += b"\0" * (-len(body) % 4)
    header = struct.pack("<4sid16s", b"SEGB", len(events), BASE_CF, b"\0" * 16)
    path.write_bytes(header + body + trailer)
    os.utime(path, (mtime, mtime))


def session(bundle, start, end):
    return [pb(bundle, BASE_CF + start), pb(bundle, BASE_CF + end, fg=False)]


@pytest.fixture
def streams(tmp_path, monkeypatch):
    root = tmp_path / "streams"
    for dev in ("dev1", "dev2"):
        (root / dev).mkdir(parents=True)
    monkeypatch.setattr(mod, "STREAMS_DIR", root)
    monkeypatch.setattr(mod, "get_device_ids", lambda *a, **k: ["dev1", "dev2"])
    monkeypatch.setattr(mod, "enrich_events_with_titles", lambda *a, **k: None)
    return root


def run(tmp_path, *args):
    return CliRunner().invoke(
        mod.app,
        ["--config", str(tmp_path / "none.toml"), "--log-level", "ERROR", *args],
    )


def preview(tmp_path):
    """Return the exit code, and per device the unreadable count and {app: seconds}."""
    result = run(tmp_path, "events", "preview")
    return result.exit_code, {
        d["device_id"]: (
            d["files_unreadable"],
            {e["data"]["app"]: e["duration_seconds"] for e in d["events"]},
        )
        for d in json.loads(result.stdout)
    }


def test_deleted_entries_are_not_imported(tmp_path):
    path = tmp_path / "f"
    write_segb(path, session("com.a", 0, 60), mtime=1)
    assert len(list(mod.iter_app_in_focus_events(path))) == 2
    write_segb(path, session("com.a", 0, 60), mtime=1, state=DELETED)
    assert list(mod.iter_app_in_focus_events(path)) == []


def test_files_are_stitched_in_event_order_not_mtime_order(tmp_path, streams):
    write_segb(streams / "dev1" / "100", [pb("com.a", BASE_CF)], mtime=2_000)
    write_segb(
        streams / "dev1" / "200",
        [pb("com.a", BASE_CF + 600, fg=False), *session("com.b", 600, 900)],
        mtime=1_000,
    )
    code, devices = preview(tmp_path)
    assert (code, devices["dev1"]) == (0, (0, {"com.a": 600.0, "com.b": 300.0}))


def test_an_unreadable_file_does_not_stop_the_other_files_or_devices(tmp_path, streams):
    write_segb(streams / "dev1" / "100", session("com.a", 0, 60), mtime=1_000)
    (streams / "dev1" / "200").write_bytes(b"")  # Biome is still creating it
    write_segb(streams / "dev2" / "100", session("com.b", 0, 30), mtime=1_000)
    code, devices = preview(tmp_path)
    assert code == 0
    assert devices == {"dev1": (1, {"com.a": 60.0}), "dev2": (0, {"com.b": 30.0})}


@pytest.mark.parametrize("unreadable_mtime", [500, 2_000, 9_000])
@pytest.mark.parametrize("last_mtime", [700, 3_000])
def test_no_interval_is_stitched_across_an_unreadable_file(
    tmp_path, streams, unreadable_mtime, last_mtime
):
    # Whatever the modification times say about where the gap is.
    dev = streams / "dev1"
    write_segb(
        dev / "100", [*session("com.a", 0, 60), pb("com.a", BASE_CF + 100)], mtime=1_000
    )
    (dev / "200").write_bytes(b"")
    os.utime(dev / "200", (unreadable_mtime, unreadable_mtime))
    write_segb(dev / "300", session("com.b", 7200, 7260), mtime=last_mtime)
    _, devices = preview(tmp_path)
    assert devices["dev1"] == (1, {"com.a": 60.0, "com.b": 60.0})


def test_exit_code_is_1_if_no_file_could_be_read(tmp_path, streams):
    assert preview(tmp_path)[0] == 0  # no files at all is no error
    (streams / "dev1" / "100").write_bytes(b"")
    assert preview(tmp_path) == (1, {"dev1": (1, {}), "dev2": (0, {})})


def test_import_reports_unreadable_files(tmp_path, streams, monkeypatch):
    write_segb(streams / "dev1" / "100", session("com.a", 0, 60), mtime=1_000)
    (streams / "dev1" / "200").write_bytes(b"")
    written = []
    monkeypatch.setattr(mod, "ActivityWatchClient", lambda **k: None)
    monkeypatch.setattr(
        mod, "ensure_and_emit", lambda s, dev, evs: written.extend(evs) or len(evs)
    )
    result = run(tmp_path, "events", "import")
    assert result.exit_code == 0
    assert [e.data["app"] for e in written] == ["com.a"]
    first, second = json.loads(result.stdout)
    assert (first["files_unreadable"], first["events_emitted"]) == (1, 1)
    assert (second["files_unreadable"], second["events_emitted"]) == (0, 0)


def test_the_file_command_still_fails_on_an_unreadable_file(tmp_path):
    path = tmp_path / "f"
    path.write_bytes(b"")
    assert run(tmp_path, "file", str(path)).exit_code == 1


def test_a_record_without_timestamp_starts_no_interval():
    events = [pb("com.a"), *session("com.b", 0, 60)]
    assert events[0].cf_absolute_time == 0.0  # proto3: not None
    stitched = list(mod.stitch_intervals(events, tzinfo=mod.UTC))
    assert [e.data["app"] for e in stitched] == ["com.b"]


def test_watch_drops_a_record_without_timestamp(streams):
    write_segb(
        streams / "dev1" / "100", [pb("com.a"), pb("com.b", BASE_CF)], mtime=1_000
    )
    res = mod.read_new_events_for_device("dev1", mod.DeviceState())
    assert [e.bundle_id for e in res.events] == ["com.b"]
