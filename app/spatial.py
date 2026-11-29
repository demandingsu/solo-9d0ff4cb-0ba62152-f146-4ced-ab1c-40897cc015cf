"""SQLite 空间索引：按区域找相交的旧遮挡框 / 在用裁图。

两条实现路径，启动时自动选择：

1. ``rtree``（优先）：两张 RTree 虚表，每行存
   ``(id, kmin, kmax, minx, maxx, miny, maxy)``。
   把图片的整数键也放进 RTree 维度，查询时同时按“哪张合照 + 哪个区域”收紧，
   不会因为库里别的合照记录很多而变慢。``rtree_i32`` 保存整数坐标，避免浮点误差。
2. ``index``（SQLite 未编译 RTree 时）：在基表上建
   ``(image_id, x, x+width, y, y+height)`` 表达式索引，仍按区域过滤，
   不再把这张合照的全部记录取回 Python 逐条判断。

RTree 的 ``id``：遮挡框直接用 ``occlusions.id``（AUTOINCREMENT，稳定）；
裁图用新增的 ``crops.crop_key``（登记时取 rowid，之后不再变动），
不用 ``crops.rowid``，避免 VACUUM 等操作重排 rowid 后索引悄悄错位。
索引表与基表在同一事务里写入；行数不一致时启动阶段整体重建。
"""
from __future__ import annotations

import sqlite3

MODE_RTREE = "rtree"
MODE_INDEX = "index"

_mode = MODE_INDEX

_RTREE_SCHEMA = [
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS occlusion_boxes USING rtree_i32(
        id, kmin, kmax, minx, maxx, miny, maxy
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS crop_boxes USING rtree_i32(
        id, kmin, kmax, minx, maxx, miny, maxy
    )
    """,
]

_INDEX_SCHEMA = [
    """
    CREATE INDEX IF NOT EXISTS idx_occlusions_region
    ON occlusions(image_id, x, (x + width), y, (y + height))
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_crops_region_active
    ON crops(image_id, x, (x + width), y, (y + height))
    WHERE active = 1
    """,
]


def mode() -> str:
    return _mode


def initialize(conn: sqlite3.Connection) -> str:
    """建索引并回填旧数据；在 init_db 的同一事务里完成，返回模式。"""
    global _mode

    _backfill_image_keys(conn)
    try:
        for stmt in _RTREE_SCHEMA:
            conn.execute(stmt)
    except sqlite3.OperationalError:
        # SQLite 未编译 RTree：清掉可能建了一半的虚表，退回表达式索引
        for name in ("occlusion_boxes", "crop_boxes"):
            try:
                conn.execute(f"DROP TABLE IF EXISTS {name}")
            except sqlite3.OperationalError:
                pass
        for stmt in _INDEX_SCHEMA:
            conn.execute(stmt)
        _mode = MODE_INDEX
        return _mode

    _rebuild_rtree_if_needed(conn)
    _mode = MODE_RTREE
    return _mode


# ---------------------------------------------------------------------------
# 图片键：RTree 的维度必须是数值，用稳定的整数键代替 TEXT image_id
# ---------------------------------------------------------------------------

def _backfill_image_keys(conn: sqlite3.Connection) -> None:
    """给旧数据卷里的图片补整数键；已有键不动。"""
    next_key = conn.execute(
        "SELECT COALESCE(MAX(image_key), 0) FROM image_keys"
    ).fetchone()[0]
    rows = conn.execute(
        "SELECT i.id FROM images i "
        "LEFT JOIN image_keys k ON k.image_id = i.id "
        "WHERE k.image_id IS NULL ORDER BY i.rowid"
    ).fetchall()
    for row in rows:
        next_key += 1
        conn.execute(
            "INSERT INTO image_keys (image_id, image_key) VALUES (?, ?)",
            (row[0], next_key),
        )


def ensure_image_key(conn: sqlite3.Connection, image_id: str) -> int:
    """取图片整数键；老卷或并发边界上缺失时即时补一个（在调用方事务内）。"""
    row = conn.execute(
        "SELECT image_key FROM image_keys WHERE image_id = ?", (image_id,)
    ).fetchone()
    if row is not None:
        return row[0]
    next_key = conn.execute(
        "SELECT COALESCE(MAX(image_key), 0) + 1 FROM image_keys"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO image_keys (image_id, image_key) VALUES (?, ?)",
        (image_id, next_key),
    )
    return next_key


# ---------------------------------------------------------------------------
# 写入索引（与业务写入同事务）
# ---------------------------------------------------------------------------

def index_occlusion(conn: sqlite3.Connection, image_key: int,
                    occlusion_id: int, box: tuple[int, int, int, int]) -> None:
    if _mode != MODE_RTREE:
        return
    x, y, width, height = box
    conn.execute(
        "INSERT INTO occlusion_boxes (id, kmin, kmax, minx, maxx, miny, maxy) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (occlusion_id, image_key, image_key, x, x + width, y, y + height),
    )


def index_crop(conn: sqlite3.Connection, image_key: int,
               crop_key: int, box: tuple[int, int, int, int]) -> None:
    if _mode != MODE_RTREE:
        return
    x, y, width, height = box
    conn.execute(
        "INSERT INTO crop_boxes (id, kmin, kmax, minx, maxx, miny, maxy) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (crop_key, image_key, image_key, x, x + width, y, y + height),
    )


# ---------------------------------------------------------------------------
# 区域查询
# ---------------------------------------------------------------------------

def occlusions_in_region(conn: sqlite3.Connection, image_id: str, image_key: int,
                         box: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """返回与 box 相交的旧遮挡框 (x, y, width, height)，不含不相交记录。"""
    x, y, width, height = box
    if _mode == MODE_RTREE:
        rows = conn.execute(
            "SELECT o.x, o.y, o.width, o.height FROM occlusion_boxes b "
            "JOIN occlusions o ON o.id = b.id "
            "WHERE b.kmin <= ? AND b.kmax >= ? "
            "AND b.minx < ? AND b.maxx > ? AND b.miny < ? AND b.maxy > ? "
            "ORDER BY o.id",
            (image_key, image_key, x + width, x, y + height, y),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT x, y, width, height FROM occlusions "
            "WHERE image_id = ? AND x < ? AND (x + width) > ? "
            "AND y < ? AND (y + height) > ? ORDER BY id",
            (image_id, x + width, x, y + height, y),
        ).fetchall()
    return [(r["x"], r["y"], r["width"], r["height"]) for r in rows]


def active_crops_in_region(conn: sqlite3.Connection, image_id: str, image_key: int,
                           box: tuple[int, int, int, int]) -> list[sqlite3.Row]:
    """返回与 box 相交、仍在用的裁图行（id/x/y/width/height）。"""
    x, y, width, height = box
    if _mode == MODE_RTREE:
        return conn.execute(
            "SELECT c.id, c.x, c.y, c.width, c.height FROM crop_boxes b "
            "JOIN crops c ON c.crop_key = b.id "
            "WHERE b.kmin <= ? AND b.kmax >= ? "
            "AND b.minx < ? AND b.maxx > ? AND b.miny < ? AND b.maxy > ? "
            "AND c.active = 1 ORDER BY c.crop_key",
            (image_key, image_key, x + width, x, y + height, y),
        ).fetchall()
    return conn.execute(
        "SELECT id, x, y, width, height FROM crops "
        "WHERE image_id = ? AND active = 1 AND x < ? AND (x + width) > ? "
        "AND y < ? AND (y + height) > ? ORDER BY crop_key",
        (image_id, x + width, x, y + height, y),
    ).fetchall()


# ---------------------------------------------------------------------------
# 旧卷升级回填
# ---------------------------------------------------------------------------

def _rebuild_rtree_if_needed(conn: sqlite3.Connection) -> None:
    """RTree 行数与基表不一致（典型是旧卷首次升级）时整体重建。"""
    for box_table, insert_sql, count_sql in (
        (
            "occlusion_boxes",
            "INSERT INTO occlusion_boxes (id, kmin, kmax, minx, maxx, miny, maxy) "
            "SELECT o.id, k.image_key, k.image_key, o.x, o.x + o.width, o.y, o.y + o.height "
            "FROM occlusions o JOIN image_keys k ON k.image_id = o.image_id",
            "SELECT COUNT(*) FROM occlusions o "
            "JOIN image_keys k ON k.image_id = o.image_id",
        ),
        (
            "crop_boxes",
            "INSERT INTO crop_boxes (id, kmin, kmax, minx, maxx, miny, maxy) "
            "SELECT c.crop_key, k.image_key, k.image_key, c.x, c.x + c.width, "
            "c.y, c.y + c.height FROM crops c "
            "JOIN image_keys k ON k.image_id = c.image_id "
            "WHERE c.crop_key IS NOT NULL",
            "SELECT COUNT(*) FROM crops c "
            "JOIN image_keys k ON k.image_id = c.image_id "
            "WHERE c.crop_key IS NOT NULL",
        ),
    ):
        box_count = conn.execute(f"SELECT COUNT(*) FROM {box_table}").fetchone()[0]
        base_count = conn.execute(count_sql).fetchone()[0]
        if box_count != base_count:
            conn.execute(f"DELETE FROM {box_table}")
            conn.execute(insert_sql)