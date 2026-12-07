# 本地修复说明（macOS 可运行 + 检索加速）

原仓库：https://github.com/yoke626/bigdata
本目录是一份打过补丁的副本，原仓库未改动。

## 改动（5 个文件，+71 / −25）

| 文件 | 改动 | 原因 |
|---|---|---|
| `vectorlab/common.py` | `/_stop` 改为 `threading.Timer(0.05, shutdown)`，先回响应再关服务 | `shutdown()` 与响应写回竞争；macOS 上连接先断，客户端收到 reset 并被映射成 503 |
| `manage.py` | `stop` 时把 `/ _stop` 的 `Problem` 吞掉 | 节点可能在写回响应前断开，应视为已停止 |
| `vectorlab/coordinator.py` | `control(stop)` 同样容忍连接错误 | 同上 |
| `vectorlab/ranking.py` | 距离计算改为 numpy 矩阵乘（平方欧氏 / 余弦），保持 `(距离, id)` 排序语义 | 原实现是纯 Python 逐行循环，1 万条 × 128 维约 92 ms |
| `vectorlab/storage.py` | 快照缓存里多存一份 `(matrix, norms)`；IVF 子集按需构建 | 每个版本只构建一次矩阵，查询变成一次矩阵乘 |

## 验证结果

```
停节点 API：POST /api/nodes/2/stop → 200（修复前 503）      tools/verify_stop.py
数值等价：  200 组随机查询，Top-5 ID 顺序 0 处不一致
            余弦距离最大差 2.2e-16（float 精度）
排序性能：  10k × 128 维，Top-10
            旧实现            91.52 ms
            numpy（每次建矩阵） 26.46 ms
            numpy（缓存矩阵）    2.45 ms   ← 37×
```

按 README 的 262 ms P50 推算：每分片约 5000 条，排名耗时约 46 ms × 2 片，
换成缓存矩阵后应降到个位数毫秒，端到端预计 **262 ms → 10~20 ms**。

## 当时的运行记录

此节保留旧版验证方式。当前启动和测试命令见[项目首页](../README.md)。

```bash
cd peer-bigdata
pip install -r news-requirements.txt     # 需要 numpy / scikit-learn / threadpoolctl
python test_cluster.py                   # 期望 4/4 通过
python tools/verify_stop.py              # 停/启节点 + 精确检索的冒烟检查
```

> 说明：本机 Python 不允许加载 pip 安装的编译扩展（macOS Team ID 不匹配），
> 所以 scikit-learn 装不上，集成测试里 IVF 那几步没能在本机跑。
> 停节点路径与 numpy 排名已用上面的脚本单独验证通过。

## 没有做的两件事（可选优化）

1. `vectorlab/storage.py` 用 `json.dumps(vector)` 存 TEXT：改 BLOB（float32 字节）可省 4 倍体积。
2. `search_view` 在锁内重建快照：改成不可变快照 + 原子替换，并发时 P50 才不会随客户端数线性上升。
