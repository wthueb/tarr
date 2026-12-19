import asyncio
import json
import os
import stat
from unittest.mock import Mock

import pytest
import yaml
from starlette.testclient import TestClient

from tarr.config import Config, WebConfig, load_config
from tarr.config_file import ConfigStore
from tarr.status import DaemonStatus
from tarr.web import create_app, status_events
from tests.test_config import minimal_config

HEADERS = {
    "X-Tarr-Request": "1",
    "Origin": "http://localhost:8790",
    "Sec-Fetch-Site": "same-origin",
}
QBIT_SECRET = "stored-qbit-password"
ARR_SECRET = "stored-arr-key"


@pytest.fixture
def web(tmp_path):
    raw = minimal_config()
    raw["qbittorrent"]["password"] = QBIT_SECRET
    raw["arrs"] = {"movies": {"host": "http://radarr", "api_key": ARR_SECRET}}
    raw["web"] = {"enabled": True}
    path = tmp_path / "config.yaml"
    path.write_text("# original comment\n" + yaml.safe_dump(raw))
    store = ConfigStore(path)
    model = Config.model_validate(raw)
    status = DaemonStatus(model, dry_run=True)
    wake = Mock()
    with TestClient(
        create_app(store, status, model.web, wake=wake), base_url="http://localhost:8790"
    ) as client:
        yield client, store, status, wake


def draft(client):
    result = client.get("/api/config").json()
    return {key: result[key] for key in ("revision", "config")}


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, None), ("/", "/"), ("/tarr", "/tarr"), ("/apps/tarr/", "/apps/tarr")],
)
def test_web_base_path_accepts_absolute_paths(value, expected):
    assert WebConfig().base_path is None
    assert WebConfig(base_path=value).base_path == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "tarr",
        "https://example.org/tarr",
        "//tarr",
        "/tarr//",
        "/../tarr",
        "/./tarr",
        "/tarr?query",
        "/tarr#fragment",
        "/tarr%2Fextra",
        "/tarr\\extra",
        "/my tarr",
    ],
)
def test_web_base_path_rejects_invalid_paths(value):
    with pytest.raises(ValueError, match="base_path"):
        WebConfig(base_path=value)


@pytest.mark.parametrize("prefix", ["/tarr", "/apps/tarr"])
def test_prefixed_web_routes(web, prefix, monkeypatch):
    _, store, status, wake = web

    async def one_event(_status):
        yield "event: status\ndata: {}\n\n"

    monkeypatch.setattr("tarr.web.status_events", one_event)
    app = create_app(store, status, WebConfig(base_path=prefix), wake=wake)
    with TestClient(app, base_url="http://localhost:8790") as client:
        redirect = client.get(f"{prefix}?test=1", follow_redirects=False)
        assert redirect.status_code == 307
        assert redirect.headers["location"] == f"{prefix}/?test=1"
        for path in (
            "/",
            "/settings",
            "/assets/style.css",
            "/assets/dashboard.js",
            "/api/status",
            "/api/schema",
        ):
            assert client.get(f"{prefix}{path}").status_code == 200
            assert client.get(path).status_code == 404
        assert client.get(f"{prefix}other/").status_code == 404
        events = client.get(f"{prefix}/api/events")
        assert events.headers["content-type"].startswith("text/event-stream")
        assert events.text.startswith("event: status\n")
        doc = client.get(f"{prefix}/api/config").json()
        data = {"revision": doc["revision"], "config": doc["config"] | {"interval_seconds": 7}}
        assert client.post(f"{prefix}/api/config/validate", headers=HEADERS, json=data).is_success
        assert client.put(f"{prefix}/api/config", headers=HEADERS, json=data).is_success
    assert load_config(store.path).interval_seconds == 7
    wake.assert_called_once()


def test_unauthenticated_pages_and_status(web):
    client, _, _, _ = web
    for url in (
        "/",
        "/settings",
        "/assets/dashboard.js",
        "/assets/settings.js",
        "/assets/style.css",
        "/api/status",
        "/api/schema",
    ):
        response = client.get(url)
        assert response.status_code == 200
        assert "WWW-Authenticate" not in response.headers
        assert response.headers["Cache-Control"] == "no-store"
    assert client.get("/api/status").json()["dry_run"]
    assert client.get("/assets/unlisted.js").status_code == 404
    assert client.get("/", headers={"Host": "untrusted.invalid"}).status_code == 400
    for host in ("LOCALHOST:8790", "127.0.0.1", "[::1]:8790"):
        assert client.get("/", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize(
    "overrides",
    [
        {"X-Tarr-Request": ""},
        {"Sec-Fetch-Site": "same-site"},
        {"Origin": "null"},
        {"Origin": "http://foreign.invalid:8790"},
        {"Origin": "http://localhost:1234"},
    ],
)
def test_reject_browser_writes_from_other_origins(web, overrides):
    client, store, _, wake = web
    before = store.path.read_bytes()
    response = client.put("/api/config", headers=HEADERS | overrides, json=draft(client))
    assert response.status_code == 403
    assert "Access-Control-Allow-Origin" not in response.headers
    assert store.path.read_bytes() == before
    wake.assert_not_called()


def test_only_json_writes_and_body_limit(web, monkeypatch):
    client, _, _, wake = web
    assert (
        client.put("/api/config", headers=HEADERS, data={"config": "not json"}).status_code == 415
    )
    monkeypatch.setattr("tarr.web.MAX_BODY", 20)
    assert client.put("/api/config", headers=HEADERS, json=draft(client)).status_code == 413
    wake.assert_not_called()


def test_validating_and_saving_nested_config_preserves_secrets(web):
    client, store, _, wake = web
    result = client.get("/api/config")
    assert QBIT_SECRET not in result.text and ARR_SECRET not in result.text
    assert result.json()["secret_set"] == {
        "qbittorrent_password": True,
        "arr_api_keys": {"movies": True},
    }
    before = store.path.stat()
    request = draft(client)
    request["config"].update(
        {
            "remove_stopped": {
                "enabled": True,
                "categories": [None, "manual", {"name": "movie", "arr_verify_removal": ["movies"]}],
            },
            "set_seed_limits": {
                "categories": [
                    {
                        "name": "sample",
                        "action": "Stop",
                        "override": {"ratio": 2, "seed_time_minutes": 300},
                    }
                ]
            },
            "maintain_free_space": {"categories": None, "ignore_categories": []},
        }
    )
    checked = client.post("/api/config/validate", headers=HEADERS, json=request)
    assert checked.status_code == 200 and checked.json()["changed"]
    assert store.path.stat() == before
    wake.assert_not_called()
    saved = client.put("/api/config", headers=HEADERS, json=request)
    assert saved.status_code == 200 and saved.json()["changed"]
    assert store.path.stat().st_ino != before.st_ino
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert store.path.read_text().startswith("# yaml-language-server:")
    assert "original comment" not in store.path.read_text()
    assert not list(store.path.parent.glob(".tarr-*"))
    wake.assert_called_once()
    active = load_config(store.path)
    assert active.arrs["movies"].api_key == ARR_SECRET
    assert active.qbittorrent.password == QBIT_SECRET
    output = draft(client)["config"]
    assert (
        output["remove_stopped"]["categories"] == request["config"]["remove_stopped"]["categories"]
    )
    assert output["maintain_free_space"] == {"categories": None, "ignore_categories": []}
    assert "remove_unregistered" not in output


def test_no_op_preserves_original_yaml(web):
    client, store, _, _ = web
    before = store.path.stat().st_ino, store.path.read_bytes()
    response = client.put("/api/config", headers=HEADERS, json=draft(client))
    assert response.status_code == 200 and response.json()["changed"] is False
    assert (store.path.stat().st_ino, store.path.read_bytes()) == before


def test_stale_draft_conflicts_after_same_mtime_external_edit(web):
    client, store, _, wake = web
    earlier = draft(client)
    before = store.path.stat()
    store.path.write_bytes(store.path.read_bytes().replace(b"localhost", b"changedxx"))
    os.utime(store.path, ns=(before.st_atime_ns, before.st_mtime_ns))
    data = store.path.read_bytes()
    response = client.put("/api/config", headers=HEADERS, json=earlier)
    assert response.status_code == 409
    assert store.path.read_bytes() == data
    assert draft(client)["revision"] != earlier["revision"]
    wake.assert_not_called()


def test_renaming_arr_requires_key_and_stored_secrets_never_return(web):
    client, store, _, wake = web
    request = draft(client)
    request["config"]["arrs"]["films"] = request["config"]["arrs"].pop("movies")
    checked = client.put("/api/config", headers=HEADERS, json=request)
    assert checked.status_code == 422
    assert checked.json()["errors"][0]["path"] == "arrs.films.api_key"
    wake.assert_not_called()
    request["secrets"] = {
        "arr_api_keys": {"films": "replacement-arr-key"},
        "qbittorrent_password": "",
    }
    response = client.put("/api/config", headers=HEADERS, json=request)
    assert response.status_code == 200
    active = load_config(store.path)
    assert active.arrs["films"].api_key == "replacement-arr-key"
    assert active.qbittorrent.password == ""
    assert "replacement-arr-key" not in client.get("/api/config").text


def test_invalid_draft_or_external_yaml_does_not_write_or_leak(web):
    client, store, _, wake = web
    edit = draft(client)
    edit["config"]["trackers"][0]["name"] = QBIT_SECRET
    edit["config"]["trackers"][0]["desired"]["ratio"] = 0
    before = store.path.read_bytes()
    response = client.put("/api/config", headers=HEADERS, json=edit)
    assert response.status_code == 422 and "desired.ratio" in response.text
    assert QBIT_SECRET not in response.text and ARR_SECRET not in response.text
    assert store.path.read_bytes() == before
    store.path.write_text(f"bad: [{QBIT_SECRET}")
    response = client.get("/api/config")
    assert response.status_code == 422 and QBIT_SECRET not in response.text
    wake.assert_not_called()


def test_write_failure_cleans_up_and_leaves_original(web, monkeypatch):
    client, store, _, wake = web
    edit = draft(client)
    edit["config"]["interval_seconds"] = 12
    before = store.path.read_bytes()
    monkeypatch.setattr("tarr.config_file.os.replace", Mock(side_effect=OSError("unavailable")))
    response = client.put("/api/config", headers=HEADERS, json=edit)
    assert response.status_code == 503
    assert store.path.read_bytes() == before
    assert not list(store.path.parent.glob(".tarr-*"))
    wake.assert_not_called()


def test_symlink_is_viewable_but_not_writable(web):
    client, store, _, wake = web
    actual = store.path.with_suffix(".real")
    store.path.rename(actual)
    store.path.symlink_to(actual)
    assert client.get("/api/config").json()["writable"] is False
    edit = draft(client)
    edit["config"]["interval_seconds"] = 15
    assert client.put("/api/config", headers=HEADERS, json=edit).status_code == 403
    assert store.path.is_symlink() and load_config(actual).interval_seconds == 60
    wake.assert_not_called()


def test_sse_updates_heartbeat_and_reconnect(web, monkeypatch):
    _, _, status, _ = web
    monkeypatch.setattr("tarr.web.HEARTBEAT_SECONDS", 0)

    async def receive():
        async with asyncio.timeout(2):
            events = status_events(status)
            initial = await anext(events)
            assert initial.startswith("event: status\n") and '"phase":"starting"' in initial
            assert (await anext(events)).startswith("event: heartbeat\n")
            status.update(phase="running", job="remove_stopped")
            delivered = await anext(events)
            assert json.loads(delivered.split("data: ", 1)[1])["job"] == "remove_stopped"
            await events.aclose()
            reconnected = status_events(status)
            assert await anext(reconnected) == delivered
            await reconnected.aclose()

    asyncio.run(receive())
