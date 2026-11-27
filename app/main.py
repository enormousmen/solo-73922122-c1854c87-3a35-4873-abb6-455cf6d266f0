"""FastAPI investigation page: ConfigMap directory mount vs subPath mount.

Run locally::

    pip install -r requirements.txt
    CONFIG_ROOT=./runtime uvicorn app.main:app --host 0.0.0.0 --port 8000

In Docker Compose the app listens on 8000 and stores the "volume" under /data,
which is a bind mount to ``./runtime`` on the host so the real files can be
inspected while the page is running.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import combined as cb
from . import config_store as cs

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
CONFIG_ROOT = Path(os.environ.get("CONFIG_ROOT", BASE_DIR.parent / "runtime"))
PIN_NAME = os.environ.get("PIN_NAME", cs.ROUTE_TABLE)
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", "1800"))
ALLOW_FAULT_INJECTION = os.environ.get("ALLOW_FAULT_INJECTION", "1") == "1"
REPIN_ON_START = os.environ.get("REPIN_ON_START", "1") == "1"

store = cs.ConfigStore(CONFIG_ROOT, pin_name=PIN_NAME)
# Combined base+override mount. All source/mapping mutations and their
# projections serialise on lab.lock, so every switch carries one consistent
# (base generation, override generation, mapping revision) tuple.
lab = cb.CombinedLab(CONFIG_ROOT, base_volume=store.volume)
publish_lock = lab.lock


class Sessions:
    """In-memory read sessions. A paused read lives across HTTP requests."""

    def __init__(self, ttl: int = SESSION_TTL_SECONDS):
        self.ttl = ttl
        self._items: dict[str, dict] = {}
        self._lock = threading.Lock()

    def create(self, first: dict) -> str:
        sid = uuid.uuid4().hex
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self._items[sid] = {"created": now, "first": first, "continued": False}
        return sid

    def get(self, sid: str) -> dict | None:
        with self._lock:
            self._prune_locked(time.time())
            return self._items.get(sid)

    def mark_continued(self, sid: str) -> bool:
        """Atomically claim a session; False if someone else already did."""
        with self._lock:
            item = self._items.get(sid)
            if item is None or item["continued"]:
                return False
            item["continued"] = True
            return True

    def _prune_locked(self, now: float) -> None:
        expired = [sid for sid, item in self._items.items() if now - item["created"] > self.ttl]
        for sid in expired:
            self._items.pop(sid, None)


sessions = Sessions()


def error(status: int, code: str, message: str, *, retryable: bool = False, **extra):
    detail = {"code": code, "message": message, "retryable": retryable}
    detail.update(extra)
    return JSONResponse(status_code=status, content={"detail": detail})


def _int_generation(payload: dict) -> int | None:
    value = payload.get("generation")
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class Mismatch(Exception):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra


def validate_pair(routes_payload: dict, upstreams_payload: dict) -> dict:
    """Return a consistency summary or raise :class:`Mismatch`.

    A pair is accepted only when both tables carry the same generation, each
    matches its own digest, the shared generation digest matches, and the two
    tables combined reproduce that digest.  Anything else is a torn read.
    """
    r_gen = _int_generation(routes_payload)
    u_gen = _int_generation(upstreams_payload)
    if r_gen is None or u_gen is None:
        raise Mismatch("read_incomplete", "某张表缺少可用的 generation 标记，无法确认代次")
    if not isinstance(routes_payload.get("routes"), list):
        raise Mismatch("read_incomplete", "routes.json 缺少 routes 列表，内容不完整")
    if not isinstance(upstreams_payload.get("upstreams"), list):
        raise Mismatch("read_incomplete", "upstreams.json 缺少 upstreams 列表，内容不完整")
    if r_gen != u_gen:
        raise Mismatch(
            "generation_changed",
            f"路由表来自第 {r_gen} 代，上游表来自第 {u_gen} 代",
            first_generation=r_gen,
            second_generation=u_gen,
        )

    r_digest = cs.digest({"routes": routes_payload["routes"]})
    u_digest = cs.digest({"upstreams": upstreams_payload["upstreams"]})
    expected_r = routes_payload.get("table_digest")
    expected_u = upstreams_payload.get("table_digest")
    generation_digest = routes_payload.get("generation_digest")
    if expected_r and expected_r != r_digest:
        raise Mismatch("read_incomplete", "路由表内容与自身摘要不符，读到半代内容",
                       first_generation=r_gen, second_generation=u_gen)
    if expected_u and expected_u != u_digest:
        raise Mismatch("read_incomplete", "上游表内容与自身摘要不符，读到半代内容",
                       first_generation=r_gen, second_generation=u_gen)
    if not generation_digest or upstreams_payload.get("generation_digest") != generation_digest:
        raise Mismatch("generation_changed", "两张表的代次摘要不一致",
                       first_generation=r_gen, second_generation=u_gen)
    combined = cs.digest(
        {
            "generation": r_gen,
            "routes": routes_payload["routes"],
            "upstreams": upstreams_payload["upstreams"],
        }
    )
    if combined != generation_digest:
        raise Mismatch("read_incomplete", "两张表合并后的摘要与代次摘要不符，内容不完整",
                       first_generation=r_gen, second_generation=u_gen)
    return {
        "generation": r_gen,
        "generation_digest": generation_digest,
        "routes_generation": r_gen,
        "upstreams_generation": u_gen,
        "routes_digest": r_digest,
        "upstreams_digest": u_digest,
    }


def _first_snapshot() -> dict:
    """Read the route table and freeze what the reader saw."""
    routes = store.read_routes()
    generation = _int_generation(routes)
    if generation is None or not isinstance(routes.get("routes"), list):
        raise Mismatch("read_incomplete", "路由表内容不完整，无法确定代次")
    return {
        "generation": generation,
        "generation_digest": routes.get("generation_digest"),
        "table_digest": routes.get("table_digest"),
        "routes": routes["routes"],
        "read_at": cs.utcnow(),
    }


def _routes_payload(first: dict) -> dict:
    return {
        "generation": first["generation"],
        "generation_digest": first["generation_digest"],
        "table_digest": first["table_digest"],
        "routes": first["routes"],
    }


@asynccontextmanager
async def lifespan(_: FastAPI):
    CONFIG_ROOT.mkdir(parents=True, exist_ok=True)
    try:
        store.read_manifest()
    except cs.ConfigError:
        gen = cs.build_generation(1)
        store.publish(gen)
        print(f"[startup] initialised volume with generation {gen.number}", flush=True)
    if REPIN_ON_START:
        # Starting the process is the local equivalent of creating the Pod:
        # a subPath mount is resolved once, here, and stays frozen afterwards.
        info = store.pin_subpath()
        print(f"[startup] pinned subPath file at generation {info['source_generation']}", flush=True)
    try:
        projection = lab.startup()
        if projection.get("reused"):
            print(f"[startup] combined mount kept at projection {projection.get('revision')}", flush=True)
        else:
            print(f"[startup] combined mount projection {projection.get('revision')}", flush=True)
    except Exception as exc:  # noqa: BLE001 - page still works for other drills
        print(f"[startup] combined projection unavailable: {exc}", flush=True)
    yield


app = FastAPI(title="ConfigMap 挂载读一致性排查", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class PublishBody(BaseModel):
    routes: list[dict] | None = Field(default=None)
    upstreams: list[dict] | None = Field(default=None)


class TornBody(BaseModel):
    mode: str = Field(pattern="^(truncated|missing|stale_mix)$")


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/health")
async def health():
    return {"ok": True, "root": str(CONFIG_ROOT)}


def _volume_state() -> dict:
    volume: dict = {"root": str(store.volume), "pin_name": store.pin_name}
    try:
        manifest = store.read_manifest()
        routes = store.read_routes()
        upstreams = store.read_upstreams()
        volume.update(
            {
                "current_generation": manifest.get("generation"),
                "digest": manifest.get("digest"),
                "published_at": manifest.get("published_at"),
                "counts": manifest.get("counts", {}),
                "data_dir": store.current_data_dir().name,
                "routes": routes.get("routes"),
                "upstreams": upstreams.get("upstreams"),
                "routes_generation": routes.get("generation"),
                "upstreams_generation": upstreams.get("generation"),
                "tables_consistent": routes.get("generation") == upstreams.get("generation")
                and routes.get("generation_digest") == upstreams.get("generation_digest"),
            }
        )
    except cs.ConfigError as exc:
        volume["error"] = str(exc)
    return volume


def _stale_warning(volume: dict, pinned: dict | None) -> str | None:
    if pinned is None:
        return "固定挂载文件不存在（相当于 subPath 未建立）。请重建挂载。"
    current = volume.get("current_generation")
    if current is None:
        return None
    if pinned.get("source_generation") != current:
        return (
            f"卷已更新到第 {current} 代，但固定挂载仍是第 "
            f"{pinned.get('source_generation')} 代。subPath 只会在 Pod/容器重建时刷新，"
            "请重建挂载后再读取。"
        )
    return None


@app.get("/api/state")
def state():
    volume = _volume_state()
    pinned = store.pin_info()
    warning = _stale_warning(volume, pinned)
    return {
        "volume": volume,
        "pinned": pinned,
        "pinned_stale": bool(warning and pinned is not None),
        "warning": warning,
        "server_time": cs.utcnow(),
    }


@app.post("/api/publish")
def publish(body: PublishBody | None = None):
    try:
        with publish_lock:
            # Never build on top of a fault-injected manifest.
            next_number = max(store.latest_generation(), store.newest_clean_generation()) + 1
            gen = cs.build_generation(
                next_number,
                routes=body.routes if body else None,
                upstreams=body.upstreams if body else None,
            )
            manifest = store.publish(gen)
            # Base source changed: regenerate the combined projection in the
            # same critical section so the switch records this exact generation.
            projection = lab.project_locked("base_publish")
    except (cs.ConfigError, cb.ProjectionError, TypeError, ValueError) as exc:
        return error(400, "publish_failed", f"发布失败：{exc}")
    return {
        "published": manifest,
        "generation": gen.number,
        "routes": gen.routes,
        "upstreams": gen.upstreams,
        "projection_ok": projection.get("ok", False),
        "projection_error": projection.get("error"),
        "server_time": cs.utcnow(),
    }


@app.post("/api/read/begin")
def read_begin():
    try:
        first = _first_snapshot()
    except cs.ConfigError as exc:
        return error(
            409, "read_incomplete",
            f"路由表读取失败：{exc}。两张表未读全，请重试。",
            retryable=True,
        )
    except Mismatch as exc:
        return error(409, exc.code, f"{exc.message}。请重试。", retryable=True, **exc.extra)
    sid = sessions.create(first)
    return {
        "session_id": sid,
        "paused": True,
        "first": {k: first[k] for k in ("generation", "table_digest", "generation_digest", "routes")},
        "hint": "已读完路由表并暂停。现在可以照常发布；继续后两张表必须来自同一代。",
        "read_at": first["read_at"],
    }


@app.post("/api/read/{session_id}/continue")
def read_continue(session_id: str):
    session = sessions.get(session_id)
    if session is None:
        return error(410, "session_expired", "读取会话不存在或已过期，请重新开始读取。", retryable=True)
    if session.get("continued"):
        return error(409, "already_continued", "该读取会话已经继续过，请重新开始。", retryable=True)

    first = session["first"]
    try:
        upstreams = store.read_upstreams()
        summary = validate_pair(_routes_payload(first), upstreams)
    except cs.ConfigError as exc:
        return error(
            409, "read_incomplete",
            f"上游表读取失败：{exc}。两张表未读全，请重试。",
            retryable=True, first_generation=first["generation"],
        )
    except Mismatch as exc:
        return error(
            409, exc.code,
            f"读取期间配置发生变化：{exc.message}。已拒绝混用两张表，请重试。",
            retryable=True, **exc.extra,
        )

    if not sessions.mark_continued(session_id):
        return error(409, "already_continued", "该读取会话已经继续过，请重新开始。", retryable=True)
    return {
        "ok": True,
        "session_id": session_id,
        "paused_seconds": round(time.time() - session["created"], 2),
        "summary": summary,
        "routes": first["routes"],
        "upstreams": upstreams["upstreams"],
        "first_read_at": first["read_at"],
        "second_read_at": cs.utcnow(),
    }


@app.post("/api/read/atomic")
def read_atomic():
    """Unpaused read: retry until both tables come from one generation.

    This is the behaviour a gateway should adopt once mixed reads are detected:
    re-read the whole pair instead of serving half-old routes.
    """
    attempts = []
    for _ in range(3):
        try:
            first = _first_snapshot()
            upstreams = store.read_upstreams()
            summary = validate_pair(_routes_payload(first), upstreams)
        except cs.ConfigError as exc:
            attempts.append({"error": str(exc)})
            time.sleep(0.02)
            continue
        except Mismatch as exc:
            attempts.append({"error": exc.message, "code": exc.code})
            time.sleep(0.02)
            continue
        return {
            "ok": True,
            "summary": summary,
            "routes": first["routes"],
            "upstreams": upstreams["upstreams"],
            "attempts": attempts,
            "read_at": cs.utcnow(),
        }
    return error(
        409, "read_incomplete",
        "连续 3 次都没能读到同一代的完整配置，请稍后重试。",
        retryable=True, attempts=attempts,
    )


@app.get("/api/subpath")
def subpath_read():
    pinned = store.pin_info()
    if pinned is None:
        return error(
            409, "pin_missing",
            "固定挂载文件不存在（相当于 subPath 尚未建立）。请在网页重建挂载。",
            retryable=True,
        )
    try:
        payload = store.read_pinned()
    except cs.ConfigError as exc:
        return error(
            409, "read_incomplete",
            f"固定挂载读取失败：{exc}。请重试。",
            retryable=True, pinned=pinned,
        )
    try:
        volume_generation = store.latest_generation()
    except cs.ConfigError:
        volume_generation = None
    pinned_generation = _int_generation(payload)
    stale = volume_generation is not None and pinned_generation != volume_generation
    return {
        "pinned": pinned,
        "pinned_generation": pinned_generation,
        "routes": payload.get("routes"),
        "volume_generation": volume_generation,
        "stale": stale,
        "warning": (
            f"卷已更新到第 {volume_generation} 代，固定挂载仍是第 {pinned_generation} 代。"
            "subPath 读的是 Pod 启动时固定的文件，需重建挂载后才能读到新文件。"
            if stale else None
        ),
        "read_at": cs.utcnow(),
    }


@app.post("/api/subpath/rebuild")
def subpath_rebuild():
    """Re-take the subPath pin from the current volume (pod recreate)."""
    try:
        info = store.pin_subpath()
        payload = store.read_pinned()
        volume_generation = store.latest_generation()
    except cs.ConfigError as exc:
        return error(409, "rebuild_failed", f"重建固定挂载失败：{exc}", retryable=True)
    pinned_generation = _int_generation(payload)
    return {
        "rebuilt": True,
        "pinned": info,
        "pinned_generation": pinned_generation,
        "volume_generation": volume_generation,
        "routes": payload.get("routes"),
        "consistent": pinned_generation == volume_generation,
        "read_at": cs.utcnow(),
    }


@app.get("/api/tables")
def tables():
    """Raw table view, for reproducing the failure outside the page."""
    try:
        return {
            "volume_generation": store.latest_generation(),
            "routes": store.read_routes(),
            "upstreams": store.read_upstreams(),
            "pinned": store.read_pinned() if store.pin_info() else None,
        }
    except cs.ConfigError as exc:
        return error(409, "read_incomplete", str(exc), retryable=True)


# ------------------------------------------------- combined mount drill API

class SlotMappingBody(BaseModel):
    path: str = ""
    required: bool = False


class SourceMappingBody(BaseModel):
    routes: SlotMappingBody = Field(default_factory=SlotMappingBody)
    upstreams: SlotMappingBody = Field(default_factory=SlotMappingBody)


class MappingBody(BaseModel):
    base: SourceMappingBody
    override: SourceMappingBody


class OverridePublishBody(BaseModel):
    # None / omitted => that table is not part of the new override release.
    routes: list[dict] | None = None
    upstreams: list[dict] | None = None


@app.get("/api/combined/state")
def combined_state():
    return lab.state()


@app.get("/api/combined/read")
def combined_read():
    try:
        return lab.read_mount()
    except cb.ProjectionError as exc:
        return error(
            409,
            exc.code,
            exc.message,
            retryable=True,
            issues=exc.issues,
        )


@app.put("/api/combined/mapping")
def combined_mapping_update(body: MappingBody):
    mapping = body.model_dump()
    result = lab.update_mapping(mapping)
    projection = result["projection"]
    return {
        "ok": True,
        "mapping": result["mapping"],
        "projection_ok": projection.get("ok", False),
        "projection_revision": (projection.get("record") or {}).get("revision")
        if projection.get("ok")
        else None,
        "projection_error": projection.get("error"),
        "state": lab.state(),
    }


@app.post("/api/combined/mapping/reset")
def combined_mapping_reset():
    result = lab.reset_mapping()
    projection = result["projection"]
    return {
        "ok": True,
        "mapping": result["mapping"],
        "projection_ok": projection.get("ok", False),
        "projection_error": projection.get("error"),
        "state": lab.state(),
    }


@app.post("/api/combined/reproject")
def combined_reproject():
    with lab.lock:
        projection = lab.project_locked("manual_reproject")
    if not projection.get("ok"):
        return error(
            409,
            (projection.get("error") or {}).get("code", "projection_failed"),
            (projection.get("error") or {}).get("message", "投影失败"),
            retryable=False,
            projection_error=projection.get("error"),
        )
    return {"ok": True, "projection": projection, "state": lab.state()}


@app.post("/api/overlay/publish")
def overlay_publish(body: OverridePublishBody | None = None):
    try:
        result = lab.publish_override(
            routes=body.routes if body else None,
            upstreams=body.upstreams if body else None,
        )
    except (TypeError, ValueError) as exc:
        return error(400, "overlay_publish_failed", f"覆盖源发布失败：{exc}")
    projection = result["projection"]
    return {
        "ok": True,
        "override": result["override"],
        "projection_ok": projection.get("ok", False),
        "projection_error": projection.get("error"),
        "state": lab.state(),
    }


@app.post("/api/overlay/withdraw")
def overlay_withdraw():
    result = lab.withdraw_override()
    projection = result["projection"]
    return {
        "ok": True,
        "override": result["override"],
        "projection_ok": projection.get("ok", False),
        "projection_error": projection.get("error"),
        "state": lab.state(),
    }


@app.post("/api/debug/inject-torn")
def inject_torn(body: TornBody):
    """Fault injection for demonstrating the incomplete-read path (demo only)."""
    if not ALLOW_FAULT_INJECTION:
        return error(404, "disabled", "Fault injection is disabled")
    try:
        generation = store.inject_current_as_torn(body.mode)
    except cs.ConfigError as exc:
        return error(400, "inject_failed", str(exc))
    return {"injected": body.mode, "generation": generation}


@app.post("/api/debug/clear")
def clear_torn():
    if not ALLOW_FAULT_INJECTION:
        return error(404, "disabled", "Fault injection is disabled")
    try:
        store.clear_torn()
    except cs.ConfigError as exc:
        return error(400, "clear_failed", str(exc))
    return {"cleared": True, "generation": store.latest_generation()}
