"""Put 喵喵亭's own icon and title into Streamlit's static index.html.

Why: st.set_page_config() swaps the favicon and title only after the frontend
connects. Mobile Chrome's tab switcher, history and "Add to Home screen" read
the icon from the first HTML response (and want a large one), so they saw
Streamlit's logo, gave up, and drew a letter monogram instead (decisions §65).

Edits the installed Streamlit package, so re-run after every
`pip install -U streamlit`:

    .venv/bin/python scripts/patch_streamlit_static.py

Idempotent; keeps the original favicon as favicon.streamlit.png.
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
LINKS = (f'{MARK}<link rel="icon" type="image/png" sizes="256x256" href="./favicon.png" />'
         f'<link rel="apple-touch-icon" sizes="256x256" href="./favicon.png" />'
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

    html = index.read_text(encoding="utf-8")
    if MARK not in html:
        html, n = re.subn(r'(<link rel="shortcut icon" href="\./favicon\.png" />)',
                          r"\1" + LINKS, html, count=1)
        if n != 1:
            print("shortcut-icon link not found; Streamlit layout changed?", file=sys.stderr)
            return 1
    html = html.replace("<title>Streamlit</title>", f"<title>{TITLE}</title>")
    index.write_text(html, encoding="utf-8")
    print(f"patched {index}\nicon    {fav} ({fav.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
