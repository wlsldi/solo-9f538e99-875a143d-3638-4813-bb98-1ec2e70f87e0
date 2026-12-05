# 发布事件外键 · Flask 值班处置台

给仍在持续接收发布事件的 PostgreSQL 表 `release_events` 补外键，并提供一个 Flask 值班页，
完成「缺单事件即时拒收 → 旧孤儿可查 → 补录发布单 / 勾选隔离 → 故障批次逐条处置与重试 →
整批退回 → 原表清零后验证外键真实状态」的闭环。

## 功能对照（需求 → 实现）

| 需求 | 实现 |
| --- | --- |
| 给仍在接收事件的表补外键 | `db/init/03_fk_not_valid.sql` 给 `release_events.release_order_id` 加 `fk_release_events_release_order` → `release_orders(id)`，策略为 `NOT VALID` |
| 启用后新缺单事件立即被数据库拒收 | 外键对新写入立即生效；`POST /api/events/report` 捕获 `ForeignKeyViolation` 返回 `409 foreign_key_violation`（含 PG 原始 `DETAIL`） |
| 正常上报照常入库 | 引用有效发布单的事件 `201` 入库，支持 `release_order_id` 或 `order_code` |
| 旧孤儿事件仍可查 | `NOT VALID` 不校验存量行；种子含 4 条旧孤儿（id 101–104，引用 9001–9004），页面与 API 始终可查 |
| 值班员补录发布单 | 页面②与 `POST /api/orders`，支持显式指定 ID（接续孤儿引用，如补 `id=9002`）或自动分配 |
| 勾选旧孤儿移入隔离表 | 页面④复选框 + `POST /api/quarantine`；隔离 = 同事务 `INSERT quarantine_events` + `DELETE release_events` |
| 提交隔离时重新核对 | 每条事件在独立事务内 `SELECT ... FOR UPDATE` 并复查发布单是否已存在；已补单的返回 `order_resolved` 留在原表 |
| 网页可让第二条写入隔离表时报错 | 勾选「注入第 2 条写入失败」后，后端在第 2 次隔离写入的事务里设置会话 GUC，由 `quarantine_fault_guard()` 触发器 `RAISE EXCEPTION`（SQLSTATE P0001） |
| 失败事件留在原表；本批已隔离事件可保留或随批退回 | 每事件独立事务，单条失败只回滚本条；批次落 `quarantine_batches` + `quarantine_event_log`；`POST /api/quarantine/batches/<id>/return` 整批退回，也可单条退回 |
| 页面列出实际隔离与仍在原表的事件 | 页面⑤隔离表、④/⑥原表孤儿与最近事件、⑦批次与逐条日志；首屏服务端渲染，动作后以 `/api/state` 对应的数据刷新 |
| 重试不能重复隔离 | 隔离表主键沿用原事件 id；重试时原表已无该行 → `already_quarantined` 跳过；数据库层也有主键保护 |
| 原表无孤儿后网页发起验证并查看 PG 实际状态 | `POST /api/fk/validate` 执行 `ALTER TABLE ... VALIDATE CONSTRAINT`；`GET /api/fk/status` 直接查 `pg_constraint.convalidated / pg_get_constraintdef`，页面①展示真实布尔状态 |
| Docker Compose 启动网页和数据库 | `docker-compose.yml`（postgres:15-alpine + 构建 Flask 镜像），db 健康检查通过后 web 才启动，init SQL 自动执行 |

## 目录结构

```
docker-compose.yml          # 一键启动 db + web
Dockerfile                  # python:3.12-slim + gunicorn，非 root 运行
requirements.txt
wsgi.py                     # gunicorn 入口
.dockerignore
db/init/
  01_schema.sql             # release_orders / release_events / quarantine_events /
                            # quarantine_batches / quarantine_event_log + 故障注入触发器
  02_seed.sql               # 3 张发布单 + 4 条正常事件 + 4 条旧孤儿（幂等）
  03_fk_not_valid.sql       # 补 NOT VALID 外键（幂等）
app/
  factory.py  config.py  db.py  services.py  api.py  pages.py
  templates/duty.html       # 值班页（单页七区）
  static/app.css  static/app.js
scripts/
  init_db.sh                # 对任意 PostgreSQL 应用 db/init/*.sql
  run_local.sh              # 不用 Docker 时本地启动 gunicorn
  e2e_check.py              # 50 项断言的端到端验收（打 HTTP API）
  demo_walkthrough.sh       # 人工可读的实测走查转录（含 psql 交叉核对）
```

## 用 Docker Compose 启动（推荐）

```bash
cd /workspace
docker compose up --build
# 值班页：      http://localhost:8000/duty
# 健康检查：    http://localhost:8000/healthz
# PostgreSQL：  localhost:5432  库 release_duty  用户 gsb  密码 gsb-pass-2026
```

首次启动时 db 容器按文件名顺序执行 `db/init/01..03`：建表 → 种子（含 4 条旧孤儿）→
建立 `NOT VALID` 外键。web 等 db 健康后启动。重复 `up` 不会重新跑 init（数据在命名卷
`pgdata` 中）；要回到初始演示状态：

```bash
docker compose down -v      # 删除卷，下次 up 重新初始化
docker compose up --build
```

## 不用 Docker 的本地核验方式

需要一个 PostgreSQL 15（或兼容版本）和 Python 3.11+：

```bash
export DATABASE_URL='postgresql://postgres@127.0.0.1:5439/release_duty'
PGHOST=127.0.0.1 PGPORT=5439 PGUSER=postgres scripts/init_db.sh
DATABASE_URL="$DATABASE_URL" GUNICORN_BIN=gunicorn scripts/run_local.sh   # :8000
# 另开终端：
BASE_URL=http://127.0.0.1:8000 python3 scripts/e2e_check.py               # 50 项断言
BASE_URL=http://127.0.0.1:8000 PSQL=psql PG_DSN="$DATABASE_URL" \
  scripts/demo_walkthrough.sh                                            # 带数据库核对的走查
```

## 主要 HTTP API

| 方法与路径 | 说明 |
| --- | --- |
| `GET /duty` | 值班页 HTML |
| `GET /api/state` | 页面全量状态：外键状态、发布单、原表孤儿/最近事件、隔离表、批次、日志 |
| `GET /api/fk/status` | 直接读 `pg_constraint` 的外键验证状态与计数 |
| `POST /api/fk/validate` | 执行 `VALIDATE CONSTRAINT`；仍有孤儿时返回 409 与 PG 错误，`convalidated` 保持 false |
| `POST /api/orders` | 补录发布单：`{"id":9002,"order_code":"REL-...","title":"..."}`（`id` 可省略） |
| `POST /api/events/report` | 上报事件：`{"release_order_id":9999}` 或 `{"order_code":"REL-..."}`；缺单 → 409 |
| `POST /api/quarantine` | `{"ids":[101,102],"fault_inject":false}`；返回批次号与逐条结果 |
| `POST /api/quarantine/batches/<uuid>/return` | 整批退回隔离事件（可带 `ids` 子集）；外键仍不满足的条目逐条被拒、留在隔离表 |
| `POST /api/quarantine/events/<id>/return` | 单条退回 |

## 事务与幂等语义（关键设计）

1. **每条事件一个事务**：隔离时先 `SELECT ... FOR UPDATE` 复查，再做隔离表插入 + 原表删除 +
   日志，最后提交。第 2 条注入故障失败只回滚第 2 条，第 1/3/4 条已提交，符合「失败留在原表、
   本批已隔离可保留」。
2. **提交时重新核对**：勾选到提交之间若有人补了发布单，该事件复查到 `release_orders` 已存在，
   结果为 `order_resolved`，不移动。
3. **重试幂等**：已隔离事件不在原表（隔离表主键即原事件 id），重试得到 `already_quarantined`；
   即使重复提交同一勾选列表也不会产生第二条隔离行。
4. **退回同样受外键约束**：把隔离事件插回 `release_events` 时外键照常生效；发布单仍缺则该条
   退回失败并留在隔离表，补齐后再退即可成功。
5. **外键验证的真实状态**：`NOT VALID` 时 `pg_constraint.convalidated=false` 但约束对新写入
   强制；`VALIDATE CONSTRAINT` 成功后变为 `true`，且约束定义中 `NOT VALID` 字样消失。

## 实测结果（在构建沙箱中用真实 PostgreSQL 15.18 + Gunicorn/Flask 3.0.3 完成）

> 本环境没有 Docker 守护进程且禁止用户命名空间，无法在此实际运行 `docker compose up`；
> 已用 Compose v2.39.1 独立二进制执行 `docker compose config` 校验编排文件（退出码 0），
> 并把同一套 `db/init/*.sql` 在用户态解压的 PostgreSQL 15.18 上初始化、用同一 Flask 代码
> 经 Gunicorn 跑通全部场景。Compose 路径的差异仅在于数据库/镜像由容器提供，SQL 与应用代码一致。

- `scripts/e2e_check.py`：**50 项断言全部通过**（`50 通过, 0 失败`），覆盖外键初始
  `convalidated=false`、缺单 409 且 PG 报错 `Key (release_order_id)=(9999) is not present in
  table "release_orders"`、正常 201、故障批 `101/103/104 quarantined` + `102 write_failed`
  （错误含 `FAULT_INJECTION` 触发器信息）、补单 9002 后重试四条分别为
  `already_quarantined×3 / order_resolved×1`、缺单状态整批退回被外键逐条拒绝、补
  9001/9003/9004 后整批退回成功、`VALIDATE` 后 `convalidated=true`、最终重试零隔离。
- `scripts/demo_walkthrough.sh` 转录（留档于 `verification/demo_walkthrough.log`）完整复现任务指定
  动线，psql 交叉核对：故障批后 `quarantine_events = {101,103,104}`、原表孤儿仅剩 `102`；
  补单重试后隔离表仍为 `{101,103,104}`、原表孤儿 `0`；最终
  `convalidated=t`，约束定义变为 `FOREIGN KEY (release_order_id) REFERENCES release_orders(id)`。
- 值班页 `/duty` 首屏与故障中途状态均 HTTP 200：初始渲染 4 个孤儿勾选框与
  「已生效·未完成全量验证 (NOT VALID)」徽章；故障中途页仅 `102` 带勾选框，隔离区出现
  101/103/104 与「故障批」标签、批次「整批退回」按钮和 `write_failed / FAULT_INJECTION` 日志；
  静态 JS/CSS 以正确 MIME 提供，`node --check app.js` 通过，`python -m compileall` 通过。

## 待补事项 / 已知限制

1. **未在本沙箱实跑 Docker Compose**（环境无 dockerd、无 root、user namespace 被禁）；
   编排已通过 `compose config` 校验，镜像依赖（Flask/psycopg2-binary/gunicorn）与本地核验
   所用版本完全一致，但容器内首次初始化的端到端启动建议在有 Docker 的环境执行一次
   `docker compose up --build` 确认。
2. 值班页目前**无登录/权限/审计鉴权**，`operator` 为表单/请求自带字段；生产使用应接 SSO 与
   CSRF 保护，并把 `SECRET_KEY` 与数据库密码改为密钥管理。
3. 故障注入触发器 `trg_quarantine_fault_guard` 是显式测试钩子（仅当会话 GUC 同时置位才触发），
   生产环境可按需要移除该触发器或改用独立测试环境。
4. 演示种子固定了 4 条孤儿与 ID 9001–9004；真实接入时可把 `02_seed.sql` 替换为历史数据迁移，
   外键上线流程不变（先 `NOT VALID` → 清理孤儿 → `VALIDATE`）。
5. 退回原表目前按事件逐条独立事务；若未来需要「整批原子退回」，可改为单事务 + 保存点，
   但那样一条缺单会导致整批退回失败，与当前「逐条报告、能退则退」的值班语义不同。
