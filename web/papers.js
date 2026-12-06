"use strict";

const byId = (name) => document.getElementById(name);
const queryInput = byId("query");
// 保存当前检索的种类，以及需要在节点切换后重新执行的查询。
let searchBusy = false;
let clusterBusy = false;
let probeBusy = false;
let lastSearch = null;
let retrySearch = null;
let queuedSearch = null;
let pendingTranslations = [];
let translationWork = null;
let collection = "paper";
let clusterState = null;
let clusterStatusKnown = false;
let latestRoute = null;
let clusterRequest = 0;
let topology = null;
let catalogRevision = null;
let catalogRequest = 0;
let catalogLoading = false;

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

function setRetrySearch(sent = null) {
  retrySearch = sent;
  byId("retry-search").hidden = sent === null;
}

function clearResults() {
  setRetrySearch();
  pendingTranslations = [];
  byId("timing").textContent = "";
  byId("query-expansion").hidden = true;
  byId("ranking-note").hidden = true;
  byId("results").replaceChildren();
  byId("routes").replaceChildren();
  byId("route-empty").hidden = false;
  byId("probe-summary").hidden = true;
  byId("probe-panel").hidden = true;
  byId("probe-status").textContent = "对同一问题逐档预热并重复测量。";
  byId("probe-results").replaceChildren();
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

function highlightText(node, text, highlight) {
  const excerpt = highlight?.text;
  // 服务端给出 Unicode 字符偏移，先换算成 JavaScript 的字符串位置。
  const offset = Number.isInteger(highlight?.start) ? Array.from(text).slice(0, highlight.start).join("").length : -1;
  const start = !excerpt ? -1 : offset >= 0 && text.startsWith(excerpt, offset) ? offset : text.indexOf(excerpt);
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
  let location = sources[highlight.source];
  if (highlight.source !== "title" && highlight.first_sentence != null) {
    const range = highlight.first_sentence === highlight.last_sentence
      ? highlight.first_sentence : `${highlight.first_sentence}–${highlight.last_sentence}`;
    location += `第 ${range} 句`;
  }
  preview.append(element("span", "passage-label", `相关原文 · ${location}`),
    element("span", "passage-score", `片段相似度 ${highlight.similarity.toFixed(3)}`));
  const excerpt = element("p", "passage-excerpt");
  excerpt.append(element("mark", "passage-mark", highlight.text));
  if (highlight.truncated) excerpt.append("…");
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

function loadTranslations(list) {
  pendingTranslations = Array.from(list.querySelectorAll(".passage-translation-text"))
    .filter((line) => line.textContent === "正在翻译…");
  startTranslations();
}

function startTranslations() {
  if (translationWork || probeBusy || !pendingTranslations.length) return;
  translationWork = translatePending().finally(() => {
    translationWork = null;
    startTranslations();
  });
}

async function translatePending() {
  // 同一页面只发一个翻译请求。快速切换查询时，尚未发出的旧译文会被新结果替换。
  while (pendingTranslations.length && !probeBusy) {
    const lines = pendingTranslations;
    pendingTranslations = [];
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
    highlightText(element("p"), figure.context || "", highlight?.source === "context" ? highlight : null));
  if (highlight) article.append(highlightPreview(highlight));
  article.append(highlightText(element("p", "figure-caption"), figure.caption || "",
    highlight?.source === "caption" ? highlight : null), actions, context);
  return article;
}

function showResult(result, sent) {
  const list = byId("results");
  list.replaceChildren();
  const highlightTime = result.highlight_ms == null ? "" : ` · 高亮 ${result.highlight_ms} ms`;
  byId("timing").textContent = `${result.rows.length} 条 · 本次检索 ${result.search_ms} ms · 编码 ${result.encoding_ms} ms${highlightTime}`;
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
    const preprint = paper.venue_type === "preprint";
    head.append(element("span", "venue", preprint ? "arXiv 预印本" : (paper.venue || "论文")),
      element("span", "", paper.year),
      element("span", "", paper.field));
    if (!preprint && paper.venue_type !== "manual") head.append(element("span", "", `OpenAlex 被引 ${paper.cited_by ?? "—"}`));
    head.append(element("span", "", `整体相似度 ${(1 - distance).toFixed(3)}`));
    if (source) head.append(resultSource(source));
    if (paper.citations_as_of) head.title = `引文统计日期 ${paper.citations_as_of}`;
    const title = element("h3", "paper-title");
    title.append(externalLink(paper.title || "未命名论文", paper.url));
    const authors = Array.isArray(paper.authors) ? paper.authors : [];
    const names = authors.slice(0, 6).join(" · ") + (authors.length > 6 ? " 等" : "");
    const abstract = document.createElement("details");
    abstract.append(element("summary", "", "查看摘要"), highlightText(element("p"),
      paper.abstract || "暂无摘要", highlight?.source === "abstract" ? highlight : null));
    article.append(head, title, element("p", "authors", names));
    if (highlight) article.append(highlightPreview(highlight));
    article.append(abstract);
    list.append(article);
  }
  const routes = byId("routes");
  routes.replaceChildren();
  byId("route-empty").hidden = true;
  const probeSummary = byId("probe-summary");
  probeSummary.hidden = result.mode !== "ivf";
  byId("probe-panel").hidden = !["exact", "ivf"].includes(result.mode) || result.rows.length === 0;
  if (!probeSummary.hidden) {
    const scanned = result.routes.reduce((sum, route) => sum + route.scanned, 0);
    probeSummary.textContent = `设定每分片 ${result.nprobe} 簇 · 合计扫描 ${scanned.toLocaleString("zh-CN")} 个向量`;
  }
  for (const route of result.routes) {
    const row = element("div", "route-line");
    const name = `分片 ${route.shard} · 节点 ${route.node}${route.replica ? "（副本）" : ""}`;
    const probes = sent.mode === "ivf" ? ` · 探测 ${route.probed}/${route.clusters} 簇` : "";
    const stats = `扫描 ${route.scanned}/${route.total} · 候选 ${route.candidates}${probes}${route.full_scan ? " · 全量矩阵计算" : ""}`;
    row.append(element("span", route.replica ? "replica" : "", name), element("span", "", stats));
    routes.append(row);
  }
  const verify = result.verification;
  byId("recall").textContent = verify?.recall == null ? "" : `Recall@5 ${(100 * verify.recall).toFixed(0)}%`;
  byId("results").dataset.revision = result.revision;
  latestRoute = { revision: result.revision, routes: result.routes };
  showCluster();
  loadTranslations(list);
}

async function search(sent) {
  if (searchBusy || probeBusy) return;
  if (waitingForWarmup()) {
    queuedSearch = sent;
    setRetrySearch();
    message("查询已提交，预热完成后会自动开始搜索。");
    return;
  }
  searchBusy = true;
  setSearchControlsDisabled(true);
  setRetrySearch();
  pendingTranslations = [];
  byId("probe-panel").hidden = true;
  byId("submit").textContent = "检索中…";
  message(lastSearch ? "正在检索新结果，下方暂时显示上一次结果。" : "正在检索两个分片，首次 IVF 查询可能需要建索引…");
  try {
    const { collection: type, ...body } = sent;
    const result = await api(`/api/${views[type].path}/search`, body, AbortSignal.timeout(45000));
    // 如果用户已切到另一类检索，就丢弃这次迟到的结果。
    if (type !== collection) return;
    clearResults();
    lastSearch = sent;
    message("");
    showResult(result, sent);
  } catch (error) {
    if (sent.collection === collection) {
      const detail = error.name === "TimeoutError" ? "等待协调节点响应超时" : error.message;
      const previous = lastSearch ? "。下方保留上一次成功的结果" : "";
      message(`本次查询未完成 · ${detail}${previous}`, true);
      setRetrySearch(sent);
    }
  } finally {
    setSearchControlsDisabled(false);
    submitLabel();
    searchBusy = false;
  }
}

function setSearchControlsDisabled(disabled) {
  for (const id of ["submit", "mode", "nprobe"]) byId(id).disabled = disabled;
}

function requeryAfterOptionChange() {
  const previous = queuedSearch || retrySearch || lastSearch;
  if (previous?.collection === collection && previous.query === queryInput.value.trim()) {
    byId("search-form").requestSubmit();
  }
}

function waitingForWarmup() {
  return !clusterStatusKnown || ["waiting", "model", "index"].includes(clusterState?.warmup?.state);
}

function showWarmup() {
  const notes = {
    waiting: "等待数据同步，完成后将预热检索。",
    model: "正在加载文本模型，可以先提交查询。",
    index: "正在加载数据快照和建立 IVF 索引，可以先提交查询。",
    deferred: "部分节点尚未同步，预热暂缓。",
    incomplete: "预热未完成，首次查询可能需要更长时间。",
  };
  const note = notes[clusterState?.warmup?.state] || "";
  byId("warmup-status").hidden = !note;
  byId("warmup-status").textContent = note;
  if (queuedSearch && !waitingForWarmup()) {
    const sent = queuedSearch;
    queuedSearch = null;
    if (sent.collection === collection && sent.query === queryInput.value.trim()) {
      void search(sent);
    } else {
      message(lastSearch ? "" : "可以开始搜索。");
    }
  }
}

function renderProbeComparison(report) {
  const table = element("table", "probe-table");
  const header = table.createTHead().insertRow();
  const columns = [["检索方式"], ["候选距离数"], ["分片计算 P50", "μs"], ["协调端 P50", "ms"],
    [`Recall@${report.k}`], ["吞吐量", "次/秒"]];
  for (const [label, unit] of columns) {
    const cell = element("th", "", label);
    cell.scope = "col";
    if (unit) cell.append(element("small", "", unit));
    header.append(cell);
  }
  const body = table.createTBody();
  const maximum = Math.max(1, ...report.measurements.map((measurement) => measurement.compute_p50_us));
  for (const measurement of report.measurements) {
    const { nprobe, scanned, compute_p50_us: compute, search_p50_ms: elapsed, search_p95_ms: tail,
      recall, search_samples_ms: samples = [] } = measurement;
    const row = body.insertRow();
    const mode = row.insertCell();
    mode.textContent = nprobe == null ? "精确" : `IVF ${nprobe} 簇`;
    if (nprobe != null) {
      mode.title = (measurement.shards || []).filter((shard) => Number.isInteger(shard.probed))
        .map((shard) => `分片 ${shard.shard} 实际访问 ${shard.probed} 簇`).join("，");
    }
    const distances = row.insertCell();
    distances.textContent = scanned.toLocaleString("zh-CN");
    distances.title = (measurement.shards || []).map((shard) => `分片 ${shard.shard} 计算 ${shard.scanned} 个候选距离`).join("，");
    const amount = element("div", "probe-amount", compute.toFixed(1));
    const track = element("span", "probe-track");
    track.setAttribute("aria-hidden", "true");
    const bar = element("span", "probe-bar");
    bar.style.width = `${100 * compute / maximum}%`;
    track.append(bar);
    amount.append(track);
    row.insertCell().append(amount);
    const coordinatorTime = row.insertCell();
    coordinatorTime.textContent = elapsed.toFixed(2);
    if (tail != null) coordinatorTime.append(element("small", "", `P95 ${tail.toFixed(2)}`));
    row.insertCell().textContent = recall == null ? "—" : `${(100 * recall).toFixed(0)}%`;
    const measuredMs = samples.reduce((sum, sample) => sum + sample, 0);
    row.insertCell().textContent = measuredMs > 0 ? (1000 * samples.length / measuredMs).toFixed(1) : "—";
  }
  const method = element("p", "route-note", "现场吞吐量为同一问题的串行检索次数除以各次协调端检索耗时之和，计入分片通信和结果合并。分片计算耗时为两个分片内存测量结果之和。");
  const scroll = element("div", "metric-scroll");
  scroll.append(table);
  byId("probe-results").replaceChildren(scroll, method);
}

async function compareProbes() {
  if (probeBusy || searchBusy || clusterBusy || !["exact", "ivf"].includes(lastSearch?.mode)) return;
  const sent = lastSearch;
  const status = byId("probe-status");
  probeBusy = true;
  setSearchControlsDisabled(true);
  byId("compare-probes").disabled = true;
  showCluster();
  byId("probe-results").replaceChildren();
  status.textContent = "正在预热并重复测量…";
  try {
    await translationWork;
    const report = await api(`/api/${views[sent.collection].path}/compare-probes`, {
      query: sent.query, filters: sent.filters,
    }, AbortSignal.timeout(35000));
    if (lastSearch !== sent) return;
    renderProbeComparison(report);
    status.textContent = `「${report.query}」 · 快照 v${report.revision} · 协调端每档 ${report.repeats} 次 · 每分片 ${report.batch_rounds} 组 × ${report.batch_size} 次`;
  } catch (error) {
    if (lastSearch === sent) status.textContent = error.message;
  } finally {
    probeBusy = false;
    setSearchControlsDisabled(false);
    byId("compare-probes").disabled = false;
    showCluster();
    startTranslations();
  }
}

const copyLabels = {
  ready: "就绪", standby: "待命", active: "本次读取", takeover: "接管读取", sync: "正在同步", offline: "不可用",
};

function cpuLabel(resources) {
  const limits = [];
  if (resources?.cpu_affinity?.length) limits.push(`${resources.cpu_affinity.length} 逻辑核`);
  if (resources?.compute_threads) limits.push(`${resources.compute_threads} 计算线程`);
  return limits.length ? ` · ${limits.join(" · ")}` : "";
}

function showCluster() {
  if (!clusterState) return;
  const { port, revision, nodes, resources } = clusterState;
  // 只把成功查询实际返回的路由连到当前仍可读的分片副本。
  const routes = latestRoute?.revision === revision
    ? latestRoute.routes.filter((route) => nodes.some((node) => node.node === route.node && node.ready))
    : [];
  const pane = byId("node-list");
  const signature = JSON.stringify([port, nodes, resources, clusterBusy, probeBusy, collection, routes]);
  if (pane.dataset.signature === signature) return;
  pane.dataset.signature = signature;
  pane.replaceChildren();
  const coordinator = element("div", "node-line");
  coordinator.append(element("strong", "", "协调节点"), element("span", "node-data", `:${port} · 在线${cpuLabel(resources)}`));
  pane.append(coordinator);

  const countPrefix = collection === "figure" ? "figure_" : "";
  const topologyNodes = nodes.map((node) => {
    const group = element("div", "node-group");
    const row = element("div", "node-line");
    const label = element("div", "node-info");
    label.append(element("span", node.ready ? "dot online" : "dot"),
      element("strong", "", `数据节点 ${node.node}`));
    const info = node.ready ? `在线 · v${node.applied}${cpuLabel(node.resources)}` : node.online ? "正在同步" : "离线";
    const action = node.online ? "stop" : "start";
    const button = element("button", "node-button", action === "stop" ? "停止" : "恢复");
    button.type = "button";
    button.setAttribute("aria-label", `${button.textContent}数据节点 ${node.node}`);
    button.disabled = clusterBusy || probeBusy;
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
      const count = node[countPrefix + (replica ? "replica" : "primary")];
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
    const state = await api("/api/status", undefined, AbortSignal.timeout(12000));
    if (request !== clusterRequest) return;
    clusterStatusKnown = true;
    clusterState = state;
    const up = state.nodes.filter((node) => node.ready).length;
    badge.dataset.online = up === 2;
    badge.replaceChildren(document.createElement("i"), document.createTextNode(`${up}/2 数据节点可读`));
    const pending = state.pending ? ` · ${state.pending} 批待同步` : "";
    byId("revision").textContent = `提交版本 ${state.revision}${pending}`;
    showCluster();
    showWarmup();
    if (!catalogLoading && state.revision !== catalogRevision) void loadCatalog(collection);
  } catch (error) {
    if (request !== clusterRequest) return;
    clusterStatusKnown = true;
    clusterState = null;
    badge.textContent = "协调节点未连接";
    badge.dataset.online = "false";
    byId("revision").textContent = "状态未知";
    const pane = byId("node-list");
    delete pane.dataset.signature;
    pane.replaceChildren(element("p", "route-note", "暂时无法读取集群状态。"));
    topology?.update([], []);
    showWarmup();
  }
}

async function controlNode(number, action) {
  if (clusterBusy || probeBusy) return;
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

async function loadCatalog(type) {
  const request = ++catalogRequest;
  catalogLoading = true;
  try {
    const path = `/api/${views[type].path}/catalog`;
    let catalog = await api(path);
    for (let i = 0; !catalog.count && i < 10 && request === catalogRequest; i += 1) {
      await new Promise((resolve) => setTimeout(resolve, 500));
      catalog = await api(path);
    }
    if (request !== catalogRequest || type !== collection) return;
    catalogRevision = catalog.revision;
    const years = catalog.years;
    if (type === "figure") {
      byId("collection").textContent = catalog.count ? `实验图表库 · ${catalog.count} 项 · ${catalog.source_count} 篇论文` : "实验图表库 · 暂无图表";
    } else {
      byId("collection").textContent = years.length ? `计算机论文库 · ${catalog.count.toLocaleString("zh-CN")} 篇 · ${years.at(-1)}–${years[0]}` : "计算机论文库 · 同步中";
    }
    for (const [id, values] of Object.entries({
      venue: Object.keys(catalog.venues), year: years, field: catalog.fields
    })) {
      const select = byId(id);
      const previous = select.value;
      select.options.length = 1;
      for (const opt of values) {
        const entry = element("option", "", id === "venue" && opt === "arXiv" ? "arXiv 预印本" : opt);
        entry.value = opt;
        select.append(entry);
      }
      if (values.some((value) => String(value) === previous)) select.value = previous;
    }
  } catch (error) {
    if (request === catalogRequest && type === collection) message(error.message, true);
  } finally {
    if (request === catalogRequest) catalogLoading = false;
  }
}

function submitLabel() {
  byId("submit").textContent = `${views[collection].submit} ↗`;
}

function showCollection(type) {
  collection = type;
  queuedSearch = null;
  const view = views[type];
  byId("hero-title").textContent = view.title;
  byId("intro").textContent = view.intro;
  byId("collection").textContent = type === "figure" ? "实验图表库" : "计算机论文库";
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

function benchmarkTable(caption, firstColumn, k, rows, firstValue) {
  const table = element("table", "bench-metrics");
  table.createCaption().textContent = caption;
  const header = table.createTHead().insertRow();
  for (const label of [firstColumn, `Recall@${k}`, "P50 / P95 (ms)", "吞吐量 (次/秒)"]) {
    const cell = element("th", "", label);
    cell.scope = "col";
    header.append(cell);
  }
  const body = table.createTBody();
  for (const item of rows) {
    const row = body.insertRow();
    for (const value of [firstValue(item), `${(item.recall * 100).toFixed(1)}%`,
      `${item.p50_ms.toFixed(2)} / ${item.p95_ms.toFixed(2)}`, item.qps.toFixed(1)]) {
      row.insertCell().textContent = value;
    }
  }
  return table;
}

async function loadBench() {
  try {
    const bench = await api("/api/papers/benchmark");
    byId("bench-table").replaceChildren(
      benchmarkTable("检索方式对照 · 单客户端", "模式", bench.k, bench.retrieval, (row) => row.label),
      benchmarkTable("分布式精确 · 并发对照", "并发数", bench.k, bench.concurrency, (row) => row.clients),
    );
    const version = bench.revision == null ? "" : ` · 快照 v${bench.revision}`;
    byId("bench-note").textContent = `归档测量 · ${bench.corpus_size.toLocaleString("zh-CN")} 篇${version} · ${bench.query_count} 条查询 × ${bench.repeats} 轮 · 吞吐量按成功请求数除以总用时统计`;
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
byId("mode").onchange = () => {
  byId("probe-label").hidden = byId("mode").value !== "ivf";
  requeryAfterOptionChange();
};
byId("nprobe").onchange = requeryAfterOptionChange;
byId("retry-search").onclick = () => { if (retrySearch) void search(retrySearch); };
byId("compare-probes").onclick = compareProbes;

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
import("/topology.js").then(({ mountTopology }) => {
  topology = mountTopology(byId("cluster-topology"));
  delete byId("node-list").dataset.signature;
  showCluster();
}).catch(() => {
  // 浏览器无法启用 WebGL 时，仍可用下面的分片状态和启停按钮。
});
loadBench();
setInterval(() => { if (!clusterBusy && !probeBusy) refreshCluster(); }, 2500);
