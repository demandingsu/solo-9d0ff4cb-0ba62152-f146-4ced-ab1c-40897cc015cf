"""遮挡框：按原图像素画不透明色块；补画时停用受影响的旧裁图链接。"""
from fastapi import APIRouter, Depends, HTTPException

from .. import spatial
from ..database import get_db, write_lock
from ..schemas import OcclusionIn, OcclusionOut
from ..services import (
    count_newly_covered,
    crop_intersects_mask,
    find_newly_covered_pixels,
    parse_hex_color,
    utcnow_iso,
    validate_box,
)

router = APIRouter(tags=["occlusions"])


def _get_image_or_404(conn, image_id: str):
    row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"图片 {image_id} 不存在")
    return row


@router.post("/images/{image_id}/occlusions", response_model=OcclusionOut,
             summary="按原图像素补画一个不透明遮挡框")
def add_occlusion(image_id: str, payload: OcclusionIn, conn=Depends(get_db)):
    with write_lock:
        image = _get_image_or_404(conn, image_id)
        img_w, img_h = image["width"], image["height"]

        try:
            validate_box(payload.x, payload.y, payload.width, payload.height,
                         img_w, img_h, "遮挡框")
            rgb = parse_hex_color(payload.color)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        color_hex = "#{:02X}{:02X}{:02X}".format(*rgb)
        new_box = (payload.x, payload.y, payload.width, payload.height)
        image_key = spatial.ensure_image_key(conn, image_id)

        # 只取与新框相交的旧遮挡框：区域索引按“这张合照 + 新框范围”收紧，
        # 不再把整张合照的全部旧框取回 Python 扫描
        existing_boxes = spatial.occlusions_in_region(conn, image_id, image_key, new_box)

        # 像素缓冲只看新框这块区域；旧框重叠处只扣一次。
        # 没有旧框相交（首次补框常见）时整块都是新像素，连缓冲都不用分配。
        if existing_boxes:
            newly_mask = find_newly_covered_pixels(existing_boxes, new_box)
            newly_pixels = count_newly_covered(newly_mask)
        else:
            newly_mask = None
            newly_pixels = new_box[2] * new_box[3]

        created_at = utcnow_iso()
        cur = conn.execute(
            "INSERT INTO occlusions (image_id, x, y, width, height, color, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (image_id, payload.x, payload.y, payload.width, payload.height, color_hex, created_at),
        )
        occlusion_id = cur.lastrowid
        spatial.index_occlusion(conn, image_key, occlusion_id, new_box)

        # 停用裁入了“新框中原先没盖住像素”的在用裁图；其余旧图保持可下载。
        # 先用区域索引找出与新框相交的 active 裁图，再用新像素掩膜精确判定。
        deactivated: list[str] = []
        if newly_pixels:
            rows = spatial.active_crops_in_region(conn, image_id, image_key, new_box)
        else:
            rows = []
        for row in rows:
            if newly_mask is None:
                hit = True  # 无旧框相交：整个裁切框只要与新框相交就有新像素
            else:
                hit = crop_intersects_mask(
                    (row["x"], row["y"], row["width"], row["height"]), newly_mask, new_box
                )
            if hit:
                conn.execute(
                    "UPDATE crops SET active = 0, deactivated_at = ?, "
                    "deactivate_reason = 'new_occlusion_uncovered_pixels' WHERE id = ?",
                    (created_at, row["id"]),
                )
                deactivated.append(row["id"])

        conn.commit()

    return OcclusionOut(
        id=occlusion_id, image_id=image_id,
        x=payload.x, y=payload.y, width=payload.width, height=payload.height,
        color=color_hex, created_at=created_at,
        newly_covered_pixels=newly_pixels,
        deactivated_crop_ids=deactivated,
    )


@router.get("/images/{image_id}/occlusions",
            summary="查看某图当前全部遮挡框（原图像素坐标）")
def list_occlusions(image_id: str, conn=Depends(get_db)):
    _get_image_or_404(conn, image_id)
    rows = conn.execute(
        "SELECT id, image_id, x, y, width, height, color, created_at "
        "FROM occlusions WHERE image_id = ? ORDER BY id",
        (image_id,),
    ).fetchall()
    return [dict(r) for r in rows]
