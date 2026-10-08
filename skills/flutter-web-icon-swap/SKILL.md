---
name: flutter-web-icon-swap
description: Replace the default Flutter icons and colors in a Flutter Web app (favicon, PWA manifest icons incl. maskable, apple-touch-icon) and verify them past browser caches.
---

# Flutter Web Icon Swap

Based on replacing Flutter's default icon with the Frely icon in `FrelyHQ/frely-app` (2026-10). Release the result with `flutter-web-forge`.

## Spot the defaults

A fresh `flutter create` Web folder still shows Flutter branding when:

- `web/manifest.json` has `"background_color"`/`"theme_color": "#0175C2"` or `"description": "A new Flutter project."`
- `web/index.html` `<meta name="description">` is the template text
- `web/favicon.png` and `web/icons/*.png` are the blue Flutter logo (open them; don't trust names)

## Files to replace

| File | Size | Content |
| --- | --- | --- |
| `web/favicon.png` | 32x32 | Logo, transparent background |
| `web/icons/Icon-192.png` | 192x192 | Logo, transparent background |
| `web/icons/Icon-512.png` | 512x512 | Logo, transparent background |
| `web/icons/Icon-maskable-192.png` | 192x192 | Full-bleed brand color, logo inside the safe zone |
| `web/icons/Icon-maskable-512.png` | 512x512 | Same as above |

Keep the file names: `manifest.json` and `index.html` already reference them, and `index.html` uses `icons/Icon-192.png` as `apple-touch-icon`.

## Source image

Reuse the desktop app icon so all platforms match, e.g. `macos/Runner/Assets.xcassets/AppIcon.appiconset/app_icon_1024.png` (largest available). Use a square, high-resolution PNG; an SVG brand mark works if rasterized at 1024.

## Generate the sizes

```python
# uv run --with pillow python gen_web_icons.py <src_1024.png> <#RRGGBB>
import sys
from PIL import Image
src, color = sys.argv[1], sys.argv[2]
logo = Image.open(src).convert("RGBA")
for size, out in [(32, "web/favicon.png"), (192, "web/icons/Icon-192.png"), (512, "web/icons/Icon-512.png")]:
    logo.resize((size, size), Image.LANCZOS).save(out, optimize=True)
rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
for size in (192, 512):
    canvas = Image.new("RGBA", (size, size), rgb + (255,))
    inner = round(size * 0.73)  # stays inside the 80% maskable safe zone
    mark = logo.resize((inner, inner), Image.LANCZOS)
    canvas.alpha_composite(mark, ((size - inner) // 2, (size - inner) // 2))
    canvas.save(f"web/icons/Icon-maskable-{size}.png", optimize=True)
```

Maskable icons: the platform crops them to a circle or squircle, so the background must be opaque edge to edge and the logo must sit inside the central 80%. frely-app's 512 maskable has the mark at ~73% (pixels 68-442). If the desktop icon already has its own rounded tile, scale the tile, not just the glyph.

## Update metadata

`web/manifest.json`:

- `name`, `short_name`, `description`
- `background_color` and `theme_color` -> brand color (frely-app: `#4E3AB2`)
- `icons` entries unchanged unless file names change; maskable entries keep `"purpose": "maskable"`

`web/index.html`:

- `<meta name="description">`, `<title>`, `apple-mobile-web-app-title`
- `<link rel="apple-touch-icon" href="icons/Icon-192.png">` and `<link rel="icon" type="image/png" href="favicon.png">` stay as they are

Do not edit `build/web`; it is regenerated.

## Verify

Local:

1. Look at every generated PNG (image viewer, or read it back) and check size and corners: regular icons transparent at (0,0), maskable icons opaque brand color at (0,0).
2. `flutter build web` (or `--wasm`) and confirm `build/web/favicon.png` and `build/web/icons/*` are the new files (`shasum` against `web/`). If a JS build is fingerprinted, icons are renamed and references rewritten; check `manifest.json` in the output points to existing files.

After deploy:

1. `curl -sI <origin>/favicon.png` and each `icons/*.png` -> 200; `curl -s <origin>/favicon.png | shasum` equals the local file.
2. Browsers cache favicons separately from the page and ignore a normal reload. To see the new icon: open `<origin>/favicon.png` directly, hard-reload, or use a private window / fresh profile. Tell the user this when handing over ("hard-refresh, the icon may be cached").
3. An installed PWA or iOS home-screen shortcut keeps the old icon until the manifest is re-fetched; reinstall the shortcut to check.
4. Optional, not used in frely-app: append a version query to the favicon link (`favicon.png?v=2`) to force a re-fetch; skip it when the site is already served with `Cache-Control: no-cache`.
