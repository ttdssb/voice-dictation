from __future__ import annotations

from collections.abc import Callable
import logging

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QIcon,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from .audio import AudioDeviceInfo, AudioRecorder
from .config import MODEL_OPTIONS, AppConfig, load_config
from .hotkey import HOTKEY_OPTIONS

logger = logging.getLogger(__name__)

# Matte-obsidian menu styling matching LanBridge / Apple / Linear
_MENU_STYLESHEET = """
QMenu {
    background-color: #13151B;
    color: #F3F4F6;
    border: 1px solid rgba(255, 255, 255, 0.10);
    border-radius: 9px;
    padding: 6px 4px;
    font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
    font-size: 9pt;
}
QMenu::item {
    padding: 6px 24px 6px 26px;
    border-radius: 6px;
    margin: 1px 4px;
}
QMenu::item:selected {
    background-color: #222632;
    color: #F3F4F6;
}
QMenu::item:disabled {
    color: #8B93A3;
    background-color: transparent;
}
QMenu::separator {
    height: 1px;
    background: rgba(255, 255, 255, 0.07);
    margin: 5px 10px;
}
QMenu::indicator {
    width: 12px;
    height: 12px;
    left: 8px;
}
QMenu::indicator:checked {
    background-color: #4F8CFF;
    border: 2px solid #13151B;
    border-radius: 6px;
}
QMenu::indicator:unchecked {
    background-color: transparent;
    border: 1px solid rgba(255, 255, 255, 0.22);
    border-radius: 6px;
}
"""


def build_tray_icon(state: str = "idle") -> QIcon:
    """Render crisp 64x64 matte-obsidian squircle tray icon with geometric soundwave mark."""
    size = 64
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    blue = QColor("#4F8CFF")
    white = QColor("#F3F4F6")
    emerald = QColor("#34D399")
    amber = QColor("#EAB308")
    coral = QColor("#F87171")

    # Matte-obsidian squircle with subtle studio gradient + razor-thin graphite rim
    badge_rect = QRectF(3.0, 3.0, size - 6.0, size - 6.0)
    bg_grad = QLinearGradient(badge_rect.topLeft(), badge_rect.bottomLeft())
    bg_grad.setColorAt(0.0, QColor("#171A23"))
    bg_grad.setColorAt(1.0, QColor("#0D0F14"))
    painter.setPen(QPen(QColor("#2A2E3A"), 2.0))
    painter.setBrush(bg_grad)
    painter.drawRoundedRect(badge_rect, 16.0, 16.0)

    # Subtle studio-blue center bloom when actively recording
    if state == "recording":
        grad = QRadialGradient(QPointF(size / 2.0, size / 2.0), 26.0)
        glow = QColor(blue)
        glow.setAlpha(68)
        edge = QColor(blue)
        edge.setAlpha(0)
        grad.setColorAt(0.0, glow)
        grad.setColorAt(1.0, edge)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(grad)
        painter.drawRoundedRect(badge_rect, 16.0, 16.0)

    # Crisp 5-bar geometric studio acoustic waveform (super legible at 16px-32px)
    bar_w = 4.6
    gap = 4.0
    heights = (14.0, 25.0, 34.0, 25.0, 14.0)
    if state == "recording":
        bar_colors = (blue, white, blue, white, blue)
    elif state in ("loading", "busy", "transcribing"):
        bar_colors = (amber, white, white, white, amber)
    elif state == "error":
        bar_colors = (coral, white, white, white, coral)
    else:
        bar_colors = (blue, white, white, white, blue)

    total_w = 5 * bar_w + 4 * gap
    start_x = (size - total_w) / 2.0
    cy = size / 2.0

    painter.setPen(Qt.PenStyle.NoPen)
    for i, (h, col) in enumerate(zip(heights, bar_colors)):
        bx = start_x + i * (bar_w + gap)
        painter.setBrush(col)
        painter.drawRoundedRect(QRectF(bx, cy - h / 2.0, bar_w, h), bar_w / 2.0, bar_w / 2.0)

    # Tiny semantic status dot at upper-right (PerfLite/LanBridge language)
    dot_color: QColor | None = None
    if state == "standby":
        dot_color = emerald
    elif state == "recording":
        dot_color = blue
    elif state in ("loading", "busy", "transcribing"):
        dot_color = amber
    elif state == "error":
        dot_color = coral

    if dot_color is not None:
        painter.setPen(QPen(QColor("#0D0F14"), 2.2))
        painter.setBrush(dot_color)
        painter.drawEllipse(QRectF(44.5, 6.5, 13.0, 13.0))

    painter.end()
    return QIcon(pixmap)


def _format_toggle_hotkey_hint(config: AppConfig) -> str:
    raw = str(getattr(config, "auto_sense_toggle_hotkey", "f9") or "f9").strip()
    return raw.upper().replace("_", " ")


class DictationTray(QSystemTrayIcon):
    """Minimal matte-obsidian system tray with live configuration controls."""

    open_panel_requested = Signal()
    auto_sense_toggled = Signal(bool)
    require_focus_toggled = Signal(bool)
    action_router_toggled = Signal(bool)
    mic_selected = Signal(object)  # int | None
    hotkey_selected = Signal(str)
    model_selected = Signal(str)
    local_clean_toggled = Signal(bool)
    llm_polish_toggled = Signal(bool)
    restore_clipboard_toggled = Signal(bool)
    open_config_requested = Signal()
    open_logs_requested = Signal()
    quit_requested = Signal()

    def __init__(
        self,
        config: AppConfig | None = None,
        get_devices: Callable[[], list[AudioDeviceInfo]] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._config = config if config is not None else load_config()
        self._get_devices = get_devices or AudioRecorder.list_input_devices

        self._icons: dict[str, QIcon] = {
            "idle": build_tray_icon("idle"),
            "standby": build_tray_icon("standby"),
            "recording": build_tray_icon("recording"),
            "loading": build_tray_icon("loading"),
            "error": build_tray_icon("error"),
        }
        self._current_icon_state = "loading"
        self.setIcon(self._icons["loading"])
        self.setToolTip("AI 语音输入 · 正在初始化…")

        # Disambiguate single left-click (toggle Auto-Sense) vs double-click (open panel)
        self._single_click_timer = QTimer(self)
        self._single_click_timer.setSingleShot(True)
        self._single_click_timer.setInterval(220)
        self._single_click_timer.timeout.connect(self._toggle_auto_sense_from_click)

        self._menu = QMenu()
        self._menu.setStyleSheet(_MENU_STYLESHEET)

        # 1. Dynamic disabled status header
        self._status_action = QAction("模型加载中…", self._menu)
        self._status_action.setEnabled(False)
        self._menu.addAction(self._status_action)

        self._act_open_panel = QAction("打开控制面板", self._menu)
        self._act_open_panel.triggered.connect(self.open_panel_requested.emit)
        self._menu.addAction(self._act_open_panel)
        self._menu.addSeparator()

        # 2. Prominent Auto-Sense & Input-Focus Guard switches
        toggle_hint = _format_toggle_hotkey_hint(self._config)
        self._act_auto_sense = QAction(
            f"自感应模式 (说话自动输入 · {toggle_hint})",
            self._menu,
        )
        self._act_auto_sense.setCheckable(True)
        self._act_auto_sense.setChecked(bool(getattr(self._config, "auto_sense_enabled", False)))
        self._act_auto_sense.toggled.connect(self.auto_sense_toggled.emit)
        self._menu.addAction(self._act_auto_sense)

        self._act_require_focus = QAction("仅在输入框内触发 (焦点保护)", self._menu)
        self._act_require_focus.setCheckable(True)
        self._act_require_focus.setChecked(bool(getattr(self._config, "require_input_focus", True)))
        self._act_require_focus.toggled.connect(self.require_focus_toggled.emit)
        self._menu.addAction(self._act_require_focus)

        self._act_action_router = QAction("语音动作路由 (开软件/放歌/控Agent)", self._menu)
        self._act_action_router.setCheckable(True)
        self._act_action_router.setChecked(bool(getattr(self._config, "action_router_enabled", True)))
        self._act_action_router.toggled.connect(self.action_router_toggled.emit)
        self._menu.addAction(self._act_action_router)
        self._menu.addSeparator()

        # 3. Microphone device submenu (populated dynamically on aboutToShow)
        self._mic_menu = QMenu("麦克风设备", self._menu)
        self._mic_menu.setStyleSheet(_MENU_STYLESHEET)
        self._mic_menu.aboutToShow.connect(self._populate_mic_menu)
        self._menu.addMenu(self._mic_menu)

        # 4. Hotkey submenu
        self._hotkey_menu = QMenu("快捷键", self._menu)
        self._hotkey_menu.setStyleSheet(_MENU_STYLESHEET)
        self._hotkey_group = QActionGroup(self._hotkey_menu)
        self._hotkey_group.setExclusive(True)
        self._hotkey_actions: dict[str, QAction] = {}
        for key_id, label in HOTKEY_OPTIONS.items():
            act = QAction(label, self._hotkey_menu)
            act.setCheckable(True)
            act.setChecked(self._config.hotkey == key_id)
            act.triggered.connect(lambda checked, k=key_id: self._emit_hotkey(k))
            self._hotkey_group.addAction(act)
            self._hotkey_menu.addAction(act)
            self._hotkey_actions[key_id] = act
        self._menu.addMenu(self._hotkey_menu)

        # 5. Recognition model submenu
        self._model_menu = QMenu("识别模型", self._menu)
        self._model_menu.setStyleSheet(_MENU_STYLESHEET)
        self._model_group = QActionGroup(self._model_menu)
        self._model_group.setExclusive(True)
        self._model_actions: dict[str, QAction] = {}
        for model_id, label in MODEL_OPTIONS.items():
            act = QAction(label, self._model_menu)
            act.setCheckable(True)
            act.setChecked(self._config.model_name == model_id)
            act.triggered.connect(lambda checked, m=model_id: self._emit_model(m))
            self._model_group.addAction(act)
            self._model_menu.addAction(act)
            self._model_actions[model_id] = act
        self._menu.addMenu(self._model_menu)

        # 6. Text processing toggles
        self._text_menu = QMenu("文本处理", self._menu)
        self._text_menu.setStyleSheet(_MENU_STYLESHEET)

        self._act_local_clean = QAction("口语清洗与术语纠错", self._text_menu)
        self._act_local_clean.setCheckable(True)
        self._act_local_clean.setChecked(self._config.enable_local_clean)
        self._act_local_clean.toggled.connect(self.local_clean_toggled.emit)
        self._text_menu.addAction(self._act_local_clean)

        self._act_llm_polish = QAction("LLM API 润色 (需配置)", self._text_menu)
        self._act_llm_polish.setCheckable(True)
        self._act_llm_polish.setChecked(self._config.enable_llm_polish)
        self._act_llm_polish.toggled.connect(self.llm_polish_toggled.emit)
        self._text_menu.addAction(self._act_llm_polish)

        self._act_restore_clip = QAction("粘贴后恢复原剪贴板", self._text_menu)
        self._act_restore_clip.setCheckable(True)
        self._act_restore_clip.setChecked(self._config.restore_clipboard)
        self._act_restore_clip.toggled.connect(self.restore_clipboard_toggled.emit)
        self._text_menu.addAction(self._act_restore_clip)

        self._menu.addMenu(self._text_menu)
        self._menu.addSeparator()

        # 7. Config & logs
        self._act_open_config = QAction("打开配置文件 (config.json)", self._menu)
        self._act_open_config.triggered.connect(self.open_config_requested.emit)
        self._menu.addAction(self._act_open_config)

        self._act_open_logs = QAction("打开日志目录", self._menu)
        self._act_open_logs.triggered.connect(self.open_logs_requested.emit)
        self._menu.addAction(self._act_open_logs)

        self._menu.addSeparator()

        # 8. Quit
        self._act_quit = QAction("退出", self._menu)
        self._act_quit.triggered.connect(self.quit_requested.emit)
        self._menu.addAction(self._act_quit)

        self.setContextMenu(self._menu)
        self.activated.connect(self._on_tray_activated)

    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason == QSystemTrayIcon.ActivationReason.DoubleClick:
            self._single_click_timer.stop()
            self.open_panel_requested.emit()
        elif reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._single_click_timer.start()

    def _toggle_auto_sense_from_click(self) -> None:
        next_state = not self._act_auto_sense.isChecked()
        self._act_auto_sense.setChecked(next_state)

    def set_icon_state(self, state: str) -> None:
        key = state if state in self._icons else "idle"
        if key != self._current_icon_state:
            self._current_icon_state = key
            self.setIcon(self._icons[key])

    def set_status_text(self, text: str) -> None:
        self._status_action.setText(text)
        self.setToolTip(
            f"AI 语音输入 · {text}\n单击切换自感应 · 双击打开面板 · 右键菜单"
        )

    def sync_config(self, config: AppConfig) -> None:
        self._config = config

        toggle_hint = _format_toggle_hotkey_hint(config)
        self._act_auto_sense.blockSignals(True)
        self._act_auto_sense.setText(f"自感应模式 (说话自动输入 · {toggle_hint})")
        self._act_auto_sense.setChecked(bool(getattr(config, "auto_sense_enabled", False)))
        self._act_auto_sense.blockSignals(False)

        self._act_require_focus.blockSignals(True)
        self._act_require_focus.setChecked(bool(getattr(config, "require_input_focus", True)))
        self._act_require_focus.blockSignals(False)

        self._act_action_router.blockSignals(True)
        self._act_action_router.setChecked(bool(getattr(config, "action_router_enabled", True)))
        self._act_action_router.blockSignals(False)

        for key_id, act in self._hotkey_actions.items():
            act.blockSignals(True)
            act.setChecked(config.hotkey == key_id)
            act.blockSignals(False)

        for model_id, act in self._model_actions.items():
            act.blockSignals(True)
            act.setChecked(config.model_name == model_id)
            act.blockSignals(False)

        self._act_local_clean.blockSignals(True)
        self._act_local_clean.setChecked(config.enable_local_clean)
        self._act_local_clean.blockSignals(False)

        self._act_llm_polish.blockSignals(True)
        self._act_llm_polish.setChecked(config.enable_llm_polish)
        self._act_llm_polish.blockSignals(False)

        self._act_restore_clip.blockSignals(True)
        self._act_restore_clip.setChecked(config.restore_clipboard)
        self._act_restore_clip.blockSignals(False)

    def _populate_mic_menu(self) -> None:
        self._mic_menu.clear()
        group = QActionGroup(self._mic_menu)
        group.setExclusive(True)

        default_act = QAction("系统默认", self._mic_menu)
        default_act.setCheckable(True)
        default_act.setChecked(self._config.mic_device is None)
        default_act.triggered.connect(lambda checked: self._emit_mic(None))
        group.addAction(default_act)
        self._mic_menu.addAction(default_act)

        try:
            devices = self._get_devices()
        except Exception as exc:
            logger.warning("Failed to enumerate input devices: %s", exc)
            err_act = QAction("无法读取麦克风列表", self._mic_menu)
            err_act.setEnabled(False)
            self._mic_menu.addAction(err_act)
            return

        if devices:
            self._mic_menu.addSeparator()

        for dev in devices:
            suffix = " (默认)" if dev.is_default else ""
            label = f"{dev.name}{suffix}"
            act = QAction(label, self._mic_menu)
            act.setCheckable(True)
            act.setChecked(self._config.mic_device == dev.index)
            act.triggered.connect(lambda checked, idx=dev.index: self._emit_mic(idx))
            group.addAction(act)
            self._mic_menu.addAction(act)

    def _emit_mic(self, device_index: int | None) -> None:
        self._config.mic_device = device_index
        self.mic_selected.emit(device_index)

    def _emit_hotkey(self, hotkey: str) -> None:
        self._config.hotkey = hotkey
        self.hotkey_selected.emit(hotkey)

    def _emit_model(self, model_name: str) -> None:
        self.model_selected.emit(model_name)
