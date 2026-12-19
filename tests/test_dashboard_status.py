import datetime as dt
import json
from typing import cast
from unittest.mock import Mock

import pytest
import qbittorrentapi

from tarr.main import run
from tarr.status import DaemonStatus
from tests.deletion_helpers import Clock, FileClient, configuration, measured_coordinator


def snapshot(status):
    return json.loads(status.snapshot()[1])


def test_delayed_removal_and_expired_retention_are_distinct(tmp_path):
    client = FileClient(tmp_path)
    unregistered = client.add("unregistered")
    unregistered.trackers[0].msg = "Unregistered torrent"
    client.add("retained", state="stoppedUP", ratio=0, seeding_time=0)
    config = configuration(
        client,
        remove_unregistered={"enabled": True, "delay_minutes": 10},
        remove_stopped={"enabled": True, "delay_minutes": 0},
    )
    status = DaemonStatus(config, dry_run=True)
    run(cast(qbittorrentapi.Client, client), config, {}, dry_run=True, status=status)
    reported = snapshot(status)
    waiting = reported["removals"]["remove_unregistered"][0]
    retained = reported["removals"]["remove_stopped"][0]
    assert waiting["reason"] == "delay" and waiting["delay_until"] - waiting["first_seen"] == 600
    assert retained["reason"] == "tracker_retention"
    assert not reported["jobs"]["remove_stopped"]["stale"]
    assert client.deleted == []


@pytest.mark.parametrize("unavailable", [True, False])
def test_arr_blocks_are_observed_without_extra_api_calls(tmp_path, monkeypatch, unavailable):
    client = FileClient(tmp_path)
    stopped = client.add("queue", state="stoppedUP")
    config = configuration(
        client,
        remove_stopped={
            "enabled": True,
            "delay_minutes": 0,
            "categories": [
                {"name": "movies", "arr_verify_removal": ["movies"]},
            ],
        },
        arrs={"movies": {"host": "http://radarr", "api_key": "secret"}},
    )
    check = Mock(return_value=True, side_effect=OSError("offline") if unavailable else None)
    monkeypatch.setattr("tarr.arr.torrent_in_queue", check)
    observed = Mock(side_effect=client.torrents_info)
    monkeypatch.setattr(client, "torrents_info", observed)
    status = DaemonStatus(config, dry_run=False)
    run(cast(qbittorrentapi.Client, client), config, {}, status=status)
    observed.assert_called_once_with(status_filter="completed")
    check.assert_called_once_with(config.arrs["movies"], stopped.hash)
    reported = snapshot(status)
    value = "arr_unavailable" if unavailable else "arr_queue"
    assert reported["removals"]["remove_stopped"][0]["reason"] == value
    assert reported["activity"][0]["event"] == value
    stopped.delete.assert_not_called()


def test_deletion_request_timeout_and_confirmation_are_distinct(tmp_path, monkeypatch):
    client = FileClient(tmp_path)
    Clock(monkeypatch)
    torrent = client.add()
    torrent.trackers[0].msg = "Unregistered torrent"
    config = configuration(client, remove_unregistered={"enabled": True, "delay_minutes": 0})
    status = DaemonStatus(config, dry_run=False)
    coordinator = measured_coordinator(client, config, monkeypatch)
    timestamps = {}

    def pending(torrent_hash):
        report = snapshot(status)
        assert report["pending"]["hash"] == torrent_hash
        assert not report["pending"]["blocked"]
        assert report["activity"][0]["event"] == "requested"

    monkeypatch.setattr(client, "on_delete", pending)
    run(
        cast(qbittorrentapi.Client, client),
        config,
        timestamps,
        deletion_coordinator=coordinator,
        status=status,
    )
    report = snapshot(status)
    assert report["pending"]["blocked"] and report["activity"][0]["event"] == "unconfirmed"
    client.finish(torrent.hash)
    run(
        cast(qbittorrentapi.Client, client),
        config,
        timestamps,
        deletion_coordinator=coordinator,
        status=status,
    )
    report = snapshot(status)
    assert report["pending"] is None and report["activity"][0]["event"] == "confirmed"
    assert not report["removals"]["remove_unregistered"]
    assert client.deleted == [torrent.hash]


def test_free_space_dry_run_preserves_observed_space(tmp_path, monkeypatch):
    client = FileClient(tmp_path)
    client.add()
    config = configuration(
        client,
        maintain_free_space={
            "enabled": True,
            "free_space_path": "/downloads",
            "free_space_threshold_gibi": 2,
        },
    )
    status = DaemonStatus(config, dry_run=True)
    run(
        cast(qbittorrentapi.Client, client),
        config,
        {},
        dry_run=True,
        deletion_coordinator=measured_coordinator(client, config, monkeypatch),
        status=status,
    )
    report = snapshot(status)
    assert report["free_space"]["observed_bytes"] == 0
    assert report["free_space"]["estimated_bytes"] == 2**30
    assert report["free_space"]["target_bytes"] == 2**31
    assert [row["event"] for row in report["activity"]] == ["preview", "free_space_selected"]
    assert report["pending"] is None and not client.deleted


def test_failed_scan_leaves_previous_rows_marked_stale(tmp_path, monkeypatch):
    client = FileClient(tmp_path)
    torrent = client.add()
    torrent.trackers[0].msg = "Unregistered torrent"
    config = configuration(client, remove_unregistered={"enabled": True, "delay_minutes": 10})
    status = DaemonStatus(config, dry_run=True)
    seen = {torrent.hash: dt.datetime.now()}
    run(cast(qbittorrentapi.Client, client), config, seen, dry_run=True, status=status)
    monkeypatch.setattr(client, "torrents_info", Mock(side_effect=RuntimeError("offline")))
    with pytest.raises(RuntimeError, match="offline"):
        run(cast(qbittorrentapi.Client, client), config, seen, dry_run=True, status=status)
    report = snapshot(status)
    assert report["jobs"]["remove_unregistered"]["stale"]
    assert report["removals"]["remove_unregistered"][0]["hash"] == torrent.hash
