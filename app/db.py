"""SQLite 连接与建表。所有区间为零基、含起点、不含终点，单位毫米。"""
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS parent_rolls (
    roll_id   TEXT PRIMARY KEY,
    length_mm INTEGER NOT NULL CHECK (length_mm > 0)
);

CREATE TABLE IF NOT EXISTS inspected_intervals (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id  TEXT NOT NULL REFERENCES parent_rolls(roll_id) ON DELETE CASCADE,
    start_mm INTEGER NOT NULL,
    end_mm   INTEGER NOT NULL,
    CHECK (start_mm >= 0 AND start_mm < end_mm)
);
CREATE INDEX IF NOT EXISTS idx_insp_roll ON inspected_intervals(roll_id, start_mm, end_mm);

CREATE TABLE IF NOT EXISTS splice_orders (
    roll_id          TEXT PRIMARY KEY,
    version          INTEGER NOT NULL,
    total_length_mm  INTEGER NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS segments (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id     TEXT NOT NULL REFERENCES splice_orders(roll_id) ON DELETE CASCADE,
    seq         INTEGER NOT NULL,
    source_type TEXT NOT NULL CHECK (source_type IN ('parent', 'roll')),
    source_ref  TEXT NOT NULL,
    start_mm    INTEGER NOT NULL,
    end_mm      INTEGER NOT NULL,
    reversed    INTEGER NOT NULL DEFAULT 0,
    UNIQUE (roll_id, seq),
    CHECK (start_mm >= 0 AND start_mm < end_mm)
);
CREATE INDEX IF NOT EXISTS idx_seg_roll ON segments(roll_id, seq);

-- 每卷未检区间覆盖（提交接卷单时预计算；改单只重算本卷，跳过下游卷）。
-- orientation: 0 = 成品卷坐标与母卷坐标同向；1 = 反向（倒卷复合结果）。
CREATE TABLE IF NOT EXISTS coverage (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id         TEXT NOT NULL REFERENCES splice_orders(roll_id) ON DELETE CASCADE,
    start_mm        INTEGER NOT NULL,
    end_mm          INTEGER NOT NULL,
    parent_roll_id  TEXT NOT NULL,
    parent_start_mm INTEGER NOT NULL,
    parent_end_mm   INTEGER NOT NULL,
    orientation     INTEGER NOT NULL DEFAULT 0,
    CHECK (start_mm < end_mm AND parent_start_mm < parent_end_mm)
);
CREATE INDEX IF NOT EXISTS idx_cov_roll ON coverage(roll_id, start_mm, end_mm);

-- 每卷完整来源映射（不论是否已检），与 coverage 同时预计算、同一快照语义：
-- 改单只重算本卷，跳过下游卷。补检开单/确认按它解析母卷位置。
CREATE TABLE IF NOT EXISTS source_map (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id         TEXT NOT NULL REFERENCES splice_orders(roll_id) ON DELETE CASCADE,
    start_mm        INTEGER NOT NULL,
    end_mm          INTEGER NOT NULL,
    parent_roll_id  TEXT NOT NULL,
    parent_start_mm INTEGER NOT NULL,
    parent_end_mm   INTEGER NOT NULL,
    orientation     INTEGER NOT NULL DEFAULT 0,
    CHECK (start_mm < end_mm AND parent_start_mm < parent_end_mm)
);
CREATE INDEX IF NOT EXISTS idx_src_roll ON source_map(roll_id, start_mm, end_mm);

-- 补检单：开单时按当时来源快照记下母卷位置，确认时再核对。
-- status: open 待确认 / confirmed 已确认 / rejected 已退回。
CREATE TABLE IF NOT EXISTS reinspect_orders (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    roll_id       TEXT NOT NULL,
    start_mm      INTEGER NOT NULL,
    end_mm        INTEGER NOT NULL,
    status        TEXT NOT NULL DEFAULT 'open'
                  CHECK (status IN ('open', 'confirmed', 'rejected')),
    order_version INTEGER NOT NULL,
    created_at    TEXT NOT NULL,
    closed_at     TEXT,
    result        TEXT,
    CHECK (start_mm >= 0 AND start_mm < end_mm)
);

-- 开单时记下的母卷位置（规范化后的段：跨裁段、间接引用、倒卷均已展开）。
CREATE TABLE IF NOT EXISTS reinspect_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL REFERENCES reinspect_orders(id) ON DELETE CASCADE,
    seq             INTEGER NOT NULL,
    fstart_mm       INTEGER NOT NULL,
    fend_mm         INTEGER NOT NULL,
    parent_roll_id  TEXT NOT NULL,
    parent_start_mm INTEGER NOT NULL,
    parent_end_mm   INTEGER NOT NULL,
    orientation     INTEGER NOT NULL DEFAULT 0,
    UNIQUE (order_id, seq),
    CHECK (fstart_mm < fend_mm AND parent_start_mm < parent_end_mm)
);

-- 已确认补检的母卷坐标覆盖：未检查询按母卷坐标扣除。
-- 独立于 inspected_intervals，重导已检 CSV 不影响，补检持续生效。
CREATE TABLE IF NOT EXISTS reinspect_coverage (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        INTEGER NOT NULL REFERENCES reinspect_orders(id) ON DELETE CASCADE,
    parent_roll_id  TEXT NOT NULL,
    start_mm        INTEGER NOT NULL,
    end_mm          INTEGER NOT NULL,
    CHECK (start_mm < end_mm)
);
CREATE INDEX IF NOT EXISTS idx_reinsp_cov ON reinspect_coverage(parent_roll_id, start_mm, end_mm);
"""


def connect(db_path):
    """isolation_level=None：事务由调用方显式 BEGIN/COMMIT/ROLLBACK 控制。"""
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def init_db(db_path):
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")  # 读写不互斥，支撑查询快照
        conn.executescript(SCHEMA)
    finally:
        conn.close()
