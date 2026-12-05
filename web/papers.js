"use strict";

const byId = (name) => document.getElementById(name);
const queryInput = byId("query");
// 保存当前检索的种类，以及需要在节点切换后重新执行的查询。
let searchBusy = false;
let clusterBusy = false;
let lastSearch = null;
let collection = "paper";

const views = {
  paper: {
    path: "papers", title: "从问题出发，找到论文",
    intro: "用中文或英文描述研究问题，检索相关论文的标题与摘要。",
    submit: "搜索论文", noun: "论文",
    placeholder: "例如，参数高效微调（PEFT、LoRA）怎样降低训练开销？",
    examples: [
      ["大模型微调", "参数高效微调 PEFT、LoRA 和 adapters 怎样降低大语言模型的训练开销？"],
      ["扩散模型", "Which papers use diffusion models for image or video generation?"],
      ["向量索引", "How do vector indexes handle continuous updates and filtered queries?"]
    ],
  },
  figure: {
    path: "figures", title: "找到论文里的实验图表",
    intro: "用图注和实验说明做检索，点开原图、原表或对应的 PDF 页。",
    submit: "搜索图表", noun: "实验图表",
    placeholder: "例如，向量索引持续写入时，查询延迟如何变化？",
    examples: [
      ["SSD 向量索引", "SSD 向量索引持续写入时的查询延迟，OdinANN 在 SIFT100M 上的表现"],
      ["H100 性能", "FlashAttention-3 在 H100 上的 FP16 BF16 前向速度与序列长度"],
      ["记忆消融", "Memory-R1 消融实验：移除 Memory Manager 和 Answer Agent 的影响"]
    ],
  },
};

function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

async function api(path, body, signal) {
  // 带参数的操作使用 POST，读取状态和筛选目录使用 GET。
  const opts = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
  };
  const response = await fetch(path, { ...opts, signal });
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
  byId("query-expansion").hidden = true;
  byId("ranking-note").hidden = true;
  byId("results").replaceChildren();
  byId("routes").replaceChildren();
  byId("route-empty").hidden = false;
  byId("recall").textContent = "";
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

function highlightText(node, text, excerpt) {
  const start = excerpt ? text.indexOf(excerpt) : -1;
  if (start < 0) {
    node.textContent = text;
  } else {
    node.replaceChildren(text.slice(0, start), element("mark", "passage-mark", excerpt),
      text.slice(start + excerpt.length));
  }
  return node;
}

function highlightPreview(highlight) {
  const sources = { title: "标题", abstract: "摘要", caption: "图表说明", context: "实验说明" };
  const preview = element("div", "passage-preview");
  preview.append(element("span", "passage-label", `相关原文 · ${sources[highlight.source]}`),
    element("span", "passage-score", `片段相似度 ${highlight.similarity.toFixed(3)}`));
  const excerpt = element("p", "passage-excerpt");
  excerpt.append(element("mark", "passage-mark", highlight.text));
  preview.append(excerpt);
  if (/[a-z]{2,}/i.test(highlight.text) && !/\p{Script=Han}/u.test(highlight.text)) {
    const translation = element("p", "passage-translation");
    translation.lang = "zh-CN";
    const text = element("span", "passage-translation-text", "正在翻译…");
    text.dataset.source = highlight.text;
    const label = element("span", "passage-translation-label", "中文译文");
    label.title = "机器翻译";
    translation.append(label, text);
    preview.append(translation);
  }
  return preview;
}

async function loadTranslations(list) {
  const lines = Array.from(list.querySelectorAll(".passage-translation-text"));
  if (!lines.length) return;
  try {
    const { translations } = await api("/api/papers/translate",
      { texts: lines.map((line) => line.dataset.source) }, AbortSignal.timeout(20000));
    for (const [index, line] of lines.entries()) {
      line.textContent = translations[index] || "译文暂不可用";
    }
  } catch (error) {
    for (const line of lines) {
      line.textContent = "译文暂不可用";
      line.title = error.message;
    }
  }
}

function resultSource(source) {
  const role = source.replica ? "副本接管" : "主副本";
  const label = element("span", "result-source", `数据节点 ${source.node} · 分片 ${source.shard} · ${role}`);
  label.dataset.replica = String(source.replica);
  return label;
}

function figureCard(figure, distance, highlight, source) {
  const article = element("article", "paper figure-card");
  const label = `${figure.figure_type === "table" ? "表" : "图"} ${figure.number}`;
  const head = element("div", "paper-head");
  head.append(element("span", "venue", label), element("span", "", `PDF 第 ${figure.page} 页`),
    element("span", "", `${figure.venue} · ${figure.year}`),
    element("span", "", `整体相似度 ${(1 - distance).toFixed(3)}`));
  if (source) head.append(resultSource(source));
  const title = element("h3", "paper-title");
  title.append(externalLink(figure.title, figure.url));
  article.append(head, title);
  const actions = element("div", "figure-actions");
  if (typeof figure.image === "string" && /^[a-z0-9-]+\.png$/.test(figure.image)) {
    const url = `/figures/${figure.image}`;
    const preview = element("a", "figure-preview");
    preview.href = url;
    preview.target = "_blank";
    preview.rel = "noopener";
    preview.setAttribute("aria-label", `打开${label}的原始裁图`);
    const img = document.createElement("img");
    img.alt = `${label}，${figure.title}`;
    img.loading = "lazy";
    img.src = url;
    preview.append(img);
    article.append(preview);
    const original = element("a", "", `${figure.figure_type === "table" ? "查看原表" : "查看原图"} ↗`);
    original.href = url;
    original.target = "_blank";
    original.rel = "noopener";
    actions.append(original);
  }
  actions.append(externalLink(`跳到 PDF 第 ${figure.page} 页 ↗`, figure.pdf_url));
  const context = element("details", "figure-context");
  context.append(element("summary", "", `查看实验说明 · PDF 第 ${figure.context_page} 页`),
    highlightText(element("p"), figure.context || "", highlight?.source === "context" ? highlight.text : null));
  if (highlight) article.append(highlightPreview(highlight));
  article.append(highlightText(element("p", "figure-caption"), figure.caption || "",
    highlight?.source === "caption" ? highlight.text : null), actions, context);
  return article;
}

function showResult(result, sent) {
  const list = byId("results");
  list.replaceChildren();
  const highlightTime = result.highlight_ms == null ? "" : ` · 高亮 ${result.highlight_ms} ms`;
  byId("timing").textContent = `${result.rows.length} 条 · 检索 ${result.search_ms} ms · 编码 ${result.encoding_ms} ms${highlightTime}`;
  const expansion = byId("query-expansion");
  expansion.hidden = !result.query_expansion;
  if (result.query_expansion) {
    const { input, encoded } = result.query_expansion;
    const english = element("span", "", encoded);
    english.lang = "en";
    expansion.replaceChildren(element("strong", "", `查询扩展 · ${input}`), " → ", english);
  }
  const note = byId("ranking-note");
  const indexedText = sent.collection === "figure" ? "图表说明、实验说明与论文标题" : "论文标题与摘要";
  note.textContent = `排序使用${indexedText}的整体向量。高亮片段在检索后单独评分，供你核对原文。`;
  note.hidden = !result.rows.some((row) => row.highlight);
  if (!result.rows.length) message(`没有符合条件的${views[sent.collection].noun}。可以放宽筛选条件。`);
  for (const { metadata: paper, distance, highlight, source } of result.rows) {
    if (sent.collection === "figure") {
      list.append(figureCard(paper, distance, highlight, source));
      continue;
    }
    const article = element("article", "paper");
    const head = element("div", "paper-head");
    head.append(element("span", "venue", paper.venue || "论文"),
      element("span", "", paper.year),
      element("span", "", paper.field),
      element("span", "", `OpenAlex 被引 ${paper.cited_by ?? "—"}`),
      element("span", "", `整体相似度 ${(1 - distance).toFixed(3)}`));
    if (source) head.append(resultSource(source));
    if (paper.citations_as_of) head.title = `引文统计日期 ${paper.citations_as_of}`;
    const title = element("h3", "paper-title");
    title.append(externalLink(paper.title || "未命名论文", paper.url));
    const authors = Array.isArray(paper.authors) ? paper.authors : [];
    const names = authors.slice(0, 6).join(" · ") + (authors.length > 6 ? " 等" : "");
    const abstract = document.createElement("details");
    abstract.append(element("summary", "", "查看摘要"), highlightText(element("p"),
      paper.abstract || "暂无摘要", highlight?.source === "abstract" ? highlight.text : null));
    article.append(head, title, element("p", "authors", names));
    if (highlight) article.append(highlightPreview(highlight));
    article.append(abstract);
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
  void loadTranslations(list);
}

async function search(sent) {
  if (searchBusy) return;
  searchBusy = true;
  byId("submit").disabled = true;
  byId("submit").textContent = "检索中…";
  message("正在检索两个分片并定位相关原文…");
  clearResults();
  try {
    const { collection: type, ...body } = sent;
    const result = await api(`/api/${views[type].path}/search`, body);
    // 如果用户已切到另一类检索，就丢弃这次迟到的结果。
    if (type !== collection) return;
    lastSearch = sent;
    message("");
    showResult(result, sent);
  } catch (error) {
    if (sent.collection === collection) message(error.message, true);
  } finally {
    byId("submit").disabled = false;
    submitLabel();
    searchBusy = false;
  }
}

async function refreshCluster() {
  try {
    const state = await api("/api/status");
    const up = state.nodes.filter((node) => node.ready).length;
    const badge = byId("header-status");
    badge.dataset.online = up === 2;
    badge.replaceChildren(document.createElement("i"), document.createTextNode(`${up}/2 数据节点可读`));
    byId("revision").textContent = `提交版本 ${state.revision}`;
    const pane = byId("node-list");
    const signature = JSON.stringify([state.port, state.nodes, clusterBusy, collection]);
    if (pane.dataset.signature === signature) return;
    pane.dataset.signature = signature;
    pane.replaceChildren();
    const coordinator = element("div", "node-line");
    coordinator.append(element("strong", "", "协调节点"), element("span", "node-data", `:${state.port} · 在线`));
    pane.append(coordinator);
    for (const stateNode of state.nodes) {
      const row = element("div", "node-line");
      const label = element("div", "node-info");
      label.append(element("span", stateNode.ready ? "dot online" : "dot"),
        element("strong", "", `数据节点 ${stateNode.node}`));
      const count = collection === "figure" ? stateNode.figure_primary : stateNode.primary;
      const info = stateNode.ready ? `分片 ${stateNode.shard} · ${count ?? 0} 主记录` : (stateNode.online ? "正在同步" : "离线");
      const action = stateNode.online ? "stop" : "start";
      const button = element("button", "node-button", action === "stop" ? "停止" : "恢复");
      button.type = "button";
      button.setAttribute("aria-label", `${button.textContent}数据节点 ${stateNode.node}`);
      button.disabled = clusterBusy;
      button.onclick = () => controlNode(stateNode.node, action);
      row.append(label, element("span", "node-data", info), button);
      pane.append(row);
    }
  } catch (error) {
    byId("header-status").textContent = "协调节点未连接";
    byId("header-status").dataset.online = "false";
  }
}

async function controlNode(number, action) {
  if (clusterBusy) return;
  clusterBusy = true;
  document.querySelectorAll(".node-button").forEach((button) => { button.disabled = true; });
  const note = byId("node-message");
  note.textContent = action === "stop" ? "正在停止节点…" : "正在恢复节点…";
  try {
    await api(`/api/nodes/${number}/${action}`, {});
    await new Promise((resolve) => setTimeout(resolve, 320));
    note.textContent = `已提交${action === "stop" ? "停机" : "恢复"}操作。`;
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

async function loadCatalog(type) {
  try {
    const path = `/api/${views[type].path}/catalog`;
    let catalog = await api(path);
    for (let i = 0; !catalog.count && i < 10 && type === collection; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 500));
      catalog = await api(path);
    }
    if (type !== collection) return;
    const years = catalog.years;
    if (type === "figure") {
      byId("collection").textContent = catalog.count ? `实验图表库 · ${catalog.count} 项 · ${catalog.source_count} 篇论文` : "实验图表库 · 暂无图表";
    } else {
      byId("collection").textContent = years.length ? `CCF-A 论文库 · ${catalog.count.toLocaleString("zh-CN")} 篇 · ${years.at(-1)}–${years[0]}` : "CCF-A 论文库 · 同步中";
    }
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
    if (type === collection) message(error.message, true);
  }
}

function submitLabel() {
  byId("submit").textContent = `${views[collection].submit} ↗`;
}

function showCollection(type) {
  collection = type;
  const view = views[type];
  byId("hero-title").textContent = view.title;
  byId("intro").textContent = view.intro;
  byId("collection").textContent = type === "figure" ? "实验图表库" : "CCF-A 论文库";
  queryInput.placeholder = view.placeholder;
  submitLabel();
  byId("results-heading").textContent = type === "figure" ? "图表检索结果" : "检索结果";
  byId("figure-type-label").hidden = type !== "figure";
  byId("figure_type").value = "";
  clearResults();
  lastSearch = null;
  message(`输入一个问题，查看最相似的 5 ${type === "figure" ? "项实验图表" : "篇论文"}。`);
  for (const id of ["year", "venue", "field"]) {
    const select = byId(id);
    select.options.length = 1;
  }
  for (const item of document.querySelectorAll("[data-collection]")) {
    if (item.tagName === "BUTTON") item.setAttribute("aria-pressed", String(item.dataset.collection === type));
    else if (item.dataset.collection === type) item.setAttribute("aria-current", "true");
    else item.removeAttribute("aria-current");
  }
  const buttons = Array.from(document.querySelectorAll("[data-query]"));
  view.examples.forEach(([label, text], i) => {
    buttons[i].textContent = label;
    buttons[i].dataset.query = text;
  });
  loadCatalog(type);
  refreshCluster();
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
  const keys = collection === "figure" ? ["venue", "year", "field", "figure_type"] : ["venue", "year", "field"];
  for (const key of keys) {
    const value = byId(key).value;
    if (value) filters[key] = key === "year" ? Number(value) : value;
  }
  const mode = byId("mode").value;
  search({ collection, query, filters, mode, nprobe: Number(byId("nprobe").value), verify: true, highlight: true });
});

document.querySelectorAll("[data-query]").forEach((button) => {
  button.onclick = () => {
    queryInput.value = button.dataset.query;
    byId("search-form").requestSubmit();
  };
});
byId("mode").onchange = () => { byId("probe-label").hidden = byId("mode").value !== "ivf"; };

document.querySelectorAll("[data-collection]").forEach((button) => {
  button.onclick = (event) => {
    event.preventDefault();
    const type = button.dataset.collection;
    if (type !== collection) {
      history.pushState(null, "", type === "figure" ? "#figures" : "#search");
      showCollection(type);
    }
    if (button.tagName === "A") byId("search").scrollIntoView();
  };
});
window.addEventListener("hashchange", () => {
  if (!["#search", "#figures", ""].includes(location.hash)) return;
  const type = location.hash === "#figures" ? "figure" : "paper";
  if (type !== collection) showCollection(type);
});
showCollection(location.hash === "#figures" ? "figure" : "paper");
loadBench();
setInterval(() => { if (!clusterBusy) refreshCluster(); }, 2500);
