from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path
from typing import Optional

import qrcode
import qrcode.image.svg
from PIL import Image, ImageDraw, ImageFont


def generate_qr_svg(payload: str) -> str:
    factory = qrcode.image.svg.SvgPathImage
    img = qrcode.make(payload, image_factory=factory, box_size=8, border=2)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")


def generate_qr_png(payload: str) -> bytes:
    img = qrcode.make(payload, box_size=6, border=2)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_watermarked_preview_png(
    mold_code: str,
    mold_name: str,
    process_type: str,
    process_attrs: dict,
    viewer_label: str,
    source_image_path: Optional[Path] = None,
) -> bytes:
    """
    受控图纸/照片动态水印渲染（满足汽车行业涉密图纸防泄密审计要求）：
    若模具已上传实景/图纸文件则读取原图，否则生成技术结构示意卡片，
    并强制在后端实时叠加全屏斜纹「操作人工号 · 姓名 · 时间戳 · 受控只读」水印。
    """
    if source_image_path and source_image_path.exists():
        base = Image.open(source_image_path).convert("RGBA")
        base.thumbnail((1080, 720))
    else:
        w, h = 920, 560
        base = Image.new("RGBA", (w, h), (247, 250, 254, 255))
        draw = ImageDraw.Draw(base)
        # Engineering blueprint grid
        for x in range(20, w - 20, 40):
            draw.line([(x, 20), (x, h - 20)], fill=(224, 234, 246, 255), width=1)
        for y in range(20, h - 20, 40):
            draw.line([(20, y), (w - 20, y)], fill=(224, 234, 246, 255), width=1)
        # Outer technical frame
        draw.rectangle([(20, 20), (w - 20, h - 20)], outline=(14, 38, 66, 255), width=3)
        draw.rectangle([(28, 28), (w - 28, h - 28)], outline=(29, 99, 184, 255), width=1)

        # Schematic mold plate outline
        draw.rectangle([(90, 95), (540, 445)], fill=(235, 244, 255, 220), outline=(29, 99, 184, 255), width=3)
        draw.rectangle([(125, 130), (505, 410)], fill=(255, 255, 255, 255), outline=(14, 38, 66, 255), width=2)
        # Cavities schematic
        cavs = int(process_attrs.get("cavities", 4) or 4)
        positions = [(185, 185), (370, 185), (185, 315), (370, 315)]
        for i, (cx, cy) in enumerate(positions[: min(4, max(1, cavs))]):
            draw.rectangle([(cx, cy), (cx + 75, cy + 55)], fill=(219, 234, 254, 255), outline=(29, 99, 184, 255), width=2)
            draw.ellipse([(cx + 30, cy + 20), (cx + 45, cy + 35)], outline=(214, 123, 12, 255), width=2)
        # Runner lines
        draw.line([(315, 130), (315, 410)], fill=(214, 123, 12, 255), width=3)
        draw.line([(222, 270), (408, 270)], fill=(214, 123, 12, 255), width=2)
        # Guide pins in 4 corners
        for gx, gy in [(108, 113), (522, 113), (108, 427), (522, 427)]:
            draw.ellipse([(gx - 10, gy - 10), (gx + 10, gy + 10)], fill=(255, 255, 255, 255), outline=(14, 38, 66, 255), width=2)

        # Technical info box on right (ASCII-safe default font so it renders cleanly in slim Linux container)
        draw.rectangle([(575, 95), (860, 445)], fill=(255, 255, 255, 245), outline=(203, 213, 225, 255), width=2)
        draw.rectangle([(575, 95), (860, 140)], fill=(14, 38, 66, 255))
        font = ImageFont.load_default()
        draw.text((592, 112), f"CONTROLLED BLUEPRINT", fill=(255, 255, 255, 255), font=font)
        info_lines = [
            f"CODE : {mold_code}",
            f"PROC : {process_type}",
            f"MAT  : {process_attrs.get('material', 'N/A')}",
            f"GATE : {process_attrs.get('gate_type', 'Standard')}",
            f"TONS : {process_attrs.get('tonnage', '120T')}",
            "-------------------------",
            "STATUS: READ-ONLY VIEW",
            "DOWNLOAD: PROHIBITED",
            "SECURITY: IATF 16949",
        ]
        yy = 160
        for line in info_lines:
            draw.text((592, yy), line[:34], fill=(15, 39, 68, 255), font=font)
            yy += 28
        draw.text((90, 58), f"MOLD SCHEMATIC // {mold_code} [{process_type}]", fill=(14, 38, 66, 255), font=font)
        draw.text((90, 470), "EJECTOR PIN & RUNNER REFERENCE - FOR INTERNAL WORKSHOP MAINTENANCE ONLY", fill=(100, 116, 139, 255), font=font)

    # Overlay diagonal tiled watermark
    w, h = base.size
    wm_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    wm_draw = ImageDraw.Draw(wm_layer)
    font = ImageFont.load_default()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    wm_text = f"CONTROLLED {viewer_label} {stamp} DO NOT COPY"
    for y in range(-h, h * 2, 95):
        for x in range(-w, w * 2, 320):
            wm_draw.text((x, y), wm_text, fill=(185, 28, 28, 52), font=font)
    wm_rot = wm_layer.rotate(24, expand=False)
    combined = Image.alpha_composite(base, wm_rot).convert("RGB")
    buf = io.BytesIO()
    combined.save(buf, format="PNG")
    return buf.getvalue()
