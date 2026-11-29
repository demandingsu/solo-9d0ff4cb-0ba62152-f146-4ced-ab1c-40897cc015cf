"""补框加速：区域索引、像素缓冲范围、失败重试语义与旧卷升级。

- 新盖住像素沿新框边缘/旧框重叠处的计数必须准确，且重叠只扣一次；
- 按区域查旧框/在用裁图，远处的大量记录不参与计算；
- 新登记的裁图从下一次补框起参与判断；
- 补框失败（如事务写库出错）时旧记录与链接状态保持不变，重试不受失败框影响；
- 旧数据卷（无空间索引）启动后可按区域查，升级后的计数与升级前一致。
"""
import sqlite3
from pathlib import Path

from PIL import Image

from .conftest import make_png, upload


def _new_crop(client, img_id, box, out=(10, 10)):
    x, y, w, h = box
    r = client.post(f"/images/{img_id}/crops",
                    json={"x": x, "y": y, "width": w, "height": h,
                          "out_width": out[0], "out_height": out[1]})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _add_occ(client, img_id, box, color="#000000"):
    x, y, w, h = box
    return client.post(f"/images/{img_id}/occlusions",
                       json={"x": x, "y": y, "width": w, "height": h, "color": color})


def _download_status(client, crop_id) -> int:
    return client.get(f"/crops/{crop_id}/download").status_code


# ---------------------------------------------------------------------------
# 像素缓冲 / 计数
# ---------------------------------------------------------------------------

def test_newly_covered_count_with_overlapping_old_boxes(client, tmp_path):
    """多个旧框互相重叠时，重叠区域也只扣一次。"""
    img_id = upload(client, make_png(tmp_path, "a.png", size=(100, 100))).json()["id"]
    assert _add_occ(client, img_id, (0, 0, 30, 30)).json()["newly_covered_pixels"] == 30 * 30
    # 与第一个框重叠 10x30 = 300 像素的第二个旧框，自身新像素 900-300
    assert _add_occ(client, img_id, (20, 0, 30, 30)).json()["newly_covered_pixels"] == 30 * 30 - 10 * 30
    # 第三块覆盖前两块，重叠处只扣一次：
    # 新框 (0,0,40,40) 内旧框并集 = 30x30 + (20..40)x(0..30) - 10x30 = 1200
    r = _add_occ(client, img_id, (0, 0, 40, 40))
    old_union = 30 * 30 + 20 * 30 - 10 * 30
    assert r.json()["newly_covered_pixels"] == 40 * 40 - old_union

    # 完全重复盖同一块：0 新像素，不产生停用
    crop_id = _new_crop(client, img_id, (0, 0, 60, 60))
    r = _add_occ(client, img_id, (0, 0, 40, 40))
    assert r.json()["newly_covered_pixels"] == 0
    assert r.json()["deactivated_crop_ids"] == []
    assert _download_status(client, crop_id) == 200


def test_crop_touching_only_old_covered_area_stays_active(client, tmp_path):
    """裁图区域只落在旧框已盖住的部分，链接不停用。"""
    img_id = upload(client, make_png(tmp_path, "a.png", size=(100, 100))).json()["id"]
    _add_occ(client, img_id, (0, 0, 50, 50))
    crop_id = _new_crop(client, img_id, (0, 0, 50, 50))
    r = _add_occ(client, img_id, (0, 0, 50, 50))  # 原地重复
    assert r.json()["newly_covered_pixels"] == 0
    assert _download_status(client, crop_id) == 200


def test_crop_intersecting_only_new_pixels_deactivated(client, tmp_path):
    """裁图只与“新像素扩展出来的部分”相交 -> 停用；与旧覆盖区相交 -> 不停用。"""
    img_id = upload(client, make_png(tmp_path, "a.png", size=(100, 100))).json()["id"]
    _add_occ(client, img_id, (0, 0, 40, 40))
    on_old = _new_crop(client, img_id, (0, 0, 40, 40))   # 全在旧覆盖区
    on_new = _new_crop(client, img_id, (40, 0, 30, 40))  # 全在新扩展区
    r = _add_occ(client, img_id, (0, 0, 70, 40))
    assert r.json()["deactivated_crop_ids"] == [on_new]
    assert _download_status(client, on_old) == 200
    assert _download_status(client, on_new) == 410


# ---------------------------------------------------------------------------
# 区域索引：远处记录不参与本次计算
# ---------------------------------------------------------------------------

def _force_rtree():
    from app import spatial
    spatial._mode = spatial.MODE_RTREE


def _force_index():
    from app import spatial
    spatial._mode = spatial.MODE_INDEX


def test_region_query_limits_work_to_new_box(client, tmp_path):
    """两种索引模式（含 SQLite 无 RTree 时）都只取回与新框相交的记录。"""
    from app import spatial

    img_id = upload(client, make_png(tmp_path, "a.png", size=(100, 100))).json()["id"]
    # 远处大量记录
    for i in range(60):
        _add_occ(client, img_id, (50 + (i % 10) * 4, 50 + (i // 10) * 4, 4, 4))
    near_crop = _new_crop(client, img_id, (0, 0, 10, 10))
    for i in range(60):
        _new_crop(client, img_id, (50 + (i % 10) * 4, 50 + (i // 10) * 4, 4, 4))

    for force in (_force_rtree, _force_index):
        force()
        from app.database import get_conn
        conn = get_conn()
        try:
            key = spatial.ensure_image_key(conn, img_id)
            conn.commit()
            near_boxes = spatial.occlusions_in_region(conn, img_id, key, (0, 0, 10, 10))
            assert len(near_boxes) == 0  # 远处遮挡都在 x>=50
            near_crops = spatial.active_crops_in_region(conn, img_id, key, (0, 0, 10, 10))
            assert [c["id"] for c in near_crops] == [near_crop]
            far_boxes = spatial.occlusions_in_region(conn, img_id, key, (86, 70, 4, 4))
            assert len(far_boxes) == 1  # 最后一格远处的框
        finally:
            conn.close()

    # 实际业务结果：新框只影响近处裁图
    r = _add_occ(client, img_id, (0, 0, 5, 5))
    assert r.json()["deactivated_crop_ids"] == [near_crop]


def test_rtree_index_keeps_other_images_isolated(client, tmp_path):
    """另一张合照的记录不会混进本图的区域查询。"""
    from app import spatial
    from app.database import get_conn

    img_a = upload(client, make_png(tmp_path, "a.png", size=(100, 100))).json()["id"]
    img_b = upload(client, make_png(tmp_path, "b.png", size=(100, 100))).json()["id"]
    crop_b = _new_crop(client, img_b, (0, 0, 10, 10))
    _add_occ(client, img_b, (60, 60, 20, 20))

    conn = get_conn()
    try:
        key_a = spatial.ensure_image_key(conn, img_a)
        conn.commit()
        assert spatial.active_crops_in_region(conn, img_a, key_a, (0, 0, 10, 10)) == []
    finally:
        conn.close()
    assert _download_status(client, crop_b) == 200


def test_new_crop_participates_from_next_occlusion(client, tmp_path):
    """新登记的裁图从下一次补框起参与判断。"""
    img_id = upload(client, make_png(tmp_path, "a.png", size=(100, 100))).json()["id"]
    crop_id = _new_crop(client, img_id, (10, 10, 10, 10))
    r = _add_occ(client, img_id, (12, 12, 4, 4))
    assert r.json()["deactivated_crop_ids"] == [crop_id]
    # 之后新出的裁图对齐当前遮挡，再次补框新像素 0，新裁图不受影响
    new_crop = _new_crop(client, img_id, (10, 10, 10, 10))
    r = _add_occ(client, img_id, (13, 13, 2, 2))
    assert r.json()["newly_covered_pixels"] == 0
    assert _download_status(client, new_crop) == 200


# ---------------------------------------------------------------------------
# 旧数据卷升级
# ---------------------------------------------------------------------------

def _build_legacy_db(data_dir: Path) -> None:
    """按旧版 schema 造库（无 image_keys / 无空间索引），模拟升级前的数据卷。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(data_dir / "app.db")
    conn.executescript(
        """
        CREATE TABLE images (id TEXT PRIMARY KEY, filename TEXT NOT NULL,
            width INTEGER NOT NULL, height INTEGER NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE occlusions (id INTEGER PRIMARY KEY AUTOINCREMENT,
            image_id TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
            x INTEGER NOT NULL, y INTEGER NOT NULL, width INTEGER NOT NULL,
            height INTEGER NOT NULL, color TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE crops (id TEXT PRIMARY KEY,
            image_id TEXT NOT NULL REFERENCES images(id) ON DELETE CASCADE,
            x INTEGER NOT NULL, y INTEGER NOT NULL, width INTEGER NOT NULL,
            height INTEGER NOT NULL, out_width INTEGER NOT NULL, out_height INTEGER NOT NULL,
            file_path TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
            deactivated_at TEXT, deactivate_reason TEXT, created_at TEXT NOT NULL);
        CREATE INDEX idx_occlusions_image ON occlusions(image_id);
        CREATE INDEX idx_crops_image ON crops(image_id, active);
        """
    )
    conn.execute(
        "INSERT INTO images VALUES ('legacy', 'old.png', 100, 100, '2020-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO occlusions (image_id,x,y,width,height,color,created_at) "
        "VALUES ('legacy', 0, 0, 10, 10, '#000000', '2020-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()


def test_legacy_volume_upgrades_and_queries_by_region(tmp_path, monkeypatch):
    """旧卷启动后自动回填索引：可按区域查，计数与新补框逻辑一致。"""
    _build_legacy_db(tmp_path)
    # 把旧图文件补上，供出图使用
    (tmp_path / "images").mkdir(exist_ok=True)
    (tmp_path / "crops").mkdir(exist_ok=True)

    monkeypatch.setenv("APP_DATA_DIR", str(tmp_path))
    import importlib
    import sys
    for name in list(sys.modules):
        if name == "app" or name.startswith("app."):
            del sys.modules[name]
    import app.config as config
    importlib.reload(config)
    import app.database as database
    importlib.reload(database)
    import app.spatial as spatial
    importlib.reload(spatial)
    import app.services as services
    importlib.reload(services)
    import app.routers.images as r_images
    importlib.reload(r_images)
    import app.routers.occlusions as r_occ
    importlib.reload(r_occ)
    import app.routers.crops as r_crops
    importlib.reload(r_crops)
    import app.main as main
    importlib.reload(main)

    assert spatial.mode() == spatial.MODE_RTREE or spatial.mode() == spatial.MODE_INDEX
    config.ensure_dirs()
    database.init_db()

    # 回填后旧记录进了索引
    conn = database.get_conn()
    try:
        assert conn.execute("SELECT COUNT(*) FROM image_keys").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM occlusion_boxes").fetchone()[0] == 1
    finally:
        conn.close()

    from fastapi.testclient import TestClient
    with TestClient(main.app) as client:
        # 旧图文件：造一张 100x100 图并覆盖到 legacy 路径
        Image.new("RGBA", (100, 100), (0, 0, 255, 255)).save(
            config.IMAGES_DIR / "legacy.png", format="PNG"
        )
        # 旧卷上的既有裁图记录（active），与新框区域相交
        from app.services import new_id, utcnow_iso
        cid = new_id()
        Image.new("RGBA", (10, 10)).save(config.CROPS_DIR / f"{cid}.png", format="PNG")
        conn = database.get_conn()
        conn.execute(
            "INSERT INTO crops (id,image_id,x,y,width,height,out_width,out_height,"
            "file_path,active,created_at) VALUES (?, 'legacy', 20,20,10,10,10,10,?,1,?)",
            (cid, str(config.CROPS_DIR / f"{cid}.png"), utcnow_iso()),
        )
        conn.commit()
        conn.close()
        database.init_db()  # 再次启动：把新插入的裁图补进索引

        # 新框与旧裁图相交：裁剪缓冲从 (10,10,20,20) 扩展而来
        r = client.post("/images/legacy/occlusions",
                        json={"x": 10, "y": 10, "width": 20, "height": 20})
        assert r.status_code == 200, r.text
        body = r.json()
        # 旧遮挡在 (0,0) 10x10，与新框 (10,10,20,20) 完全不相交 => 20x20 全为新像素
        assert body["newly_covered_pixels"] == 20 * 20
        assert body["deactivated_crop_ids"] == [cid]
        assert client.get(f"/crops/{cid}/download").status_code == 410


def test_legacy_volume_without_image_keys_gets_key(client, tmp_path):
    """图片整数键缺失时（极端旧卷）区域查询按 image_id 仍可用。"""
    from app import spatial
    from app.database import get_conn

    img_id = upload(client, make_png(tmp_path, "a.png", size=(50, 50))).json()["id"]
    conn = get_conn()
    try:
        conn.execute("DELETE FROM image_keys WHERE image_id = ?", (img_id,))
        conn.execute("DELETE FROM crop_boxes")
        conn.execute("DELETE FROM occlusion_boxes")
        conn.commit()
        assert spatial.occlusions_in_region(conn, img_id, 0, (0, 0, 50, 50)) == []
        key = spatial.ensure_image_key(conn, img_id)
        conn.commit()
        assert key == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 失败重试
# ---------------------------------------------------------------------------

def test_failed_occlusion_keeps_records_and_retry_counts_fresh(client, tmp_path, monkeypatch):
    """补框事务失败：遮挡记录与链接状态保持原样；重试成功时像素按未盖算。"""
    img_id = upload(client, make_png(tmp_path, "a.png", size=(40, 40))).json()["id"]
    crop_id = _new_crop(client, img_id, (0, 0, 20, 20))
    assert _add_occ(client, img_id, (22, 22, 10, 10)).status_code == 200
    before_occlusions = client.get(f"/images/{img_id}/occlusions").json()

    # 让写入在“更新裁图状态”这一步失败：遮挡插入和索引写入都同事务回滚
    calls = {"n": 0}

    import sqlite3 as _sqlite3

    from app.database import get_db
    import app.routers.occlusions as occ_module

    assert occ_module.get_db is get_db

    class FailingConn:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args, **kwargs):
            if sql.strip().startswith("UPDATE crops SET active = 0"):
                calls["n"] += 1
                raise _sqlite3.OperationalError("simulated disk I/O error")
            return self._conn.execute(sql, *args, **kwargs)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    def failing_db():
        for conn in get_db():
            yield FailingConn(conn)

    client.app.dependency_overrides[get_db] = failing_db
    # 独立 client 且不向上抛异常，500 以响应形式返回；请求级连接由 get_db 统一回滚/关闭
    from fastapi.testclient import TestClient
    with TestClient(client.app, raise_server_exceptions=False) as failing_client:
        assert failing_client.post(
            f"/images/{img_id}/occlusions",
            json={"x": 0, "y": 0, "width": 20, "height": 20, "color": "#000000"},
        ).status_code == 500
    client.app.dependency_overrides.clear()
    assert calls["n"] == 1

    # 遮挡记录没有多出来，链接仍是 200
    after = client.get(f"/images/{img_id}/occlusions").json()
    assert len(after) == len(before_occlusions)
    assert _download_status(client, crop_id) == 200

    # 重试同一框：失败那次没有留下遮挡，因此仍按“全新 20x20”计数
    r = _add_occ(client, img_id, (0, 0, 20, 20))
    assert r.status_code == 200
    assert r.json()["newly_covered_pixels"] == 20 * 20
    assert r.json()["deactivated_crop_ids"] == [crop_id]
    assert _download_status(client, crop_id) == 410

    # 再重试一次同样的框：已生效，不能重复计数
    r = _add_occ(client, img_id, (0, 0, 20, 20))
    assert r.json()["newly_covered_pixels"] == 0
    assert r.json()["deactivated_crop_ids"] == []


def test_invalid_occlusion_does_not_touch_index(client, tmp_path):
    """校验失败的补框（越界）不写遮挡、不建索引、不停用链接。"""
    from app.database import get_conn

    img_id = upload(client, make_png(tmp_path, "a.png", size=(40, 20))).json()["id"]
    crop_id = _new_crop(client, img_id, (0, 0, 10, 10))
    r = _add_occ(client, img_id, (30, 0, 20, 10))  # 越界 -> 400
    assert r.status_code == 400
    conn = get_conn()
    try:
        assert conn.execute("SELECT COUNT(*) FROM occlusions").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM occlusion_boxes").fetchone()[0] == 0
    finally:
        conn.close()
    assert _download_status(client, crop_id) == 200
