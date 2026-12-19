import datetime as dt
import json
import os
import time
from threading import Event, Thread
from unittest.mock import Mock

import pytest
import yaml

from tarr.config import load_config
from tarr.config_file import ConfigEdit, ConfigStore
from tarr.daemon import Daemon
from tarr.deletion import PendingDeletion
from tests.test_config import minimal_config


def contents(**fields):
    return yaml.safe_dump(minimal_config() | fields).encode()


def make_daemon(tmp_path, *, web_enabled=True, **fields):
    path = tmp_path / "settings.yml"
    data = contents(web={"enabled": web_enabled}, **fields)
    path.write_bytes(data)
    config = load_config(path)
    return Daemon(
        ConfigStore(path),
        data,
        config,
        Mock(),
        False,
        runner=Mock(),
        connect=Mock(),
        on_config_change=Mock(),
    )


def active(daemon):
    return json.loads(daemon.status.snapshot()[1])


@pytest.mark.parametrize("web_enabled", [True, False])
@pytest.mark.parametrize("replace", [True, False])
def test_daemon_reads_external_yaml_before_pass(tmp_path, web_enabled, replace):
    daemon = make_daemon(tmp_path, web_enabled=web_enabled, interval_seconds=10)
    path = daemon.store.path
    before = path.stat()
    target = path.with_suffix(".new") if replace else path
    data = contents(web={"enabled": web_enabled}, interval_seconds=15)
    assert len(data) == before.st_size
    target.write_bytes(data)
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    if replace:
        target.replace(path)
    assert daemon.reload(scheduled=True)
    daemon.run_pass()
    assert daemon.runner.call_args.args[1].interval_seconds == 15
    assert daemon.config.interval_seconds == 15


def test_formatting_only_and_web_changes_keep_timers_and_coordinator(tmp_path):
    daemon = make_daemon(tmp_path)
    now = dt.datetime.now()
    daemon.unregistered["x"] = daemon.stopped["y"] = now
    coordinator = daemon.coordinator
    path = daemon.store.path
    path.write_bytes(path.read_bytes() + b"\n# format only\n")
    assert daemon.reload(scheduled=True)
    daemon.on_config_change.assert_not_called()
    path.write_bytes(contents(web={"enabled": False, "port": 9999}, interval_seconds=1))
    assert daemon.reload(scheduled=False)
    assert active(daemon)["restart_required"] is True
    assert active(daemon)["config_revision"] == daemon.store.read().revision
    assert daemon.config.interval_seconds == 1
    assert daemon.coordinator is coordinator
    assert daemon.unregistered == {"x": now} and daemon.stopped == {"y": now}


def test_base_path_edit_requires_restart(tmp_path):
    daemon = make_daemon(tmp_path)
    daemon.store.path.write_bytes(contents(web={"enabled": True, "base_path": "/tarr"}))
    assert daemon.reload(scheduled=True)
    assert daemon.config.web.base_path == "/tarr"
    assert active(daemon)["restart_required"] is True


def test_only_affected_timers_reset_on_job_policy_changes(tmp_path):
    daemon = make_daemon(tmp_path)
    now = dt.datetime.now()
    daemon.unregistered["x"] = daemon.stopped["y"] = now
    daemon.store.path.write_bytes(
        contents(web={"enabled": True}, remove_unregistered={"delay_minutes": 12})
    )
    assert daemon.reload(scheduled=True)
    assert not daemon.unregistered and daemon.stopped == {"y": now}


@pytest.mark.parametrize("bad_data", [b"trackers: [", b"trackers: []", None])
def test_bad_external_yaml_pauses_work_but_confirms_old_deletion(tmp_path, monkeypatch, bad_data):
    daemon = make_daemon(tmp_path)
    daemon.coordinator.pending = PendingDeletion("hash", set(), 0)
    pending = daemon.coordinator.pending
    confirm = Mock(return_value=False)
    monkeypatch.setattr(daemon.coordinator, "_confirm", confirm)
    daemon.unregistered["x"] = daemon.stopped["y"] = dt.datetime.now()
    if bad_data is None:
        daemon.store.path.unlink()
    else:
        daemon.store.path.write_bytes(bad_data)
    assert not daemon.reload(scheduled=True)
    assert daemon.coordinator.pending is pending
    assert active(daemon)["phase"] == "paused" and active(daemon)["config_state"] == "error"
    confirm.assert_called_once()
    daemon.runner.assert_not_called()
    daemon.coordinator.pending = None
    daemon.store.path.write_bytes(contents(web={"enabled": True}))
    assert daemon.reload(scheduled=True)
    assert not daemon.unregistered and not daemon.stopped
    assert active(daemon)["config_state"] == "active"


def test_valid_changes_wait_for_old_deletion_and_activate_latest_file(tmp_path, monkeypatch):
    daemon = make_daemon(tmp_path)
    coordinator = daemon.coordinator
    coordinator.pending = PendingDeletion("hash", set(), 0)
    raw = minimal_config()
    raw["qbittorrent"]["host"] = "first-host"
    daemon.store.path.write_text(yaml.safe_dump(raw))
    assert not daemon.reload(scheduled=False)
    daemon.connect.assert_not_called()
    assert active(daemon)["config_state"] == "waiting"

    def confirm():
        coordinator.pending = None
        raw["qbittorrent"]["host"] = "latest-host"
        daemon.store.path.write_text(yaml.safe_dump(raw))
        return True

    monkeypatch.setattr(coordinator, "_confirm", confirm)
    assert daemon.reload(scheduled=True)
    assert daemon.config.qbittorrent.host == "latest-host"
    assert daemon.coordinator is not coordinator and daemon.coordinator.client is daemon.client
    daemon.connect.assert_called_once_with(daemon.config.qbittorrent)


def test_prepare_rejects_outdated_candidate(tmp_path):
    daemon = make_daemon(tmp_path)
    original = daemon.config
    data = minimal_config()
    data["qbittorrent"]["host"] = "new-host"
    daemon.store.path.write_text(yaml.safe_dump(data))

    def connect(_):
        daemon.store.path.write_bytes(contents(interval_seconds=3))
        return Mock()

    daemon.connect.side_effect = connect
    assert not daemon.reload(scheduled=True)
    assert daemon.config is original
    assert daemon.reload(scheduled=True)
    assert daemon.config.interval_seconds == 3


def test_failed_runtime_preparation_throttled_and_recovers(tmp_path, monkeypatch):
    daemon = make_daemon(tmp_path)
    clock = Mock(return_value=10.0)
    monkeypatch.setattr("tarr.daemon.time.monotonic", clock)
    raw = minimal_config()
    raw["qbittorrent"]["host"] = "new-host"
    daemon.store.path.write_text(yaml.safe_dump(raw))
    daemon.connect.side_effect = RuntimeError("not available or password exposed here")
    assert not daemon.reload(scheduled=True)
    assert not daemon.reload(scheduled=True)
    daemon.connect.assert_called_once()
    assert active(daemon)["config_message"] == "Cannot activate the changed qBittorrent connection."
    assert daemon.config.qbittorrent.host == "localhost"
    clock.return_value = 41.0
    daemon.connect.side_effect = None
    assert daemon.reload(scheduled=True)
    assert daemon.config.qbittorrent.host == "new-host"
    assert active(daemon)["config_state"] == "active"


def test_logging_failure_does_not_change_config(tmp_path):
    daemon = make_daemon(tmp_path)
    original = daemon.config
    daemon.store.path.write_bytes(contents(web={"enabled": True}, logging={"file": str(tmp_path)}))
    assert not daemon.reload(scheduled=True)
    assert daemon.config is original
    assert active(daemon)["config_message"] == "Cannot prepare the new logging settings."


def test_browser_save_wakes_daemon_without_extra_pass(tmp_path):
    daemon = make_daemon(tmp_path, interval_seconds=60)
    first_pass = Event()
    loaded = Event()
    daemon.runner.side_effect = lambda *args, **kwargs: first_pass.set()
    daemon.on_config_change.side_effect = lambda _: loaded.set()
    worker = Thread(target=daemon.serve_forever)
    worker.start()
    try:
        assert first_pass.wait(3)
        view = daemon.store.view()
        edit = ConfigEdit(
            revision=view["revision"], config=view["config"] | {"interval_seconds": 45}
        )
        started = time.time()
        daemon.store.edit(edit, save=True)
        daemon.wake()
        assert loaded.wait(3)
        assert daemon.config.interval_seconds == 45
        daemon.runner.assert_called_once()
        limit = time.monotonic() + 3
        while not started + 42 < (active(daemon)["next_pass_at"] or 0) < started + 47:
            assert time.monotonic() < limit
            time.sleep(0.01)
    finally:
        daemon.stop()
        worker.join(3)
    assert not worker.is_alive()
