-- =====================================================================
-- 03_fk_not_valid.sql
-- 给“仍在接收发布事件”的 release_events 补外键。
--
-- 关键策略：ADD CONSTRAINT ... NOT VALID
--   * 约束立即生效：此后任何 INSERT/UPDATE 若引用不存在的发布单，
--     PostgreSQL 直接报 foreign_key_violation 拒收；
--   * 但不扫描/校验存量行：4 条旧孤儿事件原样保留、仍可查询；
--   * 待孤儿被补单或移入隔离表、原表无孤儿后，在网页发起
--     ALTER TABLE ... VALIDATE CONSTRAINT，pg_constraint.convalidated
--     才会变为 true（网页直接读取该系统视图展示真实状态）。
-- 幂等：约束已存在则跳过。
-- =====================================================================

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint c
        WHERE c.conname = 'fk_release_events_release_order'
          AND c.conrelid = 'public.release_events'::regclass
          AND c.contype = 'f'
    ) THEN
        ALTER TABLE public.release_events
            ADD CONSTRAINT fk_release_events_release_order
            FOREIGN KEY (release_order_id)
            REFERENCES public.release_orders (id)
            NOT VALID;

        RAISE NOTICE '外键 fk_release_events_release_order 已以 NOT VALID 建立：新写入立即受限，存量孤儿暂不校验';
    ELSE
        RAISE NOTICE '外键 fk_release_events_release_order 已存在，跳过';
    END IF;
END $$;

-- 如实记录当前验证状态，便于初始化日志核对
SELECT conname, convalidated, conislocal, pg_get_constraintdef(oid) AS definition
FROM pg_constraint
WHERE conname = 'fk_release_events_release_order';
