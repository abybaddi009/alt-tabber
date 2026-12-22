"""Runtime window rules for Alt-Tabber's own windows on Hyprland.

Wayland clients cannot position or layer themselves, and Hyprland tiles new
toplevels by default. These named rules make the palette/switcher/settings
float, center, undecorated, and focusable, and are registered in the
compositor's Lua state so they can be disabled on quit or re-applied after a
config reload.

The switcher overlay and each palette design carry a distinct window title
(see ``core/palette.py`` and ``core/switcher.py``) so rules can place the
palette at the center/upper third or attach the dock to the chosen edge.
"""

from __future__ import annotations

from .backend import eval_lua, hyprland_debug

# The app sets its Wayland app_id via QGuiApplication.setDesktopFileName()
# in __main__.py; both the class regex and the titles match on that.
_APP_CLASS_PATTERN = "^alttabber$"
_SWITCHER_TITLE_PATTERN = "^Alt-Tabber Switcher$"
_PALETTE_TITLE_PATTERN = "^Alt-Tabber Palette$"
_PALETTE_UPPER_TITLE_PATTERN = "^Alt-Tabber Palette Upper$"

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
add({{
  name = "alttabber-palette-center",
  match = {{ class = "{_APP_CLASS_PATTERN}", title = "{_PALETTE_TITLE_PATTERN}" }},
  move = {{ "(monitor_w - window_w) * 0.5", "(monitor_h - window_h) * 0.5" }},
}})
add({{
  name = "alttabber-palette-upper",
  match = {{ class = "{_APP_CLASS_PATTERN}", title = "{_PALETTE_UPPER_TITLE_PATTERN}" }},
  move = {{ "(monitor_w - window_w) * 0.5", "math.max(0, (monitor_h / 3) - (window_h / 2))" }},
}})
add({{
  name = "alttabber-dock-left",
  match = {{ class = "{_APP_CLASS_PATTERN}", title = "^Alt-Tabber Dock Left$" }},
  move = {{ "0", "(monitor_h - window_h) * 0.5" }},
}})
add({{
  name = "alttabber-dock-right",
  match = {{ class = "{_APP_CLASS_PATTERN}", title = "^Alt-Tabber Dock Right$" }},
  move = {{ "(monitor_w - window_w)", "(monitor_h - window_h) * 0.5" }},
}})
add({{
  name = "alttabber-dock-top",
  match = {{ class = "{_APP_CLASS_PATTERN}", title = "^Alt-Tabber Dock Top$" }},
  move = {{ "(monitor_w - window_w) * 0.5", "0" }},
}})
add({{
  name = "alttabber-dock-bottom",
  match = {{ class = "{_APP_CLASS_PATTERN}", title = "^Alt-Tabber Dock Bottom$" }},
  move = {{ "(monitor_w - window_w) * 0.5", "(monitor_h - window_h)" }},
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
