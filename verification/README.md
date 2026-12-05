# 实测留档

本目录保存本次完工前的真实运行记录（构建沙箱无 Docker 守护进程，故在用户态解压的
PostgreSQL 15.18 + Python 3.11 虚拟环境中，用与容器内相同的 SQL 初始化脚本和相同的
Flask/Gunicorn 代码完成验证；`docker compose config` 已用 Compose v2.39.1 校验通过）。

- `e2e_check.log` —— `scripts/e2e_check.py` 的 50 项断言结果：**50 通过 / 0 失败**。
  覆盖：外键初始 `NOT VALID`、缺单事件 409 拒收、正常上报 201、故障批第 2 条写入失败、
  部分隔离落库、补单后重试不重复隔离、整批退回被外键拦截/补齐后成功、VALIDATE 后
  `convalidated=true`、最终重试零隔离。
- `demo_walkthrough.log` —— `scripts/demo_walkthrough.sh` 的人工走查转录，含每步 HTTP
  状态、API 响应体和 `psql` 对 `pg_constraint` / 两张事件表的交叉核对。

复现方式见仓库根 `README.md` 的「不用 Docker 的本地核验方式」。在装有 Docker 的环境中，
直接 `docker compose up --build` 后运行同一脚本即可（`BASE_URL=http://localhost:8000`）。
