-- =====================================================================
-- 02_seed.sql
-- 初始演示数据：
--   * 3 张已存在的发布单（id 1..3）
--   * 4 条正常事件（引用有效发布单）
--   * 4 条旧孤儿事件（release_order_id = 9001..9004，发布单从未存在）
-- 幂等：按显式主键 ON CONFLICT DO NOTHING，可重复执行。
-- =====================================================================

INSERT INTO release_orders (id, order_code, title) VALUES
    (1, 'REL-2026-0001', '春季发布单'),
    (2, 'REL-2026-0002', '数据平台发布单'),
    (3, 'REL-2026-0003', '值班热修发布单')
ON CONFLICT (id) DO NOTHING;

-- 正常上报事件：外键启用后也能照常入库
INSERT INTO release_events
    (id, release_order_id, event_type, payload, source, created_at)
VALUES
    (1, 1, 'published', '{"version": "1.0.0"}'::jsonb,        'ci-pipeline', now() - interval '3 day'),
    (2, 1, 'published', '{"version": "1.0.1"}'::jsonb,        'ci-pipeline', now() - interval '2 day'),
    (3, 2, 'published', '{"service": "ingest-worker"}'::jsonb, 'event-bus',  now() - interval '1 day'),
    (4, 3, 'hotfix',    '{"ticket": "INC-77", "scope": "auth"}'::jsonb, 'duty-cli', now() - interval '6 hour')
ON CONFLICT (id) DO NOTHING;

-- 旧孤儿事件：外键补建之前就已落库，引用的发布单不存在
INSERT INTO release_events
    (id, release_order_id, event_type, payload, source, created_at)
VALUES
    (101, 9001, 'published', '{"legacy": true, "note": "旧系统遗留孤儿 A"}'::jsonb, 'legacy-import', now() - interval '30 day'),
    (102, 9002, 'published', '{"legacy": true, "note": "旧系统遗留孤儿 B"}'::jsonb, 'legacy-import', now() - interval '29 day'),
    (103, 9003, 'rollout',   '{"legacy": true, "note": "旧系统遗留孤儿 C"}'::jsonb, 'legacy-import', now() - interval '28 day'),
    (104, 9004, 'published', '{"legacy": true, "note": "旧系统遗留孤儿 D"}'::jsonb, 'legacy-import', now() - interval '27 day')
ON CONFLICT (id) DO NOTHING;

-- 让 identity 序列越过显式种子 id，避免后续自动分配撞号
SELECT setval(
    pg_get_serial_sequence('release_orders', 'id'),
    GREATEST((SELECT COALESCE(max(id), 1) FROM release_orders), 1)
);
SELECT setval(
    pg_get_serial_sequence('release_events', 'id'),
    GREATEST((SELECT COALESCE(max(id), 1) FROM release_events), 1)
);
