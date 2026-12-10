"""备餐控制台 cross-page session keys, shared with views/plan.py (decisions §25)."""
import streamlit as st


# ── 备餐控制台 cross-page persistence ─────────────────────────
# These are widget keys, and Streamlit garbage-collects a widget's state on any
# run where that widget is not rendered. 今日规划 and 营养分析 both render them so
# hopping between those two is safe, but visiting ANY third page (库存, 菜谱库…)
# silently wipes them: the user's 临时加菜 / 主食 / 水果 vanish and the daily
# nutrition log is then saved without that food. Mirroring into plain (non-widget)
# keys makes the values survive; the widgets re-seed from the mirror.
_FD_KEYS = (
    "fd_bfst_skip", "fd_bfst_custom_txt", "fd_lunch_skip", "fd_lunch_custom_txt",
    "fd_staple_choice", "fd_staple_g", "fd_staple_custom_txt",
    "fd_fruits", "fd_fruit_g", "fd_dinner_addons_txt", "fd_dinner_solo_txt",
    "fd_snack_txt",
)


def restore_fd_state() -> None:
    """Re-seed 备餐控制台 keys from the mirror. Must run BEFORE those widgets render."""
    for k in _FD_KEYS:
        mirror = f"_keep_{k}"
        if k not in st.session_state and mirror in st.session_state:
            st.session_state[k] = st.session_state[mirror]


def remember_fd_state() -> None:
    """Mirror current 备餐控制台 values. Run AFTER those widgets render."""
    for k in _FD_KEYS:
        if k in st.session_state:
            st.session_state[f"_keep_{k}"] = st.session_state[k]
