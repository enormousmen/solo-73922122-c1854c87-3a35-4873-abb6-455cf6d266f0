"use strict";

const $ = (id) => document.getElementById(id);

let readSession = null;

function setText(id, value) {
  const el = $(id);
  if (el) el.textContent = value === null || value === undefined ? "—" : String(value);
}

function show(id, show) {
  const el = $(id);
  if (el) el.classList.toggle("hidden", !show);
}

function setResult(id, message, kind) {
  const el = $(id);
  if (!el) return;
  el.textContent = message;
  el.classList.remove("ok", "err");
  if (kind) el.classList.add(kind);
}

function setMessage(id, message, kind) {
  const el = $(id);
  if (!el) return;
  el.textContent = message;
  el.classList.remove("hidden", "ok", "err", "info");
  el.classList.add(kind || "info");
}

async function api(path, options) {
  const response = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  let body = null;
  try {
    body = await response.json();
  } catch (_) {
    body = null;
  }
  return { ok: response.ok, status: response.status, body };
}

function detailOf(body) {
  if (body && body.detail && typeof body.detail === "object") return body.detail;
  if (body && typeof body.detail === "string") return { message: body.detail };
  return { message: "未知错误" };
}

function generationLabel(gen) {
  return gen === null || gen === undefined ? "未知" : `第 ${gen} 代`;
}

function summarizeTable(rows, key, labelKey) {
  if (!Array.isArray(rows)) return "（空）";
  const ul = document.createElement("ul");
  for (const row of rows) {
    const li = document.createElement("li");
    const name = row[ key ] ?? "?";
    const label = row[ labelKey ] ?? "?";
    li.textContent = `${name} → ${label}`;
    ul.appendChild(li);
  }
  return ul;
}

/* ---------------------------------------------------------------- state */

async function refreshState() {
  const { ok, body } = await api("/api/state");
  if (!ok || !body) {
    show("state-error", true);
    setText("state-error", "无法读取状态");
    return;
  }
  const volume = body.volume || {};
  setText("vol-gen", generationLabel(volume.current_generation));
  setText("vol-dir", volume.data_dir || "—");
  setText("vol-time", volume.published_at || "—");
  setText("vol-routes-gen", generationLabel(volume.routes_generation));
  setText("vol-upstreams-gen", generationLabel(volume.upstreams_generation));
  const consistent = $("vol-consistent");
  if (consistent) {
    if (volume.tables_consistent === true) {
      consistent.textContent = "是";
      consistent.classList.remove("error");
    } else if (volume.tables_consistent === false) {
      consistent.textContent = "否（此刻两表不同代）";
      consistent.classList.add("error");
    } else {
      consistent.textContent = "—";
      consistent.classList.remove("error");
    }
  }

  const pinned = body.pinned;
  setText("pin-gen", pinned ? generationLabel(pinned.source_generation) : "不存在");
  setText("pin-time", pinned && pinned.pinned_at ? pinned.pinned_at : "—");
  setText("pin-size", pinned && pinned.size != null ? `${pinned.size} B` : "—");

  if (body.warning) {
    show("pin-stale", true);
    setText("pin-stale", body.warning);
  } else {
    show("pin-stale", false);
    setText("pin-stale", "");
  }

  if (volume.error) {
    show("state-error", true);
    setText("state-error", volume.error);
  } else {
    show("state-error", false);
    setText("state-error", "");
  }

  setText("server-time", `服务器时间 ${body.server_time || "—"}`);
}

/* -------------------------------------------------------------- publish */

async function publish(custom) {
  let payload = {};
  if (custom) {
    const routesText = $("routes-json").value.trim();
    const upstreamsText = $("upstreams-json").value.trim();
    if (routesText) {
      try {
        payload.routes = JSON.parse(routesText);
      } catch (_) {
        setResult("publish-result", "路由表不是合法 JSON", "err");
        return;
      }
    }
    if (upstreamsText) {
      try {
        payload.upstreams = JSON.parse(upstreamsText);
      } catch (_) {
        setResult("publish-result", "上游表不是合法 JSON", "err");
        return;
      }
    }
  }

  const { ok, body } = await api("/api/publish", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (!ok || !body) {
    setResult("publish-result", detailOf(body).message || "发布失败", "err");
    return;
  }
  setResult("publish-result", `已发布第 ${body.generation} 代`, "ok");
  await refreshState();
}

/* ------------------------------------------------- directory read flow */

async function atomicRead() {
  const { ok, body } = await api("/api/read/atomic", { method: "POST" });
  const badge = $("dir-status");
  if (!ok || !body) {
    const detail = detailOf(body);
    badge.textContent = "未读全";
    badge.className = "badge err";
    setMessage("dir-message", detail.message || "读取失败，请重试", "error");
    show("dir-message", true);
    show("dir-result", false);
    return;
  }
  badge.textContent = "同代读取成功";
  badge.className = "badge ok";
  show("dir-pause", false);
  const retried = body.attempts.length;
  setMessage(
    "dir-message",
    `整表读取成功：两张表同属第 ${body.summary.generation} 代` +
      (retried ? `（期间重试 ${retried} 次）` : "（一次成功）") +
      `，摘要 ${body.summary.generation_digest}`,
    "ok"
  );
  show("dir-message", true);
  renderDirectoryResult(body);
  readSession = null;
  $("read-continue").disabled = true;
  $("read-begin").disabled = false;
  await refreshState();
}

function renderDirectoryResult(body, labels = ["routes.json", "upstreams.json"]) {
  const tbody = $("dir-result-body");
  tbody.textContent = "";
  const rows = [
    [labels[0], generationLabel(body.summary.routes_generation), summarizeTable(body.routes, "id", "upstream")],
    [labels[1], generationLabel(body.summary.upstreams_generation), summarizeTable(body.upstreams, "name", "target")],
  ];
  for (const [source, gen, content] of rows) {
    const tr = document.createElement("tr");
    const td1 = document.createElement("td");
    td1.textContent = source;
    const td2 = document.createElement("td");
    td2.textContent = gen;
    const td3 = document.createElement("td");
    td3.appendChild(content);
    tr.append(td1, td2, td3);
    tbody.appendChild(tr);
  }
  setText("dir-result-gen", `${generationLabel(body.summary.generation)} · ${body.summary.generation_digest}`);
  show("dir-result", true);
}

function resetDirectoryRead() {
  readSession = null;
  $("read-continue").disabled = true;
  $("read-begin").disabled = false;
  show("dir-pause", false);
  show("dir-result", false);
  show("dir-message", false);
  const badge = $("dir-status");
  badge.textContent = "未开始";
  badge.className = "badge";
}

async function beginRead() {
  show("dir-result", false);
  show("dir-message", false);
  const { ok, body } = await api("/api/read/begin", { method: "POST" });
  const badge = $("dir-status");
  if (!ok || !body) {
    const detail = detailOf(body);
    readSession = null;
    $("read-continue").disabled = true;
    badge.textContent = "读取失败";
    badge.className = "badge err";
    setMessage("dir-message", detail.message || "读取失败，请重试", "error");
    show("dir-message", true);
    return;
  }
  readSession = body.session_id;
  $("read-continue").disabled = false;
  $("read-begin").disabled = true;
  badge.textContent = "已暂停";
  badge.className = "badge paused";
  show("dir-pause", true);
  setText("pause-gen", body.first.generation);
  setText("pause-at", body.read_at);
  setMessage("dir-message", body.hint, "info");
  show("dir-message", true);
  await refreshState();
}

async function continueRead() {
  if (!readSession) return;
  const { ok, body } = await api(`/api/read/${readSession}/continue`, { method: "POST" });
  const badge = $("dir-status");
  if (!ok || !body) {
    const detail = detailOf(body);
    badge.textContent = detail.code === "generation_changed" ? "被迫重试" : "未读全";
    badge.className = "badge err";
    const parts = [detail.message || "读取失败"];
    if (detail.first_generation !== undefined || detail.second_generation !== undefined) {
      parts.push(
        `（路由表：${generationLabel(detail.first_generation)}，上游表：${generationLabel(
          detail.second_generation
        )}）`
      );
    }
    setMessage("dir-message", parts.join(" "), "error");
    show("dir-message", true);
    show("dir-result", false);
    readSession = null;
    $("read-continue").disabled = true;
    $("read-begin").disabled = false;
    show("dir-pause", false);
    return;
  }

  badge.textContent = "同代读取成功";
  badge.className = "badge ok";
  show("dir-pause", false);
  setMessage(
    "dir-message",
    `两张表来自第 ${body.summary.generation} 代（暂停 ${body.paused_seconds}s 后继续），摘要 ${body.summary.generation_digest}`,
    "ok"
  );
  show("dir-message", true);
  renderDirectoryResult(body, ["routes.json（首读）", "upstreams.json（续读）"]);
  readSession = null;
  $("read-continue").disabled = true;
  $("read-begin").disabled = false;
  await refreshState();
}

/* ------------------------------------------------------- subPath flow */

async function readSubpath() {
  const { ok, body } = await api("/api/subpath");
  const warning = $("subpath-warning");
  if (!ok || !body) {
    const detail = detailOf(body);
    show("subpath-table", false);
    show("subpath-warning", true);
    warning.textContent = detail.message || "固定挂载读取失败";
    warning.classList.remove("hidden");
    setResult("subpath-result", "读取失败", "err");
    return;
  }
  setResult(
    "subpath-result",
    body.stale ? `固定挂载落后于卷（${generationLabel(body.pinned_generation)}）` : "固定挂载与卷同代",
    body.stale ? "err" : "ok"
  );
  renderSubpath(warning, body);
  await refreshState();
}

/* Same rendering without touching the result line, so rebuild can keep its
   own message on screen. */
async function readSubpathSilently() {
  const { ok, body } = await api("/api/subpath");
  if (!ok || !body) return;
  renderSubpath($("subpath-warning"), body);
  await refreshState();
}

function renderSubpath(warning, body) {
  if (body.warning) {
    show("subpath-warning", true);
    warning.textContent = body.warning;
  } else {
    show("subpath-warning", false);
    warning.textContent = "";
  }

  const tbody = $("subpath-body");
  tbody.textContent = "";
  const tr = document.createElement("tr");
  const td1 = document.createElement("td");
  td1.textContent = generationLabel(body.pinned_generation);
  const td2 = document.createElement("td");
  td2.textContent = generationLabel(body.volume_generation);
  const td3 = document.createElement("td");
  td3.appendChild(summarizeTable(body.routes, "id", "upstream"));
  tr.append(td1, td2, td3);
  tbody.appendChild(tr);
  show("subpath-table", true);
}

async function rebuildSubpath() {
  const { ok, body } = await api("/api/subpath/rebuild", { method: "POST" });
  if (!ok || !body) {
    setResult("subpath-result", detailOf(body).message || "重建失败", "err");
    return;
  }
  // Refresh the table/warning first, then leave the rebuild outcome visible
  // instead of letting the ordinary read message overwrite it.
  await readSubpathSilently();
  setResult(
    "subpath-result",
    body.consistent
      ? `已重建，读到第 ${body.pinned_generation} 代（与卷一致）`
      : `已重建，但读到第 ${body.pinned_generation} 代，与卷第 ${body.volume_generation} 代仍不一致`,
    body.consistent ? "ok" : "err"
  );
}

/* --------------------------------------------------------- fault inject */

async function inject(mode) {
  const { ok, body } = await api("/api/debug/inject-torn", {
    method: "POST",
    body: JSON.stringify({ mode }),
  });
  if (!ok || !body) {
    setResult("inject-result", detailOf(body).message || "注入失败", "err");
    return;
  }
  setResult("inject-result", `已注入 ${mode}`, "ok");
  await refreshState();
}

async function clearInject() {
  const { ok, body } = await api("/api/debug/clear", { method: "POST" });
  if (!ok || !body) {
    setResult("inject-result", detailOf(body).message || "清除失败", "err");
    return;
  }
  setResult("inject-result", "已清除", "ok");
  await refreshState();
}

/* ---------------------------------------------------------------- boot */

function wire() {
  $("refresh").addEventListener("click", refreshState);
  $("publish").addEventListener("click", () => publish(false));
  $("publish-custom").addEventListener("click", () => publish(true));
  $("read-begin").addEventListener("click", beginRead);
  $("read-continue").addEventListener("click", continueRead);
  $("read-atomic").addEventListener("click", atomicRead);
  $("read-reset").addEventListener("click", resetDirectoryRead);
  $("subpath-read").addEventListener("click", readSubpath);
  $("rebuild").addEventListener("click", rebuildSubpath);
  $("inject-truncated").addEventListener("click", () => inject("truncated"));
  $("inject-missing").addEventListener("click", () => inject("missing"));
  $("inject-mix").addEventListener("click", () => inject("stale_mix"));
  $("inject-clear").addEventListener("click", clearInject);
}

if (typeof document !== "undefined" && document.getElementById("refresh")) {
  wire();
  refreshState();
}

if (typeof window !== "undefined") {
  window.__configmapPage = {
    refreshState,
    publish,
    beginRead,
    continueRead,
    atomicRead,
    readSubpath,
    rebuildSubpath,
    resetDirectoryRead,
    inject,
    clearInject,
  };
}
