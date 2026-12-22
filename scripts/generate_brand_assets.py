"""生成 Token Ledger 品牌图标与 GitHub 展示资产（纯本地、可重复）。

输出：
  assets/tokenledger.ico          Windows exe / 托盘图标（16–256 px）
  assets/tokenledger-256.png      高分辨率品牌图标
  assets/icons/<app>.svg          七个应用与通用占位的独立图标
  docs/brand-banner.svg           README 顶部横幅
  docs/icon-system.svg            README 应用图标图鉴
"""
from __future__ import annotations

from pathlib import Path
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
ICON_DIR = ASSETS / "icons"
DOCS = ROOT / "docs"

APP_COLORS = {
    "opencode": ("#0F8A76", "#E1F2EE", "OpenCode", "终端式编码代理"),
    "codex": ("#4D5DF0", "#E8EAFE", "Codex", "六边形星芒 · 线程校准"),
    "workbuddy": ("#DF7A42", "#FBECE3", "WorkBuddy", "伙伴机器人 · 逐条统计"),
    "cherrystudio": ("#D34E6A", "#FBE6EB", "Cherry Studio", "双樱桃 · 白名单读取"),
    "traework": ("#7058D8", "#ECE8FB", "TraeWork CN", "立体方块 · 安全锁定"),
    "claudecode": ("#B85C38", "#F8EAE2", "Claude Code", "流式去重 · 四项精确"),
    "cline": ("#2E7CD6", "#E4EFFC", "Cline 系", "Roo / Kilo · 任务白名单"),
}

# 24×24 viewBox 的原创图标几何；页面内联 <symbol> 与这里保持一致。
APP_GLYPHS = {
    "opencode": (
        '<rect x="2.8" y="4" width="18.4" height="16" rx="4.2" fill="currentColor" opacity=".12"/>'
        '<rect x="2.8" y="4" width="18.4" height="16" rx="4.2" fill="none" stroke="currentColor" stroke-width="1.7"/>'
        '<path d="M6.6 7.3h.01M9.4 7.3h.01" fill="none" stroke="currentColor" stroke-width="2.1" stroke-linecap="round"/>'
        '<path d="M7.4 11.2L10.3 13.6L7.4 16M12.7 16h4" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "codex": (
        '<path d="M12 2.6l8.1 4.7v9.4L12 21.4l-8.1-4.7V7.3z" fill="currentColor" opacity=".12"/>'
        '<path d="M12 2.6l8.1 4.7v9.4L12 21.4l-8.1-4.7V7.3z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/>'
        '<path d="M12 7.2v9.6M7.8 9.6l8.4 4.8M16.2 9.6l-8.4 4.8" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="12" cy="12" r="1.25" fill="currentColor"/>'
    ),
    "workbuddy": (
        '<rect x="3" y="6.4" width="18" height="13.8" rx="5" fill="currentColor" opacity=".12"/>'
        '<rect x="3" y="6.4" width="18" height="13.8" rx="5" fill="none" stroke="currentColor" stroke-width="1.7"/>'
        '<path d="M12 3.4v3" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/>'
        '<circle cx="12" cy="2.8" r="1.2" fill="currentColor"/>'
        '<circle cx="8.4" cy="12.2" r="1.25" fill="currentColor"/>'
        '<circle cx="15.6" cy="12.2" r="1.25" fill="currentColor"/>'
        '<path d="M8.9 16c.85.75 1.9 1.12 3.1 1.12S14.25 16.75 15.1 16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>'
    ),
    "cherrystudio": (
        '<path d="M12.4 8.1c.1-2.6 1.5-4.4 4.2-4.9" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round"/>'
        '<path d="M12.4 8.1c-2-.9-4-.4-5.2 1 1.8.8 3.8.3 5.2-1z" fill="currentColor" opacity=".7"/>'
        '<path d="M12.4 8.1L8.2 11.2M12.4 8.1l3.4 2.8" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>'
        '<circle cx="8.2" cy="15.3" r="4.2" fill="currentColor" opacity=".14"/>'
        '<circle cx="8.2" cy="15.3" r="4.2" fill="none" stroke="currentColor" stroke-width="1.7"/>'
        '<circle cx="15.8" cy="15.3" r="4.2" fill="currentColor" opacity=".14"/>'
        '<circle cx="15.8" cy="15.3" r="4.2" fill="none" stroke="currentColor" stroke-width="1.7"/>'
    ),
    "traework": (
        '<path d="M12 2.8l8 4.2v9.6l-8 4.6-8-4.6V7z" fill="currentColor" opacity=".12"/>'
        '<path d="M12 2.8l8 4.2v9.6l-8 4.6-8-4.6V7z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/>'
        '<path d="M8 9.5l4 2.2 4-2.2M12 11.7v4.7" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M12 7.3l4 2.2v4.6l-4 2.3-4-2.3V9.5z" fill="currentColor" opacity=".28"/>'
    ),
    "claudecode": (
        '<rect x="2.8" y="5" width="18.4" height="14.8" rx="4.2" fill="currentColor" opacity=".12"/>'
        '<rect x="2.8" y="5" width="18.4" height="14.8" rx="4.2" fill="none" stroke="currentColor" stroke-width="1.7"/>'
        '<path d="M6.8 10.1l2.7 2.5-2.7 2.5M11.9 15.1h5.1" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
        '<path d="M16.7 2.6l.65 1.75 1.75.65-1.75.65-.65 1.75-.65-1.75-1.75-.65 1.75-.65z" fill="currentColor"/>'
    ),
    "cline": (
        '<path d="M5.2 4.2h13.6a2.8 2.8 0 0 1 2.8 2.8v8.4a2.8 2.8 0 0 1-2.8 2.8H12l-4.3 3v-3H5.2a2.8 2.8 0 0 1-2.8-2.8V7a2.8 2.8 0 0 1 2.8-2.8z" fill="currentColor" opacity=".12"/>'
        '<path d="M5.2 4.2h13.6a2.8 2.8 0 0 1 2.8 2.8v8.4a2.8 2.8 0 0 1-2.8 2.8H12l-4.3 3v-3H5.2a2.8 2.8 0 0 1-2.8-2.8V7a2.8 2.8 0 0 1 2.8-2.8z" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/>'
        '<path d="M7.2 8.6h7.4M7.2 12h4.8M7.2 15.3h6.2" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round"/>'
        '<path d="M15.8 10.4l1.4 1.4 2.4-2.6" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
    "unknown": (
        '<rect x="3.5" y="3.5" width="7" height="7" rx="2" fill="currentColor" opacity=".55"/>'
        '<rect x="13.5" y="3.5" width="7" height="7" rx="2" fill="currentColor" opacity=".3"/>'
        '<rect x="3.5" y="13.5" width="7" height="7" rx="2" fill="currentColor" opacity=".3"/>'
        '<rect x="13.5" y="13.5" width="7" height="7" rx="2" fill="currentColor" opacity=".55"/>'
    ),
    "all": (
        '<path d="M12 3.4l8.4 4.4-8.4 4.4-8.4-4.4z" fill="currentColor" opacity=".22"/>'
        '<path d="M4 11.8L12 16l8-4.2M4 16L12 20.2l8-4.2" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
    ),
}

BRAND_SVG = (
    '<svg viewBox="0 0 48 48" fill="none" role="img" aria-label="Token Ledger">'
    '<defs><linearGradient id="tlBg" x1="6" y1="2" x2="43" y2="47" gradientUnits="userSpaceOnUse">'
    '<stop stop-color="#1E6049"/><stop offset="1" stop-color="#0C2F24"/></linearGradient></defs>'
    '<rect width="48" height="48" rx="14" fill="url(#tlBg)"/>'
    '<rect x="11" y="26" width="6.5" height="13" rx="2" fill="#74CEB0"/>'
    '<rect x="20.75" y="19" width="6.5" height="20" rx="2" fill="#B7EEDC"/>'
    '<rect x="30.5" y="11" width="6.5" height="28" rx="2" fill="#F7F1DF"/>'
    '<path d="M13 8.6l1.35 3.55 3.55 1.35-3.55 1.35L13 18.4l-1.35-3.55L8.1 13.5l3.55-1.35z" fill="#F2C173"/>'
    '</svg>'
)


def draw_brand_pillow(size: int = 1024) -> Image.Image:
    """高分辨率绘制与 SVG 一致的品牌图标，再缩小到目标尺寸。"""
    s = size
    scale = s / 48.0
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    # 渐变背景
    bg = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    top = (30, 96, 73)
    bottom = (12, 47, 36)
    px = bg.load()
    for y in range(s):
        t = y / max(1, s - 1)
        r = round(top[0] + (bottom[0] - top[0]) * t)
        g = round(top[1] + (bottom[1] - top[1]) * t)
        b = round(top[2] + (bottom[2] - top[2]) * t)
        for x in range(s):
            px[x, y] = (r, g, b, 255)
    mask = Image.new("L", (s, s), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle([0, 0, s - 1, s - 1], radius=round(14 * scale), fill=255)
    img.paste(bg, (0, 0), mask)
    d = ImageDraw.Draw(img)

    def rect(x, y, w, h, radius, color):
        d.rounded_rectangle(
            [x * scale, y * scale, (x + w) * scale, (y + h) * scale],
            radius=round(radius * scale),
            fill=color,
        )

    rect(11, 26, 6.5, 13, 2, (116, 206, 176, 255))
    rect(20.75, 19, 6.5, 20, 2, (183, 238, 220, 255))
    rect(30.5, 11, 6.5, 28, 2, (247, 241, 223, 255))
    # 四角星芒
    cx, cy = 13.0, 13.5
    pts = []
    for i in range(8):
        ang = i * 45
        r = 4.9 if i % 2 == 0 else 1.7
        import math
        rad = math.radians(ang - 90)
        pts.append(((cx + r * math.cos(rad)) * scale, (cy + r * math.sin(rad)) * scale))
    d.polygon(pts, fill=(242, 193, 115, 255))
    return img


def make_app_tile(app_id: str, glyph: str, color: str, soft: str) -> str:
    label = APP_COLORS[app_id][2] if app_id in APP_COLORS else "未知应用"
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" role="img" aria-label="{label}">'
        f'<rect width="64" height="64" rx="17" fill="{soft}"/>'
        f'<rect x=".75" y=".75" width="62.5" height="62.5" rx="16.25" fill="none" stroke="{color}" stroke-opacity=".18" stroke-width="1.5"/>'
        f'<g transform="translate(14 14) scale(1.5)" style="color:{color}">{glyph}</g>'
        '</svg>'
    )


def write_icon_system() -> None:
    W, H = 1280, 450
    cards = []
    x0 = 40
    gap = 12
    cw = 160
    for i, (app_id, (color, soft, name, desc)) in enumerate(APP_COLORS.items()):
        x = x0 + i * (cw + gap)
        glyph = APP_GLYPHS[app_id]
        cards.append(
            f'<g transform="translate({x} 116)">'
            f'<rect width="{cw}" height="276" rx="22" fill="#FFFDF8" stroke="#E4DFD4"/>'
            f'<rect x="18" y="20" width="60" height="60" rx="17" fill="{soft}"/>'
            f'<g transform="translate(30 32) scale(1.5)" style="color:{color}">{glyph}</g>'
            f'<text x="18" y="116" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="17" font-weight="700" fill="#16211B">{name}</text>'
            f'<text x="18" y="146" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="12.5" fill="#6E786F">{desc}</text>'
            f'<rect x="18" y="180" width="11" height="11" rx="3.5" fill="{color}"/>'
            f'<text x="36" y="190" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="11.5" font-weight="600" fill="{color}">只读适配 · 零外联</text>'
            f'<text x="18" y="242" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="10.5" font-weight="700" letter-spacing="1.2" fill="#9AA39B">7-APP LOCAL</text>'
            f'</g>'
        )
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" role="img" aria-label="Token Ledger 应用图标图鉴">'
        '<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#F4F1E9"/><stop offset="1" stop-color="#E8EFE8"/></linearGradient></defs>'
        f'<rect width="{W}" height="{H}" rx="28" fill="url(#bg)"/>'
        '<text x="42" y="54" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="16" font-weight="700" letter-spacing="3" fill="#0E6B55">TOKEN LEDGER · APP ICONS</text>'
        '<text x="42" y="92" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="30" font-weight="760" fill="#16211B">七个应用，一套统一图标语言</text>'
        + "".join(cards)
        + "</svg>"
    )
    (DOCS / "icon-system.svg").write_text(svg, encoding="utf-8")


def write_banner() -> None:
    W, H = 1280, 360
    # 7 个小图标缩略
    mini = []
    for i, (app_id, (color, soft, name, _desc)) in enumerate(APP_COLORS.items()):
        x = 70 + i * 56
        glyph = APP_GLYPHS[app_id]
        mini.append(
            f'<g transform="translate({x} 268)">'
            f'<rect width="44" height="44" rx="13" fill="{soft}" stroke="{color}" stroke-opacity=".22"/>'
            f'<g transform="translate(9.5 9.5) scale(1.04)" style="color:{color}">{glyph}</g>'
            f'</g>'
        )
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" role="img" aria-label="Token Ledger">'
        '<defs>'
        '<linearGradient id="bannerBg" x1="0" y1="0" x2="1" y2="1"><stop stop-color="#F4F2EA"/><stop offset="1" stop-color="#DDEBE1"/></linearGradient>'
        '<linearGradient id="brandBg" x1="7" y1="3" x2="51" y2="57" gradientUnits="userSpaceOnUse"><stop stop-color="#1E6049"/><stop offset="1" stop-color="#0C2F24"/></linearGradient>'
        '</defs>'
        f'<rect width="{W}" height="{H}" rx="30" fill="url(#bannerBg)"/>'
        '<circle cx="1080" cy="26" r="210" fill="#FFFFFF" opacity=".28"/>'
        '<circle cx="1180" cy="330" r="190" fill="#0E6B55" opacity=".06"/>'
        '<g transform="translate(66 78)">'
        '<rect width="104" height="104" rx="30" fill="url(#brandBg)"/>'
        '<rect x="24" y="56" width="14" height="28" rx="4.5" fill="#74CEB0"/>'
        '<rect x="45" y="41" width="14" height="43" rx="4.5" fill="#B7EEDC"/>'
        '<rect x="66" y="24" width="14" height="60" rx="4.5" fill="#F7F1DF"/>'
        '<path d="M28 18.5l3 7.7 7.7 3-7.7 3-3 7.7-3-7.7-7.7-3 7.7-3z" fill="#F2C173"/>'
        '</g>'
        '<text x="202" y="126" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="52" font-weight="800" letter-spacing="-1.5" fill="#16211B">Token Ledger</text>'
        '<text x="204" y="174" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="25" font-weight="650" fill="#0E6B55">Token 计费管理器 · 本地只读多应用用量账本</text>'
        '<text x="204" y="214" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="17" fill="#5C675E">Rust 单文件 · 零联网 · 原生托盘 · API 标价参考（非官方账单）</text>'
        '<text x="70" y="248" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="13" font-weight="700" letter-spacing="2.2" fill="#7A847B">SUPPORTED LOCALLY</text>'
        + "".join(mini)
        + '<g transform="translate(920 92)">'
        '<rect width="292" height="182" rx="24" fill="#123A2B"/>'
        '<text x="26" y="45" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="13" font-weight="700" letter-spacing="2" fill="#9BD9C2">LOCAL BY DESIGN</text>'
        '<text x="26" y="88" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="27" font-weight="760" fill="#F7FAF7">只读 · 零外联</text>'
        '<text x="26" y="122" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="14" fill="#C9E4D7">不抓包，不读凭据与正文</text>'
        '<text x="26" y="142" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="14" fill="#C9E4D7">只监听 127.0.0.1</text>'
        '<text x="26" y="162" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="10.5" fill="#8BC4AE">OpenCode · Codex · WorkBuddy · Cherry</text>'
        '<text x="26" y="176" font-family="Segoe UI, Microsoft YaHei UI, sans-serif" font-size="10.5" fill="#8BC4AE">TraeWork · Claude Code · Cline 系</text>'
        '</g>'
        '</svg>'
    )
    (DOCS / "brand-banner.svg").write_text(svg, encoding="utf-8")


def main() -> None:
    ASSETS.mkdir(parents=True, exist_ok=True)
    ICON_DIR.mkdir(parents=True, exist_ok=True)
    DOCS.mkdir(parents=True, exist_ok=True)

    master = draw_brand_pillow(1024).resize((512, 512), Image.Resampling.LANCZOS)
    master.save(ASSETS / "tokenledger-256.png")
    master.save(
        ASSETS / "tokenledger.ico",
        format="ICO",
        sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
    )

    for app_id, (_color, _soft, _name, _desc) in APP_COLORS.items():
        (ICON_DIR / f"{app_id}.svg").write_text(
            make_app_tile(app_id, APP_GLYPHS[app_id], _color, _soft), encoding="utf-8"
        )
    (ICON_DIR / "unknown.svg").write_text(
        make_app_tile("unknown", APP_GLYPHS["unknown"], "#6F7E74", "#EEF1ED"), encoding="utf-8"
    )

    write_icon_system()
    write_banner()
    print("generated:", ASSETS / "tokenledger.ico")
    print("generated:", ASSETS / "tokenledger-256.png")
    print("generated:", DOCS / "brand-banner.svg")
    print("generated:", DOCS / "icon-system.svg")


if __name__ == "__main__":
    main()