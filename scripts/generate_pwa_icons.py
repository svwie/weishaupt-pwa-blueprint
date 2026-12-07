"""Generate high-resolution PWA icons and Apple Touch Icons using Playwright.
Generates:
  - client/assets/icons/apple-touch-icon.png (180x180 full bleed for iOS squircle)
  - client/assets/icons/icon-192.png (192x192)
  - client/assets/icons/icon-512.png (512x512)
  - client/assets/icons/icon-maskable-512.png (512x512 with safe-zone margin)
  - client/assets/icons/favicon-32x32.png (32x32)
  - client/assets/icons/weishaupt-flame.svg (modernized scalable vector)
"""
from __future__ import annotations

from pathlib import Path
from playwright.sync_api import sync_playwright

ICONS_DIR = Path(__file__).resolve().parent.parent / "client" / "assets" / "icons"
ICONS_DIR.mkdir(parents=True, exist_ok=True)

# Master SVG definition (512x512)
def get_svg(scale: float = 1.0, y_offset: float = 0.0) -> str:
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%" viewBox="0 0 512 512" style="display:block;">
  <defs>
    <!-- Background Gradient: Deep Apple Charcoal / Slate -->
    <linearGradient id="bgGrad" x1="0%" y1="0%" x2="0%" y2="100%">
      <stop offset="0%" stop-color="#1f2128"/>
      <stop offset="50%" stop-color="#14151a"/>
      <stop offset="100%" stop-color="#0a0b0e"/>
    </linearGradient>

    <!-- Warm Ambient Flame Glow -->
    <radialGradient id="ambientGlow" cx="50%" cy="58%" r="48%">
      <stop offset="0%" stop-color="#ff7a00" stop-opacity="0.32"/>
      <stop offset="45%" stop-color="#ff3b00" stop-opacity="0.12"/>
      <stop offset="85%" stop-color="#ff1a00" stop-opacity="0.02"/>
      <stop offset="100%" stop-color="#0a0b0e" stop-opacity="0"/>
    </radialGradient>

    <!-- Outer Flame Body Gradient (Yellow -> Vivid Orange -> Crimson) -->
    <linearGradient id="flameGrad" x1="50%" y1="8%" x2="50%" y2="92%">
      <stop offset="0%" stop-color="#ffea60"/>
      <stop offset="22%" stop-color="#ff9800"/>
      <stop offset="58%" stop-color="#ff3d00"/>
      <stop offset="100%" stop-color="#c62828"/>
    </linearGradient>

    <!-- Inner Core Heat Gradient (White-hot -> Pale Amber) -->
    <linearGradient id="coreGrad" x1="50%" y1="20%" x2="50%" y2="92%">
      <stop offset="0%" stop-color="#ffffff"/>
      <stop offset="35%" stop-color="#fff8e7"/>
      <stop offset="75%" stop-color="#ffd180"/>
      <stop offset="100%" stop-color="#ff9100"/>
    </linearGradient>

    <!-- Subtle Edge Glint -->
    <linearGradient id="edgeGlint" x1="0%" y1="0%" x2="100%" y2="100%">
      <stop offset="0%" stop-color="#ffffff" stop-opacity="0.18"/>
      <stop offset="50%" stop-color="#ffffff" stop-opacity="0.04"/>
      <stop offset="100%" stop-color="#ffffff" stop-opacity="0"/>
    </linearGradient>

    <!-- Soft Flame Blur / Bloom -->
    <filter id="flameBloom" x="-20%" y="-20%" width="140%" height="140%">
      <feGaussianBlur stdDeviation="8" result="blur"/>
      <feComposite in="SourceGraphic" in2="blur" operator="over"/>
    </filter>
  </defs>

  <!-- Full-bleed dark canvas -->
  <rect width="512" height="512" fill="url(#bgGrad)"/>

  <!-- Subtle Apple-style 1px Inner Highlight -->
  <rect x="1" y="1" width="510" height="510" fill="none" stroke="url(#edgeGlint)" stroke-width="2"/>

  <!-- Radial Heat Glow -->
  <circle cx="256" cy="295" r="215" fill="url(#ambientGlow)"/>

  <!-- Flame Group scaled and positioned -->
  <g transform="translate(256, {270 + y_offset}) scale({scale}) translate(-256, -260)" filter="url(#flameBloom)">
    <!-- Primary Outer Flame Teardrop & Tongue -->
    <path d="M266 74 C266 74 382 178 382 298 C382 376 322 438 252 438 C182 438 126 376 126 298 C126 238 162 184 196 156 C190 190 208 220 230 232 C212 174 234 114 266 74 Z"
          fill="url(#flameGrad)"/>

    <!-- Dynamic Flame Accent Curl (Right Swirl) -->
    <path d="M260 170 C280 215 315 245 320 295 C323 325 310 355 290 375 C310 350 318 315 312 285 C306 250 280 220 260 170 Z"
          fill="#ffea60" fill-opacity="0.45"/>

    <!-- White-Hot Inner Flame Core -->
    <path d="M252 238 C252 238 312 288 312 346 C312 388 284 418 250 418 C216 418 188 388 188 346 C188 308 216 270 252 238 Z"
          fill="url(#coreGrad)" fill-opacity="0.96"/>

    <!-- Small Brilliant Center Spark -->
    <ellipse cx="250" cy="360" rx="24" ry="38" fill="#ffffff" fill-opacity="0.85"/>
  </g>
</svg>"""

def main():
    svg_full = get_svg(scale=1.0, y_offset=0.0)
    svg_maskable = get_svg(scale=0.78, y_offset=8.0)

    # Save modernized vector SVG
    (ICONS_DIR / "weishaupt-flame.svg").write_text(svg_full, encoding="utf-8")
    print(f"Saved: {ICONS_DIR / 'weishaupt-flame.svg'}")

    with sync_playwright() as p:
        browser = p.chromium.launch()

        def render_png(svg_str: str, size: int, filename: str):
            page = browser.new_page(viewport={"width": size, "height": size}, device_scale_factor=1)
            page.set_content(
                f'<html style="margin:0;padding:0;width:100%;height:100%;"><body style="margin:0;padding:0;width:100%;height:100%;overflow:hidden;background:#0a0b0e;">{svg_str}</body></html>'
            )
            out_path = ICONS_DIR / filename
            page.screenshot(path=str(out_path))
            page.close()
            print(f"Generated: {out_path} ({size}x{size}, {out_path.stat().st_size} bytes)")

        # 1. Apple Touch Icon 180x180 (for iOS Home Screen)
        render_png(svg_full, 180, "apple-touch-icon.png")

        # 2. Standard PWA Icons 192x192 & 512x512
        render_png(svg_full, 192, "icon-192.png")
        render_png(svg_full, 512, "icon-512.png")

        # 3. Maskable PWA Icon 512x512 (with safe-zone 80% padding)
        render_png(svg_maskable, 512, "icon-maskable-512.png")

        # 4. Favicon 32x32
        render_png(svg_full, 32, "favicon-32x32.png")
        render_png(svg_full, 16, "favicon-16x16.png")

        browser.close()

if __name__ == "__main__":
    main()
