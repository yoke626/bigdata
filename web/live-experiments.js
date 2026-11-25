"use strict";

const experimentControls = [...el("experiment-form").querySelectorAll("button, input")];
const experimentNames = {concurrency: "并发性能对比", shards: "奇偶与哈希分片对比", ivf: "精确与 IVF 对比"};

function liveReport(result) {
  const title = "现场结果 · " + experimentNames[result.kind];
  const columns = ["方案", "成功数", "Recall@" + result.k, "P50", "P95", "吞吐量", "平均扫描量"];
  const shardComparison = result.kind === "shards";
  if (shardComparison) columns.push("实际分片 0 / 1", "全偶 ID 模拟", "快照");
  const milliseconds = value => value === null ? "—" : value.toFixed(1) + " ms";
  const rows = result.rows.map(row => {
    const values = [row.label, row.ok + " / " + row.total,
      row.recall === null ? "—" : (row.recall * 100).toFixed(1) + "%", milliseconds(row.p50_ms),
      milliseconds(row.p95_ms), row.qps.toFixed(2) + " 次/秒", row.scanned === null ? "—" : format.format(Math.round(row.scanned))];
    if (shardComparison) {
      const counts = list => list.map(value => format.format(value)).join(" / ");
      values.push(counts(row.counts), counts(row.simulated), "v" + row.revision);
    }
    return values;
  });
  const context = [format.format(result.records) + " 条快讯", metricLabel(result.metric), "Top-" + result.k,
    result.queries + " 个固定种子样本 × " + result.repeats + " 轮", "预热后测量", "单机暴力检索为召回率基准"];
  if (shardComparison) context.push("全偶 ID 一栏只模拟记录分配");
  else context.push("快照 v" + result.rows[0].revision);
  const section = tag("section", "live-experiment");
  section.id = "live-experiment-" + result.kind;
  section.append(tag("h3", "", title), tag("p", "meta", context.join(" · ")), experimentTable({title, columns, rows}));
  const previous = el(section.id);
  if (previous) previous.replaceWith(section);
  else el("live-experiment-results").append(section);
}

async function runLiveExperiment(kind) {
  if (!el("experiment-form").reportValidity()) return;
  for (const control of experimentControls) control.disabled = true;
  message("experiment-progress", "正在准备「" + experimentNames[kind] + "」…");
  try {
    const parameters = {kind, k: topK(), metric: el("search-metric").value,
      queries: el("experiment-queries").valueAsNumber, repeats: el("experiment-repeats").valueAsNumber};
    if (kind === "concurrency") {
      const values = el("experiment-clients").value.trim().split(/[,，\s]+/).filter(Boolean);
      if (!values.every(value => /^[1-8]$/.test(value))) throw new Error("并发档位请输入 1–8 的整数，用逗号分隔。");
      parameters.clients = values.map(Number);
    }
    const {id} = await api("/api/news/experiments", parameters);
    const deadline = performance.now() + 140000;
    while (performance.now() < deadline) {
      const job = await api("/api/news/experiments/" + id);
      if (job.state === "error") throw new Error(job.error);
      if (job.state === "done") {
        liveReport(job.result);
        message("experiment-progress", experimentNames[kind] + "完成 · " + job.total + " 次现场请求");
        return;
      }
      if (job.total) message("experiment-progress", "正在运行「" + experimentNames[kind] + "」 · " + job.done + " / " + job.total);
      await new Promise(resolve => setTimeout(resolve, 500));
    }
    throw new Error("等待实验结果超时，请减少样本数或重复轮次。");
  } catch (error) {
    message("experiment-progress", error.message, true);
  } finally {
    for (const control of experimentControls) control.disabled = false;
  }
}

el("experiment-form").addEventListener("submit", event => event.preventDefault());
for (const button of el("experiment-form").querySelectorAll("[data-experiment]")) {
  button.addEventListener("click", () => runLiveExperiment(button.dataset.experiment));
}
