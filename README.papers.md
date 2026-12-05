# Vector Atlas · 论文检索

在本机运行的三进程分布式向量数据库。输入中英文问题，检索 1,000 篇计算机领域论文的标题和摘要，可按年份、来源和方向筛选。结果展示出处、OpenAlex 被引量、相似度和原文链接。页面右侧显示分片路由、探测簇数以及副本接管。

页面还提供 [实验图表检索](http://127.0.0.1:8310/#figures)。首批覆盖 7 篇公开论文的 34 张实验图和 20 张实验表。可按图表类型、年份与刊会筛选。在结果中点击预览可打开原图，另有论文 PDF 的定位链接。

「系统验证」里的「节点与分片」显示每个节点的主分片、副本、提交版本和记录数。可拖动三维拓扑，查询后连线指向实际服务的分片副本，结果卡片也标注实际节点和分片。停止或恢复节点后，页面会自动重查上一次查询。Three.js 随项目提供。

## 启动

在本机可以双击 `start.command`，也可以从项目目录运行以下命令。

```bash
.venv/bin/python manage.py --config paper-cluster.json start
.venv/bin/python manage.py --config paper-cluster.json status
```

打开 [论文检索页](http://127.0.0.1:8310/)。初次初始化会将论文导入两个节点，等页面显示「2/2 数据节点可读」与 1,000 篇即可。下面是几条可以直接搜索的问题。

- 参数高效微调 PEFT、LoRA 和 adapters 怎样降低大语言模型的训练开销？
- How can a model learn from its own generated answers via self-distillation?（可选 ICML）
- 有哪些工作研究工业图像中的异常检测？
- How do vector indexes handle continuous updates and filtered queries?

停机用 `.venv/bin/python manage.py --config paper-cluster.json stop`。分支附有论文和图表数据及其向量。新克隆需要先准备模型，可以从已有可运行副本复制 `models/e5-small/`，也可以下载如下两个固定版本文件。文件的 SHA-256 记录在 [data/encoding.json](data/encoding.json)。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p models/e5-small
curl --fail --location --output models/e5-small/model.onnx https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78/onnx/model_quantized.onnx
curl --fail --location --output models/e5-small/tokenizer.json https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78/tokenizer.json
.venv/bin/python manage.py --config paper-cluster.json start
```

## 中文译文

论文和图表卡片会在高亮英文原文下显示中文译文。首次使用请运行 `python prepare_translation.py` 下载约 120 MB 的模型文件。下载完成后，本机协调节点使用 [OPUS-MT 英中模型](https://huggingface.co/Helsinki-NLP/opus-mt-en-zh) 的量化 ONNX 版本生成译文。译文在检索结果显示后单独加载。技术细节以英文原文为准。

## 实验图表

- 图表每项独立编码。检索文本包括原始图注或表注、相关实验正文和论文标题。保留图表号、PDF 文件页码、实验说明所在页，以及原始 PDF 链接。
- 本版对 7 篇公开 PDF 标注裁剪区域并保存原尺寸 PNG。PDF 页码从文件首页起算，可能与印刷页码不同。52 项实验说明来自正文明确引用，另 2 项来自邻近的实验段落。结果卡片显示原文及对应页码。
- 论文与图表共用协调节点、数据节点、版本日志与副本，分别建立向量检索快照和 IVF 索引。图表导入附加提交版本，既有论文记录保留。相同清单再次启动时直接使用已导入的图表。

| 文件 | 内容 |
|---|---|
| `data/figure-sources.json` | 论文出处、原 PDF、图表编号与标注框（PDF points） |
| `data/figures.jsonl` | 图表元数据、图注及实验说明 |
| `data/figure-vectors.npy`、`data/figure-encoding.json` | 54 × 384 维向量、来源 PDF 与编码文件校验值 |
| `data/figures/` | 从对应 PDF 裁出的原始图表 PNG |

重建图表数据时才需要安装 `pymupdf`。按来源清单将 PDF 文件保存为 `<key>.pdf`，其中 `key` 为清单中的论文键名。核对 PDF 的版本及校验值后运行准备脚本，重启集群即可读取图表清单。

```bash
.venv/bin/python -m pip install pymupdf
.venv/bin/python prepare_figures.py --pdf-dir /path/to/pdfs
.venv/bin/python manage.py --config paper-cluster.json stop
.venv/bin/python manage.py --config paper-cluster.json start
```

## 语料与编码

| 文件 | 内容 |
|---|---|
| `data/papers.jsonl` | 1,000 条论文记录，含题名、摘要、来源、作者、被引量与原文链接 |
| `data/vectors.npy` | 同顺序的 1,000 × 384 维归一化 float32 文本向量 |
| `data/manifest.json` | 来源清单、采集查询、年份与刊会分布、语料 SHA-256 |
| `data/encoding.json` | 数据、向量、编码模型和分词器校验值 |
| `data/queries.json` | 24 条中英文验收查询，含年份、会议和方向筛选用例 |

采集于 2026-12-02。覆盖 12 个来源，其中会议论文 663 篇、期刊文章 337 篇。2026 年 300 篇、2025 年 260 篇、2024 年 240 篇、2023 年 96 篇、2022 年 104 篇。四个方向各 250 篇，方向字段按刊会分组。同一来源、年份内优先取高被引记录，多个来源轮流取样。ACL 优先正式长文卷，ICML 只接纳对应届次的正式论文集。PVLDB 条目依据来源和篇幅筛选，投稿轨道未经逐篇核验。OpenAlex 是摘要和引用计数的来源，超链接指向原始出版页或 DOI。[CCF 第七版目录](https://www.ccf.org.cn/Academic_Evaluation/By_category/2026-03-31/870181.shtml) · [OpenAlex works 数据字段](https://help.openalex.org/data/works/attributes/)

编码采用 Multilingual E5 Small 的 INT8 ONNX 版本。论文输入为 `passage: 标题 + 摘要`，查询输入为 `query: 问题`。对有效 token 平均池化后做 L2 归一化，两端使用同一编码器。模型参数中输入上限是 512 token。模型文件 SHA-256 对照了 ONNX 仓库固定版本的 LFS 记录。[上游模型说明](https://huggingface.co/intfloat/multilingual-e5-small) · [ONNX 版本](https://huggingface.co/Xenova/multilingual-e5-small/tree/761b726dd34fb83930e26aab4e9ac3899aa1fa78)

「微调」「大模型微调」「PEFT」等短术语会展开为对应的英文研究主题再编码。结果上方显示实际用于编码的文本。分布式检索、单机对照和片段高亮共用同一个查询向量。

重建语料的步骤如下。OpenAlex 的被引量会随时间更新，复现本次验收请使用已归档的语料快照。使用另一批数据时，为它配置新的 `data_directory`。

```bash
.venv/bin/python collect_papers.py --as-of 2026-12-02
.venv/bin/python prepare_papers.py
```

## 系统结构

```mermaid
flowchart LR
    UI["论文检索网页"] -->|问题、筛选、模式| C["协调节点 :8310<br/>E5 编码、版本、全局 Top-K"]
    C -->|分片 0 查询| N1["数据节点 :8311<br/>分片 0 主副本 · 分片 1 副本"]
    C -->|分片 1 查询| N2["数据节点 :8312<br/>分片 1 主副本 · 分片 0 副本"]
    N1 -. 主节点离线时 .-> N2
    N2 -. 主节点离线时 .-> N1
    C --- J["SQLite 提交日志"]
```

- 协调节点将查询并发发到两个逻辑分片。各分片先按元数据筛选，再做局部 Top-K，最后由协调节点按距离和 ID 合并。
- IVF-Flat 对每个分片的向量建簇。若筛选后的候选不足，探测会继续，直到找到足够候选或扫完所有簇。
- 两个数据节点都持久化同一个写版本后才提交。单节点停机时，已同步副本可继续提供查询，写入暂时返回 HTTP 503。节点恢复后按日志补齐版本。两个节点都在同一台 Mac，协调节点为单实例。
- 启停、数据目录与端口由 `paper-cluster.json` 管理。服务仅绑定 loopback。论文版沿用上游 Vector Atlas 的核心、配置、日志与集成测试。[原项目](https://github.com/yoke626/bigdata) · [原有本地补丁说明](PATCH.md)

### 第一次读源码

可以在网页搜索一次，再按请求经过的顺序看代码。这里的 **Top-K** 是距离最近的 K 条记录，**分片**是由不同数据节点负责查询的数据范围。

1. [manage.py](manage.py) 的 `main` 读配置和启动进程，`serve` 决定每个进程承担的角色。
2. [papers.js](web/papers.js) 的 `search` 发送搜索问题。后端的 [papers.py](vectorlab/papers.py) 接收问题，用 [paper_vectors.py](vectorlab/paper_vectors.py) 把文字转成向量。
3. [coordinator.py](vectorlab/coordinator.py) 的 `search` 把同一次查询交给两个分片，再合并排名。主节点下线时，`read_shard` 会尝试另一个数据节点上的副本。
4. [storage.py](vectorlab/storage.py) 取出对应版本的记录并筛选，[ranking.py](vectorlab/ranking.py) 计算距离。如果选了 IVF，再看 [ivf.py](vectorlab/ivf.py) 如何先挑几组候选向量。

理解写入时可以单独看协调节点的 `mutate` 和 `synchronize`。两份数据都保存成功后，新版本才对查询可见。

### 接口速查

| API | 作用 |
|---|---|
| `GET /api/papers/catalog` | 查询论文数量与筛选项 |
| `POST /api/papers/search` | 接收自然语言、筛选及模式，返回论文和分片路由。`include_excerpts: true` 返回摘要摘录、句序号和字符位置 |
| `GET /api/figures/catalog`、`POST /api/figures/search` | 读取图表库及筛选项，检索图表，支持 `filters.figure_type` |
| `GET /figures/{name}.png` | 打开或查看原始图表裁图 |
| `POST /api/search` | 接收预编码向量，供程序检索和跑基准 |
| `POST /api/records`、`GET/PUT/DELETE /api/records/{id}` | 向量与元数据 CRUD。写入可使用 `Idempotency-Key` |
| `GET /api/status`、`POST /api/nodes/{1|2}/{start|stop}` | 检查拓扑、提交进度和节点故障 |

```bash
curl --noproxy '*' http://127.0.0.1:8310/api/papers/search \
  -H 'Content-Type: application/json' \
  -d '{"query":"How do agents manage long-term memory?","k":5,"filters":{"venue":"ACL","year":2026},"mode":"exact","verify":true}'
```

## 答辩验证

答辩材料见[项目答辩说明](<docs/defense/Vector Atlas 课程大作业答辩说明.docx>)和[论文检索版 PPT](<docs/defense/Vector Atlas 课程答辩 论文检索版.pptx>)。

结果见 [实验记录](results/README.md)、[原始 JSON](results/verification.json) 和 [性能曲线](results/performance.png)。

```bash
.venv/bin/python -m unittest -v test_cluster
.venv/bin/python verify_papers.py
.venv/bin/python verify_figures.py
```

验收脚本使用当前语料的两个节点，运行预热检索、并发、单节点真实停机和协调节点重启。脚本结束后恢复全部服务。用同一问题切换精确、IVF 和 `nprobe`，即可在页面观察每个分片的候选数和 Recall@5。
