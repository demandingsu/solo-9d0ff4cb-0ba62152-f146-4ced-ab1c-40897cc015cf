"""SQLite 连接、建表与写锁。

每个请求一条连接（WAL 模式），写事务用进程内写锁串行化，
保证“补遮挡框 + 停用旧裁图”在同一事务里原子完成。
"""
import sqlite3
import threading

from . import spatial
from .config import DB_PATH, ensure_dirs

write_lock = threading.RLock()

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS images (
        id         TEXT PRIMARY KEY,
        filename   TEXT NOT NULL,
        width      INTEGER NOT NULL,
        height     INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS image_keys (
        image_id  TEXT PRIMARY KEY REFERENCES images(id) ON DELETE CASCADE,
        image_key INTEGER NOT NULL UNIQUE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS occlusions (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        image_id   TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
        x          INTEGER NOT NULL,
        y          INTEGER NOT NULL,
        width      INTEGER NOT NULL,
        height     INTEGER NOT NULL,
        color      TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS crops (
        id                TEXT PRIMARY KEY,
        image_id          TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
        x                 INTEGER NOT NULL,
        y                 INTEGER NOT NULL,
        width             INTEGER NOT NULL,
        height            INTEGER NOT NULL,
        out_width         INTEGER NOT NULL,
        out_height        INTEGER NOT NULL,
        file_path         TEXT NOT NULL,
        active            INTEGER NOT NULL DEFAULT 1,
        deactivated_at    TEXT,
        deactivate_reason TEXT,
        created_at        TEXT NOT NULL,
        crop_key          INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_occlusions_image ON occlusions(image_id)",
    "CREATE INDEX IF NOT EXISTS idx_crops_image ON crops(image_id, active)",
]


def _apply_column_migrations(conn: sqlite3.Connection) -> None:
    """旧数据卷补列（ADD COLUMN 幂等检查），并给旧裁图补稳定 crop_key。"""
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(crops)")}
    if "crop_key" not in cols:
        conn.execute("ALTER TABLE crops ADD COLUMN crop_key INTEGER")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_crops_key ON crops(crop_key)")
    if conn.execute("SELECT COUNT(*) FROM crops WHERE crop_key IS NULL").fetchone()[0]:
        conn.execute(
            "UPDATE crops SET crop_key = rowid WHERE crop_key IS NULL"
        )


def init_db() -> None:
    """建表 + 建区域索引 + 旧卷回填，全部在一个事务里；迁移与写入互斥。"""
    ensure_dirs()
    with write_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            for stmt in SCHEMA:
                conn.execute(stmt)
            _apply_column_migrations(conn)
            spatial.initialize(conn)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()


def get_conn() -> sqlite3.Connection:
    # check_same_thread=False：同步路由由 FastAPI 线程池调度，
    # 连接本身仍是“每请求一条、不跨请求共享”，写事务再由 write_lock 串行化
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def get_db():
    """FastAPI 依赖：请求级连接，异常回滚、正常关闭。"""
    conn = get_conn()
    try:
        yield conn
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
