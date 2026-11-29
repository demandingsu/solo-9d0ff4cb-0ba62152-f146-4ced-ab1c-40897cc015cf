"""Pillow 图像处理与核心业务逻辑。

坐标约定（与 /docs 一致）：
- 所有 x/y/width/height 均为**原图像素坐标**，原点在左上角。
- 遮挡框、裁切框都落在原图坐标系内。
- 处理顺序固定：先把当前全部不透明遮挡色块画到原图上 -> 再裁 -> 再缩放到输出尺寸。
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

from .config import CROPS_DIR, IMAGES_DIR

HEX_COLOR_RE = re.compile(r"^#?[0-9a-fA-F]{6}$")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id() -> str:
    return uuid.uuid4().hex


def parse_hex_color(raw: str | None) -> tuple[int, int, int]:
    """解析 #RRGGBB，默认纯黑。遮挡一律不透明。"""
    if raw is None or raw.strip() == "":
        return (0, 0, 0)
    value = raw.strip()
    if not HEX_COLOR_RE.match(value):
        raise ValueError("color 必须是 #RRGGBB 六位十六进制颜色，例如 #FF0000")
    value = value.lstrip("#")
    return (int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16))


def validate_box(x: int, y: int, width: int, height: int,
                 img_w: int, img_h: int, label: str) -> None:
    """校验一个框：整数、正尺寸、完全落在原图内（含边缘）。"""
    for name, val in (("x", x), ("y", y), ("width", width), ("height", height)):
        if not isinstance(val, int):
            raise ValueError(f"{label} 的 {name} 必须是整数")
    if width <= 0 or height <= 0:
        raise ValueError(f"{label} 的 width/height 必须为正整数")
    if x < 0 or y < 0:
        raise ValueError(f"{label} 的 x/y 不能为负数")
    if x + width > img_w or y + height > img_h:
        raise ValueError(
            f"{label} 超出原图范围（原图 {img_w}x{img_h}，框右/下边界到 {x + width}/{y + height}）"
        )


def image_path(image_id: str) -> Path:
    return IMAGES_DIR / f"{image_id}.png"


def crop_path(crop_id: str) -> Path:
    return CROPS_DIR / f"{crop_id}.png"


def open_original(image_id: str) -> Image.Image:
    """打开原图并统一为 RGBA，保证色块填充与原图模式无关。"""
    return Image.open(image_path(image_id)).convert("RGBA")


def render_with_occlusions(img: Image.Image, occlusions: list[tuple]) -> Image.Image:
    """在图上按记录顺序画全部不透明遮挡色块。

    occlusions 元素为 (x, y, width, height, color_hex)。
    用 ImageDraw.rectangle 直接覆盖像素，alpha 恒为 255。
    """
    from PIL import ImageDraw

    canvas = img.copy()
    draw = ImageDraw.Draw(canvas)
    for x, y, w, h, color_hex in occlusions:
        r, g, b = parse_hex_color(color_hex)
        # inclusive 边界（width/height 为正），不透明实心块
        draw.rectangle([x, y, x + w - 1, y + h - 1], fill=(r, g, b, 255))
    return canvas


def list_occlusions(conn, image_id: str) -> list[tuple]:
    rows = conn.execute(
        "SELECT x, y, width, height, color FROM occlusions WHERE image_id = ? ORDER BY id",
        (image_id,),
    ).fetchall()
    return [(r["x"], r["y"], r["width"], r["height"], r["color"]) for r in rows]


# ---------------------------------------------------------------------------
# 补遮挡框：只停用“裁入了新框中原先没盖住的像素”的旧裁图
#
# 像素缓冲只覆盖新框本身（宽 x 高），不再按整张原图分配；
# 旧框只把与新框相交的部分画进核销掩膜，重叠多次也只扣一次。
# ---------------------------------------------------------------------------

def find_newly_covered_pixels(existing_boxes: list[tuple[int, int, int, int]],
                              new_box: tuple[int, int, int, int]) -> Image.Image:
    """返回单通道掩膜：尺寸恰为新框，新盖住像素 = 255、旧框已盖 = 0。

    existing_boxes 只需传入与新框相交的旧框（可由区域索引查出）。
    """
    from PIL import ImageDraw

    x, y, w, h = new_box
    mask = Image.new("L", (w, h), 255)  # 整个新框先视为“新像素”
    draw = ImageDraw.Draw(mask)
    for ox, oy, ow, oh in existing_boxes:
        # 旧框裁到新框范围内；画 0 多次结果相同，重叠处只扣一次
        x0, y0 = max(ox, x), max(oy, y)
        x1, y1 = min(ox + ow, x + w), min(oy + oh, y + h)
        if x0 < x1 and y0 < y1:
            draw.rectangle([x0 - x, y0 - y, x1 - x - 1, y1 - y - 1], fill=0)
    return mask


def count_newly_covered(mask: Image.Image) -> int:
    """掩膜是 0/255 二值，直方图 255 桶就是新盖住像素数（mask 只等于新框大小）。"""
    return mask.histogram()[255]


def crop_intersects_mask(crop_box: tuple[int, int, int, int],
                         newly_mask: Image.Image,
                         new_box: tuple[int, int, int, int]) -> bool:
    """裁切区域是否含任一“新盖住”像素。

    掩膜坐标以新框左上角为原点，先把裁切框换算到新框局部坐标再裁剪。
    """
    x, y, w, h = new_box
    cx, cy, cw, ch = crop_box
    x0, y0 = max(cx, x), max(cy, y)
    x1, y1 = min(cx + cw, x + w), min(cy + ch, y + h)
    if x0 >= x1 or y0 >= y1:
        return False  # 裁切区域与新框不相交，不可能碰到新像素
    region = newly_mask.crop((x0 - x, y0 - y, x1 - x, y1 - y))
    return region.getbbox() is not None


def render_crop_image(image_id: str,
                      occlusions: list[tuple],
                      crop_box: tuple[int, int, int, int],
                      out_size: tuple[int, int]) -> tuple[str, Path]:
    """完整出图管线并写入 PNG 文件，返回 (crop_id, 文件路径)。"""
    x, y, w, h = crop_box
    out_w, out_h = out_size

    original = open_original(image_id)
    occluded = render_with_occlusions(original, occlusions)
    cropped = occluded.crop((x, y, x + w, y + h))
    # LANCZOS 适合照片缩放；输出尺寸与裁切尺寸相同时等比例拷贝
    if (out_w, out_h) != (w, h):
        cropped = cropped.resize((out_w, out_h), Image.Resampling.LANCZOS)

    crop_id = new_id()
    path = crop_path(crop_id)
    cropped.save(path, format="PNG")
    return crop_id, path
