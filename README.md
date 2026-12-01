# 暗房条带补光排程（Flask + SQLite + Docker Compose）

相纸完成基础曝光后，暗房师在网页录入 **至多 6 条并排条带**各自还需补光的
整秒数（整数 **0～6**）。系统用 SQLite 保存目标与实曝记录，并在
“遮光板每次只露出**连续 1～3 条**”“每步耗时 = 开灯秒数 + 移板 2 秒”的
约束下，排出**总用时最短且恰好补足**各条带的步骤。停灯后按操作号登记
实际照到的条带与整秒数；同号同内容只记一次，同号内容有出入则退回；
每次登记都按最新实曝重排；任一条带超量则保留实曝记录、停止续排并提示换纸。

另有**药液槽（显影槽）下槽登记**：每槽登记一种尺寸的新配药液能处理的同尺寸
相纸张数；工位在槽账页勾选已补足的相纸整批确认下槽，系统按确认生效瞬间的
状态逐张校验，条件不符整批退回、余量不变；原单重发只扣一次；已下槽的纸若
因补记实曝变超量，槽账标出供工位挑出，已耗药液照计。

## 快速开始（Docker Compose，推荐）

```bash
# 在本目录（含 docker-compose.yml）执行
docker compose up --build -d

# 查看日志 / 状态
docker compose logs -f darkroom
docker compose ps

# 停止
docker compose down            # 保留数据卷
docker compose down -v         # 连同 SQLite 数据卷一起删除
```

启动后访问：

- 网页：<http://localhost:5000/>（同时映射了 <http://localhost:8000/> → 容器 5000）
- 健康检查：<http://localhost:5000/healthz> → `{"ok":true,...}`

数据保存在容器内 `/data/darkroom.db`，由命名卷 `darkroom-data` 持久化；
容器以非 root 用户（uid 1000）运行，镜像内置 HEALTHCHECK。

> 端口可在 `docker-compose.yml` 的 `ports` 中调整；容器内 gunicorn 监听 `5000`。

## 本地直接运行（无 Docker 时）

需要 Python 3.11+（仅依赖 Flask；生产入口用 gunicorn）：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 方式一：Flask 自带服务器（默认 0.0.0.0:5000）
python wsgi.py

# 方式二：与容器相同的 gunicorn 入口
DARKROOM_DB=./data/darkroom.db gunicorn -w 2 -k gthread --threads 4 \
    -b 0.0.0.0:5000 wsgi:app
```

环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `DARKROOM_DB` | 项目内 `data/darkroom.db`；容器内 `/data/darkroom.db` | SQLite 路径 |
| `SECRET_KEY` | 内置开发默认值；Compose 有默认值 | Flask 会话/Flash 密钥 |
| `PORT` | `5000`（仅 `python wsgi.py` 使用） | 监听端口 |

## 网页操作流程

1. 首页点 **＋ 新建相纸任务**；选择条带数量（1～6），逐条填写补光秒数
   （0～6 整数，不需要补光填 `0`），提交。
2. 任务页展示：
   - 每条带 **目标 / 累计实曝 / 剩余** 对照卡；
   - **当前最优步骤表**：操作号、露出的连续条带、开灯秒数、移板 2 秒、
     本步用时，以及开灯合计 / 移板合计 / **总用时**；
   - 每个当前步骤有「预填登记」（把计划带入登记表单）和「按此步登记」
     （直接按计划内容登记）两个按钮。
3. 停灯后在 **停灯后登记实曝** 表单填写：操作号、实际起始/结束条带
   （连续 1～3 条）、实际整秒数，提交。
   - 同操作号 + 同内容重复提交 → 幂等，台账只增加一条；
   - 同操作号 + 不同内容 → **退回**（页面红字提示，API 返回 409），
     原记录保持不变；
   - 登记成功后自动按全部实曝重算：恰好补足 → 任务完成；仍有缺口 →
     生成新版本排程，新步骤操作号在任务内全局续编（历史版本可折叠查看）；
   - 任一分析带累计实曝 > 目标 → 状态变为 **已超量 · 请换纸**，红色横幅
     说明超量明细，所有实曝记录保留，不再生成排程；仍可继续登记实曝日志。
4. 超量后点 **更换相纸 / 新建任务** 开始下一张纸。

## 药液槽下槽流程

1. 顶栏点 **药液槽账** → 选择相纸尺寸、填写这槽新配药液能处理的**同尺寸相纸张数**，
   登记一个药液槽。槽账显示容量 / 已耗 / **本槽还能显影几张**（余量实时计算）。
2. 相纸任务状态为 **已补足** 后，进入对应尺寸的药液槽页，勾选相纸并
   **整批确认下槽**。确认以事务生效瞬间的状态为准，逐张校验：
   - 每张都必须**已补足**（任务状态 `completed`）且**从未下槽**（一张纸至多下槽一次）；
   - 相纸尺寸必须与槽一致；
   - 整批张数必须在该槽**当前余量**内。
   任一条件不符 → **整批退回**（页面红字 / API 409，逐张说明原因），
   槽账与余量照旧，不写任何明细。
3. **原单重发**：每个确认表单带一次性确认单号（`client_key`），重复提交同一表单
   （或 API 重发同一 `client_key`）返回原批次，药液**只扣一次**。
4. 已下槽的纸若在任务页**补记实曝**后变为超量：刷新槽账时该纸被
   **红色标出供工位挑出**（横幅 + 批次明细），**已耗药液照计、余量不回补**；
   该纸也不能再次下槽。
5. 全部数据落 SQLite（`tanks / tank_batches / tank_entries`），**重启后仍可按槽
   查批次与余量**。

## HTTP / JSON API

所有 API 返回 JSON；错误返回 `{"ok": false, "error": "..."}` 与合适状态码。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查 |
| `GET /api/jobs` | 任务列表（含目标摘要、记录数、状态） |
| `POST /api/jobs` | 建任务并生成初始排程；body：`{"targets": [3,3,3], "paper_size": "8×10"}`（`paper_size` 可省略，默认 `8×10`）→ 201 含完整 state |
| `GET /api/jobs/<id>` | 任务完整状态：目标、实曝合计、条带状态、台账、全部排程版本、当前计划 |
| `POST /api/jobs/<id>/records` | 登记实曝；body：`{"op_no":1,"start":1,"end":3,"seconds":2}` 或 `{"op_no":1,"strips":[1,2,3],"seconds":2}` |
| `POST /api/plan/preview` | 只算排程不落库：`{"targets":[6,0,6]}` |
| `GET /api/plan/preview?targets=6,0,6` | 同上的 GET 形式 |
| `GET /api/tanks` | 药液槽列表（含容量、已耗、实时余量、批次数、待挑出数） |
| `POST /api/tanks` | 登记新配药液槽：`{"paper_size":"8×10","capacity":20}` → 201 |
| `GET /api/tanks/<id>` | 槽账完整状态：容量/余量、同尺寸相纸候选（含可下槽与退回原因）、全部批次与明细、待挑出超量纸 |
| `POST /api/tanks/<id>/confirm` | 整批确认下槽：`{"job_ids":[1,2],"client_key":"<唯一单号>"}`（`client_key` 可省略，服务端生成）|

下槽确认接口的 `outcome`：

- `confirmed`：整批通过已写入（HTTP 200，带 `batch` 与最新 `state`）；
- `duplicate_batch`：同一 `client_key` 原单重发，返回原批、只扣一次（HTTP 200）；
- `rejected`：条件不符整批退回（HTTP 409，`error` 逐张列明原因，槽账余量不变）。

登记接口的 `outcome`：

- `recorded`：新记录已写入（`job_status` 为 `active` / `completed` / `spoiled`，
  active 时带 `replan` 新版本）；
- `duplicate`：同号同内容，幂等忽略（HTTP 200）；
- `conflict`：同号不同内容，退回（HTTP 409，带 `existing` 与 `submitted`）。

示例：

```bash
curl -s -X POST localhost:5000/api/jobs -H 'Content-Type: application/json' \
  -d '{"targets":[3,3,3]}' | python3 -m json.tool

curl -s -X POST localhost:5000/api/jobs/1/records -H 'Content-Type: application/json' \
  -d '{"op_no":1,"start":1,"end":3,"seconds":3}' | python3 -m json.tool

# 登记一个 8×10、容量 20 张的药液槽
curl -s -X POST localhost:5000/api/tanks -H 'Content-Type: application/json' \
  -d '{"paper_size":"8×10","capacity":20}'

# 整批确认下槽（带幂等单号；重发同一单号只扣一次）
curl -s -X POST localhost:5000/api/tanks/1/confirm -H 'Content-Type: application/json' \
  -d '{"job_ids":[1,2],"client_key":"order-2026-12-01-001"}'
```

## 排程算法

实现位于 `app/planner.py`，为精确最优的扫描动态规划：

- 合法操作类型是 n≤6 条带上所有长度 1～3 的连续区间（最多 15 个），
  每步权重为正整数秒；代价 `w + 2`。
- 最优解中同一区间不会出现两次：同区间拆两步合并后开灯秒数不变、
  少付一次 2 秒移板，严格更优。
- 从左到右定稿条带 `i`，只枚举在 `i` 起点的三类区间权重
  `a=[i,i]、b=[i,i+1]、c=[i,i+2]`，满足
  `p + a + b + c = targets[i]`（`p/q` 为此前区间预置到第 `i/i+1` 条的
  受光秒数）。状态数 O(n·7²)，枚举量极小（最坏 `[6]*6` 约 0.3 ms）。
- 回溯采用确定性 tie-break（区间/权重固定顺序取首个最优），同一输入
  操作号与步骤顺序稳定。

已用一个**独立的 Dijkstra 状态搜索**对 1500 个目标向量（n=1..6、
取值覆盖 0..6）逐一对拍，总用时全部一致；并对每个排程做了覆盖可行性
校验（见 `tests/test_planner.py`）。

## 数据模型（SQLite）

- `jobs`：任务（相纸）、**相纸尺寸 `paper_size`**、条带数、状态
  `active/completed/spoiled`、超量明细、时间戳；
- `targets`：每条带目标秒数（0～6，`UNIQUE(job_id, strip_index)`）；
- `plan_versions` / `plan_steps`：每次排程一个版本；步骤含任务内全局唯一
  `op_no`、区间端点、开灯秒数、移板秒数、本步总用时；
- `actual_records`：实曝台账，`UNIQUE(job_id, op_no)` 保证一个操作号只有
  一条权威内容；`content_key` 为规范化内容指纹。
- `tanks`：药液槽，一槽一种相纸尺寸与容量（新配药液可处理张数）；
- `tank_batches`：下槽批次，`client_key UNIQUE` 实现原单重发只扣一次；
- `tank_entries`：下槽明细，`job_id UNIQUE` 保证**一张相纸至多下槽一次**；
  余量 = `tanks.capacity − COUNT(tank_entries)`，按实际明细实时计算。

旧数据库启动时若 `jobs` 缺 `paper_size` 列会自动 `ALTER TABLE` 补齐默认尺寸
（见 `app/db.py` 的 `init_db`）。登记与下槽事务都用 `BEGIN IMMEDIATE` +
`busy_timeout`，配合唯一约束保证并发语义；数据库开启 WAL。

## 测试与自测

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

`tests/` 共 49 个用例：

- `test_planner.py` / `test_flow.py`（28 例）：规划器最优性/边界/确定性/性能、
  表单与 API、正常补曝全流程、重复幂等、冲突退回、部分实曝重排、误曝超量、
  页面渲染与 404；
- `test_tanks.py`（21 例）：建槽与校验、正常整批下槽与余量核减、
  未补足/超量/尺寸不符/已下槽/超余量的**整批原子退回**、原单重发幂等、
  已下槽纸补记超量后槽账标出且药液照计、并发确认不超卖、重启持久化、
  旧库自动迁移。

另有真实 HTTP 冒烟脚本（对 gunicorn 起服务后运行）：
`/tmp/darkroom-live/smoke.py`（不在仓库内），本轮 26 项检查全部通过，
覆盖一次正常下槽与一次“补记实曝撞上确认”的完整链路。

## 目录结构

```
/workspace
├── app/
│   ├── __init__.py      # Flask 工厂、错误处理、健康检查
│   ├── planner.py       # 纯函数排程 DP 与内容校验
│   ├── db.py            # SQLite 连接/Schema（含药液槽表与旧库迁移）
│   ├── service.py       # 建任务、登记事务、重排、状态机
│   ├── tanks.py         # 药液槽：建槽、整批下槽确认、槽账查询
│   ├── routes.py        # 页面路由 + /api JSON 接口
│   ├── templates/       # base/index/new/job/tanks/tank_detail/404（中文 UI）
│   └── static/          # style.css、app.js（数量联动/预填/勾选联动）
├── tests/               # unittest 套件（49 例）
├── wsgi.py              # gunicorn 入口（wsgi:app）
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .dockerignore / .gitignore
└── README.md
```

## 已知限制 / 未完成项

- 本构建沙箱内**没有 Docker CLI / daemon**，因此未在本机实际执行
  `docker compose up --build`；已校验 Compose YAML、Dockerfile 引用与构建上下文
  （新模块随 `COPY app` 一并进镜像，无需改 Dockerfile），并使用与镜像相同的
  Python 3.11、相同版本 Flask/gunicorn 和同一 `wsgi:app` 入口，在本机以
  gunicorn（2 worker + gthread，4 线程）完成真实 HTTP 全流程与重启持久化验证。
- 未引入浏览器自动化（Playwright）点击测试；页面行为由 Flask test client
  与真实 HTTP 请求覆盖，前端 JS 仅做数量行联动、表单预填与勾选计数，
  核心流程不依赖 JavaScript。
- 定位为单工位暗房工具，未做登录/多用户与权限；SQLite 适合小规模并发。
- 药液槽暂不支持补配/扩容（容量在建槽时固定），也不提供删除槽的入口；
  余量耗尽后请登记新槽。
