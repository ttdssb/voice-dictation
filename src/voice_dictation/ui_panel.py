from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import logging
import sys

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QGuiApplication,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .audio import AudioDeviceInfo, AudioRecorder
from .config import APP_DIR, MODEL_OPTIONS, AppConfig, load_config
from .hotkey import HOTKEY_OPTIONS
from .tray import build_tray_icon

logger = logging.getLogger(__name__)

ICON_PATH = APP_DIR / "assets" / "voice_dictation.ico"

# Matte-obsidian stylesheet matching LanBridge / Apple / Linear aesthetic
_PANEL_STYLESHEET = """
QWidget#ControlPanelRoot {
    background-color: #0B0C10;
    color: #F3F4F6;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
}

QFrame#ObsidianCard {
    background-color: #13151B;
    border: 1px solid rgba(255, 255, 255, 0.075);
    border-radius: 12px;
}

QFrame#HairlineDivider {
    background-color: rgba(255, 255, 255, 0.055);
    max-height: 1px;
    min-height: 1px;
    border: none;
}

QLabel {
    background: transparent;
    color: #F3F4F6;
}

QLabel#AppTitle {
    font-size: 15px;
    font-weight: 700;
    color: #F3F4F6;
}

QLabel#RowTitle {
    font-size: 13px;
    font-weight: 600;
    color: #F3F4F6;
}

QLabel#RowSubtitle {
    font-size: 11px;
    color: #8B93A3;
}

QLabel#FieldLabel {
    font-size: 12px;
    color: #8B93A3;
}

QLabel#MutedMeta {
    font-size: 11px;
    color: #5C6373;
}

QLabel#KeycapBadge {
    background-color: #1A1D26;
    border: 1px solid rgba(255, 255, 255, 0.09);
    border-radius: 5px;
    color: #8B93A3;
    font-family: "Consolas", "Segoe UI", monospace;
    font-size: 10px;
    font-weight: 600;
    padding: 1px 6px;
}

QLabel#LatencyBadge {
    background-color: rgba(79, 140, 255, 0.11);
    border: 1px solid rgba(79, 140, 255, 0.30);
    border-radius: 9px;
    color: #4F8CFF;
    font-family: "Consolas", monospace;
    font-size: 10.5px;
    font-weight: 600;
    padding: 1px 7px;
}

QLabel#RecentText {
    font-size: 12.5px;
    color: #F3F4F6;
    line-height: 1.45;
}

QLabel#RecentPlaceholder {
    font-size: 12px;
    color: #5C6373;
}

QComboBox {
    background-color: #1A1D26;
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 7px;
    color: #F3F4F6;
    padding: 4px 26px 4px 10px;
    font-size: 12px;
    min-height: 22px;
}

QComboBox:hover {
    background-color: #222632;
    border: 1px solid rgba(255, 255, 255, 0.14);
}

QComboBox:focus {
    border: 1px solid rgba(79, 140, 255, 0.55);
}

QComboBox::drop-down {
    border: none;
    width: 22px;
    background: transparent;
}

QComboBox::down-arrow {
    image: none;
    width: 0px;
    height: 0px;
}

QComboBox QAbstractItemView {
    background-color: #13151B;
    color: #F3F4F6;
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 8px;
    padding: 4px;
    outline: none;
    selection-background-color: #222632;
    selection-color: #F3F4F6;
}

QComboBox QAbstractItemView::item {
    padding: 6px 10px;
    border-radius: 5px;
    min-height: 20px;
}

QComboBox QAbstractItemView::item:hover {
    background-color: #222632;
}

QPushButton#GhostButton {
    background-color: #1A1D26;
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 6px;
    color: #8B93A3;
    font-size: 11px;
    font-weight: 600;
    padding: 3px 9px;
}

QPushButton#GhostButton:hover {
    background-color: #222632;
    border: 1px solid rgba(255, 255, 255, 0.14);
    color: #F3F4F6;
}

QPushButton#GhostButton:pressed {
    background-color: #2A2F3E;
}

QPushButton#IconBtn {
    background-color: #1A1D26;
    border: 1px solid rgba(255, 255, 255, 0.08);
    border-radius: 7px;
    color: #8B93A3;
    font-size: 13px;
    min-width: 30px;
    max-width: 30px;
    min-height: 30px;
    max-height: 30px;
    padding: 0px;
}

QPushButton#IconBtn:hover {
    background-color: #222632;
    border: 1px solid rgba(255, 255, 255, 0.14);
    color: #F3F4F6;
}

QPushButton#LinkButton {
    background: transparent;
    border: none;
    color: #8B93A3;
    font-size: 11px;
    padding: 2px 4px;
}

QPushButton#LinkButton:hover {
    color: #F3F4F6;
}
"""


def _apply_win11_obsidian_titlebar(widget: QWidget) -> None:
    """Apply native Windows 11 dark immersive titlebar + #0B0C10 caption tint."""
    if sys.platform != "win32":
        return
    try:
        hwnd = int(widget.winId())
        if not hwnd:
            return
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dark = ctypes.c_int(1)
        res = dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(dark), ctypes.sizeof(dark))
        if res != 0:
            dwmapi.DwmSetWindowAttribute(hwnd, 19, ctypes.byref(dark), ctypes.sizeof(dark))
        # DWMWA_CAPTION_COLOR = 35 (COLORREF is 0x00BBGGRR -> #0B0C10 => 0x00100C0B)
        caption_bgr = ctypes.c_int(0x00100C0B)
        dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption_bgr), ctypes.sizeof(caption_bgr))
        # DWMWA_TEXT_COLOR = 36 (#F3F4F6 => 0x00F6F4F3)
        text_bgr = ctypes.c_int(0x00F6F4F3)
        dwmapi.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(text_bgr), ctypes.sizeof(text_bgr))
    except Exception:
        pass


class _ObsidianBrandMark(QWidget):
    """Crisp 28x28 geometric obsidian squircle + 5-bar studio waveform mark."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(28, 28)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = QRectF(0.5, 0.5, 27.0, 27.0)
        grad = QLinearGradient(rect.topLeft(), rect.bottomLeft())
        grad.setColorAt(0.0, QColor("#181B24"))
        grad.setColorAt(1.0, QColor("#0E1016"))
        p.setBrush(grad)
        p.setPen(QPen(QColor("#2A2E3A"), 1.0))
        p.drawRoundedRect(rect, 7.5, 7.5)

        # 5-bar symmetric acoustic waveform
        bar_w = 2.2
        gap = 2.0
        heights = (6.5, 11.5, 15.0, 11.5, 6.5)
        colors = (
            QColor("#4F8CFF"),
            QColor("#F3F4F6"),
            QColor("#F3F4F6"),
            QColor("#F3F4F6"),
            QColor("#4F8CFF"),
        )
        total_w = 5 * bar_w + 4 * gap
        sx = (28.0 - total_w) / 2.0
        cy = 14.2
        p.setPen(Qt.PenStyle.NoPen)
        for i, (h, col) in enumerate(zip(heights, colors)):
            bx = sx + i * (bar_w + gap)
            p.setBrush(col)
            p.drawRoundedRect(QRectF(bx, cy - h / 2.0, bar_w, h), 1.1, 1.1)

        # Signature crisp emerald indicator dot at upper-right
        p.setBrush(QColor("#34D399"))
        p.drawEllipse(QRectF(20.5, 4.2, 3.6, 3.6))
        p.end()


class _StatusPill(QWidget):
    """Restrained Linear/LanBridge status badge with colored dot + concise text."""

    _THEMES = {
        "ready": (QColor(52, 211, 153, 24), QColor(52, 211, 153, 82), QColor("#34D399")),
        "recording": (QColor(79, 140, 255, 28), QColor(79, 140, 255, 96), QColor("#4F8CFF")),
        "loading": (QColor(234, 179, 8, 22), QColor(234, 179, 8, 76), QColor("#EAB308")),
        "error": (QColor(248, 113, 113, 24), QColor(248, 113, 113, 86), QColor("#F87171")),
    }

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._kind = "loading"
        self._text = "模型加载中…"
        self._font = QFont("Microsoft YaHei UI")
        self._font.setPixelSize(11)
        self._font.setWeight(QFont.Weight.DemiBold)
        self.setFixedHeight(22)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._update_size()

    def set_status(self, kind: str, text: str) -> None:
        self._kind = kind if kind in self._THEMES else "ready"
        self._text = text
        self._update_size()
        self.update()

    def _update_size(self) -> None:
        fm = self.fontMetrics()
        p_fm = QWidget.fontMetrics(self)
        self.setFont(self._font)
        w = self.fontMetrics().horizontalAdvance(self._text) + 26
        self.setFixedWidth(max(78, min(190, w)))

    def paintEvent(self, event) -> None:  # noqa: N802
        bg, border, fg = self._THEMES[self._kind]
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        r = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        p.setBrush(bg)
        p.setPen(QPen(border, 1.0))
        p.drawRoundedRect(r, r.height() / 2.0, r.height() / 2.0)

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(fg)
        p.drawEllipse(QRectF(8.0, (self.height() - 5.5) / 2.0, 5.5, 5.5))

        p.setFont(self._font)
        p.setPen(fg)
        p.drawText(
            QRectF(17.5, 0.0, self.width() - 22.0, float(self.height())),
            Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
            self._text,
        )
        p.end()


class _ObsidianToggle(QWidget):
    """Smooth Apple/Linear pill toggle switch."""

    toggled = Signal(bool)

    def __init__(
        self,
        checked: bool = False,
        accent_hex: str = "#4F8CFF",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._checked = bool(checked)
        self._accent = QColor(accent_hex)
        self._progress = 1.0 if self._checked else 0.0
        self._hovered = False
        self.setFixedSize(38, 21)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

        self._timer = QTimer(self)
        self._timer.setInterval(16)
        self._timer.timeout.connect(self._tick)

    def isChecked(self) -> bool:  # noqa: N802
        return self._checked

    def setChecked(self, checked: bool, animate: bool = True) -> None:  # noqa: N802
        checked = bool(checked)
        if checked == self._checked:
            return
        self._checked = checked
        if animate:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._progress = 1.0 if checked else 0.0
            self._timer.stop()
            self.update()

    def _tick(self) -> None:
        target = 1.0 if self._checked else 0.0
        diff = target - self._progress
        if abs(diff) < 0.02:
            self._progress = target
            self._timer.stop()
        else:
            self._progress += diff * 0.34
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.pos()):
            self._checked = not self._checked
            if not self._timer.isActive():
                self._timer.start()
            self.toggled.emit(self._checked)
        super().mouseReleaseEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        t = self._progress
        w, h = float(self.width()), float(self.height())
        r = h / 2.0

        off_bg = QColor("#242937" if self._hovered else "#1E222E")
        bg = QColor(
            int(off_bg.red() + (self._accent.red() - off_bg.red()) * t),
            int(off_bg.green() + (self._accent.green() - off_bg.green()) * t),
            int(off_bg.blue() + (self._accent.blue() - off_bg.blue()) * t),
        )
        border = QColor(255, 255, 255, int(26 * (1.0 - t) + 18 * t))

        p.setBrush(bg)
        p.setPen(QPen(border, 1.0))
        p.drawRoundedRect(QRectF(0.5, 0.5, w - 1.0, h - 1.0), r - 0.5, r - 0.5)

        knob_d = 15.0
        knob_x = 3.0 + (w - knob_d - 6.0) * t
        knob_y = (h - knob_d) / 2.0
        knob_col = QColor("#F3F4F6") if t > 0.2 else QColor("#B8C0CF")
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(knob_col)
        p.drawEllipse(QRectF(knob_x, knob_y, knob_d, knob_d))
        p.end()


class _ToggleChip(QPushButton):
    """Sleek compact toggle chip for text-processing options."""

    def __init__(self, label: str, checked: bool = False, parent: QWidget | None = None) -> None:
        super().__init__(label, parent)
        self.setCheckable(True)
        self.setChecked(checked)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedHeight(28)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._apply_style()
        self.toggled.connect(lambda _: self._apply_style())

    def _apply_style(self) -> None:
        if self.isChecked():
            self.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(79, 140, 255, 0.14);
                    border: 1px solid rgba(79, 140, 255, 0.42);
                    border-radius: 7px;
                    color: #F3F4F6;
                    font-size: 11.5px;
                    font-weight: 600;
                    padding: 0px 8px;
                }
                QPushButton:hover {
                    background-color: rgba(79, 140, 255, 0.20);
                }
                """
            )
        else:
            self.setStyleSheet(
                """
                QPushButton {
                    background-color: #1A1D26;
                    border: 1px solid rgba(255, 255, 255, 0.075);
                    border-radius: 7px;
                    color: #8B93A3;
                    font-size: 11.5px;
                    font-weight: 500;
                    padding: 0px 8px;
                }
                QPushButton:hover {
                    background-color: #222632;
                    color: #D1D5DB;
                }
                """
            )


class _ObsidianComboBox(QComboBox):
    """Dark obsidian combobox with crisp hand-painted vector chevron."""

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        cx = self.width() - 13.0
        cy = self.height() / 2.0
        pen = QPen(QColor("#8B93A3"), 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        path = QPainterPath()
        path.moveTo(cx - 3.5, cy - 1.5)
        path.lineTo(cx, cy + 2.0)
        path.lineTo(cx + 3.5, cy - 1.5)
        p.drawPath(path)
        p.end()


class _LiquidLevelMeter(QWidget):
    """LanBridge-inspired thin matte VU bar (`#1C202A` track + smooth `#4F8CFF`->`#34D399` fill)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._target: float = 0.0
        self._level: float = 0.0
        self.setFixedHeight(5)

        self._timer = QTimer(self)
        self._timer.setInterval(25)
        self._timer.timeout.connect(self._tick)

    def set_level(self, level: float) -> None:
        """Thread-safe level update (0.0..1.0)."""
        self._target = 0.0 if level <= 0.0 else (1.0 if level >= 1.0 else float(level))

    def set_active(self, active: bool) -> None:
        if active:
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._target = 0.0
            if not self._timer.isActive() and self._level > 0.005:
                self._timer.start()

    def _tick(self) -> None:
        perceptual = self._target ** 0.65 if self._target > 0.0 else 0.0
        alpha = 0.36 if perceptual > self._level else 0.16
        self._level += (perceptual - self._level) * alpha
        if self._level < 0.004 and self._target <= 0.0:
            self._level = 0.0
            self._timer.stop()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        w, h = float(self.width()), float(self.height())
        r = h / 2.0

        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#1C202A"))
        p.drawRoundedRect(QRectF(0.0, 0.0, w, h), r, r)

        if self._level > 0.005:
            fw = max(h, w * min(1.0, self._level))
            grad = QLinearGradient(0.0, 0.0, w, 0.0)
            grad.setColorAt(0.0, QColor("#4F8CFF"))
            grad.setColorAt(1.0, QColor("#34D399"))
            p.setBrush(grad)
            p.drawRoundedRect(QRectF(0.0, 0.0, fw, h), r, r)
        p.end()


class _RefreshIconButton(QPushButton):
    """Crisp vector refresh icon button matching obsidian controls."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("IconBtn")
        self.setToolTip("刷新麦克风设备列表")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        col = QColor("#F3F4F6") if self.underMouse() else QColor("#8B93A3")
        pen = QPen(col, 1.5)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)

        cx, cy, r = self.width() / 2.0, self.height() / 2.0, 5.2
        p.drawArc(QRectF(cx - r, cy - r, r * 2.0, r * 2.0), 45 * 16, 275 * 16)
        # Tiny crisp arrowhead at upper-right end of arc
        tip_x = cx + r * 0.72
        tip_y = cy - r * 0.72
        arrow = QPainterPath()
        arrow.moveTo(tip_x - 3.0, tip_y - 0.3)
        arrow.lineTo(tip_x + 0.3, tip_y + 0.3)
        arrow.lineTo(tip_x - 0.3, tip_y - 3.0)
        p.drawPath(arrow)
        p.end()


def _make_divider() -> QFrame:
    line = QFrame()
    line.setObjectName("HairlineDivider")
    line.setFrameShape(QFrame.Shape.HLine)
    return line


class ControlPanel(QWidget):
    """Compact, sleek matte-obsidian desktop control panel for AI Voice Dictation."""

    auto_sense_toggled = Signal(bool)
    require_focus_toggled = Signal(bool)
    mic_selected = Signal(object)  # int | None
    hotkey_selected = Signal(str)
    model_selected = Signal(str)
    local_clean_toggled = Signal(bool)
    llm_polish_toggled = Signal(bool)
    restore_clipboard_toggled = Signal(bool)
    open_config_requested = Signal()
    open_logs_requested = Signal()

    def __init__(
        self,
        config: AppConfig | None = None,
        get_devices: Callable[[], list[AudioDeviceInfo]] | None = None,
        raise_msg_id: int = 0,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config if config is not None else load_config()
        self._get_devices = get_devices or AudioRecorder.list_input_devices
        self._raise_msg_id = int(raise_msg_id)
        self._allow_close = False
        self._last_text = ""

        self.setObjectName("ControlPanelRoot")
        self.setWindowTitle("AI 语音输入")
        self.setWindowFlags(
            Qt.WindowType.Window
            | Qt.WindowType.WindowTitleHint
            | Qt.WindowType.WindowCloseButtonHint
            | Qt.WindowType.WindowMinimizeButtonHint
        )
        self.setStyleSheet(_PANEL_STYLESHEET)

        icon = QIcon(str(ICON_PATH)) if ICON_PATH.exists() else QIcon()
        if icon.isNull():
            icon = build_tray_icon("idle")
        self.setWindowIcon(icon)

        self._build_ui()
        self.sync_config(self._config)
        self.refresh_microphones()

        self.setFixedWidth(418)
        self.adjustSize()
        self.setFixedHeight(self.sizeHint().height())
        self._center_on_screen()
        self.setFocus(Qt.FocusReason.OtherFocusReason)

        # Apply Win11 immersive matte-obsidian titlebar
        self.winId()
        _apply_win11_obsidian_titlebar(self)

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 12)
        root.setSpacing(10)

        # ── 1. Header ───────────────────────────────────────────────
        header = QHBoxLayout()
        header.setSpacing(9)
        header.addWidget(_ObsidianBrandMark(self))

        title = QLabel("AI 语音输入")
        title.setObjectName("AppTitle")
        header.addWidget(title)
        header.addStretch(1)

        self._status_pill = _StatusPill(self)
        header.addWidget(self._status_pill)
        root.addLayout(header)

        # ── 2. Hero Mode Switch Card ────────────────────────────────
        mode_card = QFrame()
        mode_card.setObjectName("ObsidianCard")
        mode_lay = QVBoxLayout(mode_card)
        mode_lay.setContentsMargins(14, 12, 14, 12)
        mode_lay.setSpacing(10)

        # Row A: Auto-Sense toggle
        r1 = QHBoxLayout()
        r1.setSpacing(10)
        r1_left = QVBoxLayout()
        r1_left.setSpacing(2)
        r1_title_row = QHBoxLayout()
        r1_title_row.setSpacing(6)
        lbl_as = QLabel("自感应模式")
        lbl_as.setObjectName("RowTitle")
        r1_title_row.addWidget(lbl_as)
        self._toggle_keycap = QLabel("F9")
        self._toggle_keycap.setObjectName("KeycapBadge")
        r1_title_row.addWidget(self._toggle_keycap)
        r1_title_row.addStretch(1)
        r1_left.addLayout(r1_title_row)

        sub_as = QLabel("开口自动识别并上屏，停顿后自动输入")
        sub_as.setObjectName("RowSubtitle")
        r1_left.addWidget(sub_as)
        r1.addLayout(r1_left, 1)

        self._sw_auto_sense = _ObsidianToggle(
            checked=bool(getattr(self._config, "auto_sense_enabled", False)),
            accent_hex="#34D399",
        )
        self._sw_auto_sense.toggled.connect(self.auto_sense_toggled.emit)
        r1.addWidget(self._sw_auto_sense, 0, Qt.AlignmentFlag.AlignVCenter)
        mode_lay.addLayout(r1)

        mode_lay.addWidget(_make_divider())

        # Row B: Input-Focus Guard toggle
        r2 = QHBoxLayout()
        r2.setSpacing(10)
        r2_left = QVBoxLayout()
        r2_left.setSpacing(2)
        lbl_fg = QLabel("仅在输入框内触发")
        lbl_fg.setObjectName("RowTitle")
        r2_left.addWidget(lbl_fg)
        sub_fg = QLabel("焦点保护，防止在桌面或播放器误触")
        sub_fg.setObjectName("RowSubtitle")
        r2_left.addWidget(sub_fg)
        r2.addLayout(r2_left, 1)

        self._sw_focus_guard = _ObsidianToggle(
            checked=bool(getattr(self._config, "require_input_focus", True)),
            accent_hex="#4F8CFF",
        )
        self._sw_focus_guard.toggled.connect(self.require_focus_toggled.emit)
        r2.addWidget(self._sw_focus_guard, 0, Qt.AlignmentFlag.AlignVCenter)
        mode_lay.addLayout(r2)

        mode_lay.addWidget(_make_divider())

        # Row C: Live liquid level bar + hotkey hint
        meter_head = QHBoxLayout()
        meter_lbl = QLabel("输入电平")
        meter_lbl.setObjectName("MutedMeta")
        meter_head.addWidget(meter_lbl)
        meter_head.addStretch(1)
        self._hotkey_hint = QLabel("按住 Right Alt 手动说话 · Esc 取消")
        self._hotkey_hint.setObjectName("RowSubtitle")
        meter_head.addWidget(self._hotkey_hint)
        mode_lay.addLayout(meter_head)

        self._level_meter = _LiquidLevelMeter(self)
        mode_lay.addWidget(self._level_meter)

        root.addWidget(mode_card)

        # ── 3. Quick Config Card ────────────────────────────────────
        cfg_card = QFrame()
        cfg_card.setObjectName("ObsidianCard")
        cfg_lay = QVBoxLayout(cfg_card)
        cfg_lay.setContentsMargins(14, 12, 14, 12)
        cfg_lay.setSpacing(9)

        # Model row
        row_model = QHBoxLayout()
        row_model.setSpacing(10)
        lbl_m = QLabel("识别模型")
        lbl_m.setObjectName("FieldLabel")
        lbl_m.setFixedWidth(56)
        row_model.addWidget(lbl_m)
        self._cmb_model = _ObsidianComboBox()
        self._cmb_model.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        for model_id, label in MODEL_OPTIONS.items():
            self._cmb_model.addItem(label, model_id)
        self._cmb_model.activated.connect(self._on_model_combo_activated)
        row_model.addWidget(self._cmb_model, 1)
        cfg_lay.addLayout(row_model)

        # Microphone row (exact same 56px label + 10px gap as Model & Hotkey)
        row_mic = QHBoxLayout()
        row_mic.setSpacing(10)
        lbl_mic = QLabel("麦克风")
        lbl_mic.setObjectName("FieldLabel")
        lbl_mic.setFixedWidth(56)
        row_mic.addWidget(lbl_mic)
        mic_ctl = QHBoxLayout()
        mic_ctl.setSpacing(6)
        self._cmb_mic = _ObsidianComboBox()
        self._cmb_mic.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self._cmb_mic.activated.connect(self._on_mic_combo_activated)
        mic_ctl.addWidget(self._cmb_mic, 1)
        self._btn_refresh_mic = _RefreshIconButton(self)
        self._btn_refresh_mic.clicked.connect(self.refresh_microphones)
        mic_ctl.addWidget(self._btn_refresh_mic)
        row_mic.addLayout(mic_ctl, 1)
        cfg_lay.addLayout(row_mic)

        # Hotkey row
        row_hk = QHBoxLayout()
        row_hk.setSpacing(10)
        lbl_hk = QLabel("触发热键")
        lbl_hk.setObjectName("FieldLabel")
        lbl_hk.setFixedWidth(56)
        row_hk.addWidget(lbl_hk)
        self._cmb_hotkey = _ObsidianComboBox()
        self._cmb_hotkey.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        for key_id, label in HOTKEY_OPTIONS.items():
            self._cmb_hotkey.addItem(label, key_id)
        self._cmb_hotkey.activated.connect(self._on_hotkey_combo_activated)
        row_hk.addWidget(self._cmb_hotkey, 1)
        cfg_lay.addLayout(row_hk)

        cfg_lay.addWidget(_make_divider())

        # Text processing chips
        chips_row = QHBoxLayout()
        chips_row.setSpacing(7)
        self._chip_local_clean = _ToggleChip("口语清洗", self._config.enable_local_clean)
        self._chip_local_clean.toggled.connect(self.local_clean_toggled.emit)
        self._chip_llm_polish = _ToggleChip("LLM 润色", self._config.enable_llm_polish)
        self._chip_llm_polish.toggled.connect(self.llm_polish_toggled.emit)
        self._chip_restore_clip = _ToggleChip("恢复剪贴板", self._config.restore_clipboard)
        self._chip_restore_clip.toggled.connect(self.restore_clipboard_toggled.emit)
        chips_row.addWidget(self._chip_local_clean)
        chips_row.addWidget(self._chip_llm_polish)
        chips_row.addWidget(self._chip_restore_clip)
        cfg_lay.addLayout(chips_row)

        root.addWidget(cfg_card)

        # ── 4. Recent Output Strip ──────────────────────────────────
        rec_card = QFrame()
        rec_card.setObjectName("ObsidianCard")
        rec_lay = QVBoxLayout(rec_card)
        rec_lay.setContentsMargins(14, 10, 14, 11)
        rec_lay.setSpacing(6)

        rec_head = QHBoxLayout()
        rec_head.setSpacing(6)
        lbl_rec = QLabel("最近识别")
        lbl_rec.setObjectName("FieldLabel")
        rec_head.addWidget(lbl_rec)
        rec_head.addStretch(1)

        self._latency_badge = QLabel("")
        self._latency_badge.setObjectName("LatencyBadge")
        self._latency_badge.setVisible(False)
        rec_head.addWidget(self._latency_badge)

        self._btn_copy = QPushButton("复制")
        self._btn_copy.setObjectName("GhostButton")
        self._btn_copy.setCursor(Qt.CursorShape.PointingHandCursor)
        self._btn_copy.setEnabled(False)
        self._btn_copy.clicked.connect(self._on_copy_clicked)
        rec_head.addWidget(self._btn_copy)
        rec_lay.addLayout(rec_head)

        self._recent_label = QLabel("等待语音输入…")
        self._recent_label.setObjectName("RecentPlaceholder")
        self._recent_label.setWordWrap(True)
        self._recent_label.setMinimumHeight(34)
        self._recent_label.setMaximumHeight(42)
        self._recent_label.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        rec_lay.addWidget(self._recent_label)

        root.addWidget(rec_card)

        # ── 5. Subtle Footer ────────────────────────────────────────
        footer = QHBoxLayout()
        footer.setContentsMargins(2, 0, 2, 0)
        footer.setSpacing(6)
        foot_note = QLabel("关闭窗口将最小化到右下角托盘继续运行")
        foot_note.setObjectName("MutedMeta")
        footer.addWidget(foot_note)
        footer.addStretch(1)

        btn_cfg = QPushButton("config.json")
        btn_cfg.setObjectName("LinkButton")
        btn_cfg.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_cfg.clicked.connect(self.open_config_requested.emit)
        footer.addWidget(btn_cfg)

        sep_dot = QLabel("·")
        sep_dot.setObjectName("MutedMeta")
        footer.addWidget(sep_dot)

        btn_logs = QPushButton("日志")
        btn_logs.setObjectName("LinkButton")
        btn_logs.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_logs.clicked.connect(self.open_logs_requested.emit)
        footer.addWidget(btn_logs)

        root.addLayout(footer)

    def _center_on_screen(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return
        avail = screen.availableGeometry()
        x = avail.x() + (avail.width() - self.width()) // 2
        y = avail.y() + (avail.height() - self.height()) // 2
        self.move(x, y)

    def show_and_raise(self) -> None:
        self.refresh_microphones()
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()

    def set_allow_close(self, allow: bool) -> None:
        self._allow_close = bool(allow)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._allow_close:
            super().closeEvent(event)
            return
        event.ignore()
        self.hide()

    def nativeEvent(self, eventType, message):  # noqa: N802
        if (
            self._raise_msg_id
            and sys.platform == "win32"
            and eventType in (b"windows_generic_MSG", "windows_generic_MSG")
        ):
            try:
                msg = wintypes.MSG.from_address(int(message))
                if msg.message == self._raise_msg_id:
                    QTimer.singleShot(0, self.show_and_raise)
                    return True, 0
            except Exception:
                pass
        return super().nativeEvent(eventType, message)

    def set_audio_level(self, level: float) -> None:
        """Thread-safe mic RMS level forwarding to liquid meter."""
        self._level_meter.set_level(level)

    def set_meter_active(self, active: bool) -> None:
        self._level_meter.set_active(active)

    def set_runtime_status(self, kind: str, badge_text: str) -> None:
        self._status_pill.set_status(kind, badge_text)

    def set_last_result(self, text: str, elapsed_s: float) -> None:
        self._last_text = text.strip()
        if not self._last_text:
            return
        self._recent_label.setObjectName("RecentText")
        self._recent_label.style().unpolish(self._recent_label)
        self._recent_label.style().polish(self._recent_label)
        display = self._last_text if len(self._last_text) <= 68 else self._last_text[:67] + "…"
        self._recent_label.setText(display)
        self._recent_label.setToolTip(self._last_text)

        ms = max(1, int(round(elapsed_s * 1000.0)))
        self._latency_badge.setText(f"{ms} ms")
        self._latency_badge.setVisible(True)
        self._btn_copy.setEnabled(True)

    def sync_config(self, config: AppConfig) -> None:
        self._config = config

        self._sw_auto_sense.setChecked(bool(getattr(config, "auto_sense_enabled", False)))
        self._sw_focus_guard.setChecked(bool(getattr(config, "require_input_focus", True)))

        toggle_hk = str(getattr(config, "auto_sense_toggle_hotkey", "f9") or "f9").upper()
        self._toggle_keycap.setText(toggle_hk.replace("_", " "))

        hk_raw = HOTKEY_OPTIONS.get(config.hotkey, config.hotkey)
        hk_short = hk_raw.split("(")[0].strip()
        self._hotkey_hint.setText(f"按住 {hk_short} 手动说话 · Esc 取消")

        self._cmb_model.blockSignals(True)
        idx = self._cmb_model.findData(config.model_name)
        if idx >= 0:
            self._cmb_model.setCurrentIndex(idx)
        self._cmb_model.blockSignals(False)

        self._cmb_hotkey.blockSignals(True)
        idx = self._cmb_hotkey.findData(config.hotkey)
        if idx >= 0:
            self._cmb_hotkey.setCurrentIndex(idx)
        self._cmb_hotkey.blockSignals(False)

        self._cmb_mic.blockSignals(True)
        idx = self._cmb_mic.findData(config.mic_device)
        if idx >= 0:
            self._cmb_mic.setCurrentIndex(idx)
        self._cmb_mic.blockSignals(False)

        for chip, val in (
            (self._chip_local_clean, config.enable_local_clean),
            (self._chip_llm_polish, config.enable_llm_polish),
            (self._chip_restore_clip, config.restore_clipboard),
        ):
            chip.blockSignals(True)
            chip.setChecked(bool(val))
            chip.blockSignals(False)
            chip._apply_style()

    def refresh_microphones(self) -> None:
        self._cmb_mic.blockSignals(True)
        self._cmb_mic.clear()
        self._cmb_mic.addItem("系统默认", None)
        try:
            devices = self._get_devices()
        except Exception as exc:
            logger.warning("Failed to list input devices for control panel: %s", exc)
            devices = []

        for dev in devices:
            suffix = " (默认)" if dev.is_default else ""
            self._cmb_mic.addItem(f"{dev.name}{suffix}", dev.index)

        idx = self._cmb_mic.findData(self._config.mic_device)
        self._cmb_mic.setCurrentIndex(idx if idx >= 0 else 0)
        self._cmb_mic.blockSignals(False)

    def _on_model_combo_activated(self, index: int) -> None:
        model_id = self._cmb_model.itemData(index)
        if isinstance(model_id, str) and model_id:
            self.model_selected.emit(model_id)

    def _on_mic_combo_activated(self, index: int) -> None:
        dev_idx = self._cmb_mic.itemData(index)
        self.mic_selected.emit(dev_idx)

    def _on_hotkey_combo_activated(self, index: int) -> None:
        key_id = self._cmb_hotkey.itemData(index)
        if isinstance(key_id, str) and key_id:
            self.hotkey_selected.emit(key_id)

    def _on_copy_clicked(self) -> None:
        if not self._last_text:
            return
        cb = QApplication.clipboard()
        if cb is not None:
            cb.setText(self._last_text)
        self._btn_copy.setText("已复制")
        self._btn_copy.setStyleSheet(
            """
            QPushButton {
                background-color: rgba(52, 211, 153, 0.14);
                border: 1px solid rgba(52, 211, 153, 0.42);
                border-radius: 6px;
                color: #34D399;
                font-size: 11px;
                font-weight: 600;
                padding: 3px 9px;
            }
            """
        )
        QTimer.singleShot(1200, self._reset_copy_button)

    def _reset_copy_button(self) -> None:
        self._btn_copy.setText("复制")
        self._btn_copy.setStyleSheet("")
