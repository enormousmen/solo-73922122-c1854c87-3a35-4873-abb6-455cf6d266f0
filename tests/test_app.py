"""Tests for the ConfigMap mount investigation app.

Each test gets a fresh CONFIG_ROOT; the app modules are reloaded so the
module-level store points at the temporary directory.
"""

from __future__ import annotations

import importlib
import json

import pytest
from fastapi.testclient import TestClient

from app import config_store


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("ALLOW_FAULT_INJECTION", "1")
    monkeypatch.delenv("REPIN_ON_START", raising=False)
    import app.main as main

    importlib.reload(config_store)
    importlib.reload(main)
    with TestClient(main.app) as c:
        yield c


def publish(client, **body):
    response = client.post("/api/publish", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def begin(client):
    response = client.post("/api/read/begin")
    assert response.status_code == 200, response.text
    return response.json()


def test_first_generation_is_initialised(client, tmp_path):
    state = client.get("/api/state").json()
    assert state["volume"]["current_generation"] == 1
    assert state["pinned"]["source_generation"] == 1
    volume = tmp_path / "volume"
    assert (volume / "..data").is_symlink()
    assert (volume / "routes.json").is_symlink()
    assert (volume / "routes.json").resolve().is_file()


def test_pause_publish_continue_rejects_mixed_generations(client):
    session = begin(client)
    assert session["first"]["generation"] == 1

    publish(client)  # generation 2 while the reader is paused

    response = client.post(f"/api/read/{session['session_id']}/continue")
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "generation_changed"
    assert detail["retryable"] is True
    assert detail["first_generation"] == 1
    assert detail["second_generation"] == 2
    assert "重试" in detail["message"]


def test_continue_without_publish_returns_one_generation(client):
    session = begin(client)
    response = client.post(f"/api/read/{session['session_id']}/continue")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["summary"]["generation"] == 1
    assert body["summary"]["routes_generation"] == body["summary"]["upstreams_generation"]
    assert body["routes"] and body["upstreams"]


def test_session_cannot_be_continued_twice(client):
    session = begin(client)
    assert client.post(f"/api/read/{session['session_id']}/continue").status_code == 200
    assert client.post(f"/api/read/{session['session_id']}/continue").status_code == 409


def test_unknown_session_is_gone(client):
    response = client.post("/api/read/not-a-session/continue")
    assert response.status_code == 410


def test_publishing_custom_tables_round_trips(client):
    routes = [{"id": "custom", "path": "/x", "upstream": "x-v1", "weight": 100}]
    upstreams = [{"name": "x-v1", "target": "10.9.9.9:80"}]
    body = publish(client, routes=routes, upstreams=upstreams)
    assert body["generation"] == 2
    state = client.get("/api/state").json()
    assert state["volume"]["routes"] == routes
    assert state["volume"]["upstreams"] == upstreams


def test_empty_tables_are_rejected(client):
    response = client.post("/api/publish", json={"routes": []})
    assert response.status_code == 400


@pytest.mark.parametrize("mode", ["truncated", "missing", "stale_mix"])
def test_torn_reads_are_detected_and_retryable(client, mode):
    session = begin(client)
    assert client.post("/api/debug/inject-torn", json={"mode": mode}).status_code == 200
    response = client.post(f"/api/read/{session['session_id']}/continue")
    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["retryable"] is True
    assert detail["code"] in {"read_incomplete", "generation_changed"}
    # clearing the injection restores a clean read
    assert client.post("/api/debug/clear").status_code == 200
    atomic = client.post("/api/read/atomic")
    assert atomic.status_code == 200, atomic.text


def test_subpath_pin_is_stale_after_publish_and_refreshes_on_rebuild(client):
    publish(client)
    response = client.get("/api/subpath")
    body = response.json()
    assert body["stale"] is True
    assert body["pinned_generation"] == 1
    assert body["volume_generation"] == 2
    assert "重建挂载" in body["warning"]

    rebuild = client.post("/api/subpath/rebuild").json()
    assert rebuild["consistent"] is True
    assert rebuild["pinned_generation"] == 2

    after = client.get("/api/subpath").json()
    assert after["stale"] is False
    assert after["warning"] is None
    assert after["routes"] == rebuild["routes"]


def test_pinned_file_is_a_real_frozen_copy(client, tmp_path):
    publish(client)
    pinned_path = tmp_path / "pinned" / "routes.json"
    assert pinned_path.is_file() and not pinned_path.is_symlink()
    assert json.loads(pinned_path.read_text())["generation"] == 1
    # the volume moved on, the pinned copy did not
    volume_file = tmp_path / "volume" / "routes.json"
    assert json.loads(volume_file.read_text())["generation"] == 2


def test_fault_injection_can_be_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_ROOT", str(tmp_path))
    monkeypatch.setenv("ALLOW_FAULT_INJECTION", "0")
    import app.main as main

    importlib.reload(config_store)
    importlib.reload(main)
    with TestClient(main.app) as c:
        assert c.post("/api/debug/inject-torn", json={"mode": "truncated"}).status_code == 404
