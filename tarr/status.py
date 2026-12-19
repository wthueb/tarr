from __future__ import annotations

import datetime as dt
import json
import time
from collections import deque
from threading import Lock
from typing import Any

from tarr.config import Config

JOBS = (
    "remove_unregistered",
    "set_seed_limits",
    "remove_stopped",
    "maintain_free_space",
    "cleanup_empty_dirs",
)
REMOVAL_JOBS = ("remove_unregistered", "remove_stopped")


class DaemonStatus:
    def __init__(self, config: Config, dry_run: bool):
        self._lock = Lock()
        self._revision = 0
        self._snapshot: tuple[int, str] | None = None
        self._state: dict[str, Any] = {
            "dry_run": dry_run,
            "jobs": {job: {"enabled": getattr(config, job).enabled, "stale": True} for job in JOBS},
            "phase": "starting",
            "job": None,
            "last_result": None,
            "last_pass_at": None,
            "next_pass_at": None,
            "config_state": "active",
            "config_message": None,
            "restart_required": False,
            "pending": None,
            "free_space": None,
        }
        self._activity: deque[dict[str, Any]] = deque(maxlen=100)
        self._rows: dict[str, dict[str, dict[str, Any]]] = {job: {} for job in REMOVAL_JOBS}

    def update(self, **fields: Any) -> None:
        with self._lock:
            if any(self._state.get(key) != value for key, value in fields.items()):
                self._state.update(fields)
                self._revision += 1

    def configuration(self, config: Config, reset: set[str]) -> None:
        with self._lock:
            for job, state in self._state["jobs"].items():
                state["enabled"] = getattr(config, job).enabled
                if job in reset or not state["enabled"]:
                    state["stale"] = True
                    if job in self._rows:
                        self._rows[job].clear()
                    if job == "maintain_free_space":
                        self._state["free_space"] = None
            self._revision += 1

    def stale(self, *jobs: str) -> None:
        with self._lock:
            states = self._state["jobs"]
            for job in jobs or JOBS:
                states[job]["stale"] = True
            self._revision += 1

    def start_job(self, job: str) -> None:
        self.update(job=job)
        self.stale(job)

    def finish_job(self, job: str) -> None:
        with self._lock:
            self._state["jobs"][job]["stale"] = False
            self._revision += 1

    @staticmethod
    def _torrent(torrent: Any) -> dict[str, str | None]:
        return {"hash": torrent.hash, "name": torrent.name, "category": torrent.category or None}

    def observe(
        self, job: str, torrent: Any, first_seen: dt.datetime, delay: dt.timedelta, reason: str
    ) -> None:
        row = {
            **self._torrent(torrent),
            "first_seen": first_seen.timestamp(),
            "delay_until": (first_seen + delay).timestamp(),
            "reason": reason,
        }
        with self._lock:
            if self._rows[job].get(torrent.hash) != row:
                self._rows[job][torrent.hash] = row
                self._revision += 1

    def reason(self, job: str, torrent_hash: str, reason: str) -> None:
        with self._lock:
            row = self._rows.get(job, {}).get(torrent_hash)
            if row is not None and row["reason"] != reason:
                row["reason"] = reason
                self._revision += 1

    def prune(self, job: str, tracked: set[str]) -> None:
        with self._lock:
            rows = self._rows[job]
            removed = rows.keys() - tracked
            if removed:
                for key in removed:
                    del rows[key]
                self._revision += 1

    def action(self, job: str, event: str, torrent: Any = None) -> None:
        with self._lock:
            self._append(job, event, self._torrent(torrent) if torrent is not None else {})
            self._revision += 1

    def _append(self, job: str, event: str, details: dict[str, Any]) -> None:
        self._activity.append({"at": time.time(), "job": job, "event": event, **details})

    def content_check_failed(self, torrent: Any, reason: str) -> None:
        with self._lock:
            job = self._state["job"] or "content_deletion"
            row = self._rows.get(job, {}).get(torrent.hash)
            if row is not None:
                row["reason"] = reason
            self._append(job, reason, self._torrent(torrent))
            self._revision += 1

    def content(self, event: str, torrent_hash: str, torrent: Any = None) -> None:
        with self._lock:
            pending = self._state["pending"]
            if event == "requested":
                details = self._torrent(torrent)
                job = self._state["job"] or "content_deletion"
                self._state["pending"] = {
                    **details,
                    "job": job,
                    "since": time.time(),
                    "blocked": False,
                }
            elif pending is not None and pending["hash"] == torrent_hash:
                details = {key: pending[key] for key in ("hash", "name", "category")}
                job = pending["job"]
                if event == "confirmed":
                    self._state["pending"] = None
                elif event == "unconfirmed":
                    pending["blocked"] = True
            else:
                return
            self._append(job, event, details)
            self._revision += 1

    def snapshot(self) -> tuple[int, str]:
        with self._lock:
            if self._snapshot is None or self._snapshot[0] != self._revision:
                data = {
                    **self._state,
                    "removals": {job: list(rows.values()) for job, rows in self._rows.items()},
                    "activity": list(reversed(self._activity)),
                }
                self._snapshot = self._revision, json.dumps(data, separators=(",", ":"))
            return self._snapshot
