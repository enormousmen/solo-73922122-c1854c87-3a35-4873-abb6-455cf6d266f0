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
  await refreshCombined();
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

/* ------------------------------------------------------- combined mount */

const SLOT_FIELDS = [
  ["base", "routes"],
  ["base", "upstreams"],
  ["override", "routes"],
  ["override", "upstreams"],
];

function slotPathId(source, table) { return `map-${source}-${table}-path`; }
function slotRequiredId(source, table) { return `map-${source}-${table}-required`; }

function fillMappingForm(mapping) {
  for (const [source, table] of SLOT_FIELDS) {
    const slot = (mapping && mapping[source] && mapping[source][table]) || { path: "", required: false };
    $(slotPathId(source, table)).value = slot.path || "";
    $(slotRequiredId(source, table)).checked = !!slot.required;
  }
}

function readMappingForm() {
  const mapping = { base: { routes: {}, upstreams: {} }, override: { routes: {}, upstreams: {} } };
  for (const [source, table] of SLOT_FIELDS) {
    mapping[source][table] = {
      path: $(slotPathId(source, table)).value.trim(),
      required: $(slotRequiredId(source, table)).checked,
    };
  }
  return mapping;
}

function sourceLabel(source) {
  return source === "override" ? "覆盖源" : source === "base" ? "基础源" : source || "?";
}

function sourceGenLabel(gen) {
  return gen === null || gen === undefined ? "未发版/空" : `第 ${gen} 代`;
}

function renderPathChips(container, paths, kind) {
  container.textContent = "";
  for (const p of paths || []) {
    const chip = document.createElement("span");
    chip.className = `chip path ${kind || ""}`;
    chip.textContent = p;
    container.appendChild(chip);
  }
}

function renderCombinedError(lastError) {
  const box = $("comb-error");
  if (!lastError) {
    show("comb-error", false);
    return;
  }
  show("comb-error", true);
  setText("comb-error-rev", lastError.retained_revision ?? "?");
  setText("comb-error-message", lastError.message || "投影失败");
  const allPaths = [];
  const issueBox = $("comb-error-issues");
  issueBox.textContent = "";
  for (const issue of lastError.issues || []) {
    for (const p of issue.paths || []) if (!allPaths.includes(p)) allPaths.push(p);
    const line = document.createElement("div");
    line.className = "issue-line";
    const code = document.createElement("code");
    code.textContent = issue.code;
    line.appendChild(code);
    line.append(` ${issue.message}`);
    if (issue.source_file) {
      const src = document.createElement("div");
      src.className = "mono small";
      src.style.color = "var(--muted)";
      src.textContent = `源文件：${issue.source_file}`;
      line.appendChild(src);
    }
    issueBox.appendChild(line);
  }
  renderPathChips($("comb-error-paths"), allPaths, "bad");
}

function renderCombinedFiles(mount) {
  const tbody = $("comb-files-body");
  tbody.textContent = "";
  const files = (mount && mount.files) || [];
  if (!files.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 5;
    td.className = "small";
    td.style.color = "var(--muted)";
    td.textContent = "当前投影没有任何文件（所有路径均被移除）。";
    tr.appendChild(td);
    tbody.appendChild(tr);
  }
  for (const file of files) {
    const tr = document.createElement("tr");
    const tdPath = document.createElement("td");
    tdPath.className = "mono small";
    tdPath.textContent = file.path;
    const tdSource = document.createElement("td");
    const pill = document.createElement("span");
    pill.className = `src-pill ${file.source}`;
    pill.textContent = sourceLabel(file.source);
    tdSource.appendChild(pill);
    const tdGen = document.createElement("td");
    tdGen.textContent = sourceGenLabel(file.source_generation);
    const tdDigest = document.createElement("td");
    tdDigest.className = "mono small";
    tdDigest.textContent = file.sha256 || "—";
    const tdSize = document.createElement("td");
    tdSize.className = "small";
    tdSize.textContent = file.size != null ? `${file.size} B` : "—";
    tr.append(tdPath, tdSource, tdGen, tdDigest, tdSize);
    tbody.appendChild(tr);
  }

  const omitted = (mount && mount.omitted_paths) || [];
  $("comb-omitted-wrap").classList.toggle("hidden", omitted.length === 0);
  renderPathChips($("comb-omitted"), omitted, "omitted");
}

function renderCombinedHistory(history) {
  const tbody = $("comb-history-body");
  tbody.textContent = "";
  for (const h of history || []) {
    const tr = document.createElement("tr");
    const cells = [
      h.at || "—",
      h.reason || "—",
      h.ok ? "成功" : `失败 ${h.code || ""}`,
      h.ok ? `第 ${h.revision} 代` : `保留第 ${h.retained_revision ?? "?"} 代`,
      h.mapping_revision != null ? `v${h.mapping_revision}` : "—",
      h.base_generation != null ? `第 ${h.base_generation} 代` : "—",
      h.override_generation != null ? `第 ${h.override_generation} 代` : "空",
    ];
    cells.forEach((text, idx) => {
      const td = document.createElement("td");
      td.className = "small" + (idx === 2 ? (h.ok ? " ok" : " error") : "");
      td.textContent = text;
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  }
}

function renderCombined(state) {
  if (!state) return;
  const mount = state.mount;
  const lastError = state.last_error;
  const badge = $("comb-status");
  if (lastError) {
    badge.textContent = `投影失败 · 原挂载第 ${lastError.retained_revision ?? "?"} 代`;
    badge.className = "badge err";
  } else if (mount) {
    badge.textContent = `整卷第 ${mount.revision} 代已切换`;
    badge.className = "badge ok";
  } else {
    badge.textContent = "尚未投影";
    badge.className = "badge";
  }

  setText("comb-link", state.link_target ? `combined → ${state.link_target}` : "combined → （未建立）");
  setText("comb-rev", mount ? `第 ${mount.revision} 代` : "—");
  setText("comb-base-gen", sourceGenLabel(state.sources.base.generation));
  const ov = state.sources.override || {};
  setText("comb-ov-gen", ov.generation != null ? `第 ${ov.generation} 代` : "未发版（视为空）");
  setText("comb-map-rev", state.mapping ? `v${state.mapping.revision}` : "—");
  setText("comb-at", mount ? mount.switched_at : "—");

  renderCombinedFiles(mount);
  renderCombinedError(lastError);
  renderCombinedHistory(state.history);
}

async function refreshCombined(options) {
  const fillForm = options && options.fillForm;
  const { ok, body } = await api("/api/combined/state");
  if (!ok || !body) return;
  renderCombined(body);
  if (fillForm && body.mapping) fillMappingForm(body.mapping.mapping);
}

async function saveMapping(mapping) {
  const payload = mapping || readMappingForm();
  setResult("mapping-result", "保存并投影中…");
  const { ok, body } = await api("/api/combined/mapping", {
    method: "PUT",
    body: JSON.stringify(payload),
  });
  if (!ok || !body) {
    setResult("mapping-result", detailOf(body).message || "映射保存失败", "err");
    return null;
  }
  fillMappingForm(body.mapping.mapping);
  if (body.projection_ok) {
    setResult("mapping-result", `映射 v${body.mapping.revision} 已生效，投影第 ${body.projection_revision} 代`, "ok");
  } else {
    const code = body.projection_error && body.projection_error.code;
    setResult("mapping-result", `映射 v${body.mapping.revision} 已保存，但投影失败（${code}），原挂载保留`, "err");
  }
  renderCombined(body.state);
  return body;
}

async function resetMapping() {
  const { ok, body } = await api("/api/combined/mapping/reset", { method: "POST" });
  if (!ok || !body) {
    setResult("mapping-result", detailOf(body).message || "重置失败", "err");
    return;
  }
  fillMappingForm(body.mapping.mapping);
  setResult("mapping-result", "已恢复默认映射并重新投影", body.projection_ok ? "ok" : "err");
  renderCombined(body.state);
}

async function publishOverride(custom) {
  let payload = {};
  if (custom) {
    const routesText = $("ov-routes-json").value.trim();
    const upstreamsText = $("ov-upstreams-json").value.trim();
    if (routesText) {
      try {
        payload.routes = JSON.parse(routesText);
      } catch (_) {
        setResult("ov-result", "覆盖路由表不是合法 JSON", "err");
        return;
      }
    }
    if (upstreamsText) {
      try {
        payload.upstreams = JSON.parse(upstreamsText);
      } catch (_) {
        setResult("ov-result", "覆盖上游表不是合法 JSON", "err");
        return;
      }
    }
  } else {
    payload.routes = [
      { id: "site-only", path: "/site", upstream: "site-v9", weight: 100 },
      { id: "site-home", path: "/site/home", upstream: "site-v9", weight: 100 },
    ];
  }
  const { ok, body } = await api("/api/overlay/publish", {
    method: "POST",
    body: JSON.stringify(payload),
  });
  if (!ok || !body) {
    setResult("ov-result", detailOf(body).message || "覆盖源发布失败", "err");
    return;
  }
  const gen = body.override.generation;
  if (body.projection_ok) {
    setResult("ov-result", `覆盖源第 ${gen} 代已发布并完成投影`, "ok");
  } else {
    setResult("ov-result", `覆盖源第 ${gen} 代已发布，但投影失败，原挂载保留`, "err");
  }
  await refreshCombined();
}

async function withdrawOverride() {
  const { ok, body } = await api("/api/overlay/withdraw", { method: "POST" });
  if (!ok || !body) {
    setResult("ov-result", detailOf(body).message || "撤下失败", "err");
    return;
  }
  setResult(
    "ov-result",
    body.projection_ok ? "已发布空覆盖版本，覆盖撤下，路径回落到基础源" : "空覆盖版本已发布，但投影失败",
    body.projection_ok ? "ok" : "err"
  );
  await refreshCombined();
}

async function reproject() {
  const { ok, body } = await api("/api/combined/reproject", { method: "POST" });
  if (!ok) {
    const detail = detailOf(body);
    setResult("comb-read-result", detail.message || "投影失败", "err");
    await refreshCombined();
    return;
  }
  setResult("comb-read-result", `已重新投影到第 ${body.projection.revision} 代`, "ok");
  await refreshCombined();
}

function renderCombinedRead(body) {
  const tbody = $("comb-read-body");
  tbody.textContent = "";
  for (const file of body.files || []) {
    const tr = document.createElement("tr");
    const tdPath = document.createElement("td");
    tdPath.className = "mono small";
    tdPath.textContent = file.path;
    const tdCheck = document.createElement("td");
    if (file.readable && file.digest_ok) {
      tdCheck.textContent = `真实文件 · 摘要一致 · 来源 ${sourceLabel(file.source)} 第 ${file.source_generation ?? "?"} 代`;
      tdCheck.className = "small ok";
    } else {
      tdCheck.textContent = "读取或摘要校验失败";
      tdCheck.className = "small error";
    }
    const tdContent = document.createElement("td");
    if (Array.isArray(file.rows)) {
      tdContent.appendChild(summarizeTable(file.rows, file.row_key || "id", file.row_label_key || "upstream"));
    } else {
      tdContent.textContent = file.parse_ok ? "（无表格行）" : "（非 JSON 或解析失败）";
      tdContent.className = "small";
    }
    tr.append(tdPath, tdCheck, tdContent);
    tbody.appendChild(tr);
  }
  show("comb-read-table", true);
}

async function readCombined() {
  const { ok, body } = await api("/api/combined/read");
  if (!ok || !body) {
    setResult("comb-read-result", detailOf(body).message || "读取组合挂载失败", "err");
    show("comb-read-table", false);
    return;
  }
  const bad = (body.files || []).filter((f) => !f.digest_ok).length;
  setResult(
    "comb-read-result",
    bad ? `第 ${body.revision} 代读取完成，但 ${bad} 个文件摘要不一致` : `已从同一挂载目录读到第 ${body.revision} 代全部文件，摘要一致`,
    bad ? "err" : "ok"
  );
  renderCombinedRead(body);
}

/* Example mappings: fill + immediately save so UI tests can wait on results. */
async function exampleConflictMapping() {
  fillMappingForm({
    base: {
      routes: { path: "gw-file", required: true },
      upstreams: { path: "gw-file/upstreams.json", required: true },
    },
    override: {
      routes: { path: "", required: false },
      upstreams: { path: "", required: false },
    },
  });
  await saveMapping();
}

async function exampleMissingMapping() {
  // Make the missing slot deterministic: first withdraw every override file.
  await api("/api/overlay/withdraw", { method: "POST" });
  fillMappingForm({
    base: {
      routes: { path: "routes.json", required: true },
      upstreams: { path: "upstreams.json", required: true },
    },
    override: {
      routes: { path: "routes.json", required: true },
      upstreams: { path: "upstreams.json", required: false },
    },
  });
  await saveMapping();
}

async function exampleOmitMapping() {
  await api("/api/overlay/withdraw", { method: "POST" });
  fillMappingForm({
    base: {
      routes: { path: "routes.json", required: true },
      upstreams: { path: "upstreams.json", required: true },
    },
    override: {
      routes: { path: "override-only/routes.json", required: false },
      upstreams: { path: "", required: false },
    },
  });
  await saveMapping();
}

/* ---------------------------------------------------------------- boot */

function wire() {
  $("refresh").addEventListener("click", () => {
    refreshState();
    refreshCombined();
  });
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

  $("mapping-save").addEventListener("click", () => saveMapping());
  $("mapping-reset").addEventListener("click", resetMapping);
  $("mapping-example-conflict").addEventListener("click", exampleConflictMapping);
  $("mapping-example-missing").addEventListener("click", exampleMissingMapping);
  $("mapping-example-omit").addEventListener("click", exampleOmitMapping);
  $("ov-publish-custom").addEventListener("click", () => publishOverride(true));
  $("ov-publish-routes-sample").addEventListener("click", () => publishOverride(false));
  $("ov-withdraw").addEventListener("click", withdrawOverride);
  $("comb-read").addEventListener("click", readCombined);
  $("comb-reproject").addEventListener("click", reproject);
}

if (typeof document !== "undefined" && document.getElementById("refresh")) {
  wire();
  refreshState();
  refreshCombined({ fillForm: true });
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
    refreshCombined,
    saveMapping,
    resetMapping,
    publishOverride,
    withdrawOverride,
    readCombined,
    exampleConflictMapping,
    exampleMissingMapping,
    exampleOmitMapping,
  };
}
