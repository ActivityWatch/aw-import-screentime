import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import aw_import_screentime.__main__ as mod


@pytest.fixture
def sync_db(monkeypatch, tmp_path: Path) -> Path:
    path = tmp_path / "sync.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE DevicePeer (device_identifier TEXT, platform INT)")
    monkeypatch.setattr(mod, "SYNC_DB_PATH", path)
    monkeypatch.setattr(mod, "STREAMS_DIR", tmp_path / "remote")
    return path


def add_devices(path: Path, *rows: tuple[str, int]) -> None:
    with sqlite3.connect(path) as conn:
        conn.executemany("INSERT INTO DevicePeer VALUES (?, ?)", rows)


# A path that never exists, so the CLI falls back to built-in defaults instead
# of reading the developer's saved configuration.
ISOLATED_CONFIG_PATH = Path("/nonexistent/aw-import-screentime-test-config.toml")


def run_json(*args: str) -> list[dict]:
    result = CliRunner().invoke(mod.app, ["--config", str(ISOLATED_CONFIG_PATH), *args])
    assert result.exit_code == 0, result.output
    # Log lines can precede the JSON, depending on the click version.
    start = re.search(r"^\[", result.stdout, re.MULTILINE)
    assert start, result.stdout
    return json.loads(result.stdout[start.start() :])


@pytest.mark.parametrize("command", [["devices"], ["events", "preview"]])
def test_commands_find_an_ipad_recorded_as_platform_1(sync_db, command) -> None:
    add_devices(sync_db, ("mac", 4), ("ipad", 1))

    assert [d["device_id"] for d in run_json(*command)] == ["ipad"]


def test_import_reads_an_ipad_recorded_as_platform_1(sync_db, monkeypatch) -> None:
    add_devices(sync_db, ("mac", 4), ("ipad", 1))
    monkeypatch.setattr(mod, "ActivityWatchClient", lambda **kwargs: SimpleNamespace())
    monkeypatch.setattr(mod, "ensure_and_emit", lambda sink, device, events: 0)

    assert [d["device_id"] for d in run_json("events", "import")] == ["ipad"]


def test_device_recorded_under_both_platforms_is_listed_once(sync_db) -> None:
    add_devices(sync_db, ("ipad", 1), ("phone", 1), ("phone", 2))

    assert mod.find_device_ids(sync_db) == ["phone", "ipad"]


def test_explicit_platform_returns_only_that_platform(sync_db) -> None:
    add_devices(sync_db, ("mac", 4), ("ipad", 1), ("phone", 2))

    for platform, expected in (("4", "mac"), ("1", "ipad"), ("2", "phone")):
        found = run_json("devices", "--platform", platform)
        assert [d["device_id"] for d in found] == [expected]


def test_sync_gap_is_clamped_and_normal_intervals_are_kept() -> None:
    hour = 3600.0
    events = [
        SimpleNamespace(bundle_id=app, cf_absolute_time=at, in_foreground=True)
        for app, at in (("a", hour), ("b", 190.79 * hour), ("c", 193.52 * hour))
    ]

    stitched = list(mod.stitch_intervals(events, tzinfo=timezone.utc))

    assert [e.data["app"] for e in stitched] == ["a", "b"]
    assert stitched[0].duration.total_seconds() == mod.MAX_INTERVAL_SECONDS
    assert stitched[1].duration.total_seconds() == pytest.approx(2.73 * hour)
    assert stitched[0].timestamp == datetime(2001, 1, 1, 1, tzinfo=timezone.utc)


def test_commands_ignore_a_saved_watch_device_filter(
    sync_db, tmp_path: Path, monkeypatch
) -> None:
    """A developer's saved watch.device filter must not leak into these tests."""
    saved_config = tmp_path / "saved.toml"
    saved_config.write_text('[watch]\ndevice = ["not-the-fixture-device"]\n')
    monkeypatch.setattr(mod, "DEFAULT_CONFIG_PATH", saved_config)
    add_devices(sync_db, ("mac", 4), ("ipad", 1))

    assert [d["device_id"] for d in run_json("events", "preview")] == ["ipad"]
