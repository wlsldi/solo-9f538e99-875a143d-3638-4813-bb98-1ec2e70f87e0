# 实测留档

本目录保存完工前的真实运行记录。构建沙箱无 Docker 守护进程，故在用户态解压的
PostgreSQL 15.20（Debian bookworm 官方 deb 解包到 `/tmp/pgroot`）+ Python 3.11 独立
target 目录（Flask 3.0.3 / psycopg2-binary 2.9.10 / gunicorn 23.0.0，与 `requirements.txt`
完全一致）中，用与容器内相同的 SQL 初始化脚本和相同的 Flask/Gunicorn 代码完成验证；
`docker compose config` 已用 Compose v2.39.1 独立二进制校验通过（退出码 0，命名卷 `pgdata`
保留）。

## 文件清单

- `e2e_check.log` —— `scripts/e2e_check.py` 的 **50 项断言：50 通过 / 0 失败**。
  覆盖：外键初始 `NOT VALID`、缺单事件 409 拒收、正常上报 201、故障批第 2 条写入失败、
  部分隔离落库、补单后重试不重复隔离、整批退回被外键拦截/补齐后成功、VALIDATE 后
  `convalidated=true`、最终重试零隔离。
- `demo_walkthrough.log` —— `scripts/demo_walkthrough.sh` 的人工走查转录，含每步 HTTP
  状态、API 响应体和 `psql` 对 `pg_constraint` / 两张事件表的交叉核对。
- `jsonl_import_check.log` —— `scripts/jsonl_import_check.py` 的 **74 项断言：74 通过 / 0
  失败**。覆盖 JSONL 乱序导入、幂等沿用、撞 ID/撞单号/文件内冲突、缺单（ID 与单号两种引用）、
  坏 JSON/未知类型/空文件/超限、每次拒收后的库内零残留、导入与值班员补单的确定性并发交错、
  原上报入口与裸 SQL 的外键即时拒收。
- `jsonl_walkthrough.log` —— `scripts/jsonl_walkthrough.sh` 的人工可读走查：乱序导入返回
  实际新增单数/事件数、撞单 422 带行号且 psql 核对计数不变、并发段补单在导入持锁期间阻塞、
  放行后导入 200 而补单 409、最终裸 SQL 缺单写入被 PG 外键拒绝且零泄漏。

## 复现方式

不用 Docker 时（见根 `README.md` 的「不用 Docker 的本地核验方式」）：

```bash
# 1. 初始化库（对任意 PostgreSQL 15 应用 db/init/*.sql）
PGHOST=127.0.0.1 PGPORT=5439 PGUSER=gsb scripts/init_db.sh
# 2. 启动应用（并发钩子测试请用单 worker 多线程）
DATABASE_URL=... gunicorn --workers 1 --threads 8 wsgi:app
# 3. 两套验收
BASE_URL=http://127.0.0.1:8000 python3 -I scripts/jsonl_import_check.py
BASE_URL=http://127.0.0.1:8000 python3 scripts/e2e_check.py
# 4. 人工走查
BASE_URL=http://127.0.0.1:8000 PSQL=psql PG_DSN=... bash scripts/jsonl_walkthrough.sh
```

在装有 Docker 的环境中，直接 `docker compose up --build`（沿用命名卷 `pgdata`）后，
把 `BASE_URL` 改为 `http://localhost:8000` 运行同一套脚本即可；Compose 默认 2 worker，
若要复现进程内并发钩子，可在命令行临时覆盖为
`docker compose run --rm -e GUNICORN_CMD_ARGS="--workers=1 --threads=8" -p 8000:8000 web`，
业务功能本身在多 worker 下同样正确（依赖数据库行/表锁，不依赖进程内钩子）。
