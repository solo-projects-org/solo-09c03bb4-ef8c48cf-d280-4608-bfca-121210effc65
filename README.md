# 纸机单场试车：蒸汽流量 / 出纸含水率 滞后相关分析

FastAPI + SQLite 服务，用于单场试车（一次建档 = 一个 `trial_id`）的分析接口。

## 功能

- **建档**：`POST /trials` 设置最大滞后 `max_lag`（1～30 分钟）。
- **读数**：`PUT /trials/{id}/readings` 一次可提交两路分钟读数，同一请求既是补录、改值，也是标缺测（`missing: true`）。
- **配对规则**：含水率时刻 `t` 只有在其自身及前 `1..L` 分钟的蒸汽流量都齐全时入样；同一批样本用于所有滞后档，因此各档共用同一个样本数。
- **共享蒸汽明细**：蒸汽值按 `(场次, 分钟)` 只存一份（`steam_entries`），重叠的滞后窗口共用；样本表 `sample_points` 只存含水率分钟的定长配对记录，占用与滞后档数无关。蒸汽明细带引用计数，只要还有样本用到就保留，最后一个用它的样本退出时回收；原始读数照常留存。
- **分析**：`GET /trials/{id}/analysis` 只读摘要表，返回共用样本数和每档 Pearson 系数；样本数 < 2 或任一列为常量时该档为 `null`。
- **增量回读**：补录 / 改值 / 标缺测按整批处理，只回读受改动分钟前后各一小时（`[t-1h, t+1h]`）的原始记录（多分钟改动取窗口并集），只调整受影响的样本及其蒸汽明细，入样以这一批改完的读数为准，再重算摘要。
- **原子生效**：读数、入样明细和摘要在同一事务内写入；任何步骤失败整体回滚，接口返回 500，库中保留改前的读数、明细和摘要。
- **旧卷升级**：v1 版数据文件（样本行内嵌蒸汽 JSON）打开时自动在同一事务内升级为共享明细布局；升级失败整体回滚，旧数据原样保留。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查 |
| POST | `/trials` | 建档 `{"trial_id": "run-1", "max_lag": 3}`，重复建档返回 409 |
| GET | `/trials/{id}` | 查看档位 |
| PUT | `/trials/{id}/readings` | 提交读数，返回最新的摘要 |
| GET | `/trials/{id}/analysis` | 读取摘要（样本数 + 各档相关系数） |

读数格式（分钟须对齐到整分，`Z` 或 `+00:00` 均可）：

```json
{
  "steam_flow": [
    {"minute": "2026-01-01T08:00:00Z", "value": 12.3},
    {"minute": "2026-01-01T08:01:00Z", "missing": true}
  ],
  "moisture": [
    {"minute": "2026-01-01T08:00:00Z", "value": 6.1}
  ]
}
```

`value` 与 `missing: true` 二选一；同一请求内同一路同一分钟不可重复。

分析返回：

```json
{
  "trial_id": "run-1",
  "max_lag": 3,
  "sample_count": 86,
  "correlations": [
    {"lag": 0, "pearson": 0.12},
    {"lag": 1, "pearson": 0.68},
    {"lag": 2, "pearson": 0.97},
    {"lag": 3, "pearson": 0.55}
  ],
  "updated_at": "2026-01-01T08:30:00+00:00"
}
```

## Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
```

数据库文件保存在命名卷 `trial-data` 中（容器内 `/data/trial.db`），可用 `DB_PATH` 覆盖。旧版数据卷直接挂载即可，首次打开自动升级。

## 试跑请求

`examples/demo.py` 只用标准库：建一个 `L=3` 的场次，回填 90 分钟两路读数，把某分钟蒸汽标缺测，再原值补回，最后打印分析结果。

```bash
python3 examples/demo.py                      # 默认 http://127.0.0.1:8000
python3 examples/demo.py http://host:8000
```

等价的 curl 最小流程：

```bash
curl -s -X POST localhost:8000/trials \
  -H 'Content-Type: application/json' \
  -d '{"trial_id":"curl-1","max_lag":2}'

curl -s -X PUT localhost:8000/trials/curl-1/readings \
  -H 'Content-Type: application/json' \
  -d '{
    "steam_flow": [
      {"minute":"2026-01-01T08:00:00Z","value":10.0},
      {"minute":"2026-01-01T08:01:00Z","value":11.0},
      {"minute":"2026-01-01T08:02:00Z","value":12.0},
      {"minute":"2026-01-01T08:03:00Z","value":13.0}
    ],
    "moisture": [
      {"minute":"2026-01-01T08:02:00Z","value":5.0},
      {"minute":"2026-01-01T08:03:00Z","value":6.0}
    ]
  }'

# 标缺：把 08:02 的蒸汽读数标记为缺测（样本数随之下降）
curl -s -X PUT localhost:8000/trials/curl-1/readings \
  -H 'Content-Type: application/json' \
  -d '{"steam_flow":[{"minute":"2026-01-01T08:02:00Z","missing":true}]}'

# 补回：同一分钟重新赋值（样本数恢复，摘要回到补回后的口径）
curl -s -X PUT localhost:8000/trials/curl-1/readings \
  -H 'Content-Type: application/json' \
  -d '{"steam_flow":[{"minute":"2026-01-01T08:02:00Z","value":12.0}]}'

curl -s localhost:8000/trials/curl-1/analysis
```

## 存储布局与实测

派生态两张表：

- `steam_entries(trial_id, minute, value, refs)`：同场同分钟的蒸汽值只存一份，`refs` 记录引用它的样本数，归零即回收。
- `sample_points(trial_id, minute, moisture)`：定长配对记录，蒸汽部分按分钟区间 `t-L..t` 关联 `steam_entries`，占用与档数无关。

`examples/storage_benchmark.py` 用同一段连续读数（蒸汽值各不相同、`max_lag=30`、1440 分钟）分别按优化前（v1，样本行内嵌 31 个蒸汽值的 JSON）和优化后（v2）建库，核对摘要一致后对比明细及索引占用：

```bash
python3 examples/storage_benchmark.py          # 默认 1440 分钟
```

实测（SQLite 3.40，VACUUM 后按 dbstat 统计）：

| 对象 | 优化前 (v1) | 优化后 (v2) |
| --- | ---: | ---: |
| 配对记录行数 | 1,440 | 1,440 |
| 蒸汽值副本总数 | 44,640 | 1,470 |
| sample_points 表+索引 | 602,112 B | 77,824 B |
| steam_entries 表+索引 | — | 81,920 B |
| 派生态合计（明细+索引） | 602,112 B | 159,744 B |
| 数据库文件总字节 | 1,142,784 B | 700,416 B |

派生态占用降为约 1/3.8；同一蒸汽读数从最多 31 份降为 1 份。

## 本地测试（不依赖 Docker）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest
```
