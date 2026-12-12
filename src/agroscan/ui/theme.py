"""Application-wide font, Light/Dark theming and stylesheet loading.

Performance design (theme switch used to take ~1.4 s):

* ``light_theme.qss`` is the ONLY file holding geometry (font-size, padding, radius,
  min-width...). The dark stylesheet is *derived* from it (``dark_palette.derive_dark``)
  plus a color-only overrides file, so both themes always have identical metrics.
* Both stylesheets are read, derived, URL-resolved and font-scaled ONCE and cached.
* Instead of ``QApplication.setStyleSheet`` (which re-resolves every widget of every
  page, ~1.4 s for ~1,900 widgets) the full stylesheet is applied to the top-level
  windows registered with ``ThemeManager.attach`` (measured ~150-250 ms). The
  application level only keeps a tiny chunk (``QToolTip``) that has no parent window.
* Repaints are suspended while the stylesheet is swapped, so the window is painted once.
* Registered windows that are not visible are NOT restyled; they are restyled lazily
  the moment they are shown.
"""

from __future__ import annotations

import re
import sys
import weakref
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEvent, QObject, Signal
from PySide6.QtGui import QFont, QFontDatabase, QGuiApplication
from PySide6.QtWidgets import QApplication, QWidget
import shiboken6

from agroscan.services.app_settings import UI_SCALE_OPTIONS
from agroscan.ui.dark_palette import derive_dark

_UI_DIR = Path(__file__).parent
_STYLES_DIR = _UI_DIR / "styles"
_FONT_SIZE_RE = re.compile(r"(font-size:\s*)(\d+)(px\s*;)")
_RULE_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_TOOLTIP_RE = re.compile(r"QToolTip\s*\{[^}]*\}")
_COLOR_ONLY_PROP_RE = re.compile(
    r"^(color|selection-color|selection-background-color|alternate-background-color|"
    r"background(-color)?|border(-(top|right|bottom|left))?-color|outline-color)$"
)

_FONTS_LOADED: bool = False
_BASE_LIGHT: Optional[str] = None
_QSS_CACHE: dict[tuple[str, int], str] = {}
_GLOBAL_CACHE: dict[tuple[str, int], str] = {}
_STYLE_KEY_ATTR = "_agroscan_style_key"


# ---------------------------------------------------------------------------
# Stylesheet construction (cached)
# ---------------------------------------------------------------------------


def _scale_qss(raw_qss: str, scale_pct: int) -> str:
    if scale_pct == 100:
        return raw_qss
    factor = scale_pct / 100.0

    def _repl(match: re.Match[str]) -> str:
        base_px = int(match.group(2))
        # Preserve brand logo size inside sidebar so sidebar header never overflows
        if base_px >= 30:
            scaled = max(26, min(34, round(base_px * (1.0 + (factor - 1.0) * 0.5))))
        else:
            scaled = max(10, round(base_px * factor))
        return f"{match.group(1)}{scaled}{match.group(3)}"

    return _FONT_SIZE_RE.sub(_repl, raw_qss)


def _resolve_urls(qss: str) -> str:
    return qss.replace("url(styles/", f"url({_STYLES_DIR.as_posix()}/")


def _color_only(qss: str) -> str:
    """Keep only color declarations so overrides can never change geometry."""

    def _filter(match: re.Match[str]) -> str:
        kept = []
        for decl in match.group(2).split(";"):
            if ":" not in decl:
                continue
            prop = decl.split(":", 1)[0].strip().lower()
            if _COLOR_ONLY_PROP_RE.match(prop):
                kept.append(decl.strip())
        return f"{match.group(1).strip()} {{ {'; '.join(kept)}; }}\n" if kept else ""

    return _RULE_RE.sub(_filter, re.sub(r"/\*.*?\*/", "", qss, flags=re.S))


def _base_light() -> str:
    global _BASE_LIGHT
    if _BASE_LIGHT is None:
        path = _STYLES_DIR / "light_theme.qss"
        _BASE_LIGHT = _resolve_urls(path.read_text(encoding="utf-8")) if path.exists() else ""
    return _BASE_LIGHT


def qss_for(theme: str, scale_pct: int) -> str:
    """Return the final cached stylesheet for ``theme`` ('light' | 'dark') at ``scale_pct``."""
    key = ("dark" if theme == "dark" else "light", scale_pct)
    cached = _QSS_CACHE.get(key)
    if cached is not None:
        return cached
    qss = _base_light()
    if key[0] == "dark":
        qss = derive_dark(qss)
        overrides = _STYLES_DIR / "dark_theme.qss"
        if overrides.exists():
            qss += "\n" + _resolve_urls(_color_only(overrides.read_text(encoding="utf-8")))
    qss = _scale_qss(qss, scale_pct)
    _QSS_CACHE[key] = qss
    return qss


def global_qss_for(theme: str, scale_pct: int) -> str:
    """Tiny application-level chunk for widgets that have no window ancestor (tooltips)."""
    key = ("dark" if theme == "dark" else "light", scale_pct)
    cached = _GLOBAL_CACHE.get(key)
    if cached is None:
        cached = "\n".join(_TOOLTIP_RE.findall(qss_for(*key)))
        _GLOBAL_CACHE[key] = cached
    return cached


def warm_cache(scale_pct: int = 100) -> None:
    """Pre-build both themes at startup so switching never touches the disk or regexes."""
    for theme in ("light", "dark"):
        qss_for(theme, scale_pct)
        global_qss_for(theme, scale_pct)


def apply_window_title_bar_theme(widget: QWidget, dark: bool) -> None:
    """Sync the native Windows DWM title bar with Light/Dark mode (no-op on other OSes)."""
    if sys.platform != "win32" or not widget.isWindow():
        return
    if QGuiApplication.platformName() != "windows":
        return
    try:
        hwnd = int(widget.winId())
    except (RuntimeError, TypeError, ValueError):
        return
    if not hwnd:
        return
    try:
        import ctypes

        dwmapi = ctypes.windll.dwmapi
        value = ctypes.c_int(1 if dark else 0)
        size = ctypes.sizeof(value)
        # Attribute 20 works on Windows 11 and Windows 10 20H1+ (build 19041+);
        # fall back to 19 for earlier Windows 10 builds.
        res = dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(20),
            ctypes.byref(value),
            ctypes.c_uint(size),
        )
        if res != 0:
            dwmapi.DwmSetWindowAttribute(
                ctypes.c_void_p(hwnd),
                ctypes.c_uint(19),
                ctypes.byref(value),
                ctypes.c_uint(size),
            )
        if widget.isVisible():
            # Nudge Windows 10 to repaint the non-client frame immediately.
            # SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED
            ctypes.windll.user32.SetWindowPos(
                ctypes.c_void_p(hwnd), None, 0, 0, 0, 0, 0x0037
            )
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Managers
# ---------------------------------------------------------------------------


class UiScaleManager(QObject):
    """Observable singleton managing the active UI scale percentage (internal; default 100)."""

    scale_changed = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self._scale: int = 100

    @property
    def scale(self) -> int:
        return self._scale

    def set_scale(self, scale_pct: int, app: Optional[QApplication] = None) -> int:
        clamped = min(UI_SCALE_OPTIONS, key=lambda opt: abs(opt - int(scale_pct)))
        changed = clamped != self._scale
        self._scale = clamped
        theme_manager().refresh(app, set_font=True)
        if changed:
            self.scale_changed.emit(clamped)
        return clamped

    def step_scale(self, delta_steps: int, app: Optional[QApplication] = None) -> int:
        try:
            idx = UI_SCALE_OPTIONS.index(self._scale)
        except ValueError:
            idx = 1
        next_idx = max(0, min(len(UI_SCALE_OPTIONS) - 1, idx + delta_steps))
        return self.set_scale(UI_SCALE_OPTIONS[next_idx], app=app)


class ThemeManager(QObject):
    """Observable singleton managing Light / Dark mode and where the stylesheet is applied."""

    theme_changed = Signal(str)

    def __init__(self) -> None:
        super().__init__()
        self._theme: str = "light"
        self._targets: list[weakref.ref[QWidget]] = []

    @property
    def theme(self) -> str:
        return self._theme

    @property
    def is_dark(self) -> bool:
        return self._theme == "dark"

    # -- registration ------------------------------------------------------

    def _live_targets(self) -> list[QWidget]:
        alive: list[QWidget] = []
        kept: list[weakref.ref[QWidget]] = []
        for ref in self._targets:
            widget = ref()
            if widget is not None and shiboken6.isValid(widget):
                alive.append(widget)
                kept.append(ref)
        self._targets = kept
        return alive

    def attach(self, widget: QWidget) -> None:
        """Style ``widget`` (and all its descendants/popups) directly instead of the QApplication."""
        if any(t is widget for t in self._live_targets()):
            return
        self._targets.append(weakref.ref(widget))
        widget.installEventFilter(self)
        widget.destroyed.connect(self._on_target_destroyed)
        app = QApplication.instance()
        if isinstance(app, QApplication):
            glob = global_qss_for(self._theme, ui_scale_manager().scale)
            if app.styleSheet() != glob:
                app.setStyleSheet(glob)
        self._apply_to(widget)

    def _on_target_destroyed(self, *_args) -> None:
        try:
            if not self._live_targets():
                self.refresh()
        except RuntimeError:
            pass

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 - Qt override
        if event.type() == QEvent.Type.Show and isinstance(obj, QWidget) and obj.isWindow():
            self._apply_to(obj, only_if_stale=True)
            apply_window_title_bar_theme(obj, self.is_dark)
        return False

    # -- applying ----------------------------------------------------------

    def _style_key(self) -> str:
        return f"{self._theme}:{ui_scale_manager().scale}"

    def _apply_to(self, widget: QWidget, *, only_if_stale: bool = False) -> None:
        key = self._style_key()
        if only_if_stale and getattr(widget, _STYLE_KEY_ATTR, None) == key:
            return
        qss = qss_for(self._theme, ui_scale_manager().scale)
        widget.setUpdatesEnabled(False)
        try:
            widget.setStyleSheet(qss)
        finally:
            widget.setUpdatesEnabled(True)
        setattr(widget, _STYLE_KEY_ATTR, key)
        apply_window_title_bar_theme(widget, self.is_dark)

    def refresh(self, app: Optional[QApplication] = None, *, set_font: bool = False) -> None:
        target_app = app or QApplication.instance()
        if not isinstance(target_app, QApplication):
            return
        scale = ui_scale_manager().scale
        if set_font:
            target_app.setFont(QFont("Inter", max(9, round(10 * (scale / 100.0)))))
        targets = self._live_targets()
        if not targets:
            full = qss_for(self._theme, scale)
            if target_app.styleSheet() != full:
                target_app.setStyleSheet(full)
            return
        glob = global_qss_for(self._theme, scale)
        if target_app.styleSheet() != glob:
            target_app.setStyleSheet(glob)
        for widget in targets:
            if not shiboken6.isValid(widget):
                continue
            try:
                if widget.isVisible():
                    self._apply_to(widget)
            except RuntimeError:
                continue
            # hidden windows are restyled lazily in eventFilter(Show)

    def set_theme(self, mode: str, app: Optional[QApplication] = None) -> str:
        normalized = "dark" if str(mode).strip().lower() == "dark" else "light"
        changed = normalized != self._theme
        self._theme = normalized
        self.refresh(app)
        if changed:
            self.theme_changed.emit(normalized)
        return normalized

    def toggle_theme(self, app: Optional[QApplication] = None) -> str:
        return self.set_theme("light" if self._theme == "dark" else "dark", app=app)


_SCALE_MANAGER: Optional[UiScaleManager] = None
_THEME_MANAGER: Optional[ThemeManager] = None


def ui_scale_manager() -> UiScaleManager:
    global _SCALE_MANAGER
    if _SCALE_MANAGER is None:
        _SCALE_MANAGER = UiScaleManager()
    return _SCALE_MANAGER


def theme_manager() -> ThemeManager:
    global _THEME_MANAGER
    if _THEME_MANAGER is None:
        _THEME_MANAGER = ThemeManager()
    return _THEME_MANAGER


def apply_theme(app: QApplication, scale_pct: int = 100, theme: str = "light") -> None:
    """Load the Inter variable font, warm the stylesheet cache and apply ``theme``."""
    global _FONTS_LOADED
    if not _FONTS_LOADED:
        fonts_dir = _UI_DIR / "resources" / "fonts"
        if fonts_dir.exists():
            for font_file in fonts_dir.glob("*.ttf"):
                QFontDatabase.addApplicationFont(str(font_file))
        _FONTS_LOADED = True
    ui_scale_manager()._scale = min(UI_SCALE_OPTIONS, key=lambda opt: abs(opt - int(scale_pct)))
    warm_cache(ui_scale_manager().scale)
    theme_manager().set_theme(theme, app=app)
    theme_manager().refresh(app, set_font=True)
