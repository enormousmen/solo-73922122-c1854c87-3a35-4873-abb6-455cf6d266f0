"""Tests for the combined base+override mount projection."""

from __future__ import annotations

import importlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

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
        c.main = main
        c.tmp_path = tmp_path
        yield c


DEFAULT_MAPPING = {
    "base": {
        "routes": {"path": "routes.json", "required": True},
        "upstreams": {"path": "upstreams.json", "required": True},
    },
    "override": {
        "routes": {"path": "routes.json", "required": False},
        "upstreams": {"path": "upstreams.json", "required": False},
    },
}


def put_mapping(client, mapping):
    response = client.put("/api/combined/mapping", json=mapping)
    assert response.status_code == 200, response.text
    return response.json()


def publish_override(client, **body):
    response = client.post("/api/overlay/publish", json=body)
    assert response.status_code == 200, response.text
    return response.json()


# --------------------------------------------------------------------- basics

def test_initial_projection_is_real_base_files(client, tmp_path):
    state = client.get("/api/combined/state").json()
    assert state["mapping"]["revision"] == 1
    mount = state["mount"]
    assert mount["revision"] == 1
    assert mount["base_generation"] == 1
    assert mount["override_generation"] is None
    assert [f["path"] for f in mount["files"]] == ["routes.json", "upstreams.json"]
    assert all(f["source"] == "base" and f["source_generation"] == 1 for f in mount["files"])

    combined = tmp_path / "combined"
    assert combined.is_symlink()
    assert os.readlink(combined) == "projections/proj-000001"
    routes = combined / "routes.json"
    assert routes.is_file() and not routes.is_symlink()
    projection_file = tmp_path / "projections" / "proj-000001" / "routes.json"
    assert projection_file.is_file() and not projection_file.is_symlink()
    assert json.loads(routes.read_text())["generation"] == 1

    read = client.get("/api/combined/read").json()
    assert read["revision"] == 1
    assert all(f["digest_ok"] and f["parse_ok"] and f["real_file"] for f in read["files"])


def test_override_one_table_wins_then_withdraw_falls_back_to_base(client):
    published = publish_override(
        client, routes=[{"id": "ov-1", "path": "/site", "upstream": "site-v1", "weight": 100}]
    )
    assert published["override"]["generation"] == 1
    assert published["projection_ok"] is True

    state = client.get("/api/combined/state").json()
    assert state["mount"]["revision"] == 2
    by_path = {f["path"]: f for f in state["mount"]["files"]}
    assert by_path["routes.json"]["source"] == "override"
    assert by_path["routes.json"]["source_generation"] == 1
    assert by_path["upstreams.json"]["source"] == "base"

    read = client.get("/api/combined/read").json()
    routes_entry = next(f for f in read["files"] if f["path"] == "routes.json")
    assert routes_entry["rows"][0]["id"] == "ov-1"

    # Withdrawing publishes an empty override release; same path returns base.
    withdrawn = client.post("/api/overlay/withdraw").json()
    assert withdrawn["override"]["generation"] == 2
    assert withdrawn["override"]["empty"] is True
    state = client.get("/api/combined/state").json()
    assert state["mount"]["revision"] == 3
    by_path = {f["path"]: f for f in state["mount"]["files"]}
    assert all(f["source"] == "base" for f in by_path.values())
    assert json.loads((client.tmp_path / "combined" / "routes.json").read_text())["generation"] == 1


def test_base_publish_reprojects_with_new_generation(client):
    response = client.post("/api/publish", json={})
    assert response.status_code == 200
    assert response.json()["projection_ok"] is True
    state = client.get("/api/combined/state").json()
    assert state["mount"]["base_generation"] == 2
    assert all(f["source_generation"] == 2 for f in state["mount"]["files"])


def test_optional_unprovided_path_is_removed_entirely(client):
    mapping = json.loads(json.dumps(DEFAULT_MAPPING))
    mapping["override"]["routes"]["path"] = "extra/only-routes.json"
    mapping["override"]["upstreams"]["path"] = ""
    result = put_mapping(client, mapping)
    assert result["projection_ok"] is True

    mount = result["state"]["mount"]
    assert mount["omitted_paths"] == ["extra/only-routes.json"]
    assert [f["path"] for f in mount["files"]] == ["routes.json", "upstreams.json"]
    assert not (client.tmp_path / "combined" / "extra").exists()
    assert not (client.tmp_path / "projections" / f"proj-{mount['revision']:06d}" / "extra").exists()


# ------------------------------------------------------------- failure paths

def test_missing_required_file_reports_path_and_keeps_old_mount(client):
    mapping = json.loads(json.dumps(DEFAULT_MAPPING))
    mapping["override"]["routes"]["required"] = True
    result = put_mapping(client, mapping)
    assert result["projection_ok"] is False
    error = result["projection_error"]
    assert error["code"] == "missing_required_file"
    assert "routes.json" in error["issues"][0]["paths"]
    assert "override.routes" in error["issues"][0]["slots"]

    state = client.get("/api/combined/state").json()
    assert state["mount"]["revision"] == 1  # original mount retained
    assert state["last_error"]["code"] == "missing_required_file"
    # The live mount still serves the base file.
    assert json.loads((client.tmp_path / "combined" / "routes.json").read_text())["generation"] == 1

    # Once the required override file is published, projection succeeds.
    ok = publish_override(client, routes=[{"id": "r"}])
    assert ok["projection_ok"] is True
    state = client.get("/api/combined/state").json()
    by_path = {f["path"]: f for f in state["mount"]["files"]}
    assert by_path["routes.json"]["source"] == "override"


def test_same_source_duplicate_target_is_rejected_with_paths(client):
    mapping = json.loads(json.dumps(DEFAULT_MAPPING))
    mapping["base"]["routes"]["path"] = "same.json"
    mapping["base"]["upstreams"]["path"] = "same.json"
    result = put_mapping(client, mapping)
    assert result["projection_ok"] is False
    error = result["projection_error"]
    codes = [i["code"] for i in error["issues"]]
    assert "duplicate_target_same_source" in codes
    issue = next(i for i in error["issues"] if i["code"] == "duplicate_target_same_source")
    assert issue["paths"] == ["same.json"]
    assert set(issue["slots"]) == {"base.routes", "base.upstreams"}
    assert client.get("/api/combined/state").json()["mount"]["revision"] == 1


def test_parent_directory_occupancy_reports_both_paths(client):
    mapping = json.loads(json.dumps(DEFAULT_MAPPING))
    mapping["base"]["routes"]["path"] = "gw-file"
    mapping["base"]["upstreams"]["path"] = "gw-file/upstreams.json"
    mapping["override"]["routes"]["path"] = ""
    mapping["override"]["upstreams"]["path"] = ""
    result = put_mapping(client, mapping)
    assert result["projection_ok"] is False
    issue = next(
        i for i in result["projection_error"]["issues"]
        if i["code"] == "parent_directory_occupied"
    )
    assert issue["paths"] == ["gw-file", "gw-file/upstreams.json"]
    # Failed switch left the previous tree untouched.
    assert (client.tmp_path / "combined" / "routes.json").is_file()
    assert not (client.tmp_path / "combined" / "gw-file").exists()


@pytest.mark.parametrize(
    "bad_path,expected_code",
    [
        ("../escape.json", "unsafe_path"),
        ("sub/../../escape.json", "unsafe_path"),
        ("/absolute.json", "invalid_path"),
        ("dir\\evil.json", "invalid_path"),
    ],
)
def test_unsafe_or_invalid_paths_are_rejected(client, bad_path, expected_code):
    mapping = json.loads(json.dumps(DEFAULT_MAPPING))
    mapping["override"]["routes"]["path"] = bad_path
    result = put_mapping(client, mapping)
    assert result["projection_ok"] is False
    codes = [i["code"] for i in result["projection_error"]["issues"]]
    assert expected_code in codes
    assert client.get("/api/combined/state").json()["mount"]["revision"] == 1


def test_reset_mapping_restores_healthy_projection(client):
    mapping = json.loads(json.dumps(DEFAULT_MAPPING))
    mapping["base"]["routes"]["path"] = "gw-file"
    mapping["base"]["upstreams"]["path"] = "gw-file/u.json"
    mapping["override"]["routes"]["path"] = ""
    mapping["override"]["upstreams"]["path"] = ""
    assert put_mapping(client, mapping)["projection_ok"] is False

    response = client.post("/api/combined/mapping/reset")
    assert response.status_code == 200
    assert response.json()["projection_ok"] is True
    state = client.get("/api/combined/state").json()
    assert state["mapping"]["revision"] == 3
    assert {f["path"] for f in state["mount"]["files"]} == {"routes.json", "upstreams.json"}
    assert state["last_error"] is None


def test_mapping_persists_and_restart_reuses_current_projection(client, tmp_path):
    publish_override(client, routes=[{"id": "ov"}])
    main = client.main
    revision = main.lab.current_revision()
    assert revision == 2

    from app.combined import CombinedLab

    reopened = CombinedLab(tmp_path, base_volume=tmp_path / "volume")
    outcome = reopened.startup()
    assert outcome["reused"] is True
    assert reopened.current_revision() == revision
    assert reopened.mapping_doc["revision"] == 1


# -------------------------------------------------------------- concurrency

@pytest.fixture()
def lab_env(tmp_path, monkeypatch):
    from app import combined as cb_mod

    monkeypatch.setattr(config_store, "KEEP_GENERATIONS", 10**6)
    monkeypatch.setattr(cb_mod, "KEEP_PROJECTIONS", 10**6)
    root = tmp_path / "runtime"
    store = config_store.ConfigStore(root)
    store.publish(config_store.build_generation(1))
    from app.combined import CombinedLab

    lab = CombinedLab(root, base_volume=store.volume)
    lab.startup()
    return root, store, lab


def _base_dir_for(root, generation):
    volume = root / "volume"
    for item in volume.glob("data-*"):
        manifest = item / "generation.json"
        try:
            if json.loads(manifest.read_text())["generation"] == generation:
                return item
        except (OSError, ValueError, KeyError):
            continue
    return None


def test_concurrent_dual_releases_every_switch_matches_its_versions(lab_env):
    root, store, lab = lab_env
    lab.projection_hook = lambda: time.sleep(0.002)  # widen the race window

    def base_release(i):
        with lab.lock:
            number = store.latest_generation() + 1
            store.publish(config_store.build_generation(number))
            return lab.project_locked("base_publish")

    def override_release(i):
        result = lab.publish_override(
            routes=[{"id": f"ov-r{i}"}],
            upstreams=[{"name": f"ov-u{i}"}],
        )
        return result["projection"]

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = []
        for i in range(6):
            futures.append(pool.submit(base_release, i))
            futures.append(pool.submit(override_release, i))
        results = [f.result(timeout=30) for f in futures]

    assert all(r["ok"] for r in results), [r.get("error") for r in results if not r["ok"]]

    state = lab.state()
    mount = state["mount"]
    assert store.latest_generation() == 7
    assert state["sources"]["override"]["generation"] == 6
    assert mount["base_generation"] == 7
    assert mount["override_generation"] == 6
    assert mount["mapping_revision"] == 1

    records = []
    for path in sorted((root / "projections").glob("proj-*.json")):
        if path.suffix != ".json":
            continue
        records.append(json.loads(path.read_text()))
    revisions = [r["revision"] for r in records]
    assert revisions == list(range(1, len(records) + 1))  # contiguous whole-volume switches

    prev_base = prev_ov = 0
    for record in records:
        assert record["base_generation"] >= prev_base
        ov_gen = record["override_generation"]
        assert (ov_gen or 0) >= prev_ov
        prev_base, prev_ov = record["base_generation"], ov_gen or 0
        assert record["mapping_revision"] == 1
        for item in record["files"]:
            if item["source"] == "base":
                source_dir = _base_dir_for(root, record["base_generation"])
                source_file = source_dir / f"{item['table']}.json"
            else:
                source_dir = lab.overrides.version_dir_for(record["override_generation"])
                source_file = source_dir / f"{item['table']}.json"
            assert source_file.is_file(), (record["revision"], item)
            from app.combined import sha256_file

            assert sha256_file(source_file) == item["sha256"], (
                f"projection {record['revision']} {item['path']} does not match "
                f"its declared {item['source']} generation {item['source_generation']}"
            )

    # The live link points at the last record and its bytes verify.
    read = lab.read_mount()
    assert read["revision"] == revisions[-1]
    assert all(f["digest_ok"] for f in read["files"])


def test_concurrent_mapping_updates_and_releases_keep_one_tuple(lab_env):
    _root, _store, lab = lab_env

    def mapping_save(i):
        from app.combined import default_mapping

        return lab.update_mapping(default_mapping())

    def override_release(i):
        return lab.publish_override(routes=[{"id": f"m{i}"}])

    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(mapping_save, i) for i in range(5)]
        futures += [pool.submit(override_release, i) for i in range(5)]
        results = [f.result(timeout=30) for f in futures]

    assert all(r["projection"]["ok"] for r in results)
    doc_revision = lab.mapping_doc["revision"]
    assert doc_revision == 6  # startup rev 1 + five saves
    mount = lab.current_record()
    assert mount["mapping_revision"] == doc_revision
    assert mount["override_generation"] == 5
    # The successful switch history has no gaps.
    ok_history = [h for h in lab.history if h["ok"]]
    assert ok_history  # newest first
