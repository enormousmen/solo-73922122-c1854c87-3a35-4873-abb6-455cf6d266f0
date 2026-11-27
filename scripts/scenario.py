#!/usr/bin/env python3
"""Drive the investigation page over HTTP and print a readable transcript.

Works against any running instance::

    BASE=http://127.0.0.1:8000 python3 scripts/scenario.py

Exits non-zero if an observed result differs from the expected one, so it can
serve as a smoke test for the demo.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("BASE", "http://127.0.0.1:8000").rstrip("/")
failures: list[str] = []


def call(method: str, path: str, payload=None):
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def step(title: str) -> None:
    print(f"\n== {title} " + "=" * max(0, 66 - len(title)))


def expect(label: str, actual, expected) -> None:
    ok = actual == expected
    print(f"  [{'OK' if ok else 'FAIL'}] {label}: {actual!r}")
    if not ok:
        failures.append(f"{label}: expected {expected!r}, got {actual!r}")


def expect_true(label: str, condition: bool, detail="") -> None:
    print(f"  [{'OK' if condition else 'FAIL'}] {label}" + (f": {detail}" if detail else ""))
    if not condition:
        failures.append(f"{label} {detail}")


def main() -> int:
    status, state = call("GET", "/api/state")
    expect("state endpoint", status, 200)
    base_gen = state["volume"]["current_generation"]
    print(f"  当前卷代次：{base_gen}；固定挂载代次：{state['pinned']['source_generation']}")

    step("1. 目录挂载：读完路由表后暂停")
    status, opened = call("POST", "/api/read/begin")
    expect("begin status", status, 200)
    sid = opened["session_id"]
    first_gen = opened["first"]["generation"]
    print(f"  已读路由表，代次 {first_gen}，会话 {sid[:8]}…")

    step("2. 暂停期间照常发布下一代")
    status, published = call("POST", "/api/publish", {})
    expect("publish status", status, 200)
    new_gen = published["generation"]
    expect("new generation is base+1", new_gen, base_gen + 1)
    print(f"  已发布第 {new_gen} 代，摘要 {published['published']['digest']}")

    step("3. 暂停期间：subPath 固定挂载仍读旧文件")
    status, sub = call("GET", "/api/subpath")
    expect("subpath status", status, 200)
    expect("pinned generation still old", sub["pinned_generation"], base_gen)
    expect("volume generation new", sub["volume_generation"], new_gen)
    expect("stale flag", sub["stale"], True)
    expect_true("warning asks to rebuild", "重建挂载" in (sub["warning"] or ""), sub["warning"] or "")

    step("4. 暂停期间重建固定挂载：固定文件追上新代")
    status, rebuilt = call("POST", "/api/subpath/rebuild")
    expect("rebuild status", status, 200)
    expect("pinned generation after rebuild", rebuilt["pinned_generation"], new_gen)
    expect("consistent", rebuilt["consistent"], True)
    status, sub2 = call("GET", "/api/subpath")
    expect("stale after rebuild", sub2["stale"], False)

    step("5. 继续读取：重建挂载救不了半读，跨代必须拒绝并提示重试")
    status, continued = call("POST", f"/api/read/{sid}/continue")
    expect("continue status (mixed generation rejected)", status, 409)
    detail = continued["detail"]
    expect("error code", detail["code"], "generation_changed")
    expect("retryable", detail["retryable"], True)
    expect("first table generation", detail["first_generation"], first_gen)
    expect("second table generation", detail["second_generation"], new_gen)
    expect_true("message asks to retry", "重试" in detail["message"], detail["message"])

    step("6. 重试一次：现在两张表同代")
    status, opened2 = call("POST", "/api/read/begin")
    expect("begin status", status, 200)
    status, continued2 = call("POST", f"/api/read/{opened2['session_id']}/continue")
    expect("continue status", status, 200)
    expect("single generation", continued2["summary"]["generation"], new_gen)
    expect(
        "route and upstream table generations match",
        continued2["summary"]["routes_generation"],
        continued2["summary"]["upstreams_generation"],
    )
    expect_true("routes returned", len(continued2["routes"]) > 0)
    expect_true("upstreams returned", len(continued2["upstreams"]) > 0)

    step("7. 读到一半失败：拒绝混用并提示重试")
    status, _ = call("POST", "/api/debug/inject-torn", {"mode": "truncated"})
    expect("inject status", status, 200)
    status, opened3 = call("POST", "/api/read/begin")
    expect("begin status while torn", status, 200)
    status, torn = call("POST", f"/api/read/{opened3['session_id']}/continue")
    expect("torn continue status", status, 409)
    expect("torn error retryable", torn["detail"]["retryable"], True)
    expect_true("torn message asks to retry", "重试" in torn["detail"]["message"], torn["detail"]["message"])
    call("POST", "/api/debug/clear")
    status, atomic = call("POST", "/api/read/atomic")
    expect("clean atomic read after clear", status, 200)
    expect("atomic read generation", atomic["summary"]["generation"], new_gen)

    step("8. 组合挂载：发布只含一张路由表的覆盖源，同路径覆盖胜出")
    status, comb0 = call("GET", "/api/combined/state")
    expect("combined state endpoint", status, 200)
    expect_true("initial combined projection exists", bool(comb0.get("mount")))
    expect_true("combined mapping has a revision", comb0["mapping"]["revision"] >= 1)
    ov_gen_before = comb0["sources"]["override"].get("generation") or 0
    ov_gen_new = ov_gen_before + 1

    status, ov = call(
        "POST",
        "/api/overlay/publish",
        {"routes": [{"id": "site-1", "path": "/site", "upstream": "site-v9", "weight": 100}]},
    )
    expect("overlay publish status", status, 200)
    expect("overlay generation increments", ov["override"]["generation"], ov_gen_new)
    expect("overlay projection ok", ov["projection_ok"], True)
    status, comb1 = call("GET", "/api/combined/state")
    files1 = {item["path"]: item for item in comb1["mount"]["files"]}
    expect("routes path from override", files1["routes.json"]["source"], "override")
    expect("routes override generation", files1["routes.json"]["source_generation"], ov_gen_new)
    expect("upstreams path stays base", files1["upstreams.json"]["source"], "base")
    expect("upstreams base generation", files1["upstreams.json"]["source_generation"], new_gen)
    expect("projection tuple base", comb1["mount"]["base_generation"], new_gen)
    expect("projection tuple override", comb1["mount"]["override_generation"], ov_gen_new)

    status, mounted = call("GET", "/api/combined/read")
    expect("combined read status", status, 200)
    expect_true("all mounted files digest-ok", all(item["digest_ok"] for item in mounted["files"]))
    routes_mounted = next(item for item in mounted["files"] if item["path"] == "routes.json")
    expect_true("override row visible through mount", routes_mounted["rows"][0]["id"] == "site-1")

    step("9. 撤下可选覆盖：空覆盖版本后同路径回落到基础文件")
    status, withdrawn = call("POST", "/api/overlay/withdraw", {})
    expect("withdraw status", status, 200)
    expect("empty override release", withdrawn["override"]["empty"], True)
    expect("withdraw projection ok", withdrawn["projection_ok"], True)
    status, comb2 = call("GET", "/api/combined/state")
    files2 = {item["path"]: item for item in comb2["mount"]["files"]}
    expect("routes falls back to base", files2["routes.json"]["source"], "base")
    expect("upstreams still base", files2["upstreams.json"]["source"], "base")

    step("10. 映射错误：缺少必需文件 / 父目录占用都指出路径且保留原挂载")
    bad_missing = {
        "base": {
            "routes": {"path": "routes.json", "required": True},
            "upstreams": {"path": "upstreams.json", "required": True},
        },
        "override": {
            "routes": {"path": "routes.json", "required": True},
            "upstreams": {"path": "upstreams.json", "required": False},
        },
    }
    status, missing = call("PUT", "/api/combined/mapping", bad_missing)
    expect("mapping put status", status, 200)
    expect("missing projection failed", missing["projection_ok"], False)
    expect("missing required code", missing["projection_error"]["code"], "missing_required_file")
    expect_true(
        "missing error names routes.json",
        "routes.json" in missing["projection_error"]["issues"][0]["paths"],
    )
    retained_rev = missing["projection_error"]["retained_revision"]
    status, comb3 = call("GET", "/api/combined/state")
    expect("old mount retained", comb3["mount"]["revision"], retained_rev)

    bad_conflict = {
        "base": {
            "routes": {"path": "gw-file", "required": True},
            "upstreams": {"path": "gw-file/upstreams.json", "required": True},
        },
        "override": {
            "routes": {"path": "", "required": False},
            "upstreams": {"path": "", "required": False},
        },
    }
    status, conflict = call("PUT", "/api/combined/mapping", bad_conflict)
    expect("conflict projection failed", conflict["projection_ok"], False)
    issue_codes = [item["code"] for item in conflict["projection_error"]["issues"]]
    expect_true("parent occupancy code present", "parent_directory_occupied" in issue_codes, str(issue_codes))
    conflict_paths = conflict["projection_error"]["issues"][0]["paths"]
    expect_true("both conflicting paths reported", "gw-file" in conflict_paths and "gw-file/upstreams.json" in conflict_paths)

    step("11. 恢复默认映射：组合挂载重新健康")
    status, reset = call("POST", "/api/combined/mapping/reset", {})
    expect("reset status", status, 200)
    expect("reset projection ok", reset["projection_ok"], True)
    status, comb4 = call("GET", "/api/combined/state")
    expect_true("error cleared", comb4["last_error"] is None)
    expect(
        "default paths restored",
        sorted(item["path"] for item in comb4["mount"]["files"]),
        ["routes.json", "upstreams.json"],
    )

    print()
    if failures:
        print(f"FAILED: {len(failures)} check(s)")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
