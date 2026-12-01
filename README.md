# 暗房条带补光排程（Flask + SQLite + Docker Compose）

相纸完成基础曝光后，暗房师在网页录入 **至多 6 条并排条带**各自还需补光的
整秒数（整数 **0～6**）。系统用 SQLite 保存目标与实曝记录，并在
“遮光板每次只露出**连续 1～3 条**”“每步耗时 = 开灯秒数 + 移板 2 秒”的
约束下，排出**总用时最短且恰好补足**各条带的步骤。停灯后按操作号登记
实际照到的条带与整秒数；同号同内容只记一次，同号内容有出入则退回；
每次登记都按最新实曝重排；任一条带超量则保留实曝记录、停止续排并提示换纸。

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

## HTTP / JSON API

所有 API 返回 JSON；错误返回 `{"ok": false, "error": "..."}` 与合适状态码。

| 方法与路径 | 说明 |
| --- | --- |
| `GET /healthz` | 健康检查 |
| `GET /api/jobs` | 任务列表（含目标摘要、记录数、状态） |
| `POST /api/jobs` | 建任务并生成初始排程；body：`{"targets": [3,3,3]}`（1～6 个 0～6 整数，也接受 `"2,2,2"` 字符串）→ 201 含完整 state |
| `GET /api/jobs/<id>` | 任务完整状态：目标、实曝合计、条带状态、台账、全部排程版本、当前计划 |
| `POST /api/jobs/<id>/records` | 登记实曝；body：`{"op_no":1,"start":1,"end":3,"seconds":2}` 或 `{"op_no":1,"strips":[1,2,3],"seconds":2}` |
| `POST /api/plan/preview` | 只算排程不落库：`{"targets":[6,0,6]}` |
| `GET /api/plan/preview?targets=6,0,6` | 同上的 GET 形式 |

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

- `jobs`：任务（相纸）、条带数、状态 `active/completed/spoiled`、超量明细、时间戳；
- `targets`：每条带目标秒数（0～6，`UNIQUE(job_id, strip_index)`）；
- `plan_versions` / `plan_steps`：每次排程一个版本；步骤含任务内全局唯一
  `op_no`、区间端点、开灯秒数、移板秒数、本步总用时；
- `actual_records`：实曝台账，`UNIQUE(job_id, op_no)` 保证一个操作号只有
  一条权威内容；`content_key` 为规范化内容指纹。

登记事务使用 `BEGIN IMMEDIATE` + `busy_timeout`，配合唯一约束保证
并发下“同号同内容幂等 / 同号异内容冲突退回”的语义。数据库开启 WAL。

## 测试与自测

```bash
pip install -r requirements.txt
python -m unittest discover -s tests -v
```

`tests/` 共 28 个用例，覆盖规划器最优性/边界/确定性/性能、表单与 API、
正常补曝全流程、重复幂等、冲突退回、部分实曝重排、不同覆盖范围重排、
误曝超量保留记录与停止续排、页面渲染与 404。

另有真实 HTTP 冒烟脚本（对 gunicorn 起服务后运行）：
`/tmp/darkroom-live/smoke.py`（不在仓库内），本轮 25 项检查全部通过。

## 目录结构

```
/workspace
├── app/
│   ├── __init__.py      # Flask 工厂、错误处理、健康检查
│   ├── planner.py       # 纯函数排程 DP 与内容校验
│   ├── db.py            # SQLite 连接/Schema
│   ├── service.py      # 建任务、登记事务、重排、状态机
│   ├── routes.py        # 页面路由 + /api JSON 接口
│   ├── templates/       # base/index/new/job/404（中文 UI）
│   └── static/          # style.css、app.js（数量联动/预填增强）
├── tests/               # unittest 套件（28 例）
├── wsgi.py              # gunicorn 入口（wsgi:app）
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
├── .dockerignore / .gitignore
└── README.md
```

## 已知限制 / 未完成项

- 本构建沙箱内**没有 Docker CLI / daemon**（仅有容器环境与 `docker-init`），
  因此未在本机实际执行 `docker compose up --build`；已校验 Compose YAML、
  Dockerfile 引用与构建上下文，并使用与镜像相同的 Python 3.11、
  相同版本的 Flask/gunicorn 和同一 `wsgi:app` 入口在本机以 gunicorn
  （2 worker + gthread）完成了真实 HTTP 全流程验证。
- 未引入浏览器自动化（Playwright）点击测试；页面行为由 Flask test client
  与真实 HTTP 请求覆盖，前端 JS 仅做数量行联动与表单预填，核心流程
  不依赖 JavaScript。
- 定位为单工位暗房工具，未做登录/多用户与权限；SQLite 适合小规模并发。
