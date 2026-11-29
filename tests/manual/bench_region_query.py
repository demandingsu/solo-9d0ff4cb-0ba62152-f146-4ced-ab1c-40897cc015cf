"""区域查询开销对比：同一张合照带不同量的“远处记录”补框。

用法（在项目根目录）：
    .venv/bin/python tests/manual/bench_region_query.py

对比三档（新框都在左下角，远处记录铺在右上角）：
- 本图 0 条远处记录、其他合照 0 条 —— 基线；
- 本图 20000 条远处记录 —— 验证“同一张合照记录多”；
- 本图 0 条远处记录、其他合照 20000 条 —— 验证别张合照的记录量不影响本图。
分别计时：
- 旧实现：取回整张合照的全部旧框 + 全图掩膜 + 全量裁图逐条判断；
- 新实现：区域索引只取相交记录 + 新框大小的掩膜。
不经过 HTTP，直接调用同一套 services / spatial 代码，排除网络与服务框架开销。
"""
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT))

IMG_W, IMG_H = 4000, 3000
NEW_BOX = (400, 2200, 400, 300)  # 左下角，远离远处的记录


def _fresh_db():
    os.environ["APP_DATA_DIR"] = tempfile.mkdtemp(prefix="bench-region-")
    import importlib
    import app.config as config
    import app.database as database
    import app.spatial as spatial
    import app.services as services
    for mod in (config, database, spatial, services):
        importlib.reload(mod)
    config.ensure_dirs()
    database.init_db()
    return config, database, spatial, services


def _seed_other(conn, n_other):
    """另一张合照：同样铺 n_other 条远处记录，验证不拖累本图查询。"""
    other = "bench-other"
    conn.execute(
        "INSERT INTO images (id, filename, width, height, created_at) "
        "VALUES (?, 'other.png', ?, ?, '2026-01-01T00:00:00Z')",
        (other, IMG_W, IMG_H),
    )
    occ_rows, crop_rows = [], []
    for i in range(n_other):
        x = 2000 + (i % 800) * 2
        y = 100 + (i // 800) * 2
        if i % 2 == 0:
            occ_rows.append((other, x, y, 2, 2, "#000000"))
        else:
            crop_rows.append((f"{other}-c{i}", other, x, y))
    conn.executemany(
        "INSERT INTO occlusions (image_id, x, y, width, height, color, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, '2026-01-01T00:00:00Z')", occ_rows,
    )
    conn.executemany(
        "INSERT INTO crops (id, image_id, x, y, width, height, out_width, out_height, "
        "file_path, active, created_at, crop_key) "
        "VALUES (?, ?, ?, ?, 2, 2, 2, 2, 'other.png', 1, '2026-01-01T00:00:00Z', NULL)",
        crop_rows,
    )
    conn.execute(
        "UPDATE crops SET crop_key = rowid WHERE crop_key IS NULL AND image_id = ?",
        (other,),
    )
    conn.commit()


def _seed(conn, image_id, n_far):
    """同一张合照：右上区域铺 n_far 条旧记录（遮挡框与裁图交替）。"""
    conn.execute(
        "INSERT INTO images (id, filename, width, height, created_at) "
        "VALUES (?, 'bench.png', ?, ?, '2026-01-01T00:00:00Z')",
        (image_id, IMG_W, IMG_H),
    )
    occ_rows, crop_rows = [], []
    for i in range(n_far):
        x = 2000 + (i % 800) * 2
        y = 100 + (i // 800) * 2
        if i % 2 == 0:
            occ_rows.append((image_id, x, y, 2, 2, "#000000"))
        else:
            crop_rows.append((f"{image_id}-c{i}", image_id, x, y, 2, 2))
    conn.executemany(
        "INSERT INTO occlusions (image_id, x, y, width, height, color, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, '2026-01-01T00:00:00Z')", occ_rows,
    )
    conn.executemany(
        "INSERT INTO crops (id, image_id, x, y, width, height, out_width, out_height, "
        "file_path, active, created_at, crop_key) "
        "VALUES (?, ?, ?, ?, ?, ?, 2, 2, 'bench.png', 1, '2026-01-01T00:00:00Z', NULL)",
        crop_rows,
    )
    conn.execute(
        "UPDATE crops SET crop_key = rowid WHERE crop_key IS NULL AND image_id = ?",
        (image_id,),
    )
    conn.commit()


def _near_crops(conn, image_id, n_near=50):
    """新框附近的在用裁图（与新像素相交），用于停用判断。"""
    rows = []
    for i in range(n_near):
        x = NEW_BOX[0] + (i % 10) * 30
        y = NEW_BOX[1] + (i // 10) * 50
        rows.append((f"{image_id}-n{i}", image_id, x, y, 40, 60))
    conn.executemany(
        "INSERT INTO crops (id, image_id, x, y, width, height, out_width, out_height, "
        "file_path, active, created_at, crop_key) "
        "VALUES (?, ?, ?, ?, ?, ?, 40, 60, 'bench.png', 1, '2026-01-01T00:00:00Z', NULL)",
        rows,
    )
    conn.execute(
        "UPDATE crops SET crop_key = rowid WHERE crop_key IS NULL AND image_id = ?",
        (image_id,),
    )
    conn.commit()


def _time(fn, repeats=5):
    fn()  # 预热
    samples = []
    for _ in range(repeats):
        t = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - t) * 1000)
    return statistics.median(samples)


def run(label, n_far, n_other=0):
    config, database, spatial, services = _fresh_db()
    conn = database.get_conn()
    image_id = "bench-image"
    try:
        _seed(conn, image_id, n_far)
        _near_crops(conn, image_id)
        if n_other:
            _seed_other(conn, n_other)
        conn.commit()
        # 让区域索引与基表一致（等价于启动时回填）
        database.init_db()
        conn = database.get_conn()
        image_key = spatial.ensure_image_key(conn, image_id)
        conn.commit()

        # --- 旧实现：全表取回 + 全图掩膜 ---
        def old_way():
            rows = conn.execute(
                "SELECT x, y, width, height FROM occlusions WHERE image_id = ? ORDER BY id",
                (image_id,),
            ).fetchall()
            boxes = [(r["x"], r["y"], r["width"], r["height"]) for r in rows]
            from PIL import Image, ImageDraw, ImageChops
            old_mask = Image.new("L", (IMG_W, IMG_H), 0)
            draw = ImageDraw.Draw(old_mask)
            for x, y, w, h in boxes:
                draw.rectangle([x, y, x + w - 1, y + h - 1], fill=255)
            new_mask = Image.new("L", (IMG_W, IMG_H), 0)
            draw = ImageDraw.Draw(new_mask)
            x, y, w, h = NEW_BOX
            draw.rectangle([x, y, x + w - 1, y + h - 1], fill=255)
            newly = ImageChops.subtract(new_mask, old_mask)
            count = sum(1 for v in newly.getdata() if v)
            crops = conn.execute(
                "SELECT id, x, y, width, height FROM crops "
                "WHERE image_id = ? AND active = 1", (image_id,)
            ).fetchall()
            hit = 0
            for c in crops:
                if newly.crop((c["x"], c["y"], c["x"] + c["width"],
                               c["y"] + c["height"])).getbbox() is not None:
                    hit += 1
            return count, hit

        # --- 新实现：区域索引 + 新框大小掩膜 ---
        def new_way():
            boxes = spatial.occlusions_in_region(conn, image_id, image_key, NEW_BOX)
            newly = services.find_newly_covered_pixels(boxes, NEW_BOX)
            count = services.count_newly_covered(newly)
            crops = spatial.active_crops_in_region(conn, image_id, image_key, NEW_BOX)
            hit = sum(
                1 for c in crops
                if services.crop_intersects_mask(
                    (c["x"], c["y"], c["width"], c["height"]), newly, NEW_BOX
                )
            )
            return count, hit

        old_ms = _time(old_way, repeats=3)
        new_ms = _time(new_way, repeats=10)
        assert old_way() == new_way(), (old_way(), new_way())

        n_occ = conn.execute(
            "SELECT COUNT(*) FROM occlusions WHERE image_id = ?", (image_id,)
        ).fetchone()[0]
        n_crop = conn.execute(
            "SELECT COUNT(*) FROM crops WHERE image_id = ?", (image_id,)
        ).fetchone()[0]
        n_other_occ = conn.execute(
            "SELECT COUNT(*) FROM occlusions WHERE image_id != ?", (image_id,)
        ).fetchone()[0]
        print(f"{label}：本图旧遮挡 {n_occ:6d} / 在用裁图 {n_crop:6d}，"
              f"其他合照旧遮挡 {n_other_occ:6d}，新框 {NEW_BOX[2]}x{NEW_BOX[3]}；"
              f"旧实现 {old_ms:9.2f} ms | 新实现 {new_ms:6.2f} ms | "
              f"提速 {old_ms / new_ms:7.1f}x")
        return label, old_ms, new_ms
    finally:
        conn.close()


if __name__ == "__main__":
    run("基线：本图无远处记录", 0)
    run("本图 20000 条远处记录", 20000)
    run("其他合照 20000 条记录、本图无远处记录", 0, n_other=20000)
