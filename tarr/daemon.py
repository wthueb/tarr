from __future__ import annotations

import time
from collections.abc import Callable
from threading import Event

import qbittorrentapi
import structlog

from tarr.config import CategoryFilterConfig, Config, QBittorrentConfig, RemovalCategoryConfig
from tarr.config_file import ConfigFile, ConfigFileError, ConfigStore
from tarr.deletion import ContentDeletionCoordinator
from tarr.logging import close_handlers, install_logging, prepare_logging
from tarr.status import JOBS, REMOVAL_JOBS, DaemonStatus

log = structlog.stdlib.get_logger("tarr")


def _arr_names(config: CategoryFilterConfig) -> set[str]:
    return {
        name
        for category in config.categories or []
        if isinstance(category, RemovalCategoryConfig)
        for name in category.arr_verify_removal
    }


def _affected_jobs(current: Config, next_config: Config) -> set[str]:
    if current.qbittorrent != next_config.qbittorrent:
        return set(JOBS)
    affected = {job for job in JOBS if getattr(current, job) != getattr(next_config, job)}
    if current.content_deletion != next_config.content_deletion:
        affected.update((*REMOVAL_JOBS, "maintain_free_space"))
    if current.trackers != next_config.trackers:
        affected.update(("remove_stopped", "maintain_free_space", "set_seed_limits"))
    if "set_seed_limits" in affected:
        affected.add("remove_stopped")
    for name in (*REMOVAL_JOBS, "maintain_free_space"):
        before, after = getattr(current, name), getattr(next_config, name)
        refs = _arr_names(before) | _arr_names(after)
        if any(current.arrs.get(arr) != next_config.arrs.get(arr) for arr in refs):
            affected.add(name)
    return affected


class Daemon:
    def __init__(
        self,
        store: ConfigStore,
        data: bytes,
        config: Config,
        client: qbittorrentapi.Client,
        dry_run: bool,
        *,
        runner: Callable,
        connect: Callable[[QBittorrentConfig], qbittorrentapi.Client],
        on_config_change: Callable[[Config], None],
    ):
        self.store = store
        self.config = config
        self.client = client
        self.dry_run = dry_run
        self.runner = runner
        self.connect = connect
        self.on_config_change = on_config_change
        self.status = DaemonStatus(config, dry_run) if config.web.enabled else None
        self._startup_web = config.web
        self._observed_data = data
        self._candidate: Config | None = config
        self._parse_error = ""
        self._failed_data: bytes | None = None
        self._retry_after = 0.0
        self._error: str | None = None
        self._wake = Event()
        self._stop = Event()
        self.unregistered = {}
        self.stopped = {}
        self.coordinator = ContentDeletionCoordinator(client, config.content_deletion)
        self.coordinator.status = self.status

    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop.set()
        self.wake()

    def _update(self, **fields) -> None:
        if self.status is not None:
            self.status.update(**fields)

    def _disk_config(self) -> tuple[ConfigFile, Config]:
        snapshot = self.store.read()
        if snapshot.data != self._observed_data:
            self._observed_data = snapshot.data
            try:
                self._candidate = snapshot.model()
            except ConfigFileError as error:
                self._candidate = None
                self._parse_error = str(error)
                raise
        if self._candidate is None:
            raise ConfigFileError(self._parse_error, 422)
        return snapshot, self._candidate

    def _pause(self, reason: str) -> None:
        if self._error != reason:
            log.warning("new jobs paused due to configuration", reason=reason)
            self._error = reason
        if self.status is not None:
            self.status.stale()
        self._update(config_state="error", config_message=reason, phase="paused", job=None)

    def _reset_observations(self, affected: set[str]) -> None:
        if "remove_unregistered" in affected:
            self.unregistered.clear()
        if "remove_stopped" in affected:
            self.stopped.clear()
        if self.status is not None:
            self.status.configuration(self.config, affected)

    def _activate(self, snapshot: ConfigFile, candidate: Config) -> bool:
        if self._failed_data == snapshot.data and time.monotonic() < self._retry_after:
            return False
        handlers = None
        client = self.client
        coordinator = self.coordinator
        reason = "Cannot activate the changed qBittorrent connection."
        try:
            if candidate.qbittorrent != self.config.qbittorrent:
                client = self.connect(candidate.qbittorrent)
            if (
                client is not self.client
                or candidate.content_deletion != self.config.content_deletion
            ):
                coordinator = ContentDeletionCoordinator(client, candidate.content_deletion)
                coordinator.status = self.status
            reason = "Cannot prepare the new logging settings."
            if candidate.logging != self.config.logging:
                handlers = prepare_logging(candidate.logging)
            reason = "Cannot read a stable YAML configuration file."
            if self.store.read().revision != snapshot.revision:
                if handlers is not None:
                    close_handlers(handlers)
                self._update(
                    config_state="waiting", config_message="A newer YAML edit was detected."
                )
                return False
        except Exception:
            if handlers is not None:
                close_handlers(handlers)
            self._failed_data = snapshot.data
            self._retry_after = time.monotonic() + 30
            self._pause(reason)
            return False
        if handlers is not None:
            install_logging(candidate.logging, handlers)
        affected = _affected_jobs(self.config, candidate)
        if self._error is not None:
            affected.update(REMOVAL_JOBS)
        self.config = candidate
        self.client = client
        self.coordinator = coordinator
        self._reset_observations(affected)
        self._failed_data = None
        self.on_config_change(candidate)
        log.info("activated configuration", web_restart_required=candidate.web != self._startup_web)
        return True

    def reload(self, *, scheduled: bool) -> bool:
        try:
            snapshot, candidate = self._disk_config()
        except ConfigFileError as error:
            self._pause(str(error))
            if scheduled and self.coordinator.unresolved:
                self.coordinator.begin_pass(dry_run=self.dry_run)
            return False
        if candidate != self.config and self.coordinator.unresolved:
            self._update(
                config_state="waiting",
                config_message="Waiting for content deletion confirmation.",
                phase="paused",
                job=None,
            )
            if self.status is not None:
                self.status.stale()
            if not scheduled:
                return False
            if not self.coordinator.begin_pass(dry_run=self.dry_run):
                return False
            return self.reload(scheduled=False)
        if candidate != self.config:
            if not self._activate(snapshot, candidate):
                return False
        elif self._error is not None:
            self._reset_observations(set(REMOVAL_JOBS))
        if self._error is not None:
            log.info("configuration recovered; resuming jobs")
            self._error = None
            self._failed_data = None
        self._update(
            config_state="active",
            config_message=None,
            config_revision=snapshot.revision,
            restart_required=self.config.web != self._startup_web,
        )
        return True

    def run_pass(self) -> None:
        self._update(phase="running", next_pass_at=None, job=None)
        result = "success"
        try:
            kwargs = {"status": self.status} if self.status is not None else {}
            self.runner(
                self.client,
                self.config,
                self.unregistered,
                dry_run=self.dry_run,
                stopped_first_seen=self.stopped,
                deletion_coordinator=self.coordinator,
                **kwargs,
            )
        except Exception:
            log.exception("run failed")
            if self.status is not None:
                self.status.stale()
            result = "failed"
        self._update(phase="idle", job=None, last_pass_at=time.time(), last_result=result)

    def serve_forever(self) -> None:
        last_pass = None
        while not self._stop.is_set():
            self._wake.clear()
            now = time.monotonic()
            scheduled = last_pass is None or now >= last_pass + self.config.interval_seconds
            ready = self.reload(scheduled=scheduled)
            if self._stop.is_set():
                break
            if scheduled or (
                ready
                and last_pass is not None
                and time.monotonic() >= last_pass + self.config.interval_seconds
            ):
                if ready:
                    self.run_pass()
                last_pass = time.monotonic()
            assert last_pass is not None
            remaining = max(0.0, last_pass + self.config.interval_seconds - time.monotonic())
            self._update(phase="idle" if ready else "paused", next_pass_at=time.time() + remaining)
            self._wake.wait(remaining)
