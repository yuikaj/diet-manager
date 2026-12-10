"""Phase 4 / 7: USDA-powered nutrition analysis + full-day tracking.

Package layout (formerly one 2600-line views/nutrition.py):

    settings   user_settings reads/writes + reference constants (DRI, macro split…)
    state      fd_* cross-page session keys (restore_fd_state / remember_fd_state)
    engine     gram pipeline, DRI targets, compute_fullday() arithmetic
    calc       菜谱营养计算 / 食材查询 tabs + shared _bar components
    library    食材库 tab, hand-fix form, AI 营养录入, 待补清单
    fullday    全日营养 tab + 🗣️ 一句话记一天
    history    历史记录 tab, 单日详情, 补记/修改

Import direction (no cycles): settings, state and library import nothing from
this package; engine ← settings, state; calc ← engine, library;
fullday ← engine, calc, library; history ← engine, calc.

Every name other modules import from `views.nutrition` is re-exported below, so
`from views.nutrition import X` keeps working unchanged. Tests must patch the
submodule that owns a name (e.g. `views.nutrition.engine.get_ingredients`), not
this package: a function looks up its globals in its own module.
"""
import streamlit as st

from .settings import (                                   # app.py, views/plan.py
    _MACRO_KCAL_PER_G, get_kcal_target, get_macro_split, save_macro_split,
    get_supplements, save_supplements, get_fruits_list, remember_new_fruits,
)
from .state import restore_fd_state, remember_fd_state     # views/plan.py
from .engine import (                                      # plan.py, tonight.py, tests
    _DINNER_PROTEIN_SHARE, _protein_target, _parse_placeholder, _unparsed_lines,
    _warn_unparsed, recipe_ings_for_two, compute_fullday, compute_fullday_silent,
    get_pdf_nutrition_dict,
)
from .library import ingredient_fix_form, show_mirror_error  # views/plan.py
from .fullday import _tab_fullday
from .calc import _tab_calc, _tab_lookup
from .library import _tab_food_library
from .history import _tab_history

__all__ = [
    "show",
    "_MACRO_KCAL_PER_G", "get_kcal_target", "get_macro_split", "save_macro_split",
    "get_supplements", "save_supplements", "get_fruits_list", "remember_new_fruits",
    "restore_fd_state", "remember_fd_state",
    "_DINNER_PROTEIN_SHARE", "_protein_target", "_parse_placeholder", "_unparsed_lines",
    "_warn_unparsed", "recipe_ings_for_two", "compute_fullday", "compute_fullday_silent",
    "get_pdf_nutrition_dict",
    "ingredient_fix_form", "show_mirror_error",
]


# ── Entry point ───────────────────────────────────────────────

def show() -> None:
    st.title("📊 营养分析")
    st.caption("四级降级查询：SQLite 缓存 → local_nutrition.json → USDA API → 未找到")
    show_mirror_error()   # a parked local_nutrition.json mirror failure (library._mirror_to_local)

    tab1, tab2, tab3, tab4, tab5 = st.tabs(
        ["🌅 全日营养", "🍽️ 菜谱营养计算", "🔍 食材查询", "🗄️ 食材库", "📈 历史记录"]
    )
    with tab1:
        _tab_fullday()
    with tab2:
        _tab_calc()
    with tab3:
        _tab_lookup()
    with tab4:
        _tab_food_library()
    with tab5:
        _tab_history()
