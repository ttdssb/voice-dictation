from __future__ import annotations

import ctypes
from ctypes import wintypes
import math
import sys

from PySide6.QtCore import QRectF, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QRadialGradient,
)
from PySide6.QtWidgets import QWidget

# Apple / Linear / Raycast matte-obsidian palette (aligned with LanBridge theme)
PILL_BG_TOP = QColor(22, 25, 34, 240)       # #161922 @ 94%
PILL_BG_BOT = QColor(15, 17, 23, 244)       # #0F1117 @ 96%
STANDBY_BG = QColor(17, 19, 24, 218)        # #111318 @ 85%
BORDER_HAIRLINE = QColor(255, 255, 255, 28) # ~0.11 hairline
BORDER_STANDBY = QColor(255, 255, 255, 20)  # ~0.08 hairline
TOP_SHEEN = QColor(255, 255, 255, 22)       # subtle top specular edge

TEXT_PRIMARY = QColor("#F3F4F6")
TEXT_SECONDARY = QColor("#8B93A3")

ACCENT_BLUE = QColor("#4F8CFF")             # Studio blue (active / transcribing)
ACCENT_EMERALD = QColor("#34D399")          # Calm emerald (ready / standby)
ACCENT_AMBER = QColor("#EAB308")            # Amber (loading / warning)
ACCENT_CORAL = QColor("#F87171")            # Soft coral (error)
BAR_IDLE_COLOR = QColor(243, 244, 246, 86)  # Restrained crisp white idle floor

# Win32 constants for strict non-focus-stealing topmost tool overlay
_GWL_EXSTYLE = -20
_WS_EX_TOPMOST = 0x00000008
_WS_EX_TRANSPARENT = 0x00000020
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_NOACTIVATE = 0x08000000
_SW_SHOWNOACTIVATE = 4
_HWND_TOPMOST = ctypes.c_void_p(-1)
_SWP_NOSIZE = 0x0001
_SWP_NOMOVE = 0x0002
_SWP_NOACTIVATE = 0x0010
_SWP_FRAMECHANGED = 0x0020
_WM_MOUSEACTIVATE = 0x0021
_MA_NOACTIVATE = 3


def _setup_win32_user32():
    if sys.platform != "win32":
        return None
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    is_64bit = ctypes.sizeof(ctypes.c_void_p) == 8

    long_ptr = ctypes.c_ssize_t if is_64bit else ctypes.c_long
    get_name = "GetWindowLongPtrW" if is_64bit else "GetWindowLongW"
    set_name = "SetWindowLongPtrW" if is_64bit else "SetWindowLongW"

    get_wl = getattr(user32, get_name)
    get_wl.argtypes = [wintypes.HWND, ctypes.c_int]
    get_wl.restype = long_ptr

    set_wl = getattr(user32, set_name)
    set_wl.argtypes = [wintypes.HWND, ctypes.c_int, long_ptr]
    set_wl.restype = long_ptr

    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL

    user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL

    return user32, get_wl, set_wl


_WIN32_API = _setup_win32_user32()


class FloatingCapsule(QWidget):
    """Apple Dynamic-Island / Raycast matte-obsidian HUD pill that never steals focus."""

    PILL_HEIGHT = 38
    STANDBY_HEIGHT = 28
    MIN_PILL_WIDTH = 152
    STANDBY_MIN_WIDTH = 86
    MAX_PILL_WIDTH = 360
    SHADOW_PAD = 12
    BOTTOM_MARGIN = 26

    _DEFAULT_MESSAGES = {
        "standby": "自感应",
        "loading": "模型加载中…",
        "recording": "聆听中",
        "transcribing": "识别中",
        "error": "识别失败",
        "info": "已就绪",
    }

    # 7-bar symmetric studio equalizer profile
    _BAR_COUNT = 7
    _BAR_WEIGHTS = (0.30, 0.62, 0.90, 1.00, 0.86, 0.58, 0.32)
    _BAR_PHASES = (0.0, 0.95, 1.95, 2.90, 3.85, 4.80, 5.70)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)

        self._state: str = "hidden"
        self._rest_state: str = "hidden"
        self._rest_message: str = ""
        self._message: str = ""
        self._pill_height: int = self.PILL_HEIGHT
        self._target_level: float = 0.0
        self._smooth_level: float = 0.0
        self._bar_levels: list[float] = [0.06] * self._BAR_COUNT
        self._bar_vels: list[float] = [0.0] * self._BAR_COUNT
        self._phase: float = 0.0
        self._opacity: float = 1.0

        self._font = QFont("Microsoft YaHei UI")
        self._font.setPixelSize(13)
        self._font.setWeight(QFont.Weight.DemiBold)
        self._font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)

        self._standby_font = QFont("Microsoft YaHei UI")
        self._standby_font.setPixelSize(11)
        self._standby_font.setWeight(QFont.Weight.Medium)
        self._standby_font.setStyleStrategy(QFont.StyleStrategy.PreferAntialias)

        self.setWindowFlags(
            Qt.WindowType.Tool
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.WindowDoesNotAcceptFocus
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(16)  # ~60 FPS fluid spring animations
        self._anim_timer.timeout.connect(self._on_anim_tick)

        self._auto_hide_timer = QTimer(self)
        self._auto_hide_timer.setSingleShot(True)
        self._auto_hide_timer.timeout.connect(self._on_auto_hide)

        self._resize_and_position(self.MIN_PILL_WIDTH, self.PILL_HEIGHT)

        # Pre-create native HWND and stamp Win32 non-activating flags before first show
        self.winId()
        self._apply_win32_no_activate(show_now=False)

    @property
    def current_state(self) -> str:
        return self._state

    def set_rest_state(self, state: str = "hidden", message: str = "") -> None:
        """Set state returned to after transient info/error auto-hide ('hidden' or 'standby')."""
        self._rest_state = "standby" if state == "standby" else "hidden"
        self._rest_message = message

    def set_audio_level(self, level: float) -> None:
        """Update live normalized microphone RMS level (0.0..1.0). Thread-safe."""
        clamped = 0.0 if level <= 0.0 else (1.0 if level >= 1.0 else float(level))
        self._target_level = clamped

    def set_state(
        self,
        state: str,
        message: str = "",
        auto_hide_ms: int | None = None,
    ) -> None:
        """Switch capsule visual state without stealing OS focus."""
        self._auto_hide_timer.stop()

        if state == "hidden":
            self._state = "hidden"
            self._message = ""
            self._target_level = 0.0
            self._smooth_level = 0.0
            self._bar_vels = [0.0] * self._BAR_COUNT
            self._anim_timer.stop()
            self.hide()
            return

        if state not in self._DEFAULT_MESSAGES:
            state = "info"

        was_hidden = not self.isVisible()
        self._state = state
        self._message = message or self._DEFAULT_MESSAGES[state]

        if state != "recording":
            self._target_level = 0.0
            self._smooth_level = 0.0
            self._bar_vels = [0.0] * self._BAR_COUNT

        pill_height = self.STANDBY_HEIGHT if state == "standby" else self.PILL_HEIGHT
        pill_width = self._compute_pill_width(state, self._message)
        self._pill_height = pill_height
        self._resize_and_position(pill_width, pill_height)

        if was_hidden:
            self._opacity = 0.12

        needs_anim = state in ("standby", "loading", "recording", "transcribing") or was_hidden
        if needs_anim and not self._anim_timer.isActive():
            self._anim_timer.start()

        self._show_no_activate()
        self.update()

        if auto_hide_ms is None:
            if state == "error":
                auto_hide_ms = 2200
            elif state == "info":
                auto_hide_ms = 1500

        if auto_hide_ms and auto_hide_ms > 0:
            self._auto_hide_timer.start(auto_hide_ms)

    def show(self) -> None:
        """Ensure even direct .show() calls never activate or steal focus."""
        self._apply_win32_no_activate(show_now=False)
        super().show()
        self._apply_win32_no_activate(show_now=True)

    def _show_no_activate(self) -> None:
        self._apply_win32_no_activate(show_now=False)
        if not self.isVisible():
            super().show()
        self._apply_win32_no_activate(show_now=True)

    def _apply_win32_no_activate(self, show_now: bool = False) -> None:
        if _WIN32_API is None:
            return
        hwnd = int(self.winId())
        if not hwnd:
            return

        user32, get_wl, set_wl = _WIN32_API
        ex_style = int(get_wl(hwnd, _GWL_EXSTYLE))
        desired = (
            ex_style
            | _WS_EX_NOACTIVATE
            | _WS_EX_TOOLWINDOW
            | _WS_EX_TRANSPARENT
            | _WS_EX_TOPMOST
        )
        if desired != ex_style:
            set_wl(hwnd, _GWL_EXSTYLE, desired)

        if show_now:
            user32.ShowWindow(hwnd, _SW_SHOWNOACTIVATE)

        flags = _SWP_NOMOVE | _SWP_NOSIZE | _SWP_NOACTIVATE
        if not show_now:
            flags |= _SWP_FRAMECHANGED
        user32.SetWindowPos(hwnd, _HWND_TOPMOST, 0, 0, 0, 0, flags)

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._apply_win32_no_activate(show_now=False)

    def nativeEvent(self, eventType, message):  # noqa: N802
        if sys.platform == "win32" and eventType in (b"windows_generic_MSG", "windows_generic_MSG"):
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == _WM_MOUSEACTIVATE:
                    return True, _MA_NOACTIVATE
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def _compute_pill_width(self, state: str, text: str) -> int:
        if state == "standby":
            metrics = QFontMetrics(self._standby_font)
            text_w = metrics.horizontalAdvance(text)
            content_w = 13 + 6 + 7 + text_w + 13
            return max(self.STANDBY_MIN_WIDTH, min(self.MAX_PILL_WIDTH, int(math.ceil(content_w))))

        metrics = QFontMetrics(self._font)
        text_w = metrics.horizontalAdvance(text)

        if state == "recording":
            # pad(18) + dot(7) + gap(10) + 7 bars(33) + gap(11) + text + pad(18)
            content_w = 18 + 7 + 10 + 33 + 11 + text_w + 18
            return max(172, min(self.MAX_PILL_WIDTH, int(math.ceil(content_w))))
        if state == "transcribing":
            # pad(18) + spinner(14) + gap(10) + text + pad(18)
            content_w = 18 + 14 + 10 + text_w + 18
            return max(136, min(self.MAX_PILL_WIDTH, int(math.ceil(content_w))))

        # loading / info / error: pad(18) + dot(7) + gap(10) + text + pad(18)
        content_w = 18 + 7 + 10 + text_w + 18
        return max(self.MIN_PILL_WIDTH, min(self.MAX_PILL_WIDTH, int(math.ceil(content_w))))

    def _resize_and_position(self, pill_width: int, pill_height: int) -> None:
        total_w = pill_width + self.SHADOW_PAD * 2
        total_h = pill_height + self.SHADOW_PAD * 2
        self.setFixedSize(total_w, total_h)

        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = avail.x() + (avail.width() - total_w) // 2
        y = avail.y() + avail.height() - pill_height - self.BOTTOM_MARGIN - self.SHADOW_PAD
        self.move(x, y)

    def _on_auto_hide(self) -> None:
        if self._rest_state == "standby":
            self.set_state("standby", self._rest_message)
        else:
            self.set_state("hidden")

    def _on_anim_tick(self) -> None:
        # 60fps phase increments
        step = 0.045 if self._state == "standby" else 0.115
        self._phase += step
        if self._phase > math.tau * 100:
            self._phase %= math.tau

        if self._opacity < 1.0:
            self._opacity = min(1.0, self._opacity + 0.16)

        if self._state == "recording":
            perceptual = self._target_level ** 0.62 if self._target_level > 0.0 else 0.0
            alpha = 0.28 if perceptual > self._smooth_level else 0.12
            self._smooth_level += (perceptual - self._smooth_level) * alpha

            # Spring-damped 7-bar studio equalizer physics
            stiffness = 0.24
            damping = 0.66
            for i in range(self._BAR_COUNT):
                w = self._BAR_WEIGHTS[i]
                wave = 0.5 + 0.5 * math.sin(self._phase * 1.65 + self._BAR_PHASES[i])
                idle_floor = 0.06 + 0.05 * wave
                active_boost = self._smooth_level * w * (0.56 + 0.44 * wave)
                target = min(1.0, max(idle_floor, idle_floor + active_boost * 0.94))

                vel = (self._bar_vels[i] + (target - self._bar_levels[i]) * stiffness) * damping
                nxt = min(1.0, max(0.04, self._bar_levels[i] + vel))
                self._bar_vels[i] = vel
                self._bar_levels[i] = nxt
        elif self._state not in ("standby", "loading", "transcribing") and self._opacity >= 1.0:
            self._anim_timer.stop()

        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        if self._state == "hidden":
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setOpacity(self._opacity)

        pad = float(self.SHADOW_PAD)
        pill_w = float(self.width()) - pad * 2.0
        pill_h = float(self._pill_height)
        radius = pill_h / 2.0
        pill_rect = QRectF(pad, pad, pill_w, pill_h)
        is_standby = self._state == "standby"

        # Soft ambient dark drop shadow (Apple Dynamic Island depth, works on light & dark apps)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if not is_standby:
            for dy, expand, stroke_w, alpha in (
                (3.0, 2.2, 6.0, 24),
                (1.8, 0.8, 3.0, 48),
            ):
                shadow = QColor(0, 0, 0, alpha)
                painter.setPen(QPen(shadow, stroke_w))
                painter.drawRoundedRect(
                    pill_rect.adjusted(-expand, dy - expand, expand, dy + expand),
                    radius + expand,
                    radius + expand,
                )
        else:
            shadow = QColor(0, 0, 0, 34)
            painter.setPen(QPen(shadow, 3.0))
            painter.drawRoundedRect(pill_rect.adjusted(0.0, 1.5, 0.0, 1.5), radius, radius)

        # Matte-obsidian fill
        path = QPainterPath()
        path.addRoundedRect(pill_rect, radius, radius)
        if is_standby:
            painter.fillPath(path, STANDBY_BG)
        else:
            bg_grad = QLinearGradient(pill_rect.topLeft(), pill_rect.bottomLeft())
            bg_grad.setColorAt(0.0, PILL_BG_TOP)
            bg_grad.setColorAt(1.0, PILL_BG_BOT)
            painter.fillPath(path, bg_grad)

        # Subtle top-edge inner specular sheen
        if not is_standby:
            painter.save()
            painter.setClipPath(path)
            sheen_pen = QPen(TOP_SHEEN, 1.0)
            painter.setPen(sheen_pen)
            painter.drawLine(
                int(pill_rect.left() + radius * 0.55),
                int(pill_rect.top() + 1.0),
                int(pill_rect.right() - radius * 0.55),
                int(pill_rect.top() + 1.0),
            )
            painter.restore()

        # Razor-thin 1px subtle border hairline (NEVER loud neon)
        border_color = self._border_color()
        pen = QPen(border_color, 1.0)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(
            pill_rect.adjusted(0.5, 0.5, -0.5, -0.5),
            radius - 0.5,
            radius - 0.5,
        )

        # Inner content layout
        active_font = self._standby_font if is_standby else self._font
        painter.setFont(active_font)
        metrics = QFontMetrics(active_font)
        max_text_w = int(pill_w - (76 if self._state == "recording" else (28 if is_standby else 44)))
        display_text = metrics.elidedText(self._message, Qt.TextElideMode.ElideRight, max(20, max_text_w))
        text_w = metrics.horizontalAdvance(display_text)

        cy = pad + pill_h / 2.0

        if self._state == "recording":
            # [dot 7] [gap 10] [7 bars 32.5] [gap 11] [text]
            group_w = 7.0 + 10.0 + 32.5 + 11.0 + float(text_w)
            x = pad + (pill_w - group_w) / 2.0

            self._draw_glow_dot(painter, x + 3.5, cy, 3.5, ACCENT_BLUE, breathing=True)
            x += 17.0

            self._draw_audio_bars(painter, x, cy)
            x += 43.5

            self._draw_label(painter, x, pad, float(text_w) + 2.0, pill_h, display_text, TEXT_PRIMARY)

        elif self._state == "transcribing":
            group_w = 14.0 + 10.0 + float(text_w)
            x = pad + (pill_w - group_w) / 2.0

            self._draw_spinner(painter, x + 7.0, cy, 5.8)
            x += 24.0

            self._draw_label(painter, x, pad, float(text_w) + 2.0, pill_h, display_text, TEXT_PRIMARY)

        elif is_standby:
            group_w = 5.5 + 7.0 + float(text_w)
            x = pad + (pill_w - group_w) / 2.0

            self._draw_glow_dot(painter, x + 2.75, cy, 2.75, ACCENT_EMERALD, breathing=True, subtle=True)
            x += 12.5

            self._draw_label(painter, x, pad, float(text_w) + 2.0, pill_h, display_text, TEXT_SECONDARY)

        else:
            group_w = 7.0 + 10.0 + float(text_w)
            x = pad + (pill_w - group_w) / 2.0

            dot_color = self._dot_color()
            breathing = self._state == "loading"
            self._draw_glow_dot(painter, x + 3.5, cy, 3.5, dot_color, breathing=breathing)
            x += 17.0

            self._draw_label(painter, x, pad, float(text_w) + 2.0, pill_h, display_text, TEXT_PRIMARY)

        painter.end()

    def _border_color(self) -> QColor:
        if self._state == "recording":
            return QColor(79, 140, 255, 86)   # Restrained studio-blue hairline ~0.34
        if self._state == "transcribing":
            return QColor(79, 140, 255, 68)
        if self._state == "error":
            return QColor(248, 113, 113, 82)
        if self._state == "standby":
            return BORDER_STANDBY
        return BORDER_HAIRLINE

    def _dot_color(self) -> QColor:
        if self._state == "error":
            return ACCENT_CORAL
        if self._state == "info":
            return ACCENT_EMERALD
        if self._state == "loading":
            return ACCENT_AMBER
        return ACCENT_BLUE

    def _draw_glow_dot(
        self,
        painter: QPainter,
        cx: float,
        cy: float,
        radius: float,
        color: QColor,
        breathing: bool = False,
        subtle: bool = False,
    ) -> None:
        pulse = (0.5 + 0.5 * math.sin(self._phase * 1.15)) if breathing else 0.55
        glow_r = radius * (2.3 + 0.45 * pulse)

        grad = QRadialGradient(cx, cy, glow_r)
        inner = QColor(color)
        inner.setAlpha(int((72 + 40 * pulse) if subtle else (105 + 55 * pulse)))
        outer = QColor(color)
        outer.setAlpha(0)
        grad.setColorAt(0.0, inner)
        grad.setColorAt(1.0, outer)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(grad)
        painter.drawEllipse(QRectF(cx - glow_r, cy - glow_r, glow_r * 2.0, glow_r * 2.0))

        core_r = radius * (0.88 + 0.12 * pulse) if breathing else radius
        core_color = QColor(color)
        if subtle:
            core_color.setAlpha(int(180 + 65 * pulse))
        painter.setBrush(core_color)
        painter.drawEllipse(QRectF(cx - core_r, cy - core_r, core_r * 2.0, core_r * 2.0))

    def _draw_audio_bars(self, painter: QPainter, start_x: float, cy: float) -> None:
        bar_w = 2.5
        gap = 2.5
        min_h = 3.5
        max_h = 18.0

        # Crisp white core with refined studio-blue tips
        grad = QLinearGradient(start_x, cy - max_h / 2.0, start_x, cy + max_h / 2.0)
        grad.setColorAt(0.0, ACCENT_BLUE)
        grad.setColorAt(0.32, TEXT_PRIMARY)
        grad.setColorAt(0.68, TEXT_PRIMARY)
        grad.setColorAt(1.0, ACCENT_BLUE)

        painter.setPen(Qt.PenStyle.NoPen)
        for i, lvl in enumerate(self._bar_levels):
            h = min_h + (max_h - min_h) * lvl
            bx = start_x + i * (bar_w + gap)
            by = cy - h / 2.0
            painter.setBrush(grad if lvl > 0.14 else BAR_IDLE_COLOR)
            painter.drawRoundedRect(QRectF(bx, by, bar_w, h), bar_w / 2.0, bar_w / 2.0)

    def _draw_spinner(self, painter: QPainter, cx: float, cy: float, radius: float) -> None:
        rect = QRectF(cx - radius, cy - radius, radius * 2.0, radius * 2.0)

        track = QColor(255, 255, 255, 24)
        painter.setPen(QPen(track, 1.8))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(rect)

        start_angle = int((-self._phase * 105.0) % 360) * 16
        span_angle = 225 * 16
        arc_pen = QPen(ACCENT_BLUE, 1.9)
        arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(arc_pen)
        painter.drawArc(rect, start_angle, span_angle)

    def _draw_label(
        self,
        painter: QPainter,
        x: float,
        y: float,
        w: float,
        h: float,
        text: str,
        color: QColor,
    ) -> None:
        painter.setPen(color)
        painter.drawText(
            QRectF(x, y, w, h),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            text,
        )
