import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from aw_import_screentime import __main__ as m


@pytest.mark.parametrize("tz", [timezone.utc, timezone(timedelta(hours=-5))])
@pytest.mark.parametrize("value, days_back", [("today", 0), ("Yesterday", 1)])
def test_day_names_mean_start_of_that_day(value, days_back, tz):
    day = datetime.now(tz) - timedelta(days=days_back)

    since = m.parse_since(value, tzinfo=tz)

    assert since == day.replace(hour=0, minute=0, second=0, microsecond=0)


def test_naive_since_is_read_in_utc_when_tz_is_utc(monkeypatch):
    # On a UTC machine the local zone and UTC give the same answer
    monkeypatch.setenv("TZ", "America/New_York")

    since = m.parse_since("2025-10-25 12:00", tzinfo=timezone.utc)

    assert since == datetime(2025, 10, 25, 12, tzinfo=timezone.utc)


def test_device_not_yet_checkpointed_from_wal_is_listed(tmp_path):
    db_path = tmp_path / "sync.db"
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE DevicePeer (device_identifier TEXT, platform INT)")
        writer.commit()
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute("INSERT INTO DevicePeer VALUES ('NEW-PHONE', 2)")
        writer.commit()

        assert m.get_device_ids(db_path) == ["NEW-PHONE"]
    finally:
        writer.close()


def test_sync_db_falls_back_to_immutable(tmp_path, monkeypatch):
    db_path = tmp_path / "sync.db"
    with sqlite3.connect(db_path) as writer:
        writer.execute("CREATE TABLE DevicePeer (device_identifier TEXT, platform INT)")
        writer.execute("INSERT INTO DevicePeer VALUES ('PHONE', 2)")
    real_connect = sqlite3.connect

    def locked_unless_immutable(database, **kwargs):
        if "immutable=1" not in database:
            raise sqlite3.OperationalError("database is locked")
        return real_connect(database, **kwargs)

    monkeypatch.setattr(m.sqlite3, "connect", locked_unless_immutable)

    assert m.get_device_ids(db_path) == ["PHONE"]
