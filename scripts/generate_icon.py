"""生成 IMA Sync 多分辨率 Windows 应用图标（assets/app.ico）。"""

from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw


def render_app_icon(size: int = 512) -> Image.Image:
    """绘制抗锯齿蓝色连续圆角矩形 + 白色极简双弧同步图标。"""
    hi = size * 2
    img = Image.new("RGBA", (hi, hi), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    # 现代晴空蓝圆角底板（带极微渐变质感）
    pad = int(hi * 0.04)
    radius = int(hi * 0.23)
    draw.rounded_rectangle(
        [pad, pad, hi - pad - 1, hi - pad - 1],
        radius=radius,
        fill=(37, 99, 235, 255),
    )
    # 顶部高光柔层
    inner_pad = int(hi * 0.08)
    draw.rounded_rectangle(
        [inner_pad, inner_pad, hi - inner_pad - 1, int(hi * 0.52)],
        radius=int(radius * 0.8),
        fill=(59, 130, 246, 120),
    )

    # 居中白色双圆弧同步符号（4x 超采样零锯齿）
    fg = (255, 255, 255, 255)
    cx = hi / 2.0
    cy = hi / 2.0
    r = hi * 0.275
    stroke = max(12, int(hi * 0.072))
    cap_r = stroke / 2.0

    def _cap(x: float, y: float) -> None:
        draw.ellipse([x - cap_r, y - cap_r, x + cap_r, y + cap_r], fill=fg)

    box = [cx - r, cy - r, cx + r, cy + r]
    draw.arc(box, start=208, end=352, fill=fg, width=stroke)
    draw.arc(box, start=28, end=172, fill=fg, width=stroke)

    for deg in (208, 352, 28, 172):
        rad = math.radians(deg)
        _cap(cx + math.cos(rad) * (r - stroke * 0.5), cy + math.sin(rad) * (r - stroke * 0.5))

    arm = hi * 0.125
    for deg, tangent_deg in ((208, 126), (28, 306)):
        rad = math.radians(deg)
        tip_x = cx + math.cos(rad) * (r - stroke * 0.45)
        tip_y = cy + math.sin(rad) * (r - stroke * 0.45)
        for offset in (-38, 42):
            a = math.radians(tangent_deg - 180 + offset)
            ex = tip_x + math.cos(a) * arm
            ey = tip_y + math.sin(a) * arm
            draw.line([(tip_x, tip_y), (ex, ey)], fill=fg, width=stroke)
            _cap(ex, ey)
        _cap(tip_x, tip_y)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    project_root = Path(__file__).resolve().parents[1]
    out_dir = project_root / "assets"
    out_dir.mkdir(parents=True, exist_ok=True)

    base = render_app_icon(512)
    ico_path = out_dir / "app.ico"
    base.save(
        ico_path,
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )
    print(f"Generated icon: {ico_path}")


if __name__ == "__main__":
    main()
