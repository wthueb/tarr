from __future__ import annotations

import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tarr.config import Config, parse_config
from tarr.schema import SCHEMA_DIRECTIVE


class ConfigFileError(Exception):
    def __init__(self, message: str, status: int, errors: list[dict[str, str]] | None = None):
        super().__init__(message)
        self.status = status
        self.errors = errors or []


class SecretChanges(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    qbittorrent_password: str | None = Field(default=None, repr=False)
    arr_api_keys: dict[str, str] = Field(default_factory=dict, repr=False)


class ConfigEdit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    revision: str
    config: dict[str, Any]
    secrets: SecretChanges = Field(default_factory=SecretChanges)


@dataclass(frozen=True)
class ConfigFile:
    data: bytes = field(repr=False)
    revision: str

    def model(self) -> Config:
        try:
            return parse_config(self.data)
        except ValidationError as error:
            sections = sorted(
                {
                    str(item["loc"][0])
                    for item in error.errors(include_input=False)
                    if item["loc"] and item["loc"][0] in Config.model_fields
                }
            )
            label = ", ".join(sections) if sections else "cross-field or root settings"
            raise ConfigFileError(
                f"Configuration validation failed: {label}. Fix the YAML to resume.", 422
            ) from None
        except yaml.MarkedYAMLError as error:
            mark = error.problem_mark
            label = "" if mark is None else f" (line {mark.line + 1}, column {mark.column + 1})"
            raise ConfigFileError(
                f"Invalid YAML{label}. Fix the file on disk to resume.", 422
            ) from None
        except (ValueError, yaml.YAMLError, RecursionError):
            raise ConfigFileError(
                "The YAML file is invalid. Fix it on disk to resume.", 422
            ) from None


def validation_details(error: ValidationError, secrets: set[str]) -> list[dict[str, str]]:
    def redact(text: str) -> str:
        for secret in sorted(secrets - {""}, key=len, reverse=True):
            text = text.replace(secret, "[redacted]")
        return text[:300]

    return [
        {
            "path": ".".join(redact(str(part)) for part in item["loc"]) or "Configuration",
            "message": redact(item["msg"]),
        }
        for item in error.errors(include_input=False, include_url=False, include_context=False)
    ]


class ConfigStore:
    def __init__(self, path: Path):
        self.path = path.absolute()
        self._lock = Lock()
        self._snapshot: ConfigFile | None = None

    def read(self) -> ConfigFile:
        with self._lock:
            return self._read()

    @staticmethod
    def _stamp(info: os.stat_result) -> tuple[int, ...]:
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    def _read(self) -> ConfigFile:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode):
                    raise OSError("not a regular configuration file")
                data = stream.read()
                if self._stamp(before) != self._stamp(self.path.stat()):
                    raise OSError("configuration changed during read")
        except OSError as error:
            raise ConfigFileError("Cannot read a stable YAML configuration file.", 503) from error
        if self._snapshot is None or self._snapshot.data != data:
            self._snapshot = ConfigFile(data, uuid4().hex)
        return self._snapshot

    def _writable(self) -> bool:
        try:
            return (
                stat.S_ISREG(self.path.lstat().st_mode)
                and not os.statvfs(self.path).f_flag & os.ST_RDONLY
                and not os.statvfs(self.path.parent).f_flag & os.ST_RDONLY
                and os.access(self.path, os.W_OK)
                and os.access(self.path.parent, os.W_OK | os.X_OK)
            )
        except OSError:
            return False

    def view(self) -> dict[str, Any]:
        with self._lock:
            snapshot = self._read()
            config = snapshot.model()
            fields = config.model_dump(mode="json", exclude_unset=True)
            fields["qbittorrent"].pop("password", None)
            for arr in fields.get("arrs", {}).values():
                arr.pop("api_key", None)
            return {
                "revision": snapshot.revision,
                "config": fields,
                "writable": self._writable(),
                "secret_set": {
                    "qbittorrent_password": bool(config.qbittorrent.password),
                    "arr_api_keys": {name: bool(arr.api_key) for name, arr in config.arrs.items()},
                },
            }

    @staticmethod
    def _candidate(edit: ConfigEdit, current: Config) -> Config:
        fields = edit.config.copy()
        qbit = fields.get("qbittorrent")
        secrets = {current.qbittorrent.password, *(arr.api_key for arr in current.arrs.values())}
        secrets.update(edit.secrets.arr_api_keys.values())
        if edit.secrets.qbittorrent_password is not None:
            secrets.add(edit.secrets.qbittorrent_password)
        if isinstance(qbit, dict):
            if "password" in qbit:
                raise ConfigFileError("Use the explicit password replacement field.", 422)
            password = edit.secrets.qbittorrent_password
            fields["qbittorrent"] = {
                **qbit,
                "password": current.qbittorrent.password if password is None else password,
            }
        arrs = fields.get("arrs")
        if isinstance(arrs, dict):
            updated = {}
            for name, arr in arrs.items():
                if isinstance(arr, dict):
                    if "api_key" in arr:
                        raise ConfigFileError("Use explicit API key replacement fields.", 422)
                    key = edit.secrets.arr_api_keys.get(name)
                    if key is None and name in current.arrs:
                        key = current.arrs[name].api_key
                    arr = {**arr, **({"api_key": key} if key is not None else {})}
                updated[name] = arr
            fields["arrs"] = updated
        try:
            return Config.model_validate(fields)
        except ValidationError as error:
            raise ConfigFileError(
                "Check the highlighted configuration settings.",
                422,
                validation_details(error, secrets),
            ) from None

    def edit(self, edit: ConfigEdit, *, save: bool) -> dict[str, Any]:
        with self._lock:
            snapshot = self._read()
            if snapshot.revision != edit.revision:
                raise ConfigFileError("The YAML changed on disk. Reload before saving.", 409)
            current = snapshot.model()
            candidate = self._candidate(edit, current)
            fields = candidate.model_dump(mode="json", exclude_unset=True)
            changed = fields != current.model_dump(mode="json", exclude_unset=True)
            if save and changed:
                data = (
                    SCHEMA_DIRECTIVE + "\n\n" + yaml.safe_dump(fields, sort_keys=False)
                ).encode()
                snapshot = self._replace(snapshot, data)
            return {"revision": snapshot.revision, "changed": changed}

    def _replace(self, prior: ConfigFile, data: bytes) -> ConfigFile:
        if not self._writable():
            raise ConfigFileError("The config file or its directory is read-only for tarr.", 403)
        scratch: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.path.parent, prefix=".tarr-", delete=False
            ) as f:
                scratch = Path(f.name)
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            if self._read().revision != prior.revision:
                raise ConfigFileError("The YAML changed on disk. Reload before saving.", 409)
            if not self._writable():
                raise ConfigFileError("The config path is no longer writable.", 403)
            os.replace(scratch, self.path)
            self._snapshot = ConfigFile(data, uuid4().hex)
            return self._snapshot
        except OSError as error:
            raise ConfigFileError("Could not atomically save the YAML file.", 503) from error
        finally:
            if scratch is not None:
                scratch.unlink(missing_ok=True)
