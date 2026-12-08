"use strict";

const byId = (id) => document.getElementById(id);
let active = null;
let writing = false;
let retry = null;
let checkPoll = null;
let renderedChecks = "";

function element(tag, text) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  return node;
}

async function request(path, method = "GET", body, key) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (key) headers["Idempotency-Key"] = key;
  const response = await fetch(path, { method, headers, body: JSON.stringify(body), signal: AbortSignal.timeout(45000) });
  const result = await response.json();
  if (!response.ok) throw new Error(`${response.status} · ${result.error || "请求失败"}`);
  return result;
}

function note(id, text, state = "") {
  const node = byId(id);
  node.textContent = text;
  node.dataset.error = String(state === "error");
  node.dataset.success = String(state === "success");
}

async function clusterStatus() {
  const badge = byId("ops-cluster");
  try {
    const state = await request("/api/status");
    const ready = state.nodes.filter((node) => node.ready).length;
    badge.dataset.online = String(ready === 2);
    badge.replaceChildren(element("i"), `v${state.revision} · ${ready}/2 节点可读`);
  } catch {
    badge.dataset.online = "false";
    badge.replaceChildren(element("i"), "协调节点未连接");
  }
}

function showRecord(row, revision) {
  active = row;
  byId("editor-title").textContent = row ? `编辑记录 #${row.id}` : "录入论文";
  byId("add-paper").hidden = Boolean(row);
  for (const id of ["save-paper", "delete-paper", "new-paper"]) byId(id).hidden = !row;
  byId("record-preview").hidden = !row;
  const metadata = row?.metadata || {};
  for (const [id, value] of Object.entries({
    "paper-title": metadata.title, "paper-abstract": metadata.abstract, "paper-field": metadata.field,
    "paper-year": metadata.year || new Date().getFullYear(),
  })) byId(id).value = value ?? "";
  if (!row) return;
  byId("paper-id").value = String(row.id);
  const facts = byId("record-facts");
  facts.replaceChildren();
  const fields = [["记录 ID", row.id], ["逻辑分片", row.shard ?? "—"], ["向量维数", row.vector.length]];
  if (revision != null) fields.push(["提交版本", revision]);
  for (const [label, value] of fields) {
    const pair = element("div");
    pair.append(element("dt", label), element("dd", String(value)));
    facts.append(pair);
  }
  byId("record-metadata").textContent = JSON.stringify(metadata, null, 2);
  byId("record-vector").textContent = JSON.stringify(row.vector);
}

async function withEditor(task) {
  if (writing) return;
  writing = true;
  const controls = document.querySelectorAll("#records input, #records textarea, #records button");
  for (const control of controls) control.disabled = true;
  try {
    await task();
  } finally {
    for (const control of controls) control.disabled = false;
    writing = false;
  }
}

function readRecord(id) {
  return request(`/api/records/${id}`);
}

async function saveRecord(method) {
  if (method === "DELETE" && (!active || !window.confirm(`删除记录 #${active.id}？`))) return;
  const deleting = method === "DELETE";
  const path = deleting ? `/api/records/${active.id}` : (active ? `/api/papers/records/${active.id}` : "/api/papers/records");
  const body = deleting ? {} : {
    title: byId("paper-title").value.trim(), abstract: byId("paper-abstract").value.trim(),
    year: Number(byId("paper-year").value), field: byId("paper-field").value.trim(),
  };
  await withEditor(async () => {
    const signature = JSON.stringify([method, path, body]);
    if (retry?.signature !== signature) retry = { signature, key: crypto.randomUUID() };
    note("paper-message", deleting ? "正在删除…" : "正在编码并提交到两个数据节点…");
    let result;
    try {
      result = await request(path, method, body, retry.key);
      if (deleting) {
        showRecord(null);
        note("lookup-message", "");
      } else {
        byId("paper-id").value = String(result.id);
        showRecord(await readRecord(result.id), result.revision);
      }
      retry = null;
      const verb = deleting ? "已删除" : method === "POST" ? "已新增" : "已更新";
      note("paper-message", `${verb}记录 #${result.id} · 提交版本 v${result.revision}`, "success");
      void clusterStatus();
    } catch (error) {
      const prefix = result ? `记录 #${result.id} 已提交，暂未能读取。` : "";
      note("paper-message", prefix + error.message, "error");
    }
  });
}

async function loadRecord(value) {
  const text = String(value ?? "").trim().replace(/^#/, "");
  const id = Number(text);
  if (!/^[0-9]+$/.test(text) || !Number.isSafeInteger(id) || id < 0) {
    note("lookup-message", "请输入有效的记录 ID，纯数字或带 # 前缀均可。", "error");
    return;
  }
  await withEditor(async () => {
    note("lookup-message", "正在读取…");
    try {
      showRecord(await readRecord(id));
      retry = null;
      note("paper-message", "");
      note("lookup-message", `已读取记录 #${id}`, "success");
    } catch (error) {
      note("lookup-message", error.message, "error");
    }
  });
}

async function lookup(event) {
  event.preventDefault();
  await loadRecord(byId("paper-id").value);
}

function evidenceStep(step, key, expanded) {
  const entry = element("details");
  entry.className = "evidence-step";
  entry.dataset.evidence = key;
  entry.open = expanded.has(key);
  const actual = step.actual || {};
  const facts = [];
  if (Number.isInteger(actual.status)) facts.push(`HTTP ${actual.status}`);
  if (Number.isInteger(actual.rpc_error_status)) facts.push(`RPC 错误 ${actual.rpc_error_status}`);
  if (Number.isFinite(actual.elapsed_ms)) facts.push(`${actual.elapsed_ms} ms`);
  if (Number.isInteger(actual.pid)) facts.push(`PID ${actual.pid}`);
  if (Array.isArray(actual.body?.routes) && actual.body.rows?.length) {
    facts.push(`结果 ID ${actual.body.rows.map((row) => row.id).join("、")}`);
    for (const route of actual.body.routes) {
      if (route.replica) facts.push(`分片 ${route.shard} 由节点 ${route.node} 接管`);
    }
  }
  const summary = element("summary");
  summary.append(step.label);
  if (facts.length) summary.append(element("small", facts.join(" · ")));
  const traces = {};
  if (step.request != null) traces["实际操作"] = step.request;
  if (step.actual != null) traces["观测结果"] = step.actual;
  entry.append(summary, element("pre", JSON.stringify(traces, null, 2)));
  return entry;
}

function renderCheckList(report) {
  const list = byId("check-list");
  const expanded = new Set([...list.querySelectorAll("details[open][data-evidence]")].map((item) => item.dataset.evidence));
  const focus = document.activeElement?.closest("details[data-evidence]")?.dataset.evidence;
  const fragment = document.createDocumentFragment();
  const states = { waiting: "待执行", running: "进行中", passed: "已通过", failed: "未通过" };
  for (const check of report.checks) {
    const row = element("li");
    row.className = "check-item";
    const state = check.state || (report.state === "passed" && check.detail ? "passed" : "waiting");
    const steps = check.observations || [];
    const waiting = steps.length && report.state === "running" ? "待继续" : states.waiting;
    const label = element("span", state === "waiting" ? waiting : states[state]);
    label.className = "check-state";
    label.dataset.state = state;
    row.append(element("strong", check.name), label);
    if (check.detail) row.append(element("p", check.detail));
    const evidence = element("details");
    evidence.className = "check-evidence";
    evidence.dataset.evidence = check.id;
    evidence.open = expanded.has(check.id);
    evidence.append(element("summary", steps.length ? `查看验证证据 · ${steps.length} 条` : "查看通过条件"));
    if (check.expected) {
      const expected = element("p");
      expected.append(element("strong", "通过条件"), "　", check.expected);
      evidence.append(expected);
    }
    steps.forEach((step, index) => evidence.append(evidenceStep(step, `${check.id}-${index}`, expanded)));
    if (!steps.length) {
      evidence.append(element("p", check.detail ? "重新运行可记录实际请求和响应。" : "执行到此项时会显示实际操作和结果。"));
    }
    row.append(evidence);
    fragment.append(row);
  }
  list.replaceChildren(fragment);
  if (focus) list.querySelector(`[data-evidence="${focus}"] > summary`)?.focus({ preventScroll: true });
}

function renderChecks(report) {
  clearTimeout(checkPoll);
  const signature = JSON.stringify([report.run_id, report.state, report.checks]);
  if (signature !== renderedChecks) {
    renderCheckList(report);
    renderedChecks = signature;
  }
  const environment = byId("check-environment");
  const env = report.environment;
  environment.hidden = !env;
  if (env) {
    environment.textContent = `临时端口 · 协调节点 ${env.coordinator} · 数据节点 ${env.nodes.join(" / ")} · ${env.dimension} 维 · ${env.strategy === "hash" ? "哈希分片" : "奇偶分片"}`;
  }
  byId("download-checks").hidden = !report.run_id || report.state === "running";
  byId("check-log").hidden = !report.output;
  byId("check-output").textContent = report.output || "";
  byId("run-checks").disabled = report.state === "running";
  const passed = report.checks.filter((check) => check.state === "passed").length;
  const time = report.finished_at ? ` · ${new Date(report.finished_at).toLocaleString("zh-CN", { hour12: false })}` : "";
  const messages = {
    idle: "尚未运行。",
    running: `正在运行 · ${passed}/${report.checks.length} 项已通过`,
    passed: `本次检查已通过 ${passed || report.checks.length}/${report.checks.length} 项${time}`,
    failed: `本次通过 ${passed}/${report.checks.length} 项${time}。${report.error || "请查看失败项的证据和测试输出。"}`,
  };
  note("check-message", messages[report.state], report.state === "failed" ? "error" : report.state === "passed" ? "success" : "");
  if (report.state === "running") checkPoll = setTimeout(loadChecks, 1200);
}

async function loadChecks(method = "GET") {
  const starting = method === "POST";
  if (starting) byId("run-checks").disabled = true;
  try {
    renderChecks(await request("/api/system-checks", method, starting ? {} : undefined));
  } catch (error) {
    byId("run-checks").disabled = false;
    note("check-message", error.message, "error");
  }
}

function selectPane() {
  const activePane = location.hash === "#checks" ? "checks" : "records";
  for (const item of document.querySelectorAll("[data-pane]")) {
    const selected = activePane === item.dataset.pane;
    byId(item.dataset.pane).hidden = !selected;
    if (selected) item.setAttribute("aria-current", "page");
    else item.removeAttribute("aria-current");
  }
  if (activePane === "checks") void loadChecks();
}

byId("paper-form").addEventListener("submit", (event) => {
  event.preventDefault();
  void saveRecord(active ? "PUT" : "POST");
});
byId("lookup-form").addEventListener("submit", lookup);
byId("delete-paper").onclick = () => { void saveRecord("DELETE"); };
function resetPaperForm() {
  retry = null;
  showRecord(null);
  note("paper-message", "");
  note("lookup-message", "");
}
byId("new-paper").onclick = () => {
  resetPaperForm();
  byId("paper-title").focus();
};
byId("fill-paper").onclick = () => {
  resetPaperForm();
  byId("paper-title").value = "分布式向量检索中的过滤查询";
  byId("paper-field").value = "系统与数据库";
  byId("paper-abstract").value = "本文比较分片内精确搜索与 IVF 近似搜索，分析过滤条件对候选数量、查询延迟和召回率的影响。";
};
byId("run-checks").onclick = () => { void loadChecks("POST"); };
window.addEventListener("hashchange", selectPane);
showRecord(null);
selectPane();
void clusterStatus();
const linked = new URLSearchParams(location.search).get("id");
if (linked && /^[0-9]+$/.test(linked)) {
  if (location.hash !== "#records") location.hash = "#records";
  byId("paper-id").value = linked;
  void loadRecord(linked);
}
