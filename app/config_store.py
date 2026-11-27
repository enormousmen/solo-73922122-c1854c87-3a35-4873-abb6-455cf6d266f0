"""Config publication and reads for the ConfigMap mount investigation page.

The publisher mimics the kubelet's atomic-writer layout: a generation is
written into its own ``data-<digest>`` directory and then exposed by swapping
the ``..data`` symlink.  Each table at the volume root is a symlink through
``..data``, so *every open* resolves to whatever generation is current at
that moment.  Two opens separated by a publish can therefore observe two
different generations — exactly the "gateway keeps using old routes" failure.

A ``subPath`` mount is different: Kubernetes pins the resolved file at pod
start, so the container keeps reading the frozen copy until the pod is
recreated.  We reproduce that with a real copy under ``pinned/``.

Both mount types are backed by real files on disk; nothing is simulated in
memory beyond the metadata the page needs.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

ROUTE_TABLE = "routes.json"
UPSTREAM_TABLE = "upstreams.json"
MANIFEST = "generation.json"
TABLES = (ROUTE_TABLE, UPSTREAM_TABLE)
DATA_LINK = "..data"
KEEP_GENERATIONS = 3


class ConfigError(Exception):
    """A generation could not be published, pinned, or read completely."""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def digest(payload) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(blob).hexdigest()[:12]


def default_routes(n: int) -> list[dict]:
    return [
        {"id": f"r{n}-1", "path": "/api/orders", "upstream": f"orders-v{n}", "weight": 100},
        {"id": f"r{n}-2", "path": "/api/users", "upstream": f"users-v{n}", "weight": 100},
        {"id": f"r{n}-3", "path": "/", "upstream": f"web-v{n}", "weight": 100},
    ]


def default_upstreams(n: int) -> list[dict]:
    return [
        {"name": f"orders-v{n}", "target": f"10.0.{n % 250}.11:8080"},
        {"name": f"users-v{n}", "target": f"10.0.{n % 250}.12:8080"},
        {"name": f"web-v{n}", "target": f"10.0.{n % 250}.13:8080"},
    ]


@dataclass(frozen=True)
class Generation:
    number: int
    routes: list[dict]
    upstreams: list[dict]
    published_at: str
    routes_digest: str
    upstreams_digest: str
    digest: str

    def manifest(self) -> dict:
        return {
            "generation": self.number,
            "digest": self.digest,
            "published_at": self.published_at,
            "routes_digest": self.routes_digest,
            "upstreams_digest": self.upstreams_digest,
            "counts": {ROUTE_TABLE: len(self.routes), UPSTREAM_TABLE: len(self.upstreams)},
        }


def build_generation(number: int, routes=None, upstreams=None) -> Generation:
    routes = routes if routes is not None else default_routes(number)
    upstreams = upstreams if upstreams is not None else default_upstreams(number)
    r_digest = digest({"routes": routes})
    u_digest = digest({"upstreams": upstreams})
    return Generation(
        number=number,
        routes=routes,
        upstreams=upstreams,
        published_at=utcnow(),
        routes_digest=r_digest,
        upstreams_digest=u_digest,
        digest=digest(
            {"generation": number, "routes": routes, "upstreams": upstreams}
        ),
    )


def _write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


class ConfigStore:
    """Owns ``volume/`` (directory mount) and ``pinned/`` (subPath mount)."""

    def __init__(self, root: str | Path, *, pin_name: str = ROUTE_TABLE):
        self.root = Path(root)
        self.pin_name = pin_name
        self.volume = self.root / "volume"
        self.pinned = self.root / "pinned"
        self.volume.mkdir(parents=True, exist_ok=True)
        self.pinned.mkdir(parents=True, exist_ok=True)
        # Reentrant: fault injection reads then mutates, both under the lock.
        self._lock = threading.RLock()

    # -- volume layout ---------------------------------------------------
    @property
    def data_link(self) -> Path:
        return self.volume / DATA_LINK

    def current_data_dir(self) -> Path:
        link = self.data_link
        if not link.is_symlink():
            raise ConfigError("volume has no ..data link; publish a generation first")
        return self.volume / os.readlink(link)

    def latest_generation(self) -> int:
        try:
            return int(self.read_table(MANIFEST)["generation"])
        except (ConfigError, KeyError, TypeError, ValueError):
            return 0

    def newest_clean_generation(self) -> int:
        """Highest generation present on disk, ignoring fault-injected dirs.

        Used to recover after a demo fault injection, where the ``..data``
        link may point at a deliberately broken copy.
        """
        best = 0
        for item in self.volume.iterdir():
            if not item.is_dir() or not item.name.startswith("data-"):
                continue
            if "torn" in item.name:
                continue
            try:
                number = int(json.loads((item / MANIFEST).read_text())["generation"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            best = max(best, number)
        return best

    # -- publish ---------------------------------------------------------
    def publish(self, gen: Generation) -> dict:
        """Write a complete generation, then atomically flip ``..data``."""
        if not gen.routes or not gen.upstreams:
            raise ConfigError("both route and upstream tables must be non-empty")
        with self._lock:
            data_dir = self.volume / f"data-{gen.number:06d}-{gen.digest}"
            staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=self.volume))
            try:
                _write_json(
                    staging / ROUTE_TABLE,
                    {
                        "generation": gen.number,
                        "generation_digest": gen.digest,
                        "table_digest": gen.routes_digest,
                        "routes": gen.routes,
                    },
                )
                _write_json(
                    staging / UPSTREAM_TABLE,
                    {
                        "generation": gen.number,
                        "generation_digest": gen.digest,
                        "table_digest": gen.upstreams_digest,
                        "upstreams": gen.upstreams,
                    },
                )
                _write_json(staging / MANIFEST, gen.manifest())
                # kubelet's atomic writer makes updates world-readable; keep it
                # so for anyone inspecting the bind mount from the host.
                os.chmod(staging, 0o755)
                if data_dir.exists():
                    shutil.rmtree(data_dir)
                os.replace(staging, data_dir)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)

            tmp_link = self.volume / f"..data_tmp_{gen.digest}"
            if tmp_link.is_symlink() or tmp_link.exists():
                tmp_link.unlink()
            os.symlink(data_dir.name, tmp_link)
            os.replace(tmp_link, self.data_link)

            for name in TABLES + (MANIFEST,):
                entry = self.volume / name
                self._ensure_symlink(entry, Path(DATA_LINK) / name)

            self._prune()
        return gen.manifest()

    @staticmethod
    def _ensure_symlink(entry: Path, target: Path) -> None:
        if entry.is_symlink():
            if os.readlink(entry) != str(target):
                entry.unlink()
                entry.symlink_to(target)
        elif entry.exists():
            raise ConfigError(f"{entry} is a real file; refusing to replace volume entry")
        else:
            entry.symlink_to(target)

    def _prune(self) -> None:
        """Keep the newest clean generations; drop stale fault-injected dirs."""
        current = self.current_data_dir().name
        dirs = []
        for item in self.volume.iterdir():
            if not item.is_dir() or not item.name.startswith("data-"):
                continue
            if item.name == current:
                continue
            if "torn" in item.name:
                # A published clean generation supersedes the injected one.
                shutil.rmtree(item, ignore_errors=True)
                continue
            try:
                number = int(json.loads((item / MANIFEST).read_text())["generation"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            dirs.append((number, item))
        dirs.sort(key=lambda pair: pair[0], reverse=True)
        for _, item in dirs[KEEP_GENERATIONS:]:
            shutil.rmtree(item, ignore_errors=True)

    # -- directory mount reads ------------------------------------------
    def read_table(self, name: str) -> dict:
        """Open through the volume symlink — resolves ``..data`` on every call."""
        path = self.volume / name
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ConfigError(f"无法读取 {name}：{exc}") from exc
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise ConfigError(f"{name} 不是完整合法的 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise ConfigError(f"{name} 内容格式不正确（应为对象）")
        return payload

    def read_routes(self) -> dict:
        return self.read_table(ROUTE_TABLE)

    def read_upstreams(self) -> dict:
        return self.read_table(UPSTREAM_TABLE)

    def read_manifest(self) -> dict:
        return self.read_table(MANIFEST)

    # -- subPath mount ---------------------------------------------------
    def pin_subpath(self) -> dict:
        """Freeze the current route table, like a subPath bind at pod start.

        A real kubelet bind-mounts the *inode* that ``volume/..data/routes.json``
        resolves to at container start.  Replacing ``..data`` afterwards does
        not change what the container reads, and pruning the old data dir does
        not affect it either — the bind mount keeps the inode alive.  A hard
        link reproduces that exactly with real files; if the filesystem refuses
        (cross-device), fall back to a byte-for-byte copy.
        """
        with self._lock:
            try:
                resolved = (self.volume / self.pin_name).resolve(strict=True)
            except OSError as exc:
                raise ConfigError(f"无法固定挂载：{exc}") from exc
            try:
                raw = resolved.read_bytes()
                body = json.loads(raw)
            except OSError as exc:
                raise ConfigError(f"无法固定挂载：{exc}") from exc
            except ValueError as exc:
                raise ConfigError(f"无法固定挂载：{self.pin_name} 不是合法 JSON") from exc
            if not isinstance(body, dict) or not isinstance(body.get("generation"), int):
                raise ConfigError("无法固定挂载：卷中的路由表缺少 generation 标记")

            target = self.pinned / self.pin_name
            staging = target.with_name(target.name + ".tmp")
            if staging.exists() or staging.is_symlink():
                staging.unlink()
            method = "hardlink"
            try:
                os.link(resolved, staging)
            except OSError:
                method = "copy"
                staging.write_bytes(raw)
            os.replace(staging, target)

            info = {
                "pinned_at": utcnow(),
                "source_generation": body.get("generation"),
                "size": len(raw),
                "path": str(target),
                "method": method,
                "source_path": str(resolved),
            }
            meta_path = self.pinned / ".pin-meta.json"
            meta_path.write_text(json.dumps(info, indent=2), encoding="utf-8")
        return info

    def pin_info(self) -> dict | None:
        target = self.pinned / self.pin_name
        if not target.is_file():
            return None
        meta: dict = {}
        try:
            meta = json.loads((self.pinned / ".pin-meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        try:
            body = json.loads(target.read_text(encoding="utf-8"))
            size = target.stat().st_size
        except (OSError, ValueError):
            return {"pinned_at": meta.get("pinned_at"), "source_generation": None, "size": None}
        return {
            "pinned_at": meta.get("pinned_at")
            or datetime.fromtimestamp(
                target.stat().st_mtime, timezone.utc
            ).isoformat(timespec="seconds"),
            "source_generation": meta.get("source_generation")
            if meta
            else (body.get("generation") if isinstance(body, dict) else None),
            "size": size,
            "path": str(target),
            "method": meta.get("method"),
        }

    def read_pinned(self) -> dict:
        target = self.pinned / self.pin_name
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ConfigError(f"无法读取固定挂载文件：{exc}") from exc
        except ValueError as exc:
            raise ConfigError(f"固定挂载文件不是完整合法的 JSON：{exc}") from exc
        if not isinstance(payload, dict):
            raise ConfigError("固定挂载文件内容格式不正确（应为对象）")
        return payload

    # -- fault injection (demo only) ------------------------------------
    def inject_current_as_torn(self, mode: str) -> int:
        """Read the current generation and break it, all under one lock."""
        with self._lock:
            generation = self.latest_generation()
            routes = self.read_routes()
            upstreams = self.read_upstreams()
            self.inject_torn(mode, routes=routes, upstreams=upstreams, generation=generation)
        return generation

    def inject_torn(self, mode: str, *, routes: dict, upstreams: dict, generation: int) -> None:
        """Point ``..data`` at a deliberately broken copy of the current generation.

        The reader has no way to know this is fake: it must detect the torn
        read through the per-table and per-generation digests and tell the
        operator to retry.
        """
        if mode not in {"truncated", "missing", "stale_mix"}:
            raise ConfigError(f"未知的注入模式：{mode}")
        with self._lock:
            torn_name = f"data-torn-{mode}"
            torn_dir = self.volume / torn_name
            if torn_dir.exists():
                shutil.rmtree(torn_dir)
            torn_dir.mkdir()
            routes_body = {
                "generation": generation,
                "generation_digest": routes.get("generation_digest"),
                "table_digest": routes.get("table_digest"),
                "routes": routes.get("routes"),
            }
            upstreams_body = {
                "generation": generation,
                "generation_digest": upstreams.get("generation_digest"),
                "table_digest": upstreams.get("table_digest"),
                "upstreams": upstreams.get("upstreams"),
            }
            if mode == "truncated":
                blob = json.dumps(upstreams_body, indent=2)
                _write_json(torn_dir / ROUTE_TABLE, routes_body)
                (torn_dir / UPSTREAM_TABLE).write_text(blob[: len(blob) // 2], encoding="utf-8")
            elif mode == "missing":
                _write_json(torn_dir / ROUTE_TABLE, routes_body)
            else:  # stale_mix: one table from an older payload with a newer gen stamp
                _write_json(torn_dir / ROUTE_TABLE, routes_body)
                old = {
                    "generation": generation - 1,
                    "generation_digest": routes.get("generation_digest"),
                    "table_digest": upstreams.get("table_digest"),
                    "upstreams": upstreams.get("upstreams"),
                }
                _write_json(torn_dir / UPSTREAM_TABLE, old)
            _write_json(torn_dir / MANIFEST, {"generation": generation, "torn": mode})

            tmp_link = self.volume / f"..data_tmp_torn_{mode}"
            if tmp_link.is_symlink() or tmp_link.exists():
                tmp_link.unlink()
            os.symlink(torn_name, tmp_link)
            os.replace(tmp_link, self.data_link)

    def clear_torn(self) -> None:
        """Restore ``..data`` to the highest clean generation."""
        with self._lock:
            best_number = self.newest_clean_generation()
            if best_number == 0:
                raise ConfigError("没有可恢复的完整代次")
            best = None
            for item in self.volume.iterdir():
                if not item.is_dir() or not item.name.startswith("data-") or "torn" in item.name:
                    continue
                try:
                    number = int(json.loads((item / MANIFEST).read_text())["generation"])
                except (OSError, ValueError, KeyError, TypeError):
                    continue
                if number == best_number:
                    best = item
                    break
            if best is None:
                raise ConfigError("没有可恢复的完整代次")
            tmp_link = self.volume / "..data_tmp_clear"
            if tmp_link.is_symlink() or tmp_link.exists():
                tmp_link.unlink()
            os.symlink(best.name, tmp_link)
            os.replace(tmp_link, self.data_link)
            for item in self.volume.iterdir():
                if item.is_dir() and "torn" in item.name:
                    shutil.rmtree(item, ignore_errors=True)
