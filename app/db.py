"""PostgreSQL 连接管理：每个请求从连接池借还连接。

服务层在需要逐事件独立事务时直接对借出的连接 commit/rollback，
请求结束时由 Flask teardown 归还连接池。
"""

import contextlib
import json
import uuid as uuid_lib

import psycopg2
import psycopg2.extras
import psycopg2.pool
from flask import current_app, g
from psycopg2.extensions import AsIs, register_adapter

# 让 jsonb 列默认反序列化为 dict/list，而不是字符串
psycopg2.extras.register_default_jsonb(loads=json.loads, globally=True)


# 本环境的 psycopg2 未内置 uuid.UUID 适配器，统一注册为带 ::uuid 转换的字面量。
# UUID 的字符串形式格式固定（十六进制+连字符），不存在注入风险。
def _adapt_uuid(value):
    return AsIs("'%s'::uuid" % str(value))


register_adapter(uuid_lib.UUID, _adapt_uuid)


def init_pool(app):
    app.extensions["pg_pool"] = psycopg2.pool.ThreadedConnectionPool(
        minconn=0,
        maxconn=10,
        dsn=app.config["DATABASE_URL"],
    )


def get_conn():
    """返回当前请求复用的连接（RealDict 游标由调用方指定）。"""
    if "pg_conn" not in g:
        g.pg_conn = current_app.extensions["pg_pool"].getconn()
    return g.pg_conn


def close_conn(_exc=None):
    conn = g.pop("pg_conn", None)
    if conn is not None:
        try:
            # 归还前确保没有遗留事务
            if not conn.closed and conn.status != psycopg2.extensions.STATUS_READY:
                conn.rollback()
        finally:
            current_app.extensions["pg_pool"].putconn(conn)


def dict_cursor(conn):
    return conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)


@contextlib.contextmanager
def transaction(conn, isolation_level=None):
    """显式事务上下文：正常退出 commit，任何异常 rollback，绝不留下脏事务。

    用法::

        with transaction(conn, ISOLATION_LEVEL_REPEATABLE_READ) as cur:
            cur.execute(...)

    - 进入前先 rollback，清掉连接上可能残留的 aborted transaction；
    - 隔离级别在事务块开启前设置，退出后恢复默认，避免污染连接池中的复用连接；
    - psycopg2 的 set_isolation_level 会在非默认级别下隐式 commit，
      因此必须在 rollback 之后、新事务开始之前调用，绝不能在失败事务里调用。
    """
    conn.rollback()
    previous = conn.isolation_level
    if isolation_level is not None:
        conn.set_isolation_level(isolation_level)
    try:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        # 此时事务已结束（commit 或 rollback），恢复级别不会触发隐式提交
        if isolation_level is not None:
            conn.set_isolation_level(previous)
