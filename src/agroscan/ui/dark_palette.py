"""Dark palette: derives ``dark`` QSS from the single structural source ``light_theme.qss``.

Why derive instead of maintaining two full stylesheets?
    Every size-related declaration (font-size, padding, margin, radius, min/max
    width & height, spacing, borders' width...) lives ONLY in ``light_theme.qss``.
    The dark theme is produced by remapping *colors only*, so a button can never
    be wider, taller or shifted by a few pixels in one theme compared to the other.

Colors are remapped by declaration type because the same hex has different roles:
    * ``color`` / ``selection-color``            -> TEXT map (dark-on-light -> light-on-dark)
    * ``background*``                            -> BG map
    * ``border*`` / ``outline``                  -> BORDER map
Sidebar / navigation rules are already dark navy in both themes, so their text
and borders stay untouched and only their background shades are deepened.
"""

from __future__ import annotations

import re

_HEX_RE = re.compile(r"#[0-9A-Fa-f]{6}\b")
_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
_SIDEBAR_SEL_RE = re.compile(r"#(Sidebar|Brand|BrandSubtitle|Navigation|SidebarAccount\w*)\b")

# --- text: dark-on-light  ->  light-on-dark -----------------------------------
TEXT_MAP = {
    "#0F172A": "#F8FAFC", "#1E293B": "#E2E8F0", "#334155": "#CBD5E1", "#475569": "#B4C0D2",
    "#64748B": "#94A3B8", "#1D4ED8": "#7DD3FC", "#2563EB": "#38BDF8", "#1E40AF": "#93C5FD",
    "#1E3A8A": "#BAE6FD", "#0369A1": "#7DD3FC", "#15803D": "#4ADE80", "#059669": "#34D399",
    "#B91C1C": "#F87171", "#DC2626": "#F87171", "#7F1D1D": "#FCA5A5", "#B45309": "#FBBF24",
    "#6D28D9": "#C4B5FD",
}

# --- backgrounds: light surfaces -> dark surfaces ------------------------------
BG_MAP = {
    "#FFFFFF": "#1E293B", "#F8FAFC": "#162033", "#F8FAFF": "#1B2740", "#F4F7FB": "#0F172A",
    "#F1F5F9": "#243145", "#E2E8F0": "#334155", "#CBD5E1": "#475569", "#94A3B8": "#64748B",
    "#EFF6FF": "#14243D", "#F0F9FF": "#122B44", "#E0F2FE": "#0C2D48", "#DBEAFE": "#1E3A5F",
    "#BFDBFE": "#1F4377", "#DCFCE7": "#123524", "#ECFDF5": "#0F2E22", "#D1FAE5": "#15402D",
    "#FEE2E2": "#3B1618", "#FEF2F2": "#2F1517", "#FEF3C7": "#3A2A0C", "#FFFBEB": "#2B2008",
    "#EDE9FE": "#2A2150",
}

# --- borders --------------------------------------------------------------------
BORDER_MAP = {
    "#E2E8F0": "#334155", "#CBD5E1": "#475569", "#94A3B8": "#64748B", "#F1F5F9": "#273449",
    "#2563EB": "#38BDF8", "#60A5FA": "#4A8FD8", "#93C5FD": "#2E62A8", "#BFDBFE": "#1F4377",
    "#DBEAFE": "#22406B", "#BAE6FD": "#0C4A6E", "#7DD3FC": "#0EA5E9", "#FDE68A": "#6B4F10",
    "#FECACA": "#6B2A2D", "#FCA5A5": "#7F3A3C", "#86EFAC": "#1F6B3E", "#BBF7D0": "#1C5A38",
    "#6EE7B7": "#1F6B4D", "#DDD6FE": "#4C3F8A",
}

# --- sidebar (already navy in light): just a deeper shade of the same hue --------
SIDEBAR_BG_MAP = {
    "#183059": "#0E1B33", "#132647": "#0A1426", "#1D355E": "#15284A", "#203A66": "#172B4D",
    "#254375": "#1B3258", "#1A2F54": "#12233F", "#0F1C35": "#0A1424", "#253B63": "#1B2D4D",
    "#3B5998": "#2C4A80",
}

_ICON_SWAPS = {
    "chevron_down_disabled.svg": "chevron_down_dark_disabled.svg",
    "chevron_down.svg": "chevron_down_dark.svg",
    "spin_plus.svg": "spin_plus_dark.svg",
    "spin_minus.svg": "spin_minus_dark.svg",
}

_TEXT_PROPS = {"color", "selection-color"}
_BG_PROPS = {"selection-background-color", "alternate-background-color"}


def _remap(value: str, table: dict[str, str]) -> str:
    return _HEX_RE.sub(lambda m: table.get(m.group(0).upper(), m.group(0)), value)


def _map_declaration(prop: str, value: str, sidebar: bool) -> str:
    p = prop.strip().lower()
    if p in _TEXT_PROPS:
        return value if sidebar else _remap(value, TEXT_MAP)
    if p.startswith("background") or p in _BG_PROPS:
        return _remap(value, SIDEBAR_BG_MAP if sidebar else BG_MAP)
    if p.startswith("border") or p == "outline":
        return value if sidebar else _remap(value, BORDER_MAP)
    return value


def _map_body(selector: str, body: str) -> str:
    sidebar = bool(_SIDEBAR_SEL_RE.search(_COMMENT_RE.sub("", selector)))
    out: list[str] = []
    for decl in body.split(";"):
        if ":" not in decl:
            out.append(decl)
            continue
        prop, value = decl.split(":", 1)
        out.append(f"{prop}:{_map_declaration(prop, value, sidebar)}")
    return ";".join(out)


def derive_dark(light_qss: str) -> str:
    """Return the dark variant of ``light_qss`` (identical geometry, remapped colors)."""
    dark = _RULE_RE.sub(lambda m: f"{m.group(1)}{{{_map_body(m.group(1), m.group(2))}}}", light_qss)
    dark = dark.replace("rgba(30, 58, 138, 0.72)", "rgba(147, 197, 253, 0.80)")
    for light_icon, dark_icon in _ICON_SWAPS.items():
        dark = dark.replace(light_icon, dark_icon)
    return dark

