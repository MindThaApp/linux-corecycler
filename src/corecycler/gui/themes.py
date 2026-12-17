"""The colour themes, as plain data. To add a theme, add one dict to ``THEMES``.

"System" is not listed here: it follows the desktop's own palette and light/dark switch.
Every entry is keyed by a short id and holds exactly these keys:

  label         name shown in the picker (colours only, no brands or logos)
  tooltip       one line shown on hover in the picker
  base          "dark" or "light": which status-colour family to use
                (pass/fail/warn/phase hues are chosen for that family)
  window        window background
  base_bg       text-field, table and chart background
  alt           panels and alternate rows
  text          body text
  mid           borders and dividers
  highlight     selection background
  on_highlight  text on a selection
  accent        selected tab, focus rings, links and primary highlights
  gradient      None, or (top, bottom) colours for a subtle window gradient

The contrast tests loop over every entry: text on window/base_bg/alt needs 4.5:1,
on_highlight on highlight 4.5:1, accent on window 3:1. A new theme must pass them.
"""

from __future__ import annotations

THEME_KEYS = (
    "label",
    "tooltip",
    "base",
    "window",
    "base_bg",
    "alt",
    "text",
    "mid",
    "highlight",
    "on_highlight",
    "accent",
    "gradient",
)

SYSTEM = "system"
DEFAULT_DARK = "zen"

THEMES: dict[str, dict] = {
    "zen": {
        "label": "Zen",
        "tooltip": "Calm dark slate with a teal accent",
        "base": "dark",
        "window": "#1b222c",
        "base_bg": "#161c25",
        "alt": "#222a36",
        "text": "#e6edf3",
        "mid": "#3a4658",
        "highlight": "#2bb5a0",
        "on_highlight": "#06201c",
        "accent": "#34d1b9",
        "gradient": None,
    },
    "daylight": {
        "label": "Daylight",
        "tooltip": "Clean light with a blue accent",
        "base": "light",
        "window": "#f3f5f9",
        "base_bg": "#ffffff",
        "alt": "#e9edf4",
        "text": "#1c2430",
        "mid": "#c5cdda",
        "highlight": "#1d5fd1",
        "on_highlight": "#ffffff",
        "accent": "#1d5fd1",
        "gradient": None,
    },
    "ember": {
        "label": "Ember",
        "tooltip": "Warm dark with an amber accent",
        "base": "dark",
        "window": "#241e1a",
        "base_bg": "#1a1511",
        "alt": "#2e2621",
        "text": "#f1e6db",
        "mid": "#4d4036",
        "highlight": "#e8892b",
        "on_highlight": "#1d1005",
        "accent": "#ffa04a",
        "gradient": None,
    },
    "team_red": {
        "label": "Team Red",
        "tooltip": "Red and black, like AMD's style",
        "base": "dark",
        "window": "#141414",
        "base_bg": "#0b0b0b",
        "alt": "#1e1e1e",
        "text": "#f2f2f2",
        "mid": "#3e3e3e",
        "highlight": "#d92027",
        "on_highlight": "#ffffff",
        "accent": "#ff4a4a",
        "gradient": None,
    },
    "team_blue": {
        "label": "Team Blue",
        "tooltip": "Blue on navy, like Intel's style",
        "base": "dark",
        "window": "#0f1c30",
        "base_bg": "#0a1424",
        "alt": "#172a47",
        "text": "#e8f0fb",
        "mid": "#34507c",
        "highlight": "#1f8bff",
        "on_highlight": "#03101f",
        "accent": "#45a6ff",
        "gradient": None,
    },
    "space": {
        "label": "Space",
        "tooltip": "Deep navy-black with violet and cyan",
        "base": "dark",
        "window": "#0c0c20",
        "base_bg": "#07071a",
        "alt": "#16163a",
        "text": "#e9e9ff",
        "mid": "#38386e",
        "highlight": "#7c4dff",
        "on_highlight": "#ffffff",
        "accent": "#22d3ee",
        "gradient": ("#15123a", "#06060f"),
    },
}
