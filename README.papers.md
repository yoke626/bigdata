# Vector Atlas · 论文检索

在本机运行的三进程分布式向量数据库。输入中英文问题，检索 1,000 篇计算机领域论文的标题和摘要，可按年份、来源和方向筛选。每条结果显示相关的摘要摘录、论文出处、OpenAlex 被引量、相似度和原文链接。展开完整摘要可看到对应的高亮原文。页面右侧显示分片路由、探测簇数以及副本接管。

在「系统验证」的「节点与分片」中可以拖动三维机箱，查看每台节点的主分片、副本、版本和记录数。搜索后，连线指向实际服务的分片副本。用该区域的「停止」与「恢复」操作演示故障切换时，页面会自动重查上一次查询。Three.js 随项目本地提供。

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

停机用 `.venv/bin/python manage.py --config paper-cluster.json stop`。分支附有论文语料及其向量。新克隆需要先准备模型，可以从已有可运行副本复制 `models/e5-small/`，也可以下载如下两个固定版本文件。文件的 SHA-256 记录在 [data/encoding.json](data/encoding.json)。

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
mkdir -p models/e5-small
curl --fail --location --output models/e5-small/model.onnx https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78/onnx/model_quantized.onnx
curl --fail --location --output models/e5-small/tokenizer.json https://huggingface.co/Xenova/multilingual-e5-small/resolve/761b726dd34fb83930e26aab4e9ac3899aa1fa78/tokenizer.json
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
| `POST /api/papers/search` | 接收自然语言、筛选及模式，返回论文和分片路由。传入 `include_excerpts: true` 为结果附上从摘要中选出的原句和字符位置 |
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
```

验收脚本使用当前语料的两个节点，运行预热检索、并发、单节点真实停机和协调节点重启。脚本结束后恢复全部服务。用同一问题切换精确、IVF 和 `nprobe`，即可在页面观察每个分片的候选数和 Recall@5。
