"""Runtime window rules for Alt-Tabber's own windows on Hyprland.

Wayland clients cannot position or layer themselves, and Hyprland tiles new
toplevels by default. These named rules make the palette/switcher/settings
float, center, undecorated, and focusable, and are registered in the
compositor's Lua state so they can be disabled on quit or re-applied after a
config reload.

The switcher overlay gets a title (see ``core/switcher.py``) so it can be
moved to 40% of the monitor height instead of being centered.
"""

from __future__ import annotations

from .backend import eval_lua, hyprland_debug

# The app sets its Wayland app_id via QGuiApplication.setDesktopFileName()
# in __main__.py; both the class regex and the switcher title match on that.
_APP_CLASS_PATTERN = "^alttabber$"
_SWITCHER_TITLE_PATTERN = "^Alt-Tabber Switcher$"

_RULES_LUA = f"""
if _G.__alttabber_rules then
  for _, r in ipairs(_G.__alttabber_rules) do r:set_enabled(false) end
end
_G.__alttabber_rules = {{}}
local function add(rule)
  local handle = hl.window_rule(rule)
  if handle then table.insert(_G.__alttabber_rules, handle) end
end
add({{
  name = "alttabber-float",
  match = {{ class = "{_APP_CLASS_PATTERN}" }},
  float = true,
  center = true,
  decorate = false,
  no_shadow = true,
  focus_on_activate = true,
}})
add({{
  name = "alttabber-switcher-position",
  match = {{ class = "{_APP_CLASS_PATTERN}", title = "{_SWITCHER_TITLE_PATTERN}" }},
  move = {{ "(monitor_w - window_w) * 0.5", "(monitor_h * 0.4) - (window_h * 0.5)" }},
}})
"""

_DISABLE_LUA = """
if _G.__alttabber_rules then
  for _, r in ipairs(_G.__alttabber_rules) do r:set_enabled(false) end
  _G.__alttabber_rules = nil
end
"""


def apply_rules() -> bool:
    """Install (or re-install) the app's window rules."""
    ok = eval_lua(_RULES_LUA)
    if not ok:
        hyprland_debug("window rules: eval failed")
    return ok


def clear_rules() -> None:
    """Disable the app's window rules (best effort; used on quit)."""
    eval_lua(_DISABLE_LUA)
