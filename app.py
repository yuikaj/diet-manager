import base64
import hashlib
import logging
from datetime import datetime
from pathlib import Path

import streamlit as st
import config
from db.init_db import init_database
import views.inventory as pg_inventory
import views.recipes   as pg_recipes
import views.nutrition as pg_nutrition
import views.plan      as pg_plan
import views.shopping  as pg_shopping
import views.wishlist  as pg_wishlist
import views.tonight   as pg_tonight
import views.log       as pg_log

# The root logger has no handler under Streamlit (its own loggers don't
# propagate), so stdlib logging.exception() calls in views/utils would only
# reach stderr through the bare lastResort handler, without a timestamp. WARNING
# keeps the volume as before. stderr is logs/streamlit.err.log under launchd.
logging.basicConfig(
    level=logging.WARNING,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

MIMI_DIR = Path(__file__).parent / "assets" / "mimi"


def _mimi_asset(name: str):
    """Path to a 喵喵 photo if present, else None (repo works fine without the
    gitignored personal photos — e.g. a fresh clone)."""
    p = MIMI_DIR / name
    return p if p.exists() else None


def _mimi_img_tag(name: str, css_class: str) -> str:
    p = _mimi_asset(name)
    if not p:
        return ""
    b64 = base64.b64encode(p.read_bytes()).decode()
    ext = p.suffix.lstrip(".") or "jpeg"
    return f'<img class="{css_class}" src="data:image/{ext};base64,{b64}">'


def _mimi_of_the_day() -> str:
    """Deterministic per-day pick from the rotating photo pool — same photo for
    everyone on a given day, changes the next day."""
    pool = sorted(MIMI_DIR.glob("pool_*.jpg"))
    if not pool:
        return ""
    today = datetime.now().strftime("%Y-%m-%d")
    idx = int(hashlib.sha256(today.encode()).hexdigest(), 16) % len(pool)
    b64 = base64.b64encode(pool[idx].read_bytes()).decode()
    return f'<img class="mimi-of-the-day" src="data:image/jpeg;base64,{b64}">'


st.set_page_config(
    page_title="喵喵亭",
    page_icon=_mimi_asset("favicon.png") or "🐈",
    layout="wide",
    initial_sidebar_state="auto",  # collapsed on narrow (mobile) viewports, expanded on desktop
)

st.markdown("""
<style>
/* Bigger touch targets on small screens — buttons/inputs default to a fairly
   compact desktop size that's hard to tap accurately on a phone. */
@media (max-width: 640px) {
    button[kind], .stButton > button, .stDownloadButton > button {
        min-height: 2.75rem;
        font-size: 1rem;
    }
    div[data-testid="stRadio"] label {
        min-height: 2.5rem;
        display: flex;
        align-items: center;
    }
    input, textarea, select {
        font-size: 16px !important;  /* prevents iOS Safari auto-zoom on focus */
    }
    .block-container {
        padding-left: 1rem;
        padding-right: 1rem;
        padding-top: 1.5rem;
    }
    /* st.title() defaults to a desktop-sized h1 that wraps mid-word on narrow
       screens (e.g. "今夜のおすすめ" splitting after "お") — shrink it and
       keep CJK/Japanese runs from breaking at an awkward point. Scale h2–h4
       down to match so nested headings (dish names, section labels) stay
       visually smaller than the page title instead of towering over it. */
    h1 { font-size: 1.5rem  !important; line-height: 1.35 !important; }
    h2 { font-size: 1.3rem  !important; line-height: 1.3  !important; }
    h3 { font-size: 1.15rem !important; line-height: 1.3  !important; }
    h4 { font-size: 1.05rem !important; line-height: 1.3  !important; }
    h1, h2, h3, h4 {
        word-break: keep-all;
        overflow-wrap: break-word;
    }
}
/* Never let a wide table/dataframe force the whole page to scroll sideways —
   the offending element scrolls internally instead. */
div[data-testid="stDataFrame"], div[data-testid="stTable"] {
    max-width: 100%;
    overflow-x: auto;
}
.mimi-avatar-wrap {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    box-sizing: content-box;
    width: 56px;
    height: 56px;
    border-radius: 50%;
    border: 2px solid #D97B4F;
    overflow: hidden;
    vertical-align: middle;
}
.mimi-avatar {
    width: 100%;
    height: 100%;
    border-radius: 50%;
    object-fit: cover;
    display: block;
}
.mimi-of-the-day {
    width: 100%;
    max-width: 220px;
    border-radius: 12px;
    object-fit: cover;
    display: block;
    margin: 0.25rem auto 0;
}
</style>
""", unsafe_allow_html=True)


@st.cache_resource(show_spinner=False)
def _access_jwk_client():
    from jwt import PyJWKClient
    return PyJWKClient(
        f"https://{config.CF_ACCESS_TEAM_DOMAIN}/cdn-cgi/access/certs",
        cache_keys=True,
    )


def _check_cf_access() -> bool:
    """Verify Cloudflare Access's signed assertion, when configured.

    Defence in depth for the tunnel: cloudflared forwards to this origin whether
    or not the Access policy actually ran, so without a check here a disabled or
    misconfigured Access application leaves the app open on a public hostname.
    Checking the header's mere presence would not help — if Access is off, the
    edge no longer overwrites a client-supplied one — so the signature, audience
    and expiry are all verified against Cloudflare's published keys.

    Returns True when the request is allowed (including "not configured").
    """
    if not (config.CF_ACCESS_TEAM_DOMAIN and config.CF_ACCESS_AUD):
        return True
    try:
        import jwt
    except ImportError:
        # Configured to verify but unable to: fail closed and name the missing piece.
        st.error("🔒 已配置 Cloudflare Access 校验，但未安装 PyJWT，拒绝访问。")
        return False
    token = (st.context.headers or {}).get("Cf-Access-Jwt-Assertion")
    if not token:
        st.error("🔒 未通过 Cloudflare Access 验证（请求缺少 Access 令牌）。"
                 "如果你是从本机直接访问，请改用 https://diet.<你的域名>。")
        return False
    try:
        key = _access_jwk_client().get_signing_key_from_jwt(token).key
        jwt.decode(token, key, algorithms=["RS256"],
                   audience=config.CF_ACCESS_AUD,
                   issuer=f"https://{config.CF_ACCESS_TEAM_DOMAIN}")
        return True
    except jwt.PyJWTError as e:
        # The expected rejections: bad signature / audience / issuer / expiry,
        # or the JWKS fetch failed (PyJWKClientConnectionError).
        st.error(f"🔒 Cloudflare Access 令牌校验失败：{e}")
        return False
    except Exception as e:
        # Anything else (ssl, socket, malformed header) must still fail closed:
        # this is the auth gate. Logged so the real cause reaches streamlit.err.log.
        logging.getLogger(__name__).exception("Cloudflare Access 校验异常")
        st.error(f"🔒 Cloudflare Access 令牌校验异常：{e}")
        return False


def _check_password():
    # Gate the app when it's exposed via Cloudflare Tunnel (no password set = local dev, skip).
    if not config.APP_ACCESS_PASSWORD:
        return True
    if st.session_state.get("_authenticated"):
        return True

    st.title("🐈 喵喵亭")
    pw = st.text_input("请输入访问密码", type="password")
    if pw:
        if pw == config.APP_ACCESS_PASSWORD:
            st.session_state["_authenticated"] = True
            st.rerun()
        else:
            st.error("密码错误")
    return False


if not _check_cf_access():
    st.stop()

if not _check_password():
    st.stop()


@st.cache_resource(show_spinner=False)
def _init_database_once():
    # Runs schema creation + migrations once per server process instead of
    # on every rerun (every button click / widget change triggers a rerun).
    init_database()
    return True


_init_database_once()


# ── Pages & routing ──────────────────────────────────────────
# One real URL per page (/inventory, /nutrition, ...) via st.navigation, so the
# browser's back/forward buttons and the iPhone edge-swipe move between pages
# instead of leaving the site. The slug is both the url_path and the value other
# views put in st.session_state["_nav_pending"] to request a hop (decisions §59).
#
# PAGE_SPECS / DEFAULT_SLUG / split_deeplink() are plain Python on purpose:
# tests/test_routing.py pulls them out of this file with `ast` and checks them
# without starting Streamlit.
PAGE_SPECS = (
    # (slug, title, icon)
    ("log",       "饮食记录",         "📝"),
    ("tonight",   "今夜のおすすめ", "🍽️"),
    ("inventory", "库存",           "📦"),
    ("recipes",   "菜谱库",         "🍳"),
    ("wishlist",  "食愿之书",       "🌌"),
    ("shopping",  "购物清单",       "📋"),
    ("plan",      "今日规划",       "📅"),
    ("nutrition", "营养分析",       "📊"),
    ("settings",  "设置",           "⚙️"),
)
DEFAULT_SLUG = "log"      # the phone habit: open the site, say a sentence (decisions §64)
_DEEPLINK_STASH = "_deeplink_params"


def split_deeplink(params, slugs):
    """Pre-st.navigation deep links looked like ``/?page=nutrition&log=…``.

    Returns ``(slug, extras)``: the requested page slug when ``page`` names a
    known page (else None), and every other param as a plain dict — those must
    survive the hop, because ``st.switch_page`` wipes the query string. The
    ``page`` key itself is never part of ``extras``.
    """
    slug = params.get("page")
    extras = {k: v for k, v in params.items() if k != "page"}
    if slug not in slugs:
        slug = None
    return slug, extras


def _page_settings() -> None:
    st.title("⚙️ 设置")

    from db.init_db import get_connection, DB_PATH

    conn = get_connection()
    counts = {
        "inventory":     conn.execute("SELECT COUNT(*) FROM inventory").fetchone()[0],
        "meal_presets":  conn.execute("SELECT COUNT(*) FROM meal_presets").fetchone()[0],
        "user_settings": conn.execute("SELECT COUNT(*) FROM user_settings").fetchone()[0],
    }
    conn.close()

    st.info("调料摄入比例现已改为**每道菜独立设置**，请在菜谱编辑页调整（默认 100%）。")

    # ── Personal targets ─────────────────────────────────────
    st.subheader("🎯 个人目标")
    from views.nutrition import get_kcal_target

    cur_kcal = get_kcal_target()
    kc1, kc2 = st.columns([2, 3])
    new_kcal = kc1.number_input(
        "每日热量目标（每人 kcal）", min_value=800, max_value=4000,
        value=int(cur_kcal), step=50, key="set_kcal_target",
        help="营养分析页的「热量 % DRI」按这个值计算。之前它一直用写死的 2000，"
             "忽略了这里的设置。",
    )
    if kc2.button("💾 保存热量目标", key="set_kcal_save"):
        conn = get_connection()
        try:
            conn.execute(
                "INSERT OR REPLACE INTO user_settings (key, value) VALUES (?, ?)",
                ("target_kcal_per_day", str(int(new_kcal))),
            )
            conn.commit()
        finally:
            conn.close()
        st.success(f"✅ 已保存：{int(new_kcal)} kcal/人/天")
        st.rerun()

    # ── Macro split ──────────────────────────────────────────
    from views.nutrition import get_macro_split, save_macro_split, _MACRO_KCAL_PER_G

    st.markdown("**三大营养素供能比例**")
    st.caption("碳水/脂肪/蛋白质各占每日热量的百分比，三项须合计 100%。"
               "AMDR 可接受范围：蛋白质 10–35% · 脂肪 20–35% · 碳水 45–65%。")
    cur = get_macro_split()
    m1, m2, m3 = st.columns(3)
    p_pct = m1.number_input("蛋白质 %", 10.0, 40.0, float(cur["protein"]), 1.0, key="set_pct_p")
    f_pct = m2.number_input("脂肪 %",   15.0, 45.0, float(cur["fat"]),     1.0, key="set_pct_f")
    c_pct = m3.number_input("碳水 %",   25.0, 70.0, float(cur["carbs"]),   1.0, key="set_pct_c")

    total_pct = p_pct + f_pct + c_pct
    grams = {k: new_kcal * (v / 100.0) / _MACRO_KCAL_PER_G[k]
             for k, v in (("protein", p_pct), ("fat", f_pct), ("carbs", c_pct))}
    st.caption(f"按 {int(new_kcal)} kcal 折算：蛋白质 **{grams['protein']:.0f} g** · "
               f"脂肪 **{grams['fat']:.0f} g** · 碳水 **{grams['carbs']:.0f} g**")

    if abs(total_pct - 100.0) > 0.01:
        st.warning(f"三项合计 {total_pct:.0f}%，需要正好 100% 才能保存")
    elif st.button("💾 保存供能比例", key="set_pct_save"):
        save_macro_split(p_pct, f_pct, c_pct)
        st.success("✅ 已保存")
        st.rerun()

    # ── Daily supplements ────────────────────────────────────
    from views.nutrition import get_supplements, save_supplements

    st.markdown("**每日补剂**")
    st.caption("每天固定服用的营养素，会自动加进全日营养合计。"
               "维生素 D 靠食物很难达标，不记进来的话 DRI 条会一直是红的。")
    supp = get_supplements()
    s1, s2, s3 = st.columns(3)
    vd = s1.number_input("维生素D (µg)", 0.0, 250.0, float(supp.get("vitd", 0)), 2.5, key="set_sup_vitd")
    ca = s2.number_input("钙 (mg)",      0.0, 2000.0, float(supp.get("calcium", 0)), 50.0, key="set_sup_ca")
    fe = s3.number_input("铁 (mg)",      0.0, 100.0, float(supp.get("iron", 0)), 1.0, key="set_sup_fe")
    if st.button("💾 保存补剂", key="set_sup_save"):
        save_supplements({k: v for k, v in
                          (("vitd", vd), ("calcium", ca), ("iron", fe)) if v > 0})
        st.success("✅ 已保存")
        st.rerun()

    st.subheader("数据库状态")
    col1, col2, col3 = st.columns(3)
    col1.metric("库存条目", counts["inventory"])
    col2.metric("餐食预设", counts["meal_presets"])
    col3.metric("用户设置", counts["user_settings"])
    # Relative to the project: the absolute form put the account name on screen.
    st.caption(f"数据库：`{DB_PATH.relative_to(DB_PATH.parents[1])}`（项目目录下）")


_PAGE_FUNCS = {
    "tonight":   pg_tonight.show,
    "log":       pg_log.show,
    "inventory": pg_inventory.show,
    "recipes":   pg_recipes.show,
    "wishlist":  pg_wishlist.show,
    "shopping":  pg_shopping.show,
    "plan":      pg_plan.show,
    "nutrition": pg_nutrition.show,
    "settings":  _page_settings,
}

# The default page is served at "/" and must not also claim its slug as a
# pathname, or the alias below ("/log" → "/") collides with it.
PAGES = {
    slug: st.Page(_PAGE_FUNCS[slug], title=title, icon=icon,
                  url_path=("" if slug == DEFAULT_SLUG else slug),
                  default=(slug == DEFAULT_SLUG))
    for slug, title, icon in PAGE_SPECS
}

# position="hidden": the built-in nav would sit above the brand block in the
# sidebar; we draw our own links below it with st.page_link instead. Routing,
# URLs and history still come from st.navigation.


def _alias_log() -> None:
    """``/log`` kept as a path after 饮食记录 became the default page (``/``).

    The default page is served at "/" only; a plain ``/log`` would pop
    "Page not found" and run the main page — the shortcut still worked, but
    with a dialog on top. This alias takes the hit instead: stash the query
    string (st.switch_page clears it) and hop to ``/``.
    """
    extras = st.query_params.to_dict()
    if extras:
        st.session_state[_DEEPLINK_STASH] = extras
    st.switch_page(PAGES[DEFAULT_SLUG])


# Routed but not drawn in the sidebar (the sidebar iterates PAGES).
_ALIAS_PAGES = [st.Page(_alias_log, url_path="log", title="饮食记录", icon="📝")]

pg = st.navigation(list(PAGES.values()) + _ALIAS_PAGES, position="hidden")

# Programmatic hop requested by another view (e.g. 菜谱库 → 营养分析). Views set
# the slug and st.rerun(); they must not import app.py.
if "_nav_pending" in st.session_state:
    _target = st.session_state.pop("_nav_pending")
    if _target in PAGES and PAGES[_target] is not pg:
        st.switch_page(PAGES[_target])

# Old-format deep link ``/?page=<slug>&log=…`` (phone shortcuts saved before the
# routing change): redirect to the real path. st.switch_page clears the query
# string, so the other params ride along in session_state and are written back
# below, on the target page, before it runs.
if "page" in st.query_params:
    _slug, _extras = split_deeplink(st.query_params.to_dict(), PAGES)
    st.query_params.pop("page", None)
    if _slug and PAGES[_slug] is not pg:
        if _extras:
            st.session_state[_DEEPLINK_STASH] = _extras
        st.switch_page(PAGES[_slug])

if _DEEPLINK_STASH in st.session_state:
    for _k, _v in st.session_state.pop(_DEEPLINK_STASH).items():
        st.query_params[_k] = _v

with st.sidebar:
    avatar_tag = _mimi_img_tag("avatar.jpg", "mimi-avatar")
    if avatar_tag:
        st.markdown(f'<span class="mimi-avatar-wrap">{avatar_tag}</span>'
                    f'&nbsp;&nbsp;<span style="font-size:1.75rem;'
                    f'font-weight:600;vertical-align:middle;">喵喵亭</span>',
                    unsafe_allow_html=True)
    else:
        st.title("🐈 喵喵亭")
    st.divider()
    for _p in PAGES.values():
        st.page_link(_p, label=_p.title, icon=_p.icon)

    motd_tag = _mimi_of_the_day()
    if motd_tag:
        st.divider()
        st.caption("今日份喵喵 🐾")
        st.markdown(motd_tag, unsafe_allow_html=True)

pg.run()
