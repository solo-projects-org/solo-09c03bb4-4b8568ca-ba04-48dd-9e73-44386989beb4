# 交付说明：展馆在场人数峰值核查页

交付日期：2026-12-08
工作目录：`/workspace`
技术栈：Python 3.11（开发实测）/ Python 3.12（Docker 镜像）、Flask 3.1.1、
SQLite（标准库 `sqlite3`）、Gunicorn 23.0.0；前端为服务端渲染 Jinja 模板 +
自包含 SVG（无 CDN/无前端构建，离线可用）。

---

## 1. 任务要求与落实对照

| 任务要求 | 落实位置与方式 |
|---|---|
| 用 Flask 做核查页 | `app/routes.py`（蓝图）、`app/templates/*.html`、`app/static/app.css`；`wsgi.py`/`app/__main__.py` 两种启动方式 |
| SQLite 保存一场从空馆开始、至多 180 分钟的数据 | `app/db.py` 四张表；`solver.MAX_MINUTE=180` 与 `validate_dataset` 强制分钟范围、第 0 分钟开场、`N(0)=0` |
| 上传进、出闸机累计读数 CSV（分钟号、读数） | `app/csvio.py` 严格两列整数解析（兼容表头/BOM/空行）；`POST /upload`，页面 `upload_card.html` |
| 两表都须有开场和结束读数，中间抄表时刻可错开 | 校验两表均含第 0 分钟；结束分钟须同为 T（≤180）；中间分钟任意、两表时刻独立（样例即错开） |
| 缺报读数只补整数 | 模型变量为整数差分约束，BF/SPFA 势函数与最短路权均为整数，见证曲线逐分钟为整数 |
| 两路累计数各自不递减 | 相邻分钟零权边 + 录入期显式校验，递减直接返回中文冲突 |
| 按开场以来进出差算在场人数，每分钟末非负且对得上人工点数 | `N_t=A_t−B_t`（已减各自第 0 分钟基线，支持非零开场计数器原值）；`A_t→B_t w=0` 强制非负；人工点等式双向边精确锁定 |
| 给出可达最低/最高峰值，各附一条逐分钟曲线 | `app/solver.py`：Pmax=max 最短路、Pmin=二分 cap；各构造一条真实可行整数见证曲线；`app/charts.py` 画 SVG，页面含明细 `<details>` 与合并对照表 |
| 网页可更正读数或增改人工点数 | 读数整表编辑表单（`/sessions/<id>/readings`）；人工点新增/行内改/删（`/sessions/<id>/manuals`、`/manuals/<id>/update|delete`），均带“先求解候选、冲突不写库”语义 |
| 新数据无解时提示冲突，保留原数据和结论 | 所有变更/上传先在内存构造候选并 `solve`；冲突返回 409 JSON 或 flash+302；**不执行任何写库**；页面始终展示最近一次成功结论快照（`verifications` 表）。交付脚本对此有断言 |
| Docker Compose 启动 | `Dockerfile`（python:3.12-slim + gunicorn + HEALTHCHECK + 入口播种）、`docker-compose.yml`（命名卷持久化 `/data`、8000 端口、健康检查）、`entrypoint.sh`（幂等 `python -m app.seed` 后启动 gunicorn） |
| 附一份可在网页核查峰值的样例 | `sample/in_readings.csv`、`sample/out_readings.csv`、`sample/manual_counts.csv`；容器首启/`python -m app.seed` 自动入库并核查，打开 `http://localhost:8000` 即见 110/220 与两条曲线 |
| 交付前对照改动试跑峰值核查和冲突更正 | `tests/delivery_check.py`（72 项断言，`bash scripts/run_delivery_check.sh`）；另用真实 gunicorn + curl 做了 HTTP 闭环，见第 4 节 |
| 写清实现内容、实测结果和未完成项 | 本文件 + `README.md` |

---

## 2. 实现内容

### 2.1 核心求解器 `app/solver.py`（纯标准库，无第三方求解器）

将问题建成**差分约束图**。节点：`A_t`（进闸基线减累计，t=0..T）、
`B_t`（出闸同理）、平移锚点 `Z`，共 `2(T+1)+1 ≤ 363` 个节点。
每条约束 `x_v − x_u ≤ w` 对应有向边 `u→v, w`：

- 累计不递减：`A_t→A_{t-1}`、`B_t→B_{t-1}`，权 0；
- 在场非负：`A_t→B_t`，权 0；
- 抄表定点（原始读数 R、开场 R0、增量 v=R−R0）：`Z→A_m w=v` 与 `A_m→Z w=−v`（出闸同理）；
- 人工点 `N_c=h`：`B_c→A_c w=h` 与 `A_c→B_c w=−h`；
- 峰值上限 P：`B_t→A_t w=P`（二分用）。

算法：

1. **可行性**：Bellman–Ford（全零初始距离等价超级源）判负环；
   冲突时 SPFA 前驱链提取负环，并做两层**针对性诊断**：
   先在“仅抄表+非负”图上判定是否抄表自身矛盾（如结束进出差为负），
   否则逐条人工点计算抄表约束下该分钟可达区间 `[lo, hi]`，
   输出“第 c 分钟登记 h，可达区间 [lo, hi]，无法对上”。
2. **最高峰值**：对每个 t 跑单源 SPFA 求 `dist(B_t→A_t)`，
   这正是 `N_t=A_t−B_t` 的紧上界（差分约束对偶）；
   `Pmax=max_t`；取 `t*` 的源点最短路势函数 `x_v=dist(B_{t*}→v)` 作为
   达到 Pmax 的整数见证赋值，曲线 `N_t=x[A_t]−x[B_t]`。
3. **最低峰值**：`lo=max(0, max人工点)`、`hi=Pmax` 二分最小可行 cap P
   （每次用加入全部 cap 边的 Bellman–Ford 判负环）；
   在 `Pmin` 下取 BF 势函数生成 Pmin 见证曲线。
4. 两条曲线返回前自检：长度 T+1、全整数、非负、`N_0=0`、
   逐个人工点精确相等、曲线最大值等于所报峰值。

正确性依据：差分约束系统可行 iff 无负环；整数权下 BF/SPFA 势函数为整数解；
最短路给出差变量的紧上界且势函数构造达到该界；二分单调性保证 Pmin 为
`min_合法补全 max_t N_t`。另用独立 Floyd–Warshall 全源最短路交叉核对
样例全部 121 个 `dist(B_t,A_t)`，**零差异**；并逐条边验证两条见证势函数
满足全部边不等式（零违规）。

### 2.2 Web 与数据层

- `app/db.py`：`sessions / readings / manual_counts / verifications` 四表；
  核查结论以 JSON 快照保存两条曲线、峰值分钟、上界数组与冲突列表；
  页面取“最近一次核查”和“最近一次成功核查”两个视图，冲突时仍展示上次有效结论。
- `app/routes.py`：页面与 API；所有写操作遵循
  **解析候选 → `solve` → 成功才在同一事务写数据行+结论快照并提交；
  冲突 `rollback` 并返回原因**。表单走 flash+302（PRG），
  JSON/`?format=json`/`Accept: application/json` 走 409 JSON。
- `app/charts.py`：纯 Python 生成 SVG（自适应坐标、nice 刻度、网格、
  折线+面积、峰值虚線/圆点/标注、人工点橙色菱形、图例、`<title>` 可访问提示）。
- `app/seed.py`：幂等播种样例（已有会话则跳过），容器入口与本地 CLI 共用。
- 模板：`base/session/welcome/404/upload_card`；样式 `static/app.css` 响应式。
- 安全/健壮性：上传文件只在内存解析、不落盘、不按文件名读路径；
  所有输入整数严格解析；404/健康检查；SQLite 外键开启；Gunicorn 多 worker
  各自连接、请求结束关闭。

### 2.3 容器化

- `Dockerfile`：`python:3.12-slim`，先拷 `requirements.txt` 装依赖利用层缓存，
  拷 `app/ sample/ wsgi.py entrypoint.sh`；非 root 未额外创建用户（演示用途）；
  `HEALTHCHECK` 调 `/healthz`；`ENTRYPOINT entrypoint.sh`。
- `entrypoint.sh`：`mkdir -p /data` → `python -m app.seed`（幂等）→
  `exec python -m gunicorn -b 0.0.0.0:${PORT:-8000} -w ${GUNICORN_WORKERS:-2} wsgi:app`。
- `docker-compose.yml`：服务 `venue-peak-check`，构建当前目录，
  端口 `8000:8000`，环境 `VENUE_DB=/data/venue.db`、`SECRET_KEY`、`PORT`、
  `GUNICORN_WORKERS`，命名卷 `venue-peak-check-data:/data`，`restart: unless-stopped`。
- `.dockerignore` 排除 `.git/`、`data/`、`*.db`、`__pycache__`、测试与文档等。

---

## 3. 样例与预期核查结论

`sample/`（T=120，开场空馆；进闸开场计数器原值 1000、出闸 5000，
用于验证“减各自开场基线”）：

- 进闸：`0→1000, 30→1120, 60→1260, 90→1400, 120→1480`
  （基线增量 0/120/260/400/480）
- 出闸：`0→5000, 20→5060, 50→5180, 80→5300, 120→5420`
  （基线增量 0/60/180/300/420）
- 人工点数：`(45,90)、(75,110)、(100,70)`

求解实测：

- **Pmin = 110 人**，峰值分钟为第 61–75 分钟末（下界由第 75 分钟人工点 110 锁定，
  二分验证 cap=109 不可行）；
- **Pmax = 220 人**，仅第 61 分钟末达到。机理：第 60 分钟进闸定点增量 260、
  第 90 分钟 400，第 50 分钟出闸定点 180、第 80 分钟 300；
  极值补全把 60→90 的 140 个进人集中在第 61 分钟、把 50→80 的出人后移，
  使 `N_61 = 400 − 180 = 220`，同时满足第 75 分钟人工点 110（见证曲线随后回落）。
- 两条曲线在第 45/75/100 分钟分别精确为 90/110/70，端点第 120 分钟为
  `(480−420)=60`。

冲突更正演示链路（已被自动化脚本覆盖）：

1. 把进闸第 0 分钟读数 1000 改成 500（仍单调，但基线整体移动）→
   三个手工点全部冲突，诊断给出第 45/75/100 分钟可达区间
   `[440,700] / [460,720] / [480,680]`，接口 409、库内原值与 110/220 结论不变；
2. 表单提交第 60 分钟读数 1260→1100（相对第 30 分钟 1120 递减）→
   flash 提示“进闸 累计读数递减：第 30 分钟 1120 -> 第 60 分钟 1100”，输入框仍为 1260；
3. 把第 75 分钟人工点改成 500 → 409，诊断“可达区间 [0,220]”；
4. 改为可行的 `(60,80)` 新增人工点 → 200，曲线第 60 分钟=80；
   再把该点改成 9999 → 409 且未生效；删除该点 → 结论回到 110/220；
5. 上传 `in: (0,0),(120,0)` + `out: (0,0),(120,100)`（结束进出差 −100）→
   页面提示抄表自身违反非负（负环三约束链），不创建会话；
   上传含 `0,x` 的坏 CSV → 中文“不是整数”解析错误；
   上传合法 T=30 两表 → 201 并得到自洽峰值（实测 Pmin=20、Pmax=60、端点 N=10）。

---

## 4. 实测结果

### 4.1 自动化交付核查

命令：`python3 tests/delivery_check.py`（脚本自建临时 SQLite 与 Flask 测试客户端，
覆盖渲染、API、冲突拒绝、更正、人工点增改删与合并、上传、T=0 边界、404）。

最终结果（本机 Python 3.11.2，Flask 3.1.1）：

```
== 临时数据库: /tmp/venue-delivery-atwh0sxk/venue.db
[PASS] ...（共 72 项）
== 交付核查：72/72 项通过；临时目录 /tmp/venue-delivery-atwh0sxk
全部通过 ✅
real  0m0.865s   user 0m0.576s
```

72 项包括：样例播种；`/` 302 跳转会话页；页面 200、含两个峰值标题、
恰好 2 个 `<svg>`、含 `110`/`220`、人工菱形标记、全部编辑表单字段；
`/healthz`；核查 API 峰值与曲线长度/整数/非负/人工点命中；
冲突更正全链路（409、原因文本、**未写库**、结论快照不增加、PRG+flash 转义文本）；
可行更正与独立 `solve()` 结果逐值一致并落库；人工点冲突/可行/修改/删除/
跨分钟合并回归；无解上传拒绝且会话数仍为 1、原结论保持；坏 CSV 中文报错；
合法上传 201 且新页含 2 张 SVG；T=0 空场会话上传与页面 SVG 渲染；
未知会话 404（HTML 与 JSON）。

### 4.2 求解器正确性与性能（独立原型脚本，已删除临时脚本，结论如下）

- Floyd–Warshall 全源最短路（363 节点，约 0.54–0.65 s）与 SPFA 逐源结果
  在样例 121 个目标对上 **0 差异**；Floyd 给出的 `Pmax=220` 一致。
- 最高/最低两条见证势函数对全部边不等式校验：**0 违规**；
  `cap=109` 判定不可行、`cap=110` 可行，与 Pmin=110 一致。
- 冲突场景全部正确检出并给出中文原因：不可能人工点、结束负差、读数递减、
  结束分钟不一致、第 0 分钟人工点非 0、分钟 181 超界。
- 性能：样例求解平均约 **29 ms/次**（20 次均值，含二分与两次见证构造）；
  极限密集数据（T=180、两路每分钟都有读数共 362 行 + 每分钟人工点 181 个）
  约 **63 ms**，且因人工点逐分钟锁定，两条曲线与构造真值路径**逐点完全相等**，
  `Pmin=Pmax=357`（随机种子 7 的构造）。

### 4.3 真实 WSGI/HTTP 冒烟（Gunicorn，等同容器入口命令）

沙箱无 Docker（见第 6 节），改为在本机用容器同款 WSGI 入口启动：

```
VENUE_DB=/tmp/venue-live.db python3 -m app.seed
VENUE_DB=/tmp/venue-live.db python3 -m gunicorn --bind 127.0.0.1:8000 \
  --workers 2 --timeout 60 wsgi:app
```

curl 实测：

- `GET /healthz` → 200 `{"ok":true,"service":"venue-peak-check"}`；
- `GET /` → 302 `/sessions/1`；`GET /sessions/1` → 200，85,607 字节，页面含 2 个 `<svg>`；
- `GET /api/sessions/1/result` → peaks `110 220`，曲线长度 121/121；
- `POST /sessions/1/manuals?format=json` `{"minute":75,"count":500}` → **HTTP 409**，
  原因含“可达人数区间为 [0, 220]”；
- `POST /sessions/1/verify?format=json` → 200 `peaks 110 220`；
- 运行中再做读数更正 1120→1150→恢复 1120、冲突人工点 9999（409）、
  可行点 (60,80) 新增（200）与删除（200）闭环；
- 访问日志状态码统计：`200×9、302×1、409×2`（409 均为预期冲突）；
  Gunicorn 错误日志无 traceback。

静态资源：`GET /static/app.css` → 200，11,442 字节，`text/css`。
`docker-compose.yml` 已用 PyYAML 解析通过；`entrypoint.sh` 通过 `sh -n` 语法检查；
所有 Python 文件 `py_compile` 通过。

---

## 5. 过程中发现并修复的问题

1. **`ConflictError` 定义行写入损坏**：一次文件写入把
   `super().__init__(...)` 落盘成了 `super().__init>(...)`，
   被 Python 解析为比较表达式并触发名字改写 AttributeError；
   已改为 `Exception.__init__(self, ...)`，并对全部 Python 文件编译扫描确认无同类损坏。
2. **负环诊断环边映射方向错误**：初版按错误的前驱方向映射，冲突只显示一条约束；
   重写前驱链回溯后，结束负差等冲突能完整列出 3 条环上约束。
3. **人工点跨分钟合并误删目标行**：`update_manual` 在把某点改到已被占用的分钟时，
   旧代码先 upsert 目标行又把“另一条占用行”删除，会导致两行都丢；
   已修正为只更新目标行、删除被编辑的旧行，并在 `tests/delivery_check.py`
   新增跨分钟合并回归用例（修复前该用例会失败）。
4. **SVG 刻度步长在 T=0 全零曲线时除零**：`_nice_step` 对极小 `raw_max=1`
   可能返回整数截断后的 0，导致页面渲染 500；已改为从正整数友好步长序列
   `(1,2,5,10,20,25,50,…)` 中选择，并为 T=0/大数值增加了 SVG 良构性与
   上传页面回归断言（当前 72/72）。

---

## 6. 未完成项 / 环境限制 / 已知限制

1. **本沙箱没有 Docker/Compose 运行时**（无 `docker`/`podman`/`nerdctl`，
   且无 sudo、无 rootless 容器工具），因此**未在本机实际 `docker compose build/up`**。
   已完成的替代验证：compose YAML 解析、entrypoint shell 语法、Dockerfile 指令审查、
   容器入口所使用的 `python -m app.seed` 与 `gunicorn wsgi:app` 已在本机以
   相同命令、2 worker 真实跑通 HTTP 全链路。在有 Docker 的环境执行
   `docker compose up --build` 即可按 README 验证；镜像基于官方 `python:3.12-slim`，
   依赖仅 Flask/Gunicorn（均有 wheel），构建需要访问 PyPI/ Docker Hub。
2. 未做真实浏览器的视觉/交互 E2E（未安装浏览器自动化）；页面 HTML/SVG 由测试客户端
   断言内容与结构，SVG 为服务端确定性生成，已通过结构与数据断言。
3. 应用为**单机单租户演示/工具形态**：无登录鉴权、无 CSRF  token
   （Flask 表单未启用 Flask-WTF）、无多用户权限与审计；`SECRET_KEY` 有内置演示默认值，
   生产部署请通过环境变量覆盖并置于反向代理之后。
4. SQLite + 2 sync worker 适合单场馆值班低频核查；高并发写入场景建议换 PostgreSQL
   或降低 worker 数/启用 WAL（当前未显式开启 WAL）。
5. 上传的新会话初始**不带人工点数**（需求只规定上传两张闸机 CSV；人工点是“已有”数据，
   样例中已预置）；用户需在网页补录。若后续需要，可再支持第三个 `manual_counts.csv` 上传。
6. 对两表结束分钟**对齐同一 T** 做了硬性校验（理由见 README“输入数据格式”）：
   这是峰值有限且语义明确的必要条件；若业务上确实允许某一闸机提前结束抄表，
   需要额外定义该闸机末尾段的计数假设（如保持不变或给出结束后流量边界），
   当前模型不接受无锚点尾部（会得到无界上界）。
7. 曲线图为每条极值各给一条**见证**曲线，未对曲线做平滑/最贴近实际流量的二次优化；
   极值本身是严格最优的，见证曲线仅需合法。页面提供逐分钟明细表供值班员核对。
8. 未提交 git commit（用户未要求）；所有交付文件在 `/workspace` 工作区，
   `data/venue.db`、`__pycache__/` 已被 `.gitignore` 排除。

---

## 7. 复现实验步骤（一键）

```bash
# A. 自动化交付核查（约 1 秒，临时库）
cd /workspace && bash scripts/run_delivery_check.sh

# B. 本地起网页看样例
pip install -r requirements.txt          # 已在用户站点安装时可跳过
python -m app.seed
python -m app                            # http://localhost:8000

# C. 容器方式（在有 Docker 的机器上）
docker compose up --build                # http://localhost:8000
# 预期：页首两张卡片显示 Pmin=110（蓝）/ Pmax=220（红）与两条 SVG 曲线

# D. 手工冲突更正冒烟
curl -s localhost:8000/api/sessions/1/result | python3 -m json.tool
curl -s -X POST 'localhost:8000/sessions/1/manuals?format=json' \
  -H 'Content-Type: application/json' -d '{"minute":75,"count":500}' -i | head -20
```
