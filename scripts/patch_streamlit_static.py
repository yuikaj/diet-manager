"""Put 喵喵亭's own icon and title into Streamlit's static index.html.

Why: st.set_page_config() swaps the favicon and title only after the frontend
connects. Mobile Chrome's tab switcher, history and "Add to Home screen" read
the icon from the first HTML response (and want a large one), so they saw
Streamlit's logo, gave up, and drew a letter monogram instead (decisions §65).

Edits the installed Streamlit package, so re-run after every
`pip install -U streamlit`:

    .venv/bin/python scripts/patch_streamlit_static.py

Idempotent; keeps the original favicon as favicon.streamlit.png.

The icon is served under its OWN name (mimi-icon.png), not as favicon.png:
Streamlit's static handler sends ``Cache-Control: public, immutable,
max-age=31536000`` for every static file, so a phone that ever loaded the old
Streamlit logo at /favicon.png keeps it for a year. A new URL misses that cache.
"""
import re
import shutil
import sys
from pathlib import Path

import streamlit

ROOT = Path(__file__).resolve().parent.parent
ICON = ROOT / "assets" / "mimi" / "favicon.png"       # 256×256, gitignored
STATIC = Path(streamlit.__file__).parent / "static"
MARK = "<!-- mimi-icon -->"
TITLE = "喵喵亭"
ICON_NAME = "mimi-icon.png"
LINKS = (f'{MARK}<link rel="icon" type="image/png" sizes="256x256" href="./{ICON_NAME}" />'
         f'<link rel="apple-touch-icon" sizes="256x256" href="./{ICON_NAME}" />'
         f'<meta name="apple-mobile-web-app-title" content="{TITLE}" />')


def main() -> int:
    if not ICON.is_file():
        print(f"icon missing: {ICON}", file=sys.stderr)
        return 1
    index = STATIC / "index.html"
    fav = STATIC / "favicon.png"
    keep = STATIC / "favicon.streamlit.png"
    if not keep.exists():
        shutil.copy2(fav, keep)
    shutil.copy2(ICON, fav)
    shutil.copy2(ICON, STATIC / ICON_NAME)

    html = index.read_text(encoding="utf-8")
    # Replace Streamlit's shortcut-icon link, plus any block a previous run of
    # this script put after it, with the current block (so re-runs can change it).
    pat = (r'<link rel="shortcut icon" href="\./[^"]+" />'
           r'(?:' + re.escape(MARK) + r'.*?apple-mobile-web-app-title" content="[^"]*" />)?')
    html, n = re.subn(pat, f'<link rel="shortcut icon" href="./{ICON_NAME}" />' + LINKS,
                      html, count=1, flags=re.S)
    if n != 1:
        print("shortcut-icon link not found; Streamlit layout changed?", file=sys.stderr)
        return 1
    html = html.replace("<title>Streamlit</title>", f"<title>{TITLE}</title>")
    index.write_text(html, encoding="utf-8")
    print(f"patched {index}\nicon    {STATIC / ICON_NAME} ({ICON.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
