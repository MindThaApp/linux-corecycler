"""The colour themes, as plain data. To add a theme, add one dict to ``THEMES``.

"System" is not listed here: it follows the desktop's own palette and light/dark switch.
Every entry is keyed by a short id. Required keys (``THEME_KEYS``):

  label         name shown in the picker (colours only, no brands or logos)
  tooltip       one line shown on hover in the picker
  base          "dark" or "light": which status-colour family to use
                (pass/fail/warn/phase hues are chosen for that family)
  window        window background
  base_bg       text-field and table background
  alt           panels and alternate rows
  text          body text
  mid           borders and dividers
  highlight     selection background
  on_highlight  text on a selection
  accent        selected tab, focus rings, links and primary highlights
  gradient      None, or (top, bottom) colours for a subtle window gradient

Optional keys (``OPTIONAL_KEYS``); leave them out and the defaults apply:

  chart         four line colours (frequency, temperature, power, voltage);
                default: the standard series colours of the "base" family
  chart_bg      chart background; default: base_bg
  pattern       decorative window background drawn faintly behind the content when the
                Background setting is Pattern or Animated: "stars", "synthgrid",
                "code_rain", "circuit", "waves", "aurora"; default: None (plain)

Surfaces (window, base_bg, alt, mid) are best hand-tinted toward the accent so each
theme has its own mood rather than neutral grey. Chart fills are the line colour at
low alpha, and the group boxes, selected tab and chart panels mix in a little accent.

The contrast tests loop over every entry: text on window/base_bg/alt needs 4.5:1,
on_highlight on highlight 4.5:1, accent on window 3:1, each chart colour on the chart
background 3:1. A new theme must pass them.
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

OPTIONAL_KEYS = ("chart", "chart_bg", "pattern")

SYSTEM = "system"
DEFAULT_DARK = "zen"

THEMES: dict[str, dict] = {
    "zen": {
        "label": "Zen",
        "tooltip": "Calm dark slate with a teal accent",
        "base": "dark",
        "window": "#18232b",
        "base_bg": "#111b22",
        "alt": "#1f2f38",
        "text": "#e6edf3",
        "mid": "#34505a",
        "highlight": "#2bb5a0",
        "on_highlight": "#06201c",
        "accent": "#34d1b9",
        "gradient": ("#1c2c34", "#131d24"),
        "chart": ("#34d1b9", "#ffb454", "#6cb6ff", "#c792ea"),
    },
    "daylight": {
        "label": "Daylight",
        "tooltip": "Clean light with a blue accent",
        "base": "light",
        "window": "#f1f5fb",
        "base_bg": "#ffffff",
        "alt": "#e3ecf8",
        "text": "#1c2430",
        "mid": "#bccbe0",
        "highlight": "#1d5fd1",
        "on_highlight": "#ffffff",
        "accent": "#1d5fd1",
        "gradient": ("#f8fbff", "#e9f0fa"),
        "chart": ("#1d5fd1", "#d9480f", "#1b8a3a", "#7b3fc4"),
        "chart_bg": "#fbfdff",
    },
    "ember": {
        "label": "Ember",
        "tooltip": "Warm dark with an amber accent",
        "base": "dark",
        "window": "#2a1d14",
        "base_bg": "#1c120b",
        "alt": "#3a281a",
        "text": "#f5e9dc",
        "mid": "#5e4330",
        "highlight": "#e8892b",
        "on_highlight": "#1d1005",
        "accent": "#ffa04a",
        "gradient": ("#35231a", "#1a110b"),
        "chart": ("#ffa04a", "#ff5d3a", "#ffd166", "#e0457b"),
    },
    "team_red": {
        "label": "Team Red",
        "tooltip": "Red and black",
        "base": "dark",
        "window": "#180b0c",
        "base_bg": "#0d0506",
        "alt": "#2a1113",
        "text": "#f7ecec",
        "mid": "#552629",
        "highlight": "#d92027",
        "on_highlight": "#ffffff",
        "accent": "#ff4a4a",
        "gradient": ("#2e0e11", "#0b0405"),
        "chart": ("#ff3b3b", "#ff8a3d", "#f4e9e9", "#ff6fa5"),
        "chart_bg": "#0f0607",
        "pattern": "waves",
    },
    "team_blue": {
        "label": "Team Blue",
        "tooltip": "Blue on navy",
        "base": "dark",
        "window": "#0d1a30",
        "base_bg": "#08111f",
        "alt": "#16294a",
        "text": "#e8f0fb",
        "mid": "#2f4f82",
        "highlight": "#1f8bff",
        "on_highlight": "#03101f",
        "accent": "#45a6ff",
        "gradient": ("#12295a", "#07101e"),
        "chart": ("#45a6ff", "#56e0ff", "#9ec2ff", "#a395ff"),
        "chart_bg": "#091428",
        "pattern": "circuit",
    },
    "space": {
        "label": "Space",
        "tooltip": "Deep indigo to violet with cyan and magenta",
        "base": "dark",
        "window": "#0e0b26",
        "base_bg": "#08061a",
        "alt": "#1b1646",
        "text": "#ebe9ff",
        "mid": "#433a85",
        "highlight": "#7c4dff",
        "on_highlight": "#ffffff",
        "accent": "#22d3ee",
        "gradient": ("#2a1675", "#050412"),
        "chart": ("#22d3ee", "#ff4fd8", "#a78bfa", "#5eead4"),
        "chart_bg": "#0a0720",
        "pattern": "stars",
    },
    "ubuntu": {
        "label": "Ubuntu",
        "tooltip": "Aubergine and orange, like Ubuntu",
        "base": "dark",
        "window": "#2c0a18",
        "base_bg": "#1e0710",
        "alt": "#3f1225",
        "text": "#f7eef2",
        "mid": "#5e2036",
        "highlight": "#e95420",
        "on_highlight": "#1e0710",
        "accent": "#ff8c42",
        "gradient": ("#4a0f26", "#1c0610"),
        "chart": ("#e95420", "#f9a825", "#c77dff", "#4ad1c1"),
        "chart_bg": "#200711",
    },
    "fedora": {
        "label": "Fedora",
        "tooltip": "Navy and Fedora blue",
        "base": "dark",
        "window": "#162032",
        "base_bg": "#0f1828",
        "alt": "#1e2f4a",
        "text": "#eef3fb",
        "mid": "#33507e",
        "highlight": "#3c6eb4",
        "on_highlight": "#ffffff",
        "accent": "#51a0fd",
        "gradient": ("#203455", "#0c1627"),
        "chart": ("#51a0fd", "#3fdaa8", "#f5c542", "#ff8f6b"),
    },
    "arch": {
        "label": "Arch",
        "tooltip": "Charcoal with Arch cyan-blue",
        "base": "dark",
        "window": "#171a1f",
        "base_bg": "#0f1216",
        "alt": "#232a33",
        "text": "#e9edf2",
        "mid": "#33414f",
        "highlight": "#0e6fa3",
        "on_highlight": "#ffffff",
        "accent": "#54c1ee",
        "gradient": ("#1e2530", "#0e1116"),
        "chart": ("#54c1ee", "#7ee0a0", "#f0b849", "#e07ca0"),
    },
    "mint": {
        "label": "Mint",
        "tooltip": "Dark grey with mint green",
        "base": "dark",
        "window": "#1f2320",
        "base_bg": "#161a17",
        "alt": "#2b302c",
        "text": "#e8efe9",
        "mid": "#3f4a40",
        "highlight": "#89e0a8",
        "on_highlight": "#0d1410",
        "accent": "#89e0a8",
        "gradient": ("#2a302b", "#151815"),
        "chart": ("#89e0a8", "#5ec8e5", "#f0b849", "#d98cc0"),
        "pattern": "aurora",
    },
    "nord": {
        "label": "Nord",
        "tooltip": "The Nord palette, cold blue-grey",
        "base": "dark",
        "window": "#1e232b",
        "base_bg": "#191d25",
        "alt": "#2e3644",
        "text": "#eceff4",
        "mid": "#4c566a",
        "highlight": "#4c6b96",
        "on_highlight": "#eceff4",
        "accent": "#88c0d0",
        "gradient": ("#2e3440", "#171b23"),
        "chart": ("#88c0d0", "#a3be8c", "#d08770", "#b48ead"),
        "pattern": "aurora",
    },
    "dracula": {
        "label": "Dracula",
        "tooltip": "The Dracula palette, dark with violet",
        "base": "dark",
        "window": "#20212b",
        "base_bg": "#1b1c24",
        "alt": "#2d303d",
        "text": "#f8f8f2",
        "mid": "#44475a",
        "highlight": "#5a6a9c",
        "on_highlight": "#f8f8f2",
        "accent": "#8be9fd",
        "gradient": ("#323442", "#181921"),
        "chart": ("#8be9fd", "#50fa7b", "#ffb86c", "#ff79c6"),
        "chart_bg": "#1b1c24",
        "pattern": "stars",
    },
    "synthwave": {
        "label": "Synthwave",
        "tooltip": "Deep purple with pink and cyan neon",
        "base": "dark",
        "window": "#1a0b2e",
        "base_bg": "#12071f",
        "alt": "#2a1148",
        "text": "#f2e9ff",
        "mid": "#3d1a63",
        "highlight": "#7607f7",
        "on_highlight": "#ffffff",
        "accent": "#00f0ff",
        "gradient": ("#3b0a6b", "#12062a"),
        "chart": ("#00f0ff", "#ff2e97", "#ffde5c", "#7df9a8"),
        "pattern": "synthgrid",
    },
    "matrix": {
        "label": "Matrix",
        "tooltip": "Black and green, like the Matrix",
        "base": "dark",
        "window": "#0a0f0a",
        "base_bg": "#050805",
        "alt": "#101810",
        "text": "#d8f5d8",
        "mid": "#1a3a22",
        "highlight": "#00b140",
        "on_highlight": "#020502",
        "accent": "#00ff41",
        "gradient": ("#0d140d", "#030603"),
        "chart": ("#00ff41", "#39ff14", "#b6ff8a", "#00d4aa"),
        "chart_bg": "#060906",
        "pattern": "code_rain",
    },
}
