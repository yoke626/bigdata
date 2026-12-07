# Hakimi Atlas 分布式向量检索系统

当前答辩使用论文检索。项目还提供中文新闻快讯相似推荐，两种应用共用同一套分片、检索和副本逻辑。

## 从哪里开始

- **运行论文版**。Windows 双击 `start-paper.cmd`，用 `stop-paper.cmd` 停止。macOS 对应 `start.command` 和 `stop.command`。等待两个数据节点可读后打开 [论文检索页](http://127.0.0.1:8310/)。首次安装见[论文检索文档](docs/README.papers.md)。
- **读代码**。先看 `manage.py` 怎么启动三个进程，再按[一次搜索经过的源码](docs/README.papers.md#第一次读源码)跟进向量编码、分片 Top-K 和协调端合并。
- **查实验或答辩材料**。见[实验报告](results/README.md)和[答辩材料目录](docs/defense/)。

## 目录

| 位置 | 这里放什么 |
|---|---|
| `manage.py` | 启动、查看状态和停止服务的入口 |
| `config/` | 论文、新闻奇偶分片和新闻哈希分片的三套配置 |
| `vectorlab/` | 后端。协调节点、数据节点、距离计算、IVF 和文本编码都在这里 |
| `web/` | 网页、样式和浏览器端交互 |
| `scripts/` | 采集与编码语料、验收、性能对照和绘图工具 |
| `tests/` | 使用临时端口和数据库的集成测试 |
| `data/`、`models/` | 语料、预计算向量和本机模型 |
| `docs/`、`results/` | 使用说明、答辩材料和实验结果 |

本机数据库和日志位于 `runtime/` 与 `runtime-papers/`。VS Code 资源管理器默认隐藏运行目录和缓存，可在 `.vscode/settings.json` 的 `files.exclude` 中重新显示。

## 常用命令

在项目根目录用项目的 Python 环境执行。

```powershell
python manage.py --config config/paper-cluster.json status
python -m unittest -v tests.test_cluster
python -m scripts.verify_papers --performance-only
```

论文性能测试需要论文服务已经启动。新闻版的准备、启动和对照实验见[新闻检索文档](docs/news.md)。
