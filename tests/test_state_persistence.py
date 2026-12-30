import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

import aw_import_screentime.__main__ as mod


def make_focus_event(bundle_id: str, cf_absolute_time: float, in_foreground: bool):
    return SimpleNamespace(
        bundle_id=bundle_id,
        cf_absolute_time=cf_absolute_time,
        in_foreground=in_foreground,
    )


@pytest.fixture
def state_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state_dir = tmp_path / "state"
    monkeypatch.setattr(mod, "STATE_DIR", state_dir)
    monkeypatch.setattr(mod, "STATE_FILE", state_dir / "state.json")
    monkeypatch.setattr(mod, "LEGACY_STATE_FILE", tmp_path / "legacy-state.json")
    monkeypatch.setattr(mod.save_device_states, "_warned", False, raising=False)
    return state_dir / "state.json"


def test_failed_state_write_keeps_previous_state(
    state_paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod.save_device_states(
        {
            "device-1": mod.DeviceState(
                last_cf=500.0,
                open_interval=mod.OpenIntervalState("com.example.a", 480.0),
            )
        }
    )
    assert mod.load_device_states()["device-1"].last_cf == 500.0

    def dump_then_enospc(obj, f, *args, **kwargs):
        f.write('{"last_cf": {"device-1": 6')  # partial write, then disk full
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as m:
        m.setattr(mod.json, "dump", dump_then_enospc)
        mod.save_device_states({"device-1": mod.DeviceState(last_cf=600.0)})

    loaded = mod.load_device_states()
    assert loaded["device-1"].last_cf == 500.0
    assert loaded["device-1"].open_interval == mod.OpenIntervalState(
        "com.example.a", 480.0
    )
    assert list(state_paths.parent.iterdir()) == [state_paths]


def test_load_device_states_warns_on_corrupt_state_file(
    state_paths: Path, caplog: pytest.LogCaptureFixture
) -> None:
    state_paths.parent.mkdir(parents=True)
    state_paths.write_text('{"last_cf": {"device-1": 6', encoding="utf-8")

    with caplog.at_level(logging.DEBUG, logger=mod.logger.name):
        assert mod.load_device_states() == {}

    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warnings, "corrupt state file should be logged at WARNING"


def test_load_device_states_is_quiet_when_state_file_missing(
    state_paths: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger=mod.logger.name):
        assert mod.load_device_states() == {}

    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


# --------------------------------------------------------------------------------------
# Harness that drives the real `watch` main loop with fakes
# --------------------------------------------------------------------------------------


class StopLoop(Exception):
    pass


class FakeClient:
    def __init__(self, *args, **kwargs):
        self.client_hostname = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class FakeSink:
    def __init__(self, client, bucket_suffix=None):
        pass

    def ensure_bucket(self, device_id):
        return f"bucket-{device_id}"

    def emit(self, bucket_id, events):
        return len(events)


class FakeObserver:
    def schedule(self, handler, path, recursive=False):
        pass

    def start(self):
        pass

    def stop(self):
        pass

    def join(self, timeout=None):
        pass


def run_watch(tmp_path, monkeypatch, ids, *, read_fn, extra_args=()):
    streams = tmp_path / "streams"
    for device_id in ids:
        (streams / device_id).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(mod, "STREAMS_DIR", streams)
    monkeypatch.setattr(mod, "get_device_ids", lambda db, platform=2: list(ids))
    monkeypatch.setattr(mod, "ActivityWatchClient", FakeClient)
    monkeypatch.setattr(mod, "ActivityWatchSink", FakeSink)
    monkeypatch.setattr(mod, "Observer", FakeObserver)
    monkeypatch.setattr(mod, "WATCH_SAFETY_RESCAN_SECONDS", 0.01)
    monkeypatch.setattr(
        mod, "enrich_events_with_titles", lambda events, storefronts: None
    )
    monkeypatch.setattr(mod, "read_new_events_for_device", read_fn)
    # init_logging sets logger.propagate=False, which would hide records from
    # caplog in tests that run afterwards.
    monkeypatch.setattr(mod, "init_logging", lambda level: None)
    return CliRunner().invoke(
        mod.app,
        [
            "--config",
            str(tmp_path / "missing.toml"),
            "--log-level",
            "ERROR",
            "watch",
            *extra_args,
        ],
    )


def test_watch_with_device_filter_preserves_other_devices_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_paths: Path
) -> None:
    mod.save_device_states(
        {
            "device-a": mod.DeviceState(last_cf=100.0),
            "device-b": mod.DeviceState(
                last_cf=777.0,
                open_interval=mod.OpenIntervalState("com.example.b", 700.0),
            ),
        }
    )
    calls = {"n": 0}

    def read_fn(device_id, state, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return mod.NewEvents(
                [make_focus_event("com.example.a", 200.0, True)],
                tmp_path / "segb-file",
                200.0,
                True,
            )
        raise StopLoop()

    result = run_watch(
        tmp_path,
        monkeypatch,
        ["device-a", "device-b"],
        read_fn=read_fn,
        extra_args=["--device", "device-a"],
    )

    assert isinstance(result.exception, StopLoop), repr(result.exception)
    loaded = mod.load_device_states()
    assert loaded["device-a"].last_cf == 200.0
    assert loaded["device-a"].open_interval == mod.OpenIntervalState(
        "com.example.a", 200.0
    )
    assert loaded["device-b"].last_cf == 777.0
    assert loaded["device-b"].open_interval == mod.OpenIntervalState(
        "com.example.b", 700.0
    )
    # Sanity: the on-disk payload is still a well-formed state file.
    assert set(json.loads(state_paths.read_text())["devices"]) == {
        "device-a",
        "device-b",
    }


def test_merge_save_keeps_progress_written_by_another_watcher(
    state_paths: Path,
) -> None:
    # Watcher A loaded its snapshot at startup, then watcher B advanced device-b.
    mod.save_device_states({"device-a": mod.DeviceState(last_cf=100.0)})
    mod.save_device_states(
        {
            "device-b": mod.DeviceState(
                last_cf=900.0,
                open_interval=mod.OpenIntervalState("com.example.b", 880.0),
            )
        },
        merge=True,
    )

    # A flushes only its own device; B's newer state must survive.
    mod.save_device_states({"device-a": mod.DeviceState(last_cf=150.0)}, merge=True)

    loaded = mod.load_device_states()
    assert loaded["device-a"].last_cf == 150.0
    assert loaded["device-b"].last_cf == 900.0
    assert loaded["device-b"].open_interval == mod.OpenIntervalState(
        "com.example.b", 880.0
    )


def test_concurrent_merge_saves_do_not_lose_updates(state_paths: Path) -> None:
    import threading

    # Real flock serializes separate file descriptors, even within one process.
    ids = [f"device-{i}" for i in range(8)]
    barrier = threading.Barrier(len(ids))

    def flush(device_id: str) -> None:
        barrier.wait()
        for n in range(5):
            mod.save_device_states(
                {device_id: mod.DeviceState(last_cf=float(n))}, merge=True
            )

    threads = [threading.Thread(target=flush, args=(d,)) for d in ids]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert set(mod.load_device_states()) == set(ids)


def test_save_creates_private_file_regardless_of_umask(state_paths: Path) -> None:
    import os
    import stat

    old = os.umask(0o022)
    try:
        mod.save_device_states({"device-1": mod.DeviceState(last_cf=1.0)})
        mod.save_device_states({"device-1": mod.DeviceState(last_cf=2.0)})
    finally:
        os.umask(old)

    assert stat.S_IMODE(state_paths.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "content", ['{"devices": null}', '{"devices": null, "last_cf": 3}', "[1, 2]", "{}"]
)
def test_load_warns_on_unrecognized_state_layout(
    state_paths: Path, caplog: pytest.LogCaptureFixture, content: str
) -> None:
    state_paths.parent.mkdir(parents=True)
    state_paths.write_text(content, encoding="utf-8")

    with caplog.at_level(logging.DEBUG, logger=mod.logger.name):
        assert mod.load_device_states() == {}

    assert [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_legacy_last_cf_layout_still_loads(state_paths: Path) -> None:
    state_paths.parent.mkdir(parents=True)
    state_paths.write_text('{"last_cf": {"device-1": 42.0}}', encoding="utf-8")

    assert mod.load_device_states()["device-1"].last_cf == 42.0


def test_merge_save_never_moves_a_watermark_back(state_paths: Path) -> None:
    # Another watcher already advanced device-b past this watcher's startup copy.
    mod.save_device_states(
        {
            "device-b": mod.DeviceState(
                last_cf=900.0,
                open_interval=mod.OpenIntervalState("com.example.b", 880.0),
            )
        }
    )

    # This watcher flushes its stale copy of device-b along with device-a.
    mod.save_device_states(
        {
            "device-a": mod.DeviceState(last_cf=150.0),
            "device-b": mod.DeviceState(
                last_cf=500.0,
                open_interval=mod.OpenIntervalState("com.example.old", 480.0),
            ),
        },
        merge=True,
    )

    loaded = mod.load_device_states()
    assert loaded["device-a"].last_cf == 150.0
    # Watermark and open interval stay together, taken from the newer saved state.
    assert loaded["device-b"].last_cf == 900.0
    assert loaded["device-b"].open_interval == mod.OpenIntervalState(
        "com.example.b", 880.0
    )


def test_merge_save_aborts_when_existing_state_cannot_be_read(
    state_paths: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mod.save_device_states({"device-b": mod.DeviceState(last_cf=900.0)})
    before = state_paths.read_bytes()

    real_open = Path.open

    def deny_state_read(self: Path, *args, **kwargs):
        if self == state_paths:
            raise PermissionError(13, "Permission denied")
        return real_open(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "open", deny_state_read)
        # A read failure must not look like an empty file and wipe device-b.
        mod.save_device_states({"device-a": mod.DeviceState(last_cf=1.0)}, merge=True)

    assert state_paths.read_bytes() == before
    assert mod.load_device_states()["device-b"].last_cf == 900.0


def test_watch_retries_a_failed_save_on_the_next_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_paths: Path
) -> None:
    real_save = mod.save_device_states
    saves = {"n": 0}

    def flaky_save(states, **kwargs):
        saves["n"] += 1
        if saves["n"] == 1:
            return False  # e.g. state.json briefly unreadable; nothing written
        return real_save(states, **kwargs)

    monkeypatch.setattr(mod, "save_device_states", flaky_save)
    monkeypatch.setattr(mod, "SAVE_RETRY_SECONDS", 0.0)
    calls = {"n": 0}

    def read_fn(device_id, state, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return mod.NewEvents(
                [make_focus_event("com.example.a", 200.0, True)],
                tmp_path / "segb-file",
                200.0,
                True,
            )
        if calls["n"] <= 3:
            # Idle rescans: the watermark already moved, so nothing is dirty.
            return mod.NewEvents([], None, None, False)
        # The retry must happen while running, not only in the exit save.
        saves_before_stop["n"] = saves["n"]
        raise StopLoop()

    saves_before_stop = {"n": 0}
    result = run_watch(tmp_path, monkeypatch, ["device-a"], read_fn=read_fn)

    assert isinstance(result.exception, StopLoop), repr(result.exception)
    assert saves_before_stop["n"] >= 2
    assert mod.load_device_states()["device-a"].last_cf == 200.0


@pytest.mark.parametrize(
    "content",
    [
        '{"devices": {"device-a": {"last_cf": NaN}}}',
        '{"last_cf": {"device-a": NaN}}',
    ],
)
def test_nan_watermark_loads_as_unscanned_and_can_be_replaced(
    state_paths: Path, content: str
) -> None:
    state_paths.parent.mkdir(parents=True)
    state_paths.write_text(content, encoding="utf-8")

    assert mod.load_device_states()["device-a"].last_cf == float("-inf")

    mod.save_device_states({"device-a": mod.DeviceState(last_cf=300.0)}, merge=True)
    assert mod.load_device_states()["device-a"].last_cf == 300.0


def test_watch_does_not_retry_a_failed_save_on_every_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_paths: Path
) -> None:
    saves = {"n": 0}

    def failing_save(states, **kwargs):
        saves["n"] += 1
        return False  # e.g. broken state.json and a full disk

    monkeypatch.setattr(mod, "save_device_states", failing_save)
    monkeypatch.setattr(mod, "SAVE_RETRY_SECONDS", 3600.0)
    calls = {"n": 0}

    def read_fn(device_id, state, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return mod.NewEvents(
                [make_focus_event("com.example.a", 200.0, True)],
                tmp_path / "segb-file",
                200.0,
                True,
            )
        if calls["n"] <= 5:
            return mod.NewEvents([], None, None, False)
        raise StopLoop()

    result = run_watch(tmp_path, monkeypatch, ["device-a"], read_fn=read_fn)

    assert isinstance(result.exception, StopLoop), repr(result.exception)
    # One attempt while running (the rescans wait out SAVE_RETRY_SECONDS),
    # plus the single final attempt on exit.
    assert saves["n"] == 2


def test_watch_saves_pending_progress_on_ctrl_c(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_paths: Path
) -> None:
    real_save = mod.save_device_states
    saves = {"n": 0}

    def flaky_save(states, **kwargs):
        saves["n"] += 1
        if saves["n"] == 1:
            return False  # disk full; it frees up before the user quits
        return real_save(states, **kwargs)

    monkeypatch.setattr(mod, "save_device_states", flaky_save)
    monkeypatch.setattr(mod, "SAVE_RETRY_SECONDS", 3600.0)
    calls = {"n": 0}

    def read_fn(device_id, state, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return mod.NewEvents(
                [make_focus_event("com.example.a", 200.0, True)],
                tmp_path / "segb-file",
                200.0,
                True,
            )
        raise KeyboardInterrupt

    run_watch(tmp_path, monkeypatch, ["device-a"], read_fn=read_fn)

    assert saves["n"] == 2
    assert mod.load_device_states()["device-a"].last_cf == 200.0


def test_watch_warns_when_the_final_save_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    state_paths: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(mod, "save_device_states", lambda states, **kw: False)
    monkeypatch.setattr(mod, "SAVE_RETRY_SECONDS", 3600.0)
    calls = {"n": 0}

    def read_fn(device_id, state, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            return mod.NewEvents(
                [make_focus_event("com.example.a", 200.0, True)],
                tmp_path / "segb-file",
                200.0,
                True,
            )
        raise KeyboardInterrupt

    with caplog.at_level(logging.WARNING, logger=mod.logger.name):
        run_watch(tmp_path, monkeypatch, ["device-a"], read_fn=read_fn)

    assert "Final state save on exit failed" in caplog.text


def test_watch_saves_a_finished_device_when_a_later_device_is_interrupted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state_paths: Path
) -> None:
    def read_fn(device_id, state, **kwargs):
        if device_id == "device-a":
            return mod.NewEvents(
                [make_focus_event("com.example.a", 200.0, True)],
                tmp_path / "segb-file",
                200.0,
                True,
            )
        # Ctrl+C lands while device-b is read, before the device loop ends.
        raise KeyboardInterrupt

    # The scan targets are a set; pin the order so device-a is read first.
    monkeypatch.setattr(
        mod, "determine_watch_scan_targets", lambda **kw: ["device-a", "device-b"]
    )
    run_watch(tmp_path, monkeypatch, ["device-a", "device-b"], read_fn=read_fn)

    assert mod.load_device_states()["device-a"].last_cf == 200.0
