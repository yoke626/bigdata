# Vector Atlas 分布式向量检索系统

论文检索的启动方法、数据说明和验收命令见[论文检索文档](README.papers.md)。

## 中文新闻快讯相似推荐

新闻版从 jevm-news 固定版本的 holdout 分片提取正文、来源和日期。数据集的正文字段上限为 600 个字符，导入时排除达到上限、可能已被截断的记录，对其余文本去重并从新到旧取 10,000 条 2026 年快讯。每条快讯保留数据源提供的整段正文，并用它生成向量。本批样本覆盖 2026-09-09 至 2026-09-23，正文长度为 13 至 597 个字符。语料与数据库存放在本机 runtime 目录，数据集有非商业研究用途限制。[jevm-news 数据集](https://huggingface.co/datasets/TriadParty/jevm-news)

## 在 VS Code 启动与停止

用 VS Code 打开包含 `manage.py` 的项目文件夹，选择「终端 → 新建终端」，在项目根目录的 PowerShell 中执行下面的命令。集群在本机后台运行，一个终端即可启动全部进程。

### 日常启动与检查

```powershell
python manage.py start
python manage.py --config config/news-hash-cluster.json start
python manage.py status
python manage.py --config config/news-hash-cluster.json status
```

第一条启动奇偶分片，端口为 8100、8101、8102。第二条启动哈希分片，端口为 8200、8201、8202。只使用推荐、CRUD、距离切换及故障恢复时，启动默认集群即可。要在两个页面比较分片策略，再启动哈希集群。每套集群的协调节点和两个数据节点显示 `online` 后打开页面，首次导入时等拓扑区显示 10,000 条快讯和 2 / 2 可读节点。记录管理和测试位于页面下方的「系统操作与实验」。[奇偶分片](http://127.0.0.1:8100/) · [哈希分片](http://127.0.0.1:8200/)

### 停止后台服务

```powershell
python manage.py --config config/news-hash-cluster.json stop
python manage.py stop
python manage.py status
python manage.py --config config/news-hash-cluster.json status
```

关闭浏览器或 VS Code 终端后，后台服务仍在运行。用上面的命令停机，并用 `status` 确认六个进程均显示 `offline`。已写入的数据会在下次启动时重新加载。若用 `serve node1`、`serve node2` 或 `serve coordinator` 在不同终端前台调试，则在对应终端按 Ctrl+C 停止。

### 新电脑首次准备

当前工作区已准备好两套语料，新电脑首次运行时先安装依赖，再生成新闻向量。准备哈希对照时将同一份 `news.jsonl` 复制到独立目录。

```powershell
python -m pip install -r scripts/news-requirements.txt
python -m scripts.prepare_news
New-Item -ItemType Directory -Force runtime/news-2026-hash
Copy-Item -LiteralPath runtime/news-2026-full/news.jsonl -Destination runtime/news-2026-hash/news.jsonl
Copy-Item -LiteralPath runtime/news-2026-full/news-encoder.npz -Destination runtime/news-2026-hash/news-encoder.npz
```

首次准备默认会下载固定版本的 Parquet 文件。已有文件时，可用 `python -m scripts.prepare_news --input 路径` 读取本地文件。准备完成后按「日常启动与检查」运行。要测试不同规模，可复制配置，设定新的数据目录和空闲端口，再给 `scripts/prepare_news.py` 传入 `--config 配置路径 --limit 30000`。

若有旧语料快照但缺少 `news-encoder.npz`，用原来的 Parquet 文件、样本数量和依赖版本运行 `python -m scripts.prepare_news --restore-model --input 路径`。它会将重新生成的记录和向量与旧快照核对，再保存匹配的编码器。两个集群用相同的初始快照时，也可复制编码器到哈希集群目录。

## 项目功能

页面的集群拓扑区会自动刷新，显示协调节点、数据节点和副本分布。每张数据节点卡片提供「停止节点」和「恢复节点」按钮。操作完成后，页面自动重查已选快讯并更新实际路由、局部候选数和服务端耗时。终端也可用 `python manage.py stop node1` 和 `python manage.py start node1` 实现同样的停机与恢复。

向量来自正文的字符二元和三元组 TF-IDF，经截断 SVD 降至 128 维，再作 L2 归一化。导入时统一拟合，不调用大模型。新闻选择接口使用已存向量，按平方欧氏距离合并并排除原快讯。共同字词取自双方高权重字符片段，仅供解释。接口 POST /api/news/feed 支持按 ID 游标翻页，POST /api/news/related 接收含整数 id 的 JSON 对象。原版性能报告使用 72 条三维样例，新闻版需要单独评测。

新闻库首次同步完成后，运行 `python -m scripts.verify_news` 验证两个连续分页，并用固定种子抽取 10 条快讯，逐条与单机全库暴力检索比较。输出包含每条查询的期望 ID、实际 ID、请求耗时，以及 Recall@5、平均延迟和按连续请求耗时计算的单客户端吞吐量。该命令针对初始语料快照。Recall@5 衡量分布式结果与精确结果的一致性，业务相关性可另选样例由组员判断。

### 系统操作与实验

打开新闻页面，先选一条快讯，再向下滚动到「系统操作与实验」。在线测试调用正在运行的集群。下方可运行现场对照，也可展开历史实验记录。

1. 在「快讯管理」录入正文、来源和发布时间。新增时系统分配编号，用新闻库同一套 TF-IDF 和 SVD 参数生成 128 维向量。可载入列表已选快讯或按编号查询，编辑正文后保存会重新生成向量。展开存储详情可只读查看向量和元数据。删除后按编号查询返回 404。
2. 在「相似推荐」设置 Top-K（1–100，默认 5），选择平方欧氏距离或余弦距离，再选分布式暴力检索、单机暴力检索或 IVF。点「暴力检索对照」可查看同一快照下的两组 Top-K ID、扫描量、Recall@K 和服务端查询耗时。选择单机方式运行对照时，分布式一侧使用暴力检索。
3. 点「运行并发测试」查看 4 个并发请求、2 轮的成功数、P95 和吞吐量。点「运行异常测试」查看非法向量 400、无响应节点的内部请求限时 250 ms、相同幂等键的重试及冲突 409。
4. 点「停节点并校验恢复」实际停掉数据节点 1，检查副本接管，启动后核对 PID、版本、记录、排名以及主分片路由。两个数据节点均离线时，分布式检索返回 503，单机方式仍可扫描最后提交的快照。
5. 在「实验对照」设置查询样本数、重复轮次及并发档位，点击对应按钮生成现场表格。三组实验均使用推荐区的 K 与距离，按固定种子从当前快照抽样，以单机暴力结果计算 Recall@K。并发组与分片组使用分布式暴力检索，IVF 组比较逐片全扫与探测 1、4、8 簇。分片对比需要 8100 和 8200 两套集群均就绪、当前数据一致。测试期间保持数据和节点状态稳定。全偶 ID 一栏只模拟记录分配。[历史并发实验原始数据](../experiment-results/acceptance/benchmark-20261122-151516-280176.json)

| 考核项目 | 新闻版的验收入口 |
| --- | --- |
| 向量及元数据增查改删 | 页面「快讯管理」调用 `POST /api/news/records` 和 `PUT /api/news/records/{id}` 将正文编码后保存。`GET/DELETE /api/records/{id}` 用于读取存储详情或删除记录。通用向量接口仍可直接接收向量与 JSON 元数据。 |
| 两个数据节点与局部 Top-K | 在页面查看主分片和副本分布，再选一条快讯查看每个分片的候选数与服务节点。每片最多取 6 条，协调节点排除原快讯后取全局前 5 条。公共 `/api/search` 支持指定 K。 |
| 副本可用性和重启恢复 | 停止节点 1 后，节点 2 从副本读出分片 0。单节点故障期间可查询，写入需要两份确认。两份副本都不可读时，分布式检索返回 503。集成测试验证协调节点重启后重放未完成提交的版本，也检查数据节点重启后的向量与元数据。 |
| 超时、不可达、重复请求与非法输入 | 集成测试用不响应的本机端口验证 RPC 超时返回 503，另测节点离线、相同幂等键并发重试、幂等键冲突、非法 ID、维度和 K。 |
| 一键启动和停止 | `config/news-cluster.json` 指定三个端口、数据目录、向量维度和节点调用超时。`manage.py --config config/news-cluster.json` 提供 `start`、`stop` 和 `status`。 |
| 精确距离、Recall@K、延迟与吞吐量 | 可用平方欧氏距离或余弦距离。页面可运行单机暴力检索和在线对照，并展示延迟、吞吐量和历史结果。`scripts/verify_news.py` 和 `scripts/benchmark.py` 提供批量实验入口。 |

SQLite 负责各进程的本地持久化，项目代码负责分片、距离计算、全局合并和副本切换。推荐页可以切换 IVF 与精确检索并查看各片扫描量。两套集群可对照奇偶分片与哈希分片。

单机暴力检索从协调节点的本地提交日志恢复全量快照，逐条计算距离。分布式暴力检索在两个逻辑分片上逐条计算，再合并候选。两种方式共用距离计算和排序逻辑。在线对照使用同一条快讯、距离和快照，分别从获取查询向量计到推荐结果生成。首次查询可能包含本地缓存加载或 IVF 索引构建。因为三个服务都在一台机器上，分布式方式的 HTTP 通信、序列化和合并开销可能超过并行扫描的收益。

```powershell
python -m unittest -v tests.test_cluster
python -m scripts.benchmark --config config/news-cluster.json --queries 10 --repeats 3 --clients 1 2 4 --output experiment-results/news-2026-full
```

以下为引入检索快照缓存和 IVF 前的并发实验。2026-11-22 实测环境为本机 Windows 11、Python 3.14.6，两个数据节点均在线，使用 10,000 条 128 维快讯向量和已提交快照 v50。固定种子生成同一批 10 条查询向量，K=5。每档并发重复 3 轮，共 30 次查询。P50 和 P95 汇总每档的全部请求耗时，吞吐量用成功数除以三轮耗时之和。

| 并发客户端 | 成功 / 请求 | Recall@5 | 端到端 P50 | 端到端 P95 | 吞吐量 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 30 / 30 | 1.000 | 262.6 ms | 310.5 ms | 3.74 次/秒 |
| 2 | 30 / 30 | 1.000 | 506.1 ms | 562.3 ms | 3.87 次/秒 |
| 4 | 30 / 30 | 1.000 | 1,055.3 ms | 1,255.0 ms | 3.53 次/秒 |

90 次查询的返回 ID 及顺序均与单机全量检索一致。在本机双节点和这一语料规模下，提高并发显著增加了延迟，吞吐量约为每秒 3.53 至 3.87 次。该实验使用固定随机向量访问公共检索 API，适用于比较本机条件下的查询性能。逐次请求、期望 ID、实际 ID 和各轮耗时可在 JSON 原始记录中查看。[新闻版并发实验原始记录](../experiment-results/news-2026-full/benchmark-20261122-131157-811535.json)

新闻版建议分工：A 负责语料清洗、向量生成并解释特征选择；B 负责节点存取、分片、局部检索与全局合并；C 负责推荐页面、检索验收和故障演示。

### IVF-Flat 近似检索

每个分片按提交版本缓存向量快照。IVF 第一次访问某个分片的快照时，用 MiniBatch K-means 建立至多 32 个簇，记录各簇的向量位置。查询按平方欧氏距离选择最近的 `nprobe` 个簇，再在这些簇内用原始向量计算精确距离和局部 Top-K。候选不足 K 条时继续探测，直到够用或所有簇已访问。协调节点仍合并两个分片的局部结果。提高 `nprobe` 通常会扩大候选范围，探测全部簇时等价于扫描整片。

精确模式与 IVF 共享快照缓存，精确模式始终扫描当前分片的全部向量。写入发布新版本后，新查询按新快照重建索引。节点重启或切到尚未命中的副本时，第一次 IVF 查询需要建立本地索引。对比实验测量两种模式预热后的端到端延迟。扫描量统计参与精排的原始向量，簇中心的距离比较单列在页面的探测簇数中。

打开推荐页，在「相似推荐」选择精确检索或 IVF，并查看查询路由中每片的扫描量、探测簇数和服务端延迟。公共检索 `/api/search` 与 `/api/news/related` 都支持可选 `mode: "ivf"` 和 `nprobe`（1–32，默认 4），默认模式为 `exact`。有新闻库运行时，用以下命令生成同一批新闻查询的实验图和 JSON 原始数据。

```powershell
python -m pip install matplotlib
python -m scripts.compare_search
```

在 10,000 条快讯的同一快照上，固定种子抽取 60 条快讯作为查询。每种模式在单客户端预热后运行 2 轮，并与独立的单机全库扫描比对。每片探测 4 簇时，Recall@5 为 94.0%，端到端 P95 从精确模式的 150.9 ms 降到 78.7 ms，平均扫描 1,806 条向量。结果适用于当前本机、语料和单客户端条件。[检索对比图](../experiment-results/search-comparison/comparison.png) · [原始结果](../experiment-results/search-comparison/results.json)

### 分片策略对照

默认 `parity` 用 `ID % 2` 分片。`hash` 将非负整数 ID 编码成 8 字节，再用 BLAKE2b 的 1 字节摘要取最低位，得到分片 0 或 1。同一个 ID 在不同进程和重启后得到相同的分片号。两种策略都把每条记录保存到两个节点，主副本身份由逻辑分片号决定，协调节点读取每片的一份结果。

哈希实验集群使用独立端口和数据目录。先从奇偶集群复制初始语料一次，让两套集群用完全相同的输入。已初始化的哈希集群后续只需启动。

```powershell
New-Item -ItemType Directory -Force runtime/news-2026-hash
Copy-Item runtime/news-2026-full/news.jsonl runtime/news-2026-hash/news.jsonl
Copy-Item runtime/news-2026-full/news-encoder.npz runtime/news-2026-hash/news-encoder.npz
python manage.py start
python manage.py --config config/news-hash-cluster.json start
python -m scripts.compare_shards
```

两套页面的拓扑区分别显示分片规则、每片记录数及副本状态。对照脚本固定同一批新闻查询，用单机全量搜索验证两套集群的精确 Top-5。脚本还模拟所有 ID 都是偶数时的记录分布。只需停止哈希集群时，运行 `python manage.py --config config/news-hash-cluster.json stop`。[奇偶分片页面](http://127.0.0.1:8100/) · [哈希分片页面](http://127.0.0.1:8200/)

本机两套集群都使用同一份 10,000 条快讯，单客户端预热后按固定种子从新闻中抽 20 条查询，重复 2 轮。表中记录数与延迟来自实际集群，全偶数一栏为将记录依次编号为 2、4、…、20,000 的分布模拟。每套集群的 40 次 Top-5 均与独立单机全量搜索的结果和顺序一致。[实验原始记录](../experiment-results/sharding-comparison.json)

| 策略 | 连续 ID，分片 0 / 1 | 全偶数 ID 模拟，分片 0 / 1 | Recall@5 | 本次 P50 | 本次 P95 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 奇偶 | 5,000 / 5,000 | 10,000 / 0 | 100% | 136.3 ms | 144.6 ms |
| 哈希 | 5,039 / 4,961 | 4,969 / 5,031 | 100% | 136.9 ms | 343.5 ms |

连续 ID 下两种策略的记录数都接近均衡。本次中位延迟接近，哈希的尾延迟较高。全偶数 ID 的模拟说明哈希可以缓解由 ID 奇偶模式造成的倾斜，该模拟只比较记录分布。

## 分片、查询与恢复

- ID 为非负安全整数，分片规则由配置文件中的 `shard_strategy` 指定。节点 01 主存分片 0，节点 02 主存分片 1，两个节点互为副本。物理上每条记录存两份，页面总数按逻辑记录计数。
- 协调节点读取已提交版本，并行向两个主分片请求局部精确 Top-K。节点对所在分片的可见向量计算平方欧氏距离，按距离、ID 排序。协调节点使用同一顺序合并结果。某条记录如果排在局部第 K 名之后，同分片已有至少 K 条记录排在它之前，所以全局 Top-K 只需合并各分片前 K 条。
- 写入由协调节点串行登记。两份 SQLite 存储均应用同一版本后，协调节点才提高已提交版本。节点保留旧版本，查询期间发生写入也能按原快照读取；删除操作记录为墓碑。Idempotency-Key 支持同内容重试，不同操作使用相同键将返回 409。
- 若发现数据节点已离线，新写入返回 503。写入登记后才发生节点故障时，调用方可能收到 503，恢复后该操作仍可能提交；用同一请求标识重试即可确认。已确认数据可通过存活副本检索。两份副本都不可读时，分布式检索返回 503。
- 协调节点从 SQLite 日志恢复提交进度，后台按版本重放落后的副本。前端的「停止节点」实际停止对应服务进程，「恢复节点」重新启动该进程。运行日志位于 runtime/news-2026-full 下各角色的 .log 文件。

## 公共 API

请求体为 UTF-8 JSON。写入接口可加请求头 `Idempotency-Key`。所有服务默认仅监听本机。

| 方法和路径 | 请求或结果 |
| --- | --- |
| GET /api/status | 节点在线与同步状态、主分片与副本数量、维度、提交版本 |
| GET /api/records | 当前快照中的所有逻辑记录，按 ID 排序 |
| POST /api/records | 新增记录，传 id、vector 和 metadata；重复 ID 返回 409 |
| GET /api/records/{id} | 获取单条记录。记录缺失返回 404 |
| PUT /api/records/{id} | 用 vector 和 metadata 完整替换当前内容 |
| DELETE /api/records/{id} | 删除该 ID 的记录 |
| POST /api/search | 传 vector 和 k。`metric` 可为 `l2` 或 `cosine`。`mode` 可为 `exact`（分布式暴力检索）、`single`（单机暴力检索）或 `ivf`。返回 rows、routes、revision 和 elapsed_ms |
| POST /api/news/records | 传正文 `text`、可选来源 `source`、本地发布时间 `date`（例如 `2026-09-10T09:30`），自动分配编号并编码正文 |
| PUT /api/news/records/{id} | 保存修改后的快讯，从正文重新生成向量，保留导入的文档编号等附加元数据 |
| POST /api/news/related | 传快讯 id 和可选检索参数，`k` 可为 1–100，默认 5。返回排除原快讯后的 Top-K 和实际查询路由 |
| POST /api/news/verify | 传相同参数，返回同一快照下的两组 Top-K、Recall@K、扫描数和耗时 |
| POST /api/news/experiments | 提交现场对照的类型、距离、K、样本数和重复轮次，返回任务 ID |
| GET /api/news/experiments/{id} | 查看现场实验进度、统计及逐请求记录 |
| POST /api/nodes/{1或2}/{start或stop} | 在本机启动或停止指定的数据进程 |

余弦距离为 1 减余弦相似度。零查询向量会返回 HTTP 400，库中的零向量按距离 1 处理。原有平方欧氏距离对零向量照常计算。

PowerShell 查询示例：

```powershell
$query = @{ vector = @(0) * 128; k = 5 } | ConvertTo-Json -Compress
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8100/api/search -ContentType application/json -Body $query | ConvertTo-Json -Depth 6
```

## 复现实验

```powershell
python -m unittest -v tests.test_cluster
python -m scripts.benchmark
```

集成测试自动创建临时数据库、选择独立端口并运行三个真实服务，覆盖空库、CRUD、平局、非法输入、幂等和并发请求、逐个停节点、双节点不可用、进程重启，以及写入只完成一份时的快照可见性和日志恢复。

压测读取已启动集群的快照。客户端固定随机种子生成查询，用单机全量欧氏距离计算真值（与平方欧氏距离排序等价）。默认 K=5，每组 30 条查询，在并发 1、4、8 下各重复 3 次。原始查询、真值、每次返回的 ID、延迟、错误和各组汇总保存在 experiment-results 目录。实验期间保持数据集稳定。

- Recall@K = 每条查询命中的真值 ID 数 / K，再对成功查询取平均。失败数单列。
- P50 为成功查询耗时的中位数，P95 取升序延迟中第 ⌈0.95 × 成功数⌉ 项，单位为毫秒。
- 吞吐量为成功查询数 / 该轮经过的秒数，包含客户端并发调度和本机 HTTP 开销。

可通过 `python -m scripts.benchmark --queries 100 --repeats 3 --k 10 --clients 1 4 8` 改变实验条件。在节点页停掉一个数据节点后可以用同一命令采集故障状态的数据。两阶段报告都记录实际节点状态。

## 实现范围

这是一套本机双分片教学系统。协调节点为单点，其数据库保存完整操作日志。节点用 128 维向量进行全量扫描，并保留历史向量版本与删除标记。两数据节点均离线时，数据检索暂不可用。
