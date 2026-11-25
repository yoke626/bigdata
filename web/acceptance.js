"use strict";

const recordControls = [...el("record-manager").querySelectorAll("button, input, textarea")];
const checkButtons = [...el("check-buttons").querySelectorAll("button")];
let editingId = null;
let recordBusy = false;
let pendingWrite = null;

function demoId() {
  return 10000000000 + crypto.getRandomValues(new Uint32Array(1))[0];
}

function setRecordMode(id) {
  editingId = id;
  el("record-mode").textContent = id === null ? "新建快讯 · 由系统分配编号" : "正在编辑 #" + id;
  el("record-save").textContent = id === null ? "添加快讯" : "保存修改";
  el("record-delete").hidden = id === null;
}

function newRecord() {
  setRecordMode(null);
  pendingWrite = null;
  el("record-id").value = "";
  el("record-text").value = "";
  el("record-source").value = "";
  const now = new Date();
  el("record-date").value = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 19);
  el("record-stored").replaceChildren();
  el("record-stored").hidden = true;
  message("record-output", "");
}

function showRecord(row) {
  setRecordMode(row.id);
  el("record-id").value = row.id;
  el("record-text").value = typeof row.metadata.text === "string" ? row.metadata.text : "";
  el("record-source").value = typeof row.metadata.source === "string" ? row.metadata.source : "";
  const date = typeof row.metadata.date === "string" ? row.metadata.date.slice(0, 19).replace(" ", "T") : "";
  el("record-date").value = date.length === 10 ? date + "T00:00" : date;
  const evidence = {id: row.id, shard: row.shard, dimension: row.vector.length, metadata: row.metadata, vector: row.vector};
  el("record-stored").textContent = JSON.stringify(evidence, null, 2);
  el("record-stored").hidden = false;
}

async function recordTask(work) {
  if (recordBusy) return;
  recordBusy = true;
  for (const control of recordControls) control.disabled = true;
  message("record-output", "正在处理…");
  try {
    await work();
  } catch (error) {
    message("record-output", (error.status ? "HTTP " + error.status + " · " : "") + error.message, true);
  } finally {
    recordBusy = false;
    for (const control of recordControls) control.disabled = false;
  }
}

async function loadRecord(id) {
  const row = await api("/api/records/" + id);
  showRecord(row);
  return row;
}

function lookupRecord(id) {
  if (id === null) return message("record-output", "请先在快讯列表选中一条内容。", true);
  return recordTask(async () => {
    const row = await loadRecord(id);
    message("record-output", "已载入 #" + id + " · 分片 " + row.shard + " · " + row.vector.length + " 维");
  });
}

async function submitRecord(path, method, data) {
  const signature = JSON.stringify([path, method, data]);
  if (pendingWrite?.signature !== signature) pendingWrite = {signature, key: crypto.randomUUID()};
  const result = await api(path, data, {method, key: pendingWrite.key});
  pendingWrite = null;
  return result;
}

el("record-form").addEventListener("submit", event => {
  event.preventDefault();
  const creating = editingId === null;
  const path = "/api/news/records" + (creating ? "" : "/" + editingId);
  const data = {text: el("record-text").value.trim(), source: el("record-source").value.trim(), date: el("record-date").value};
  recordTask(async () => {
    const result = await submitRecord(path, creating ? "POST" : "PUT", data);
    setRecordMode(result.id);
    el("record-id").value = result.id;
    const row = await loadRecord(result.id).catch(() => null);
    const detail = row ? " · " + row.vector.length + " 维 · 分片 " + row.shard : " · 可按编号查询详情";
    message("record-output", (creating ? "已添加 #" : "已保存 #") + result.id + detail + " · v" + result.revision);
    await Promise.all([refreshHealth(), loadPage(0, {firstPage: creating, preferred: result.id})]);
  });
});
el("record-new").addEventListener("click", () => {
  newRecord();
  el("record-text").focus();
});
el("record-selected").addEventListener("click", () => lookupRecord(selected));
el("record-lookup").addEventListener("submit", event => {
  event.preventDefault();
  lookupRecord(el("record-id").valueAsNumber);
});
el("record-delete").addEventListener("click", () => {
  const id = editingId;
  if (id === null || !confirm("删除快讯 #" + id + "？")) return;
  recordTask(async () => {
    const result = await submitRecord("/api/records/" + id, "DELETE", {});
    newRecord();
    message("record-output", "已删除 #" + id + " · v" + result.revision);
    await Promise.all([refreshHealth(), loadPage()]);
  });
});
newRecord();

function journal(text, error = false) {
  el("check-output").append(tag("p", error ? "error" : "", text));
}

function check(condition, info) {
  if (!condition) throw new Error(info);
}

function currentNews() {
  check(selected !== null, "请先选择一条快讯。");
  return selected;
}

function orderedIds(result) {
  return result.rows.map(row => row.id).join("、");
}

async function expectStatus(call, status) {
  try {
    await call();
  } catch (error) {
    if (error.status === status) return error;
    throw error;
  }
  throw new Error("预期 HTTP " + status + "，但请求成功。");
}

async function verifyTopK() {
  currentNews();
  const result = await api("/api/news/verify", selectedQuery());
  const top = "Top-" + result.k;
  journal("快讯 #" + result.ident + " · " + metricLabel(result.metric) + " · 快照 v" + result.revision);
  journal("单机暴力检索 · 扫描 " + format.format(result.rows_scanned) + " 条 · " + top + " " + (result.expected.join("、") || "无结果"));
  const distributed = modeLabel(result.mode);
  const scanned = result.routes.reduce((total, route) => total + route.scanned, 0);
  journal(distributed + " · 扫描 " + format.format(scanned) + " 条 · " + top + " " + (result.actual.join("、") || "无结果"));
  const recall = result.recall === null ? "—" : (100 * result.recall).toFixed(1) + "%";
  journal("Recall@" + result.k + " " + recall + " · " + (result.same_order ? "顺序一致" : "结果存在差异"));
  journal("服务端查询耗时 · 单机 " + result.baseline_ms + " ms · " + distributed + " " + result.elapsed_ms + " ms");
  journal("两项均计入各自的读取或通信、距离计算与排序。首次查询可能包含缓存加载或索引构建。");
  if (result.mode === "exact") check(result.same_order, "精确检索的排名和单机基线不同。");
}

async function verifyConcurrency() {
  const query = {id: currentNews(), metric: el("search-metric").value, k: topK()};
  const baseline = await api("/api/news/related", query);
  const started = performance.now();
  const rounds = [];
  for (let round = 0; round < 2; round++) {
    rounds.push(...await Promise.all(Array.from({length: 4}, async () => {
      const tick = performance.now();
      try {
        const result = await api("/api/news/related", query);
        return {good: result.revision === baseline.revision && orderedIds(result) === orderedIds(baseline),
          ms: performance.now() - tick};
      } catch (error) {
        return {good: false, error: error.message};
      }
    })));
  }
  const elapsed = (performance.now() - started) / 1000;
  const times = rounds.filter(run => run.good).map(run => run.ms).sort((a, b) => a - b);
  journal("4 个并发请求 × 2 轮 · " + times.length + "/8 返回相同快照与排名");
  if (times.length) {
    const p95 = times[Math.ceil(times.length * 0.95) - 1];
    journal("浏览器端到端 P95 " + p95.toFixed(1) + " ms · 吞吐量 " + (times.length / elapsed).toFixed(2) + " 次/秒");
  }
  check(times.length === rounds.length, "存在失败请求或快照变化。" + (rounds.find(run => run.error)?.error || ""));
}

async function verifyErrors() {
  const error = await expectStatus(() => api("/api/search", {vector: [], k: 5}), 400);
  journal("非法向量 · HTTP 400 · " + error.message);
  const timeout = await api("/api/demo/timeout", {});
  check(timeout.status === 503, "节点超时校验失败。");
  journal("模拟无响应节点 · 内部调用 HTTP 503 · 限时 " + timeout.timeout_ms + " ms · 实测 " + timeout.elapsed_ms + " ms");

  const status = await refreshHealth();
  check(status?.nodes.every(node => node.ready), "重复写入测试需要两个数据节点在线。");
  const id = demoId();
  const path = "/api/records/" + id;
  const key = crypto.randomUUID();
  const vector = Array(status.dimension).fill(0);
  vector[0] = 1;
  const row = {id, vector, metadata: {acceptance_run: key}};
  try {
    const submissions = await Promise.allSettled([api("/api/records", row, {key}), api("/api/records", row, {key})]);
    const failed = submissions.find(result => result.status === "rejected");
    if (failed) throw failed.reason;
    check(submissions[0].value.revision === submissions[1].value.revision, "重复写入产生了多个版本。");
    journal("相同幂等键重复提交 · 都返回 HTTP 200 · 只写入 v" + submissions[0].value.revision);
    await expectStatus(() => api("/api/records", {...row, metadata: {}}, {key}), 409);
    journal("同一幂等键提交不同内容 · HTTP 409");
  } finally {
    const temporary = await api(path).catch(error => {
      if (error.status === 404) return null;
      throw error;
    });
    if (temporary?.metadata.acceptance_run === key) {
      await api(path, {}, {method: "DELETE", key: key + "-cleanup"});
      journal("本次生成的临时记录已清理。");
    }
    await refreshHealth();
  }
}

async function verifyRecovery() {
  const id = currentNews();
  const query = {id, k: topK(), metric: el("search-metric").value};
  check(!changingNode, "正在操作节点，请稍后再试。");
  setNodeControls(true);
  let restore = false;
  try {
    const status = await refreshHealth();
    check(status?.nodes.every(node => node.ready), "请先恢复两个数据节点。");
    const original = status.nodes[0];
    const before = await api("/api/news/related", query);
    const record = await api("/api/records/" + id);
    journal("重启前 · 节点 1 PID " + original.pid + " · 已应用 v" + original.applied + " · Top-" + query.k + " " + orderedIds(before));
    restore = true;
    await setNodeRunning(1, false);
    const offline = await api("/api/news/related", query);
    check(offline.routes.some(route => route.shard === 0 && route.node === 2 && route.replica), "未检测到分片 0 的副本接管。");
    check(offline.revision === before.revision && orderedIds(offline) === orderedIds(before), "故障期间的快照或排名变化。");
    journal("节点 1 离线 · 节点 2 通过副本接管分片 0 · Top-" + query.k + " 顺序一致 · " + offline.elapsed_ms + " ms");
    const recovered = await setNodeRunning(1, true);
    restore = false;
    const after = await api("/api/news/related", query);
    const reloaded = await api("/api/records/" + id);
    check(recovered.pid !== original.pid, "进程 PID 没有发生变化。");
    check(recovered.applied === original.applied && recovered.primary === original.primary &&
      recovered.replica === original.replica && before.revision === after.revision &&
      orderedIds(before) === orderedIds(after) && after.routes.every(route => !route.replica) &&
      JSON.stringify(record) === JSON.stringify(reloaded), "重启前后的分片数据、记录或排序不一致。");
    journal("重启后 · 节点 1 PID " + recovered.pid + " · 恢复 v" + recovered.applied +
      " · 主分片恢复服务 · 向量、元数据和排名一致");
  } finally {
    try {
      if (restore) await setNodeRunning(1, true);
    } finally {
      setNodeControls(false);
      const row = feed.find(item => item.id === selected);
      if (row) selectNews(row);
    }
  }
}

for (const [id, run] of Object.entries({"check-exact": verifyTopK, "check-concurrency": verifyConcurrency,
  "check-errors": verifyErrors, "check-recovery": verifyRecovery})) {
  el(id).addEventListener("click", async () => {
    for (const button of checkButtons) button.disabled = true;
    el("check-output").replaceChildren();
    const running = tag("p", "", "正在运行「" + el(id).textContent + "」…");
    el("check-output").append(running);
    try {
      await run();
      journal("校验完成。");
    } catch (error) {
      journal("校验未完成 · " + error.message, true);
    } finally {
      running.remove();
      for (const button of checkButtons) button.disabled = false;
    }
  });
}

function experimentTable(report) {
  const table = tag("table", "");
  table.setAttribute("aria-label", report.title);
  const head = table.createTHead().insertRow();
  for (const label of report.columns) {
    const cell = tag("th", "", label);
    cell.scope = "col";
    head.append(cell);
  }
  const body = table.createTBody();
  for (const values of report.rows) {
    const tr = body.insertRow();
    for (const value of values) tr.append(tag("td", "", value));
  }
  const scroll = tag("div", "table-scroll");
  scroll.append(table);
  return scroll;
}

async function renderExperiments() {
  try {
    const reports = await api("/acceptance-results.json");
    el("experiment-results").replaceChildren(...reports.map(report => {
      const section = tag("details", "");
      section.open = true;
      section.append(tag("summary", "", report.title), tag("p", "meta", report.context), experimentTable(report));
      return section;
    }));
  } catch (error) {
    el("experiment-results").textContent = "无法读取实验数据 · " + error.message;
  }
}

renderExperiments();
