"use strict";

const el = id => document.getElementById(id);
const format = new Intl.NumberFormat("zh-CN");
const sources = {
  jinshi_news: "金十数据", cls_news: "财联社",
  eastmoney_kuaixun: "东方财富", jiemian_kuaixun: "界面新闻",
  laoyaoba: "集微网", zhidx: "智东西", latepost: "晚点 LatePost", trendforce: "TrendForce"
};
const cursors = [Number.MAX_SAFE_INTEGER];
let feed = [];
let more = false;
let selected = null;
let querySequence = 0;
let loadingPage = false;
let healthRequest = null;
let displayedNodes = "";
let changingNode = false;

function tag(name, className, text = "") {
  const element = document.createElement(name);
  element.className = className;
  element.textContent = text;
  return element;
}

async function api(path, body, {method = body ? "POST" : "GET", key} = {}) {
  const headers = {"Content-Type": "application/json"};
  if (key) headers["Idempotency-Key"] = key;
  let response;
  try {
    response = await fetch(path, {
      method,
      headers,
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(35000)
    });
  } catch (error) {
    if (error.name === "TimeoutError") throw new Error("请求超过 35 秒，已停止等待。");
    if (error instanceof TypeError) throw new Error("未能连接到协调节点。");
    throw error;
  }
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(data.error || "请求失败"), {status: response.status});
  return data;
}

function message(id, text, error = false) {
  el(id).textContent = text;
  el(id).classList.toggle("error", error);
}

function byline(row) {
  const {source, date} = row.metadata;
  const publisher = typeof source === "string" && source ? (Object.hasOwn(sources, source) ? sources[source] : source) : "来源未知";
  return [publisher, typeof date === "string" && date.slice(0, 16)].filter(Boolean).join(" · ");
}

function newsText(row) {
  return typeof row.metadata.text === "string" && row.metadata.text ? row.metadata.text : "向量记录 #" + row.id;
}

function metricLabel(metric) {
  return metric === "cosine" ? "余弦距离" : "平方欧氏距离";
}

function modeLabel(mode) {
  if (mode === "single") return "单机暴力检索";
  if (mode === "ivf") return "分布式 IVF 近似检索";
  return "分布式暴力检索";
}

function topK() {
  const input = el("top-k");
  if (!input.checkValidity()) throw new Error("请输入 1–100 之间的整数作为 Top-K。");
  return input.valueAsNumber;
}

function selectedQuery() {
  const method = el("search-mode").value;
  const metric = el("search-metric").value;
  const query = {id: selected, metric, k: topK()};
  if (method === "exact" || method === "single") return {...query, mode: method};
  return {...query, mode: "ivf", nprobe: Number(method)};
}

function showSearchSettings() {
  if (!el("top-k").checkValidity()) return;
  const label = metricLabel(el("search-metric").value) + " · Top-" + topK();
  el("top-k-badge").textContent = "Top " + topK();
  el("experiment-settings").textContent = "距离与返回数量取自推荐区 · " + label;
  if (selected !== null) el("acceptance-query").textContent = "当前查询 #" + selected + " · " + label;
}

function shardBadge(shard, count, strategy, replica = false) {
  const role = replica ? "副本" : "主分片";
  const rule = strategy === "hash" ? "哈希桶 " + shard : shard === 0 ? "偶数 ID" : "奇数 ID";
  const label = count == null ? "—" : format.format(count) + "\u00a0条";
  return tag("span", replica ? "shard replica" : "shard", role + " " + shard + " · " + rule + " · " + label);
}

function renderNode(node, strategy) {
  const article = tag("article", "node");
  article.dataset.node = node.node;
  const heading = tag("div", "node-title");
  const status = tag("span", "state", node.ready ? "就绪" : node.online ? "同步中" : "离线");
  status.dataset.state = node.ready ? "online" : node.online ? "waiting" : "offline";
  heading.append(tag("h3", "", "数据节点 " + node.node), status);
  const state = node.online ? " · 已应用 v" + node.applied + " · PID " + node.pid : "";
  const shards = tag("div", "shard-list");
  shards.append(shardBadge(node.shard, node.ready ? node.primary : null, strategy),
    shardBadge(1 - node.shard, node.ready ? node.replica : null, strategy, true));
  const controls = tag("div", "node-controls");
  const action = node.online ? "stop" : "start";
  const button = tag("button", node.online ? "button stop-node" : "button", node.online ? "停止节点" : "恢复节点");
  button.type = "button";
  button.disabled = changingNode;
  button.setAttribute("aria-label", button.textContent + " " + node.node);
  button.addEventListener("click", () => changeNode(node.node, action));
  controls.append(button);
  article.append(heading, tag("p", "", "端口 " + node.port + state), shards, controls);
  return article;
}

function renderHealth(status) {
  const ready = status.nodes.filter(node => node.ready).length;
  const strategy = status.shard_strategy ?? "parity";
  const rule = strategy === "hash" ? "哈希分片 · BLAKE2b(ID) 取最低位" : "奇偶分片 · ID 对 2 取余";
  const health = el("health");
  health.dataset.state = ready === 0 ? "offline" : ready === status.nodes.length ? "online" : "waiting";
  health.textContent = ready === 0 ? "数据节点不可读" : status.pending ? "正在同步" :
    ready === status.nodes.length ? "集群正常" : "副本接管";
  el("count").textContent = status.count == null ? "—" : format.format(status.count);
  el("node-count").textContent = ready + " / " + status.nodes.length;
  el("shard-count").textContent = new Set(status.nodes.map(node => node.shard)).size;
  el("dimension").textContent = status.dimension;
  el("shard-strategy").textContent = rule + " · 两节点互存副本";
  el("coordinator-info").textContent = "端口 " + status.port + " · 分发查询并合并全局结果";
  el("revision").textContent = "已提交 v" + status.revision;
  const snapshot = JSON.stringify([strategy, status.nodes]);
  if (displayedNodes !== snapshot) {
    el("nodes").replaceChildren(...status.nodes.map(node => renderNode(node, strategy)));
    displayedNodes = snapshot;
  }
  const pending = status.pending ? "等待提交 " + status.pending + " 批数据。" : "";
  const note = ready === 1 ? "可读节点同时检索主分片和副本。" : "";
  message("cluster-message", [pending, note].filter(Boolean).join(" "));
}

function refreshHealth() {
  healthRequest ??= fetchHealth().finally(() => { healthRequest = null; });
  return healthRequest;
}

async function fetchHealth() {
  try {
    const status = await api("/api/status");
    renderHealth(status);
    if (!feed.length && status.count) loadPage();
    return status;
  } catch (error) {
    el("health").dataset.state = "offline";
    el("health").textContent = "连接异常";
    for (const id of ["count", "node-count", "shard-count", "dimension", "revision"]) {
      el(id).textContent = "—";
    }
    el("coordinator-info").textContent = "暂无法读取协调节点";
    el("shard-strategy").textContent = "分片策略暂不可读";
    el("nodes").replaceChildren(tag("p", "empty", "当前无法获取数据节点与分片状态。"));
    displayedNodes = "";
    message("cluster-message", error.message, true);
    return null;
  }
}

function setNodeControls(busy) {
  changingNode = busy;
  for (const button of el("nodes").querySelectorAll("button")) button.disabled = busy;
}

async function setNodeRunning(number, online) {
  await api("/api/nodes/" + number + "/" + (online ? "start" : "stop"), {});
  for (let attempt = 0; attempt < 8; attempt++) {
    const status = await refreshHealth();
    const current = status?.nodes.find(node => node.node === number);
    if (!current) break;
    if (online ? current.ready : !current.online) return current;
    await new Promise(resolve => setTimeout(resolve, 250));
  }
  throw new Error("未能确认节点新状态，请刷新集群状态。");
}

async function changeNode(number, action) {
  if (changingNode) return;
  setNodeControls(true);
  const starting = action === "start";
  const label = starting ? "恢复" : "停止";
  message("node-action-message", "正在" + label + "数据节点 " + number + "…");
  try {
    await setNodeRunning(number, starting);
    message("node-action-message", "数据节点 " + number + " 已" + label + "。");
    const row = feed.find(item => item.id === selected);
    if (row) selectNews(row);
  } catch (error) {
    message("node-action-message", label + "节点失败。" + error.message, true);
    await refreshHealth();
  } finally {
    setNodeControls(false);
  }
}

function renderTrace(result) {
  const trace = el("query-trace");
  const label = modeLabel(result.mode) + " · " + metricLabel(result.metric) + " · 快照 v" + result.revision +
    " · 服务端 " + result.elapsed_ms.toFixed(1) + " ms";
  const routes = tag("ul", "");
  for (const route of result.routes) {
    const serving = route.local ? "协调进程本地全库" :
      "分片 " + route.shard + " → 节点 " + route.node + (route.replica ? "（副本）" : "（主）");
    const scanned = " · 扫描 " + format.format(route.scanned) + "/" + format.format(route.total) + " 条";
    const candidates = route.local ? "" : " · 局部候选 " + route.candidates;
    const clusters = route.clusters ? " · 探测 " + route.probed + "/" + route.clusters + " 簇" : "";
    routes.append(tag("li", route.replica ? "fallback" : "", serving + scanned + candidates + clusters));
  }
  trace.replaceChildren(tag("strong", "", label), routes);
  trace.hidden = false;
}

function recommendation(row, index, metric) {
  const entry = tag("li", "result");
  const details = tag("div", "");
  const shared = row.shared.length ? " · 共同字词 " + row.shared.join("、") : "";
  details.append(tag("span", "meta", "#" + row.id + " · " + byline(row)), tag("p", "", newsText(row)),
    tag("p", "details", metricLabel(metric) + " " + row.distance.toFixed(4) + shared));
  entry.append(tag("span", "rank", index + 1), details);
  return entry;
}

async function selectNews(row, showResults = false) {
  selected = row.id;
  showSearchSettings();
  const sequence = ++querySequence;
  for (const button of el("list").querySelectorAll("button")) {
    button.setAttribute("aria-pressed", Number(button.dataset.id) === selected);
  }
  el("selected").replaceChildren(tag("span", "meta", "原快讯 #" + selected + " · " + byline(row)),
    tag("p", "", newsText(row)));
  el("hits").replaceChildren();
  el("query-trace").hidden = true;
  message("note", "正在检索…");
  try {
    const result = await api("/api/news/related", selectedQuery());
    if (sequence !== querySequence) return;
    el("hits").replaceChildren(...result.rows.map((hit, index) => recommendation(hit, index, result.metric)));
    renderTrace(result);
    message("note", result.rows.length ? "" : "没有其他快讯可推荐。");
  } catch (error) {
    if (sequence === querySequence) message("note", error.message, true);
  } finally {
    if (showResults && sequence === querySequence && matchMedia("(max-width: 760px)").matches) {
      el("related-title").scrollIntoView();
    }
  }
}

async function loadPage(change = 0, {firstPage = false, preferred = selected} = {}) {
  if (loadingPage) return;
  loadingPage = true;
  const next = firstPage ? cursors.slice(0, 1) : cursors.slice();
  if (change > 0 && feed.length) next.push(feed.at(-1).id);
  if (change < 0 && next.length > 1) next.pop();
  el("prev").disabled = el("next").disabled = true;
  try {
    const page = await api("/api/news/feed", {before: next.at(-1)});
    cursors.splice(0, cursors.length, ...next);
    feed = page.rows;
    more = page.more;
    el("page").textContent = "第 " + cursors.length + " 页";
    const buttons = feed.map(row => {
      const button = tag("button", "item");
      button.type = "button";
      button.dataset.id = row.id;
      button.append(tag("span", "meta", byline(row)), tag("p", "", newsText(row)));
      button.addEventListener("click", () => selectNews(row, true));
      return button;
    });
    el("list").replaceChildren(...buttons);
    el("list").scrollTop = 0;
    message("feed-message", feed.length ? "" : "等待新闻库首次同步…");
    if (feed.length) selectNews((change === 0 && feed.find(row => row.id === preferred)) || feed[0]);
  } catch (error) {
    message("feed-message", error.message, true);
  } finally {
    loadingPage = false;
    el("prev").disabled = cursors.length < 2;
    el("next").disabled = !more;
  }
}

el("prev").addEventListener("click", () => loadPage(-1));
el("next").addEventListener("click", () => loadPage(1));
el("refresh").addEventListener("click", refreshHealth);
for (const id of ["search-mode", "search-metric", "top-k"]) {
  el(id).addEventListener("change", () => {
    if (!el("top-k").reportValidity()) return;
    showSearchSettings();
    const row = feed.find(item => item.id === selected);
    if (row) selectNews(row);
  });
}
el("top-k").addEventListener("keydown", event => {
  if (event.key === "Enter") event.target.blur();
});
showSearchSettings();
loadPage();
refreshHealth();
setInterval(refreshHealth, 4000);
