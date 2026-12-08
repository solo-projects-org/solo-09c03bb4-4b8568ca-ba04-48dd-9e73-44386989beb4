# 展馆值班员 · 在场人数峰值核查（Flask + SQLite + Docker Compose）

展馆值班员上传进、出闸机的累计读数 CSV，系统按“开场以来的进出差”逐分钟核算在场人数，
在**整数补全、两路累计不递减、每分钟末非负、与人工点数精确一致**的全部约束下，
求出**可达的最低峰值 Pmin 与最高峰值 Pmax**，并各附一条逐分钟人数曲线（SVG，离线可用）。
网页支持更正读数、增改删人工点数；新数据无解时给出冲突原因，且**不写入、不替换原数据与原结论**。

## 并发与一致性（多进程部署同样成立）

- 所有写操作（上传/更正读数/增改删人工点/重新核查）都在 `BEGIN IMMEDIATE` 写事务内
  **先重读当时已生效的全部资料**、叠加本次改动求解，再把资料行与新结论快照**同一事务提交**；
  无解则整体回滚并返回中文冲突原因。
- 同时提交的两笔更正：**相容则先后生效**；**合起来无解则保留先入库的一笔**，
  后一笔被退回（HTTP 409）并附冲突说明。
- 重新核查与更正串行：若更正先入库，核查看到的就是更正后的资料，
  **按旧资料重算的结果不会成为现行结论**。
- 场次页与结果接口的每次查询都在**同一读事务**内取资料与结论，
  页面曲线与人工点标记永远来自同一次已提交快照；结果接口额外返回
  `data_hash`（资料哈希）与结论的 `input_hash`，两者相等即一致。
- SQLite 开启 **WAL** + `busy_timeout`：读不阻塞写、写不阻塞读，锁竞争时等待而非报错。
- 网页读数表单整表提交时，**未改动的分钟以库内当前值为准**（随表单渲染的基准值比对），
  并发的两笔表单更正不会互相静默覆盖。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
```

首次启动会自动：构建镜像 → 在命名卷 `venue-peak-check-data` 的 `/data/venue.db` 建库 →
幂等载入 `sample/` 样例并完成首次核查 → 启动 Gunicorn（2 worker，端口 8000）。

浏览器打开：

```
http://localhost:8000
```

会自动跳转到样例会话页，可直接看到：

- **最低可达峰值 110 人**（蓝色曲线，第 61–75 分钟末达到，由第 75 分钟人工点数 110 锁定）；
- **最高可达峰值 220 人**（红色曲线，第 61 分钟末达到，来自两表错峰抄表之间的整数调度空间）；
- 两张 SVG 逐分钟曲线（橙色菱形为人工点数，曲线与其精确重合）、合并对照表与逐分钟明细表；
- 读数更正表单、人工点数增改删、上传新 CSV 入口。

停止：`docker compose down`（数据保留在命名卷中；`docker compose down -v` 可清除数据）。

> 端口可改：修改 `docker-compose.yml` 的 `ports` 左侧，或设置 `PORT`（容器内监听端口）。

## 本地运行（无 Docker）

需要 Python 3.10+（开发实测 Python 3.11）：

```bash
pip install -r requirements.txt          # 仅 Flask 与 gunicorn
python -m app.seed                       # 可选：载入样例到 data/venue.db 并核查
python -m app                            # 开发服务器，http://localhost:8000
# 或生产方式：
VENUE_DB=$PWD/data/venue.db python -m gunicorn --bind 0.0.0.0:8000 wsgi:app
```

运行交付前自检（79 项端到端断言 + 54 项多进程并发断言，均使用临时数据库）：

```bash
bash scripts/run_delivery_check.sh
# 或分别：python3 tests/delivery_check.py && python3 tests/concurrency_check.py
```

## 输入数据格式

两个 CSV 均为两列、UTF-8、可带表头，分钟号与读数都是**非负整数**：

```csv
minute,reading
0,1000      # 第 0 分钟开场读数（累计计数器原值，可为非 0）
30,1120
...
120,1480    # 结束读数
```

规则（与任务要求一一对应）：

1. 第 0 分钟为开场，两表都必须有第 0 分钟行；
2. 两表都必须有结束读数，且结束分钟同为会话终点 **T**（`1 ≤ T ≤ 180`）；
   中间抄表时刻允许错开（样例进闸在 0/30/60/90/120，出闸在 0/20/50/80/120）；
3. 每路累计读数按分钟单调不递减（录入递减会被直接判为冲突）；
4. 在场人数 `N(t) = (I_t − I_0) − (O_t − O_0)`，每个分钟末 `N(t) ≥ 0`，且 `N(0)=0`；
5. 人工点数（网页维护，样例见 `sample/manual_counts.csv`）在登记分钟必须与 `N(t)` 精确相等；
6. 两次抄表之间未报的分钟读数由求解器补成**整数**（差分约束势函数天然为整数）。

> 为什么要求两表结束分钟对齐到同一 T？若某一路在会话终点前就没有锚点，
> 该路累计值在末尾段可任意增大，最高峰值将无有限上界；对齐结束读数保证峰值区间有限且语义明确。

### 样例数据

| 闸机 | 抄表分钟 → 原始累计读数 |
|---|---|
| 进闸 | 0→1000，30→1120，60→1260，90→1400，120→1480（开场以来增量 0/120/260/400/480） |
| 出闸 | 0→5000，20→5060，50→5180，80→5300，120→5420（增量 0/60/180/300/420） |
| 人工点数 | 第 45 分钟 90 人、第 75 分钟 110 人、第 100 分钟 70 人 |

该样例下求解结果为 **Pmin = 110、Pmax = 220**，两条见证曲线均通过全部约束自检。

## 网页操作

- **重新核查峰值**：对库内当前数据重算并保存一条结论快照（`POST /sessions/<id>/verify`）。
- **更正读数**：每张闸机表逐行可改；整表提交后先做候选求解，
  有解才落库并刷新结论；无解则整表回滚、页首红色冲突框列出原因（含人工点可达区间），原数据与原结论保留。
- **人工点数**：表单新增/按分钟改点（同分钟重复登记即更新）、行内更正分钟与人数、删除（带确认）。
  每次变更同样“先求解、后提交”。
- **上传新会话**：两个 CSV 一起上传；解析或求解失败时不创建会话，当前会话与结论不受影响；
  成功则创建新会话并立即给出峰值与曲线（新会话初始无人工点，可在页面补录）。
- 页面顶部可在多个会话间切换；底部 `<details>` 提供逐分钟对照表。

## JSON API（便于脚本/值班系统对接）

| 方法与路径 | 说明 |
|---|---|
| `GET /healthz` | 健康检查 |
| `GET /api/sessions/<id>/result` | 现行结论（峰值、两条曲线、峰值分钟）+ `data_hash`；`latest.input_hash == data_hash` 即资料与结论同属一次提交 |
| `POST /sessions/<id>/verify?format=json` | 重新核查（写锁内按当时已生效资料重算），返回 `{ok, result}` |
| `POST /sessions/<id>/readings?format=json` | 更正读数，body：`{"in":{"60":1265},"out":{...}}`（可只传改动分钟） |
| `POST /sessions/<id>/manuals?format=json` | 新增/按分钟改点：`{"minute":60,"count":80}` |
| `POST /manuals/<mid>/update?format=json` | 更正某条人工点：`{"minute":60,"count":80}` |
| `POST /manuals/<mid>/delete?format=json` | 删除人工点 |
| `POST /upload?format=json`（multipart） | 上传 `in_file`/`out_file`，成功 201 |

冲突时修改类接口返回 **HTTP 409** 与 `{"ok":false,"conflicts":["…中文原因…"]}`；
并发下后入库且与先入库更正合起来无解的一笔同样收到 409，先入库的更正保留。
不带 `?format=json` 时表单流程使用 flash + 302 重定向（PRG）。

## 实现与算法

核心在 `app/solver.py`，纯标准库实现：

- 把每个分钟的两路基线减累计值 `A_t、B_t` 作为整数变量，所有约束写成差分约束 `x_v − x_u ≤ w`（有向边 `u→v,w`）；
- 可行性 = 约束图无负环（Bellman–Ford），冲突时用 SPFA 前驱链提取负环并做**针对性诊断**
  （区分“抄表本身违反非负”与“某个人工点超出抄表可达区间 [lo, hi]”）；
- `Pmax = max_t dist(B_t → A_t)`：差分约束中 `A_t − B_t` 的紧上界即最短路，
  取该源点最短路势函数构造达到 Pmax 的整数曲线；
- `Pmin`：二分最小整数 P，使加入全部峰值上限边 `B_t→A_t (w=P)` 后无负环；
  用临界点的 BF 势函数构造达到 Pmin 的整数曲线；
- 两条曲线在返回前做断言自检（长度、整数、非负、开场 0、精确命中人工点、峰值一致）。

详见 [`DELIVERY.md`](DELIVERY.md)（实现内容、实测结果与未完成项）。

## 配置与数据

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `VENUE_DB` | 本地 `data/venue.db`；容器 `/data/venue.db` | SQLite 路径 |
| `SECRET_KEY` | 内置演示值（Compose 可覆盖） | Flask session/flash 签名，生产请修改 |
| `PORT` | `8000` | 容器内 gunicorn 监听端口 |
| `GUNICORN_WORKERS` | `2` | Gunicorn worker 数 |

数据库表：`sessions`（一场数据）、`readings`（session+gate+minute 唯一）、
`manual_counts`（session+minute 唯一）、`verifications`（每次核查的峰值与曲线 JSON 快照，
`input_hash` 标识结论所依据的资料快照）。数据库以 WAL 模式打开；
事务与锁策略见 `app/db.py` 与 `app/routes.py` 顶部说明。

## 目录结构

```
app/
  __init__.py      # Flask 应用工厂
  routes.py        # 页面/上传/更正/人工点/API（写操作 BEGIN IMMEDIATE 串行化）
  solver.py        # 差分约束求解、极值与见证曲线、冲突诊断
  csvio.py         # CSV 解析（整数、表头/BOM 兼容）
  db.py            # SQLite schema、WAL 连接、读快照/写事务、资料哈希
  charts.py        # 自包含 SVG 曲线图
  seed.py          # 样例播种（幂等）
  templates/       # base / session / welcome / 404 / upload_card
  static/app.css
sample/            # 随附样例 CSV（进/出读数 + 人工点数）
tests/delivery_check.py     # 79 项端到端交付核查
tests/concurrency_check.py  # 54 项多进程并发核查（gunicorn 2 worker）
scripts/run_delivery_check.sh
Dockerfile  docker-compose.yml  entrypoint.sh  requirements.txt  wsgi.py
DELIVERY.md        # 交付说明：实现内容 / 实测结果 / 未完成项
```
