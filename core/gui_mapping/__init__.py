"""Cross-software built-in GUI target mapping, slot detection, caching, and on-demand WB disambiguation."""

from core.gui_mapping.resolver import (
    GuiLocateOutcome,
    LayoutSignature,
    TargetSpec,
    ToolbarSlot,
    clear_gui_cache,
    detect_toolbar_slots,
    disambiguate_slots_via_wb,
    gui_cache_path,
    load_gui_cache,
    match_template_in_strip,
    resolve_gui_target,
    resolve_target_spec,
    save_manual_calibration,
)

__all__ = [
    "GuiLocateOutcome",
    "LayoutSignature",
    "TargetSpec",
    "ToolbarSlot",
    "clear_gui_cache",
    "detect_toolbar_slots",
    "disambiguate_slots_via_wb",
    "gui_cache_path",
    "load_gui_cache",
    "match_template_in_strip",
    "resolve_gui_target",
    "resolve_target_spec",
    "save_manual_calibration",
]
