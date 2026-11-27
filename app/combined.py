"""Combined mount projection: base volume + independently released overrides.

The site gateway reads its routing table and upstream table from **one** mount
directory.  Two sources feed that directory:

* ``base``     -- the existing ConfigMap-style volume managed by
  :class:`app.config_store.ConfigStore` (``runtime/volume``);
* ``override`` -- a separate, independently released source
  (``runtime/override``).  An override release may contain just one table or
  no table at all (an empty release means "withdraw every override file").

A mapping assigns each of the four slots (two sources x two tables) a
mount-relative target path and a ``required`` flag.  Rules:

* target paths of the two slots *within one source* must be different;
* both sources may target the same path -- the override file wins;
* a non-required slot whose source file is absent is simply skipped;
* when every slot mapped to a path is optional and none provides a file, the
  path is removed from the projection;
* a required slot without its source file, or a file that would occupy the
  parent directory of another projected file, fails the projection with the
  relevant paths.

Projection writes a complete new tree of *real files* under
``runtime/projections/proj-N`` and switches ``runtime/combined`` to it with a
single atomic symlink rename ("whole-volume switch").  Every mutation and its
projection run under one re-entrant lock, so concurrent base/override releases
always produce a switch whose provenance tuple
``(base_generation, override_generation, mapping_revision)`` was effective
together.  A failed projection never touches the live symlink: the previous
good mount stays in place.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import threading
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

ROUTES = "routes"
UPSTREAMS = "upstreams"
TABLES = (ROUTES, UPSTREAMS)
SOURCES = ("base", "override")

TABLE_FILE = {ROUTES: "routes.json", UPSTREAMS: "upstreams.json"}

MOUNT_LINK = "combined"
PROJECTION_DIR = "projections"
OVERRIDE_DIR = "override"
MAPPING_FILE = "mapping.json"
DATA_LINK = "..data"
KEEP_PROJECTIONS = 10
HISTORY_LIMIT = 30


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_bytes(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()[:12]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()[:12]


def write_json(path: Path, payload) -> None:
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def default_mapping() -> dict:
    """Same target paths for both sources; only base files are required."""
    return {
        "base": {
            ROUTES: {"path": TABLE_FILE[ROUTES], "required": True},
            UPSTREAMS: {"path": TABLE_FILE[UPSTREAMS], "required": True},
        },
        "override": {
            ROUTES: {"path": TABLE_FILE[ROUTES], "required": False},
            UPSTREAMS: {"path": TABLE_FILE[UPSTREAMS], "required": False},
        },
    }


def iter_slots(mapping: dict):
    """Yield ``(source, table, path, required)`` for all four slots."""
    for source in SOURCES:
        source_map = mapping.get(source) if isinstance(mapping, dict) else None
        source_map = source_map if isinstance(source_map, dict) else {}
        for table in TABLES:
            slot = source_map.get(table) if isinstance(source_map.get(table), dict) else {}
            raw_path = slot.get("path", "")
            required = bool(slot.get("required", False))
            yield source, table, raw_path if isinstance(raw_path, str) else "", required


def normalize_target(raw_path) -> tuple[str | None, dict | None]:
    """Return a safe normalized relative path, or a structured issue."""
    if not isinstance(raw_path, str):
        return None, {
            "code": "invalid_path",
            "message": f"挂载路径必须是字符串：{raw_path!r}",
            "paths": [],
        }
    text = raw_path.strip()
    if text == "":
        return None, None  # slot unmapped
    if "\x00" in text or "\\" in text:
        return None, {
            "code": "invalid_path",
            "message": f"挂载路径 {text!r} 含非法字符（NUL 或反斜杠）",
            "paths": [text],
        }
    pure = PurePosixPath(text)
    if pure.is_absolute() or text.startswith("/"):
        return None, {
            "code": "invalid_path",
            "message": f"挂载路径 {text!r} 必须是相对路径，不能以 / 开头",
            "paths": [text],
        }
    if any(part == ".." for part in pure.parts):
        return None, {
            "code": "unsafe_path",
            "message": f"挂载路径 {text!r} 含 .. ，会越出挂载根目录",
            "paths": [text],
        }
    normalized = str(pure)
    if normalized in ("", "."):
        return None, {
            "code": "invalid_path",
            "message": f"挂载路径 {text!r} 无效",
            "paths": [text],
        }
    return normalized, None


def validate_mapping(mapping: dict) -> list[dict]:
    """Static mapping checks: path syntax and same-source uniqueness."""
    issues: list[dict] = []
    seen_by_source: dict[str, dict[str, str]] = {s: {} for s in SOURCES}
    for source, table, raw_path, _required in iter_slots(mapping):
        normalized, issue = normalize_target(raw_path)
        if issue is not None:
            issue["slots"] = [f"{source}.{table}"]
            issues.append(issue)
            continue
        if normalized is None:
            continue
        previous_table = seen_by_source[source].get(normalized)
        if previous_table is not None and previous_table != table:
            issues.append(
                {
                    "code": "duplicate_target_same_source",
                    "message": (
                        f"同一来源 {source} 的 {previous_table} 与 {table} "
                        f"不能映射到同一路径 {normalized}"
                    ),
                    "paths": [normalized],
                    "slots": [f"{source}.{previous_table}", f"{source}.{table}"],
                }
            )
        else:
            seen_by_source[source][normalized] = table
    return issues


def parent_conflict_paths(paths: list[str]) -> list[dict]:
    """Find path pairs where one file would occupy the other's parent dir."""
    issues: list[dict] = []
    ordered = sorted(set(paths), key=len)
    for i, child in enumerate(ordered):
        for parent in ordered[:i]:
            if child == parent or child.startswith(parent.rstrip("/") + "/"):
                issues.append(
                    {
                        "code": "parent_directory_occupied",
                        "message": (
                            f"文件 {parent} 占用了目录位置，导致另一个挂载文件 "
                            f"{child} 无法创建（{parent} 不能同时是文件和父目录）"
                        ),
                        "paths": [parent, child],
                        "slots": [],
                    }
                )
    return issues


class ProjectionError(Exception):
    """One or more structured issues make a projection impossible."""

    def __init__(self, issues: list[dict]):
        self.issues = issues
        first = issues[0] if issues else {"code": "projection_failed", "message": "投影失败"}
        super().__init__(first.get("message", "投影失败"))
        self.code = first.get("code", "projection_failed")


class OverrideStore:
    """Independent, versioned override source under ``root/override``."""

    def __init__(self, lab_root: Path):
        self.dir = Path(lab_root) / OVERRIDE_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        self.data_link = self.dir / DATA_LINK

    def current_version_dir(self) -> Path | None:
        if not self.data_link.is_symlink():
            return None
        target = self.dir / os.readlink(self.data_link)
        return target if target.is_dir() else None

    def current_doc(self) -> dict | None:
        version_dir = self.current_version_dir()
        if version_dir is None:
            return None
        try:
            return json.loads((version_dir / "source.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def latest_generation(self) -> int:
        best = 0
        for item in self.dir.iterdir():
            if not item.is_dir() or not item.name.startswith("ov-"):
                continue
            try:
                best = max(best, int(item.name.split("-")[1]))
            except (IndexError, ValueError):
                continue
        return best

    def version_dir_for(self, generation: int) -> Path | None:
        for item in self.dir.iterdir():
            if item.is_dir() and item.name.startswith(f"ov-{generation:06d}-"):
                return item
        return None

    def publish(self, routes=None, upstreams=None) -> dict:
        """Publish a new full-snapshot override release.

        A table is part of the release only when its value is not ``None``;
        publishing with neither yields an empty release that withdraws all
        overrides.
        """
        generation = self.latest_generation() + 1
        tables: dict[str, dict | None] = {ROUTES: None, UPSTREAMS: None}
        envelopes: dict[str, dict] = {}
        for table, value in ((ROUTES, routes), (UPSTREAMS, upstreams)):
            if value is None:
                continue
            if not isinstance(value, list):
                raise ValueError(f"覆盖{TABLE_FILE[table]} 必须是数组")
            digest = sha256_bytes(
                json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
            )
            tables[table] = {"file": TABLE_FILE[table], "digest": digest, "count": len(value)}
            key = table if table == ROUTES else UPSTREAMS
            envelopes[TABLE_FILE[table]] = {
                "source": "override",
                "generation": generation,
                "table": table,
                "table_digest": digest,
                key: value,
            }
        version_digest = sha256_bytes(
            json.dumps(
                {"generation": generation, "tables": tables},
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        )
        doc = {
            "source": "override",
            "generation": generation,
            "digest": version_digest,
            "published_at": utcnow(),
            "empty": not envelopes,
            "tables": tables,
        }

        staging = Path(tempfile.mkdtemp(prefix=".staging-ov-", dir=self.dir))
        try:
            for filename, body in envelopes.items():
                write_json(staging / filename, body)
            write_json(staging / "source.json", doc)
            os.chmod(staging, 0o755)
            version_dir = self.dir / f"ov-{generation:06d}-{version_digest}"
            if version_dir.exists():
                shutil.rmtree(version_dir)
            os.replace(staging, version_dir)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        tmp_link = self.dir / f"{DATA_LINK}_tmp_{generation}"
        if tmp_link.is_symlink() or tmp_link.exists():
            tmp_link.unlink()
        os.symlink(version_dir.name, tmp_link)
        os.replace(tmp_link, self.data_link)
        return doc


class CombinedLab:
    """Owns mapping, projections, the combined mount link and switch history."""

    def __init__(self, root: str | Path, base_volume: str | Path):
        self.root = Path(root)
        self.base_volume = Path(base_volume)
        self.root.mkdir(parents=True, exist_ok=True)
        self.proj_root = self.root / PROJECTION_DIR
        self.proj_root.mkdir(parents=True, exist_ok=True)
        self.mount_link = self.root / MOUNT_LINK
        self.mapping_path = self.root / MAPPING_FILE
        self.overrides = OverrideStore(self.root)
        self.lock = threading.RLock()
        self.history: deque[dict] = deque(maxlen=HISTORY_LIMIT)
        self.last_error: dict | None = None
        # Test hook: invoked while the lock is held, right before the switch.
        self.projection_hook = None
        self.mapping_doc = self._load_mapping_doc()

    # ------------------------------------------------------------- mapping
    def _load_mapping_doc(self) -> dict:
        try:
            doc = json.loads(self.mapping_path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("mapping"), dict):
                return doc
        except (OSError, ValueError):
            pass
        return {"revision": 0, "updated_at": None, "mapping": default_mapping()}

    def ensure_mapping(self) -> dict:
        """Persist revision 1 default mapping on first start."""
        with self.lock:
            if self.mapping_doc.get("revision", 0) == 0:
                self._save_mapping_locked(default_mapping())
            return self.mapping_doc

    def _save_mapping_locked(self, mapping: dict) -> dict:
        doc = {
            "revision": int(self.mapping_doc.get("revision", 0)) + 1,
            "updated_at": utcnow(),
            "mapping": mapping,
        }
        tmp = self.mapping_path.with_name(self.mapping_path.name + ".tmp")
        write_json(tmp, doc)
        os.replace(tmp, self.mapping_path)
        self.mapping_doc = doc
        return doc

    def update_mapping(self, mapping: dict) -> dict:
        with self.lock:
            doc = self._save_mapping_locked(mapping)
            projection = self.project_locked("mapping_update")
            return {"mapping": doc, "projection": projection}

    def reset_mapping(self) -> dict:
        return self.update_mapping(default_mapping())

    # ------------------------------------------------------------ versions
    def _base_doc(self) -> dict:
        try:
            return json.loads((self.base_volume / "generation.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _max_revision_on_disk(self) -> int:
        best = 0
        for item in self.proj_root.glob("proj-*.json"):
            try:
                best = max(best, int(item.stem.split("-")[1]))
            except (IndexError, ValueError):
                continue
        return best

    def current_revision(self) -> int | None:
        if not self.mount_link.is_symlink():
            return None
        target = os.readlink(self.mount_link)
        name = target.rstrip("/").split("/")[-1]
        if not name.startswith("proj-"):
            return None
        try:
            return int(name.split("-")[1])
        except (IndexError, ValueError):
            return None

    def current_record(self) -> dict | None:
        revision = self.current_revision()
        if revision is None:
            return None
        record_path = self.proj_root / f"proj-{revision:06d}.json"
        try:
            return json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def startup(self) -> dict:
        """Load persisted mapping; create the first projection if absent."""
        with self.lock:
            self.ensure_mapping()
            record = self.current_record()
            if record is not None:
                return {"ok": True, "revision": record.get("revision"), "reused": True}
            return self.project_locked("startup")

    # ---------------------------------------------------------- publishing
    def publish_override(self, routes=None, upstreams=None) -> dict:
        with self.lock:
            doc = self.overrides.publish(routes=routes, upstreams=upstreams)
            projection = self.project_locked("override_publish")
            return {"override": doc, "projection": projection}

    def withdraw_override(self) -> dict:
        return self.publish_override(routes=None, upstreams=None)

    # ----------------------------------------------------------- projection
    def _slot_source_file(self, source: str, table: str) -> tuple[Path, int | None]:
        filename = TABLE_FILE[table]
        if source == "base":
            path = self.base_volume / filename
            generation = None
            try:
                body = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(body, dict) and isinstance(body.get("generation"), int):
                    generation = body["generation"]
            except (OSError, ValueError):
                generation = None
            return path, generation
        version = self.overrides.current_doc()
        version_dir = self.overrides.current_version_dir()
        generation = version.get("generation") if version else None
        path = (version_dir / filename) if version_dir is not None else (self.overrides.dir / filename)
        return path, generation

    def _plan_locked(self) -> tuple[list[dict], list[str], list[dict]]:
        """Resolve slots into chosen files; return plan, omitted, issues."""
        mapping = self.mapping_doc["mapping"]
        issues = validate_mapping(mapping)
        if issues:
            # Structural mapping problems make any planning unreliable.
            raise ProjectionError(issues)

        infos_by_path: "OrderedDict[str, list[dict]]" = OrderedDict()
        for source, table, raw_path, required in iter_slots(mapping):
            normalized, issue = normalize_target(raw_path)
            if issue is not None:
                issues.append(issue)
                continue
            if normalized is None:
                continue
            source_file, source_generation = self._slot_source_file(source, table)
            exists = source_file.is_file()
            info = {
                "source": source,
                "table": table,
                "slot": f"{source}.{table}",
                "path": normalized,
                "required": required,
                "source_file": source_file,
                "exists": exists,
                "source_generation": source_generation if exists else None,
            }
            infos_by_path.setdefault(normalized, []).append(info)
            if required and not exists:
                issues.append(
                    {
                        "code": "missing_required_file",
                        "message": (
                            f"必需文件缺失：{source} 源的 {TABLE_FILE[table]} "
                            f"（槽位 {source}.{table}）应挂载到 {normalized}"
                        ),
                        "paths": [normalized],
                        "slots": [f"{source}.{table}"],
                        "source_file": str(source_file),
                    }
                )

        planned: list[dict] = []
        omitted: list[str] = []
        for path, infos in infos_by_path.items():
            available = [info for info in infos if info["exists"]]
            if not available:
                if not any(info["required"] for info in infos):
                    omitted.append(path)
                continue
            override_available = [info for info in available if info["source"] == "override"]
            chosen = override_available[0] if override_available else available[0]
            planned.append(chosen)

        for conflict in parent_conflict_paths([info["path"] for info in planned]):
            slots = [
                info["slot"]
                for info in planned
                if info["path"] in conflict["paths"]
            ]
            conflict["slots"] = slots
            issues.append(conflict)

        if issues:
            raise ProjectionError(issues)
        return planned, omitted, issues

    def project_locked(self, reason: str = "update") -> dict:
        """Build a fresh tree of real files and atomically switch the link."""
        try:
            planned, omitted, _ = self._plan_locked()
        except ProjectionError as exc:
            return self._fail_locked(reason, exc.issues)

        base_doc = self._base_doc()
        override_doc = self.overrides.current_doc()
        revision = self._max_revision_on_disk() + 1
        staging = Path(tempfile.mkdtemp(prefix=f".proj-{revision:06d}-", dir=self.proj_root))
        record_files: list[dict] = []
        try:
            for info in planned:
                destination = staging / info["path"]
                destination.parent.mkdir(parents=True, exist_ok=True)
                # copyfile follows symlinks: bytes from the resolved source
                # become a brand-new real file in the projection tree.
                shutil.copyfile(info["source_file"], destination)
                os.chmod(destination, 0o644)
                size = destination.stat().st_size
                record_files.append(
                    {
                        "path": info["path"],
                        "source": info["source"],
                        "slot": info["slot"],
                        "table": info["table"],
                        "required": info["required"],
                        "source_generation": info["source_generation"],
                        "sha256": sha256_file(destination),
                        "size": size,
                    }
                )
            for root_dir, dirs, _files in os.walk(staging):
                for name in dirs:
                    try:
                        os.chmod(Path(root_dir) / name, 0o755)
                    except OSError:
                        pass
            os.chmod(staging, 0o755)

            tree_digest = sha256_bytes(
                json.dumps(
                    sorted((f["path"], f["sha256"]) for f in record_files),
                    separators=(",", ":"),
                ).encode()
            )
            record = {
                "revision": revision,
                "reason": reason,
                "switched_at": utcnow(),
                "base_generation": base_doc.get("generation", 0) or 0,
                "base_digest": base_doc.get("digest"),
                "override_generation": override_doc.get("generation") if override_doc else None,
                "override_digest": override_doc.get("digest") if override_doc else None,
                "mapping_revision": self.mapping_doc["revision"],
                "mapping": self.mapping_doc["mapping"],
                "files": record_files,
                "omitted_paths": omitted,
                "tree_digest": tree_digest,
                "mount_path": str(self.mount_link),
            }
            record_path = self.proj_root / f"proj-{revision:06d}.json"
            write_json(record_path, record)

            final_dir = self.proj_root / f"proj-{revision:06d}"
            if final_dir.exists() or final_dir.is_symlink():
                if final_dir.is_symlink():
                    final_dir.unlink()
                else:
                    shutil.rmtree(final_dir)
            os.replace(staging, final_dir)

            if self.projection_hook is not None:
                self.projection_hook()

            tmp_link = self.root / f".{MOUNT_LINK}_tmp_{revision}"
            if tmp_link.is_symlink() or tmp_link.exists():
                tmp_link.unlink()
            relative_target = os.path.relpath(final_dir, self.root)
            os.symlink(relative_target, tmp_link)
            os.replace(tmp_link, self.mount_link)
        except Exception as exc:  # noqa: BLE001 - any failure retains old mount
            issues = [
                {
                    "code": "projection_failed",
                    "message": f"投影写盘或切换失败，已保留原挂载：{exc}",
                    "paths": [],
                    "slots": [],
                }
            ]
            return self._fail_locked(reason, issues)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        self.last_error = None
        summary = {
            "at": record["switched_at"],
            "reason": reason,
            "ok": True,
            "revision": revision,
            "mapping_revision": record["mapping_revision"],
            "base_generation": record["base_generation"],
            "override_generation": record["override_generation"],
            "files": len(record_files),
            "omitted": len(omitted),
        }
        self.history.appendleft(summary)
        self._prune_locked(revision)
        return {"ok": True, "revision": revision, "record": record, "error": None}

    def _fail_locked(self, reason: str, issues: list[dict]) -> dict:
        error = {
            "at": utcnow(),
            "reason": reason,
            "mapping_revision": self.mapping_doc.get("revision"),
            "code": issues[0].get("code", "projection_failed") if issues else "projection_failed",
            "message": issues[0].get("message", "投影失败") if issues else "投影失败",
            "issues": issues,
            "retained_revision": self.current_revision(),
        }
        self.last_error = error
        self.history.appendleft(
            {
                "at": error["at"],
                "reason": reason,
                "ok": False,
                "code": error["code"],
                "mapping_revision": error["mapping_revision"],
                "retained_revision": error["retained_revision"],
            }
        )
        return {"ok": False, "revision": None, "record": self.current_record(), "error": error}

    def _prune_locked(self, current_revision: int) -> None:
        records = sorted(self.proj_root.glob("proj-*.json"))
        for record_path in records[:-KEEP_PROJECTIONS]:
            try:
                revision = int(record_path.stem.split("-")[1])
            except (IndexError, ValueError):
                continue
            if revision == current_revision or revision == self.current_revision():
                continue
            record_path.unlink(missing_ok=True)
            directory = self.proj_root / f"proj-{revision:06d}"
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory, ignore_errors=True)

    # --------------------------------------------------------------- reads
    def state(self) -> dict:
        with self.lock:
            record = self.current_record()
            base_doc = self._base_doc()
            override_doc = self.overrides.current_doc()
            link_target = os.readlink(self.mount_link) if self.mount_link.is_symlink() else None
            return {
                "root": str(self.root),
                "mount_path": str(self.mount_link),
                "link_target": link_target,
                "mapping": self.mapping_doc,
                "default_mapping": default_mapping(),
                "sources": {
                    "base": {
                        "generation": base_doc.get("generation"),
                        "published_at": base_doc.get("published_at"),
                        "digest": base_doc.get("digest"),
                        "path": str(self.base_volume),
                    },
                    "override": override_doc
                    or {"generation": None, "empty": True, "published_at": None, "tables": {}},
                },
                "mount": record,
                "last_error": self.last_error,
                "history": list(self.history),
                "server_time": utcnow(),
            }

    def read_mount(self) -> dict:
        """Read every projected file through the live combined mount link."""
        with self.lock:
            record = self.current_record()
            if record is None:
                raise ProjectionError(
                    [
                        {
                            "code": "mount_missing",
                            "message": "组合挂载尚未生成，请先保存映射或发布来源",
                            "paths": [],
                        }
                    ]
                )
            files = []
            for item in record.get("files", []):
                path = self.mount_link / item["path"]
                entry = dict(item)
                try:
                    raw = path.read_bytes()
                    entry["readable"] = True
                    entry["real_path"] = str(path.resolve())
                    entry["real_file"] = path.resolve().is_file()
                    entry["sha256_now"] = sha256_bytes(raw)
                    entry["digest_ok"] = entry["sha256_now"] == item.get("sha256")
                    try:
                        body = json.loads(raw.decode("utf-8"))
                        entry["parse_ok"] = True
                        if isinstance(body, dict):
                            if "routes" in body:
                                entry["rows"] = body.get("routes")
                                entry["row_key"] = "id"
                                entry["row_label_key"] = "upstream"
                            elif "upstreams" in body:
                                entry["rows"] = body.get("upstreams")
                                entry["row_key"] = "name"
                                entry["row_label_key"] = "target"
                            entry["generation_stamp"] = body.get("generation")
                    except (UnicodeDecodeError, ValueError):
                        entry["parse_ok"] = False
                except OSError as exc:
                    entry["readable"] = False
                    entry["error"] = str(exc)
                files.append(entry)
            return {
                "revision": record["revision"],
                "switched_at": record.get("switched_at"),
                "files": files,
                "omitted_paths": record.get("omitted_paths", []),
            }
