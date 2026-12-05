"use strict";

const byId = (name) => document.getElementById(name);
const queryInput = byId("query");
// 节点切换后使用同一问题重查，便于对比切换前后的路由。
let searchBusy = false;
let clusterBusy = false;
let lastSearch = null;
let clusterState = null;
let latestRoute = null;
let clusterRequest = 0;
let topology = null;

function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

async function api(path, body) {
  // 带参数的操作使用 POST，读取状态和筛选目录使用 GET。
  const opts = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
  };
  const response = await fetch(path, opts);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || `请求失败（${response.status}）`);
  return result;
}

function message(note, error = false) {
  byId("message").hidden = !note;
  byId("message").textContent = note;
  byId("message").dataset.error = String(error);
}

function clearResults() {
  byId("timing").textContent = "";
  byId("results").replaceChildren();
  byId("routes").replaceChildren();
  byId("route-empty").hidden = false;
  byId("recall").textContent = "";
  latestRoute = null;
  showCluster();
}

function externalLink(label, url) {
  const link = element("a", "", label);
  if (typeof url === "string" && /^https:\/\//i.test(url)) {
    link.href = url;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
  }
  return link;
}

function appendAbstract(card, text, excerpt) {
  const abstract = typeof text === "string" ? text : "";
  const full = element("p", "", abstract || "暂无摘要");
  if (excerpt) {
    const range = excerpt.first_sentence === excerpt.last_sentence
      ? excerpt.first_sentence : `${excerpt.first_sentence}–${excerpt.last_sentence}`;
    const quote = element("blockquote", "abstract-excerpt");
    quote.append(
      element("div", "excerpt-label", `摘要摘录 · 第 ${range} 句`),
      element("p", "", excerpt.text + (excerpt.truncated ? "…" : ""))
    );
    card.append(quote);

    // API 用 Unicode 字符位置标注原句，避免特殊字符让高亮偏移。
    const characters = Array.from(abstract);
    full.replaceChildren(
      characters.slice(0, excerpt.start).join(""),
      element("mark", "", excerpt.text),
      characters.slice(excerpt.end).join("")
    );
  }
  const details = element("details", "");
  details.append(element("summary", "", "查看完整摘要"), full);
  card.append(details);
}

function showResult(result, sent) {
  const list = byId("results");
  list.replaceChildren();
  byId("timing").textContent = `${result.rows.length} 条 · 检索 ${result.search_ms} ms · 编码 ${result.encoding_ms} ms`;
  if (!result.rows.length) message("没有符合条件的论文。可以放宽筛选条件。");
  for (const { metadata: paper, distance, excerpt } of result.rows) {
    const article = element("article", "paper");
    const head = element("div", "paper-head");
    head.append(element("span", "venue", paper.venue || "论文"),
      element("span", "", paper.year),
      element("span", "", paper.field),
      element("span", "", `OpenAlex 被引 ${paper.cited_by ?? "—"}`),
      element("span", "", `相似度 ${(1 - distance).toFixed(3)}`));
    if (paper.citations_as_of) head.title = `引文统计日期 ${paper.citations_as_of}`;
    const title = element("h3", "paper-title");
    title.append(externalLink(paper.title || "未命名论文", paper.url));
    const authors = Array.isArray(paper.authors) ? paper.authors : [];
    const names = authors.slice(0, 6).join(" · ") + (authors.length > 6 ? " 等" : "");
    article.append(head, title, element("p", "authors", names));
    appendAbstract(article, paper.abstract, excerpt);
    list.append(article);
  }
  const routes = byId("routes");
  routes.replaceChildren();
  byId("route-empty").hidden = true;
  for (const route of result.routes) {
    const row = element("div", "route-line");
    const name = `分片 ${route.shard} · 节点 ${route.node}${route.replica ? "（副本）" : ""}`;
    const stats = `扫描 ${route.scanned}/${route.total} · 候选 ${route.candidates}${sent.mode === "ivf" ? ` · 探测 ${route.probed}/${route.clusters} 簇` : ""}`;
    row.append(element("span", route.replica ? "replica" : "", name), element("span", "", stats));
    routes.append(row);
  }
  const verify = result.verification;
  byId("recall").textContent = verify?.recall == null ? "" : `Recall@5 ${(100 * verify.recall).toFixed(0)}%`;
  byId("results").dataset.revision = result.revision;
  latestRoute = { revision: result.revision, routes: result.routes };
  showCluster();
}

async function search(sent) {
  if (searchBusy) return;
  searchBusy = true;
  byId("submit").disabled = true;
  byId("submit").textContent = "检索中…";
  message("正在编码查询并检索两个分片…");
  clearResults();
  try {
    const result = await api("/api/papers/search", sent);
    lastSearch = sent;
    message("");
    showResult(result, sent);
  } catch (error) {
    message(error.message, true);
  } finally {
    byId("submit").disabled = false;
    byId("submit").textContent = "搜索论文 ↗";
    searchBusy = false;
  }
}

const copyLabels = {
  ready: "就绪", standby: "待命", active: "本次读取", takeover: "接管读取", sync: "正在同步", offline: "不可用",
};

function showCluster() {
  if (!clusterState) return;
  const { port, revision, nodes } = clusterState;
  // 只把成功查询实际返回的路由连到当前仍可读的分片副本。
  const routes = latestRoute?.revision === revision
    ? latestRoute.routes.filter((route) => nodes.some((node) => node.node === route.node && node.ready))
    : [];
  const pane = byId("node-list");
  const signature = JSON.stringify([port, nodes, clusterBusy, routes]);
  if (pane.dataset.signature === signature) return;
  pane.dataset.signature = signature;
  pane.replaceChildren();
  const coordinator = element("div", "node-line");
  coordinator.append(element("strong", "", "协调节点"), element("span", "node-data", `:${port} · 在线`));
  pane.append(coordinator);

  const topologyNodes = nodes.map((node) => {
    const group = element("div", "node-group");
    const row = element("div", "node-line");
    const label = element("div", "node-info");
    label.append(element("span", node.ready ? "dot online" : "dot"),
      element("strong", "", `数据节点 ${node.node}`));
    const info = node.ready ? `在线 · v${node.applied}` : node.online ? "正在同步" : "离线";
    const action = node.online ? "stop" : "start";
    const button = element("button", "node-button", action === "stop" ? "停止" : "恢复");
    button.type = "button";
    button.setAttribute("aria-label", `${button.textContent}数据节点 ${node.node}`);
    button.disabled = clusterBusy;
    button.onclick = () => controlNode(node.node, action);
    row.append(label, element("span", "node-data", info), button);

    const grid = element("div", "shard-copies");
    const copies = [0, 1].map((shard) => {
      const replica = shard !== node.shard;
      const serves = routes.some((route) => route.node === node.node && route.shard === shard);
      const state = !node.online ? "offline" : !node.ready ? "sync"
        : serves ? (replica ? "takeover" : "active") : replica ? "standby" : "ready";
      const copy = element("div", "shard-copy");
      copy.dataset.state = state;
      copy.dataset.shard = shard;
      const count = node[replica ? "replica" : "primary"];
      const countLabel = Number.isInteger(count) && node.ready ? ` · ${count.toLocaleString("zh-CN")} 条` : "";
      copy.append(element("strong", "", `分片 ${shard} · ${replica ? "副本" : "主分片"}`),
        element("span", "", copyLabels[state] + countLabel));
      grid.append(copy);
      return { shard, state };
    });
    group.dataset.node = node.node;
    group.append(row, grid);
    pane.append(group);
    return { id: node.node, health: node.ready ? "active" : node.online ? "sync" : "offline", copies };
  });
  topology?.update(topologyNodes, routes);
}

async function refreshCluster() {
  const request = ++clusterRequest;
  const badge = byId("header-status");
  try {
    const state = await api("/api/status");
    if (request !== clusterRequest) return;
    clusterState = state;
    const up = state.nodes.filter((node) => node.ready).length;
    badge.dataset.online = up === 2;
    badge.replaceChildren(document.createElement("i"), document.createTextNode(`${up}/2 数据节点可读`));
    byId("revision").textContent = `提交版本 ${state.revision}`;
    showCluster();
  } catch (error) {
    if (request !== clusterRequest) return;
    clusterState = null;
    badge.textContent = "协调节点未连接";
    badge.dataset.online = "false";
    byId("revision").textContent = "状态未知";
    const pane = byId("node-list");
    delete pane.dataset.signature;
    pane.replaceChildren(element("p", "route-note", "暂时无法读取集群状态。"));
    topology?.update([], []);
  }
}

async function controlNode(number, action) {
  if (clusterBusy) return;
  clusterBusy = true;
  byId("node-list").querySelectorAll(".node-button").forEach((button) => { button.disabled = true; });
  const note = byId("node-message");
  note.textContent = action === "stop" ? "正在停止节点…" : "正在恢复节点…";
  try {
    await api(`/api/nodes/${number}/${action}`, {});
    await new Promise((resolve) => setTimeout(resolve, 320));
    note.textContent = `已提交${action === "stop" ? "停机" : "恢复"}操作。`;
    await refreshCluster();
    // 保留原问题，重查一次才能在同一查询上看到新路由。
    if (lastSearch) await search(lastSearch);
  } catch (error) {
    note.textContent = error.message;
  } finally {
    clusterBusy = false;
    delete byId("node-list").dataset.signature;
    await refreshCluster();
  }
}

async function loadCatalog() {
  try {
    const path = "/api/papers/catalog";
    let catalog = await api(path);
    for (let i = 0; !catalog.count && i < 10; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 500));
      catalog = await api(path);
    }
    const years = catalog.years;
    byId("collection").textContent = years.length
      ? `CCF-A 论文库 · ${catalog.count.toLocaleString("zh-CN")} 篇 · ${years.at(-1)}–${years[0]}`
      : "CCF-A 论文库 · 同步中";
    for (const [id, values] of Object.entries({
      venue: Object.keys(catalog.venues), year: years, field: catalog.fields
    })) {
      const select = byId(id);
      const previous = select.value;
      select.options.length = 1;
      for (const opt of values) {
        const entry = element("option", "", opt);
        entry.value = opt;
        select.append(entry);
      }
      if (values.some((value) => String(value) === previous)) select.value = previous;
    }
  } catch (error) {
    message(error.message, true);
  }
}

async function loadBench() {
  try {
    const bench = await api("/api/papers/benchmark");
    const tbl = document.createElement("table");
    const header = tbl.createTHead().insertRow();
    for (const text of ["模式", "Recall@5", "P95"]) {
      const cell = element("th", "", text);
      cell.scope = "col";
      header.append(cell);
    }
    const body = tbl.createTBody();
    for (const item of bench.retrieval) {
      const row = body.insertRow();
      for (const value of [item.label, `${(item.recall * 100).toFixed(1)}%`, `${item.p95_ms.toFixed(2)} ms`]) {
        row.insertCell().textContent = value;
      }
    }
    byId("bench-table").append(tbl);
    const params = bench.concurrency.map((row) => `${row.clients} 客户端 ${row.qps.toFixed(0)} QPS`);
    byId("bench-table").append(element("p", "route-note", params.join(" · ")));
    byId("bench-note").textContent = `论文检索 · ${bench.corpus_size} 篇 · ${bench.query_count} 条查询 × ${bench.repeats} 轮`;
    byId("metrics").hidden = false;
  } catch (error) {
    // 刚安装时可能还没有生成实验记录，实时检索页面仍可用。
  }
}

byId("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const query = queryInput.value.trim();
  if (query.length < 2) {
    message("请至少输入两个字符。", true);
    queryInput.focus();
    return;
  }
  const filters = {};
  for (const key of ["venue", "year", "field"]) {
    const value = byId(key).value;
    if (value) filters[key] = key === "year" ? Number(value) : value;
  }
  const mode = byId("mode").value;
  search({ query, filters, mode, nprobe: Number(byId("nprobe").value), verify: true, include_excerpts: true });
});

document.querySelectorAll("[data-query]").forEach((button) => {
  button.onclick = () => {
    queryInput.value = button.dataset.query;
    byId("search-form").requestSubmit();
  };
});
byId("mode").onchange = () => { byId("probe-label").hidden = byId("mode").value !== "ivf"; };

loadCatalog();
refreshCluster();
import("/topology.js").then(({ mountTopology }) => {
  topology = mountTopology(byId("cluster-topology"));
  delete byId("node-list").dataset.signature;
  showCluster();
}).catch(() => {
  // 浏览器无法启用 WebGL 时，仍可用下面的分片状态和启停按钮。
});
loadBench();
setInterval(() => { if (!clusterBusy) refreshCluster(); }, 2500);
