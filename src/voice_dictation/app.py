from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sys
import threading
from typing import Any

from .config import (
    APP_DIR,
    CONFIG_PATH,
    MODEL_OPTIONS,
    AppConfig,
    ensure_cache_env,
    load_config,
    save_config,
)

# Must run before importing faster-whisper / ctranslate2 / huggingface_hub / modelscope
ensure_cache_env()

from PySide6.QtCore import QObject, Qt, QTimer, Signal, Slot
from PySide6.QtWidgets import QApplication

from .action_bridge import ActionRouterBridge
from .asr import Transcriber
from .audio import AudioRecorder
from .focus_guard import InputFocusGuard
from .hotkey import HOTKEY_OPTIONS, GlobalHotkeyListener
from .injector import TextInjector
from .postprocess import TextPostProcessor
from .tray import DictationTray
from .ui_capsule import FloatingCapsule
from .ui_panel import ControlPanel
from .vad_listener import AutoSenseListener

LOG_DIR = APP_DIR / "logs"
LOG_FILE = LOG_DIR / "app.log"
MUTEX_NAME = "Local\\AntigravityVoiceDictationMutex"
SHOW_PANEL_MSG_NAME = "AntigravityVoiceDictationShowPanel"
_HWND_BROADCAST = 0xFFFF
_ERROR_ALREADY_EXISTS = 183
_MIN_AUDIO_SECONDS = 0.15
_SAMPLE_RATE = 16000

logger = logging.getLogger("voice_dictation")


def _register_show_panel_message() -> int:
    if sys.platform != "win32":
        return 0
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterWindowMessageW.restype = wintypes.UINT
        return int(user32.RegisterWindowMessageW(SHOW_PANEL_MSG_NAME))
    except Exception:
        return 0


def _notify_existing_instance_show_panel() -> None:
    if sys.platform != "win32":
        return
    msg_id = _register_show_panel_message()
    if not msg_id:
        return
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.PostMessageW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            ctypes.c_size_t,
            ctypes.c_ssize_t,
        ]
        user32.PostMessageW.restype = wintypes.BOOL
        user32.PostMessageW(wintypes.HWND(_HWND_BROADCAST), msg_id, 0, 0)
    except Exception:
        pass


def setup_logging() -> None:
    """Configure rotating UTF-8 file logging and safe console logging (pythonw-compatible)."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    if root.handlers:
        return

    root.setLevel(logging.INFO)
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    root.addHandler(file_handler)

    # Under pythonw.exe, sys.stdout / sys.stderr can be None
    stream = sys.stdout if sys.stdout is not None else sys.stderr
    if stream is not None and hasattr(stream, "write"):
        console_handler = logging.StreamHandler(stream)
        console_handler.setFormatter(fmt)
        root.addHandler(console_handler)

    # Suppress verbose third-party HTTP request logs (avoids logging custom LLM endpoints)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


class SingleInstanceGuard:
    """Win32 named mutex guard to prevent duplicate background instances."""

    def __init__(self, name: str = MUTEX_NAME) -> None:
        self._name = name
        self._handle: int | None = None
        self._kernel32 = None

    def acquire(self) -> bool:
        if sys.platform != "win32":
            return True
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.CreateMutexW(None, False, self._name)
        last_err = ctypes.get_last_error()
        self._kernel32 = kernel32

        if not handle:
            logger.warning("CreateMutexW failed (err=%d); continuing without lock.", last_err)
            return True

        if last_err == _ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            return False

        self._handle = int(handle)
        return True

    def release(self) -> None:
        if self._handle and self._kernel32 is not None:
            try:
                self._kernel32.CloseHandle(wintypes.HANDLE(self._handle))
            except Exception:
                pass
            self._handle = None


def _hotkey_short_label(hotkey: str) -> str:
    raw = HOTKEY_OPTIONS.get(hotkey, hotkey)
    return raw.split("(")[0].strip()


def _model_short_label(model_name: str) -> str:
    raw = MODEL_OPTIONS.get(model_name, model_name)
    return raw.split("(")[0].strip()


def _short_device_label(device_info: str) -> str:
    if not device_info:
        return "GPU"
    return device_info.split("·")[0].strip()


class DictationController(QObject):
    """Thread-safe Qt orchestrator for Manual PTT & Auto-Sense voice dictation."""

    sig_ptt_press = Signal()
    sig_ptt_release = Signal()
    sig_ptt_cancel = Signal()
    sig_toggle_auto_sense = Signal()
    sig_vad_speech_start = Signal()
    sig_vad_speech_end = Signal(object)
    sig_model_loaded = Signal(str, str)
    sig_model_load_failed = Signal(str)
    sig_transcription_done = Signal(str, float, float, bool)
    sig_transcription_failed = Signal(str)
    sig_inject_finished = Signal()
    sig_action_handled = Signal(str, bool)
    sig_action_unmatched_no_focus = Signal()

    def __init__(self, app: QApplication, show_panel_on_start: bool = True) -> None:
        super().__init__()
        self._app = app
        self._show_panel_on_start = show_panel_on_start
        self._config: AppConfig = load_config()
        self._state: str = "loading"  # loading | idle | recording | auto_recording | transcribing | shutting_down
        self._is_shutdown: bool = False
        self._auto_sense_running: bool = False
        self._auto_sense_suspended_for_ptt: bool = False
        self._ptt_in_input_box: bool = True
        self._inject_lock = threading.Lock()
        self._model_lock = threading.Lock()
        self._last_device_info: str = ""
        self._last_latency_s: float | None = None

        # Core UI components
        self._capsule = FloatingCapsule()
        self._panel = ControlPanel(
            config=self._config,
            get_devices=AudioRecorder.list_input_devices,
            raise_msg_id=_register_show_panel_message(),
        )
        self._tray = DictationTray(
            config=self._config,
            get_devices=AudioRecorder.list_input_devices,
            parent=self,
        )

        # Core backend components
        self._focus_guard = InputFocusGuard()
        self._recorder = AudioRecorder(
            device=self._config.mic_device,
            on_level=self._on_audio_level,
        )
        self._auto_sense = AutoSenseListener(
            device=self._config.mic_device,
            on_speech_start=self.sig_vad_speech_start.emit,
            on_speech_end=self.sig_vad_speech_end.emit,
            on_level=self._on_audio_level,
            should_listen=self._should_auto_listen,
            silence_duration_s=float(getattr(self._config, "vad_silence_s", 1.0)),
        )
        self._transcriber = Transcriber(self._config)
        self._postprocessor = TextPostProcessor(self._config)
        self._injector = TextInjector()
        self._action_bridge = ActionRouterBridge(self._config)
        self._hotkey = GlobalHotkeyListener(
            hotkey=self._config.hotkey,
            on_press=self.sig_ptt_press.emit,
            on_release=self.sig_ptt_release.emit,
            on_cancel=self.sig_ptt_cancel.emit,
            toggle_hotkey=str(getattr(self._config, "auto_sense_toggle_hotkey", "f9")),
            on_toggle_auto_sense=self.sig_toggle_auto_sense.emit,
        )

        self._connect_signals()

    def _on_audio_level(self, level: float) -> None:
        """Thread-safe audio level fan-out to HUD capsule and control panel."""
        self._capsule.set_audio_level(level)
        self._panel.set_audio_level(level)

    def _connect_signals(self) -> None:
        q = Qt.ConnectionType.QueuedConnection
        self.sig_ptt_press.connect(self._on_ptt_press, q)
        self.sig_ptt_release.connect(self._on_ptt_release, q)
        self.sig_ptt_cancel.connect(self._on_ptt_cancel, q)
        self.sig_toggle_auto_sense.connect(self._on_toggle_auto_sense_hotkey, q)
        self.sig_vad_speech_start.connect(self._on_vad_speech_start, q)
        self.sig_vad_speech_end.connect(self._on_vad_speech_end, q)
        self.sig_model_loaded.connect(self._on_model_loaded, q)
        self.sig_model_load_failed.connect(self._on_model_load_failed, q)
        self.sig_transcription_done.connect(self._on_transcription_done, q)
        self.sig_transcription_failed.connect(self._on_transcription_failed, q)
        self.sig_inject_finished.connect(self._on_inject_finished, q)
        self.sig_action_handled.connect(self._on_action_handled, q)
        self.sig_action_unmatched_no_focus.connect(self._on_action_unmatched_no_focus, q)

        # Tray signals
        self._tray.open_panel_requested.connect(self.show_panel)
        self._tray.auto_sense_toggled.connect(self._on_auto_sense_toggled)
        self._tray.require_focus_toggled.connect(self._on_require_focus_toggled)
        self._tray.action_router_toggled.connect(self._on_action_router_toggled)
        self._tray.mic_selected.connect(self._on_mic_selected)
        self._tray.hotkey_selected.connect(self._on_hotkey_selected)
        self._tray.model_selected.connect(self._on_model_selected)
        self._tray.local_clean_toggled.connect(self._on_local_clean_toggled)
        self._tray.llm_polish_toggled.connect(self._on_llm_polish_toggled)
        self._tray.restore_clipboard_toggled.connect(self._on_restore_clipboard_toggled)
        self._tray.open_config_requested.connect(self._on_open_config)
        self._tray.open_logs_requested.connect(self._on_open_logs)
        self._tray.quit_requested.connect(self.shutdown)

        # Control panel signals (bidirectional sync)
        self._panel.auto_sense_toggled.connect(self._on_auto_sense_toggled)
        self._panel.require_focus_toggled.connect(self._on_require_focus_toggled)
        self._panel.mic_selected.connect(self._on_mic_selected)
        self._panel.hotkey_selected.connect(self._on_hotkey_selected)
        self._panel.model_selected.connect(self._on_model_selected)
        self._panel.local_clean_toggled.connect(self._on_local_clean_toggled)
        self._panel.llm_polish_toggled.connect(self._on_llm_polish_toggled)
        self._panel.restore_clipboard_toggled.connect(self._on_restore_clipboard_toggled)
        self._panel.open_config_requested.connect(self._on_open_config)
        self._panel.open_logs_requested.connect(self._on_open_logs)

    @Slot()
    def show_panel(self) -> None:
        if self._is_shutdown:
            return
        self._panel.sync_config(self._config)
        self._panel.show_and_raise()

    def _sync_all_views(self) -> None:
        self._tray.sync_config(self._config)
        self._panel.sync_config(self._config)

    def _rest_capsule_state(self) -> str:
        if self._config.auto_sense_enabled and self._transcriber.is_loaded:
            return "standby"
        return "hidden"

    def _rest_tray_icon(self) -> str:
        if self._config.auto_sense_enabled and self._transcriber.is_loaded:
            return "standby"
        return "idle"

    def _update_status_header(self) -> None:
        if not self._transcriber.is_loaded:
            self._tray.set_status_text("正在加载模型…")
            self._panel.set_runtime_status("loading", "模型加载中…")
            return
        mode = "自感应" if self._config.auto_sense_enabled else "手动"
        model_lbl = _model_short_label(self._config.model_name)
        self._tray.set_status_text(
            f"✓ {self._last_device_info} | {model_lbl} · {mode}"
        )
        dev_short = _short_device_label(self._last_device_info)
        if self._last_latency_s is not None:
            self._panel.set_runtime_status("ready", f"{dev_short} · {self._last_latency_s:.2f}s")
        else:
            self._panel.set_runtime_status("ready", f"{dev_short} · 就绪")

    def _start_auto_sense(self) -> bool:
        if self._auto_sense_running or self._is_shutdown:
            return self._auto_sense_running
        try:
            self._auto_sense.set_paused(False)
            self._auto_sense.start()
            self._auto_sense_running = True
            self._panel.set_meter_active(True)
            logger.info("AutoSenseListener started.")
            return True
        except Exception as exc:
            logger.exception("Failed to start AutoSenseListener: %s", exc)
            self._auto_sense_running = False
            return False

    def _stop_auto_sense(self) -> None:
        if not self._auto_sense_running:
            return
        try:
            self._auto_sense.stop()
        except Exception as exc:
            logger.warning("Error stopping AutoSenseListener: %s", exc)
        self._auto_sense_running = False
        if self._state != "recording":
            self._panel.set_meter_active(False)
        logger.info("AutoSenseListener stopped.")

    def _check_input_focus(self) -> tuple[bool, Any]:
        """Query real OS input-box focus state regardless of require_input_focus."""
        try:
            focus = self._focus_guard.is_text_input_focused()
            if focus is not None:
                return bool(focus.is_input_box), focus
        except Exception as exc:
            logger.debug("Input focus check error: %s", exc)
        return True, None

    def _should_auto_listen(self) -> bool:
        """Called gently (~150ms) from AutoSenseListener when idle."""
        if (
            self._is_shutdown
            or not self._config.auto_sense_enabled
            or self._state != "idle"
            or not self._transcriber.is_loaded
        ):
            return False

        if not self._config.require_input_focus:
            return True

        try:
            return bool(self._focus_guard.is_text_input_focused().is_input_box)
        except Exception as exc:
            logger.debug("Focus guard check error in auto-sense: %s", exc)
            return False

    def start(self) -> None:
        logger.info(
            "Starting Voice Dictation (model=%s, hotkey=%s, auto_sense=%s, focus_guard=%s, action_router=%s, mic=%s)",
            self._config.model_name,
            self._config.hotkey,
            self._config.auto_sense_enabled,
            self._config.require_input_focus,
            self._config.action_router_enabled,
            self._config.mic_device,
        )
        self._tray.set_icon_state("loading")
        self._tray.set_status_text("正在加载模型…")
        self._tray.show()

        self._panel.set_runtime_status("loading", "模型加载中…")
        if self._show_panel_on_start:
            self._panel.show()

        self._capsule.set_rest_state("hidden")
        self._capsule.set_state("loading", "模型加载中…")

        try:
            self._hotkey.start()
        except Exception as exc:
            logger.exception("Failed to start global hotkey listener: %s", exc)
            self._capsule.set_state("error", "全局快捷键启动失败")

        threading.Thread(
            target=self._load_model_worker,
            name="asr-loader",
            daemon=True,
        ).start()

        if self._config.action_router_enabled and self._config.action_router_auto_start:
            threading.Thread(
                target=self._start_action_router_worker,
                name="action-router-loader",
                daemon=True,
            ).start()

    def _start_action_router_worker(self) -> None:
        try:
            ok = self._action_bridge.ensure_started()
            if ok:
                logger.info("Voice Action Router ready at %s", self._action_bridge.base_url)
            else:
                logger.warning(
                    "Voice Action Router could not auto-start (%s); dictation fallback active.",
                    self._action_bridge.base_url,
                )
        except Exception as exc:
            logger.warning("ActionRouterBridge startup error: %s", exc)

    def _load_model_worker(self) -> None:
        with self._model_lock:
            try:
                self._transcriber.load()
                self.sig_model_loaded.emit(
                    self._transcriber.device_info,
                    self._config.model_name,
                )
            except Exception as exc:
                logger.exception("Failed to load ASR model: %s", exc)
                self.sig_model_load_failed.emit(str(exc))

    def _reload_model_worker(self, model_name: str) -> None:
        with self._model_lock:
            try:
                self._transcriber.reload(model_name)
                self.sig_model_loaded.emit(
                    self._transcriber.device_info,
                    model_name,
                )
            except Exception as exc:
                logger.exception("Failed to reload ASR model '%s': %s", model_name, exc)
                self.sig_model_load_failed.emit(str(exc))

    @Slot(str, str)
    def _on_model_loaded(self, device_info: str, model_name: str) -> None:
        if self._is_shutdown:
            return
        self._state = "idle"
        self._last_device_info = device_info
        self._update_status_header()

        if self._config.auto_sense_enabled:
            if self._start_auto_sense():
                self._capsule.set_rest_state("standby")
                self._tray.set_icon_state("standby")
                self._capsule.set_state("info", "已就绪 · 自感应模式已开启", auto_hide_ms=1800)
            else:
                self._config.auto_sense_enabled = False
                save_config(self._config)
                self._sync_all_views()
                self._update_status_header()
                self._capsule.set_rest_state("hidden")
                self._tray.set_icon_state("idle")
                self._capsule.set_state("error", "自感应启动失败，已切换手动模式", auto_hide_ms=2400)
        else:
            self._capsule.set_rest_state("hidden")
            self._tray.set_icon_state("idle")
            hotkey_lbl = _hotkey_short_label(self._config.hotkey)
            self._capsule.set_state(
                "info",
                f"已就绪 · 按住 {hotkey_lbl} 说话",
                auto_hide_ms=1800,
            )

        logger.info("ASR ready: %s | %s", device_info, model_name)

    @Slot(str)
    def _on_model_load_failed(self, error_msg: str) -> None:
        if self._is_shutdown:
            return
        self._state = "idle" if self._transcriber.is_loaded else "loading"
        self._tray.set_icon_state("error")
        self._tray.set_status_text("✗ 模型加载失败 (查看日志)")
        self._panel.set_runtime_status("error", "模型加载失败")
        self._capsule.set_state("error", "模型加载失败，请查看日志", auto_hide_ms=3000)
        logger.error("Model load error: %s", error_msg)

    @Slot()
    def _on_toggle_auto_sense_hotkey(self) -> None:
        if self._is_shutdown:
            return
        self._on_auto_sense_toggled(not self._config.auto_sense_enabled)

    @Slot(bool)
    def _on_auto_sense_toggled(self, enabled: bool) -> None:
        if self._is_shutdown:
            return
        enabled = bool(enabled)
        self._config.auto_sense_enabled = enabled
        save_config(self._config)
        self._sync_all_views()
        self._update_status_header()

        if enabled:
            logger.info("Auto-Sense mode toggled ON.")
            if not self._transcriber.is_loaded:
                self._capsule.set_rest_state("standby")
                return

            if self._state == "idle":
                if not self._start_auto_sense():
                    self._config.auto_sense_enabled = False
                    save_config(self._config)
                    self._sync_all_views()
                    self._update_status_header()
                    self._capsule.set_rest_state("hidden")
                    self._tray.set_icon_state("idle")
                    self._capsule.set_state("error", "无法开启自感应：麦克风打开失败")
                    return
                self._capsule.set_rest_state("standby")
                self._tray.set_icon_state("standby")
                self._capsule.set_state("info", "自感应已开启 · 说话自动输入", auto_hide_ms=1500)
            else:
                self._capsule.set_rest_state("standby")
        else:
            logger.info("Auto-Sense mode toggled OFF.")
            self._stop_auto_sense()
            self._auto_sense_suspended_for_ptt = False
            self._capsule.set_rest_state("hidden")
            if self._state == "auto_recording":
                self._state = "idle"
            if self._state == "idle":
                self._tray.set_icon_state("idle")
                self._capsule.set_state("info", "自感应已关闭 · 手动模式", auto_hide_ms=1400)

    @Slot(bool)
    def _on_require_focus_toggled(self, enabled: bool) -> None:
        self._config.require_input_focus = bool(enabled)
        save_config(self._config)
        self._sync_all_views()
        logger.info("Input focus guard toggled: %s", enabled)
        msg = "焦点保护已开启 · 仅输入框内触发" if enabled else "焦点保护已关闭 · 全局可触发"
        self._capsule.set_state("info", msg, auto_hide_ms=1400)

    @Slot(bool)
    def _on_action_router_toggled(self, enabled: bool) -> None:
        if self._is_shutdown:
            return
        enabled = bool(enabled)
        self._config.action_router_enabled = enabled
        save_config(self._config)
        self._sync_all_views()
        self._action_bridge.update_config(self._config)
        logger.info("Voice Action Router toggled: %s", enabled)
        if enabled:
            if self._config.action_router_auto_start:
                threading.Thread(
                    target=self._start_action_router_worker,
                    name="action-router-starter",
                    daemon=True,
                ).start()
            self._capsule.set_state("info", "语音动作路由已开启", auto_hide_ms=1400)
        else:
            self._capsule.set_state("info", "语音动作路由已关闭 · 纯听写模式", auto_hide_ms=1400)

    @Slot()
    def _on_ptt_press(self) -> None:
        if self._is_shutdown:
            return
        if self._state == "loading" or not self._transcriber.is_loaded:
            self._capsule.set_state("loading", "模型加载中…")
            return
        if self._state != "idle":
            return

        # Always detect real input-box focus (even when require_input_focus is False)
        in_input_box, focus = self._check_input_focus()
        if not in_input_box:
            if self._config.require_input_focus and not self._config.action_router_enabled:
                logger.info(
                    "PTT blocked by focus guard (app=%s, control=%s, reason=%s).",
                    getattr(focus, "app_name", ""),
                    getattr(focus, "control_type", ""),
                    getattr(focus, "reason", ""),
                )
                self._capsule.set_state("info", "请先点击输入框", auto_hide_ms=1500)
                return
            if self._config.action_router_enabled:
                logger.info(
                    "PTT entered command mode outside input box (app=%s, control=%s, reason=%s).",
                    getattr(focus, "app_name", ""),
                    getattr(focus, "control_type", ""),
                    getattr(focus, "reason", ""),
                )

        self._ptt_in_input_box = in_input_box

        # Suspend Auto-Sense mic stream cleanly during manual PTT to avoid dual-stream conflicts
        if self._auto_sense_running:
            self._stop_auto_sense()
            self._auto_sense_suspended_for_ptt = True

        try:
            self._recorder.start()
        except Exception as exc:
            logger.exception("Failed to start microphone capture: %s", exc)
            if self._auto_sense_suspended_for_ptt and self._config.auto_sense_enabled:
                self._auto_sense_suspended_for_ptt = False
                self._start_auto_sense()
            self._capsule.set_state("error", "无法打开麦克风")
            return

        is_command_mode = (not in_input_box) and self._config.action_router_enabled
        listen_label = "指令模式 · 聆听中" if is_command_mode else "聆听中"
        self._state = "recording"
        self._tray.set_icon_state("recording")
        self._panel.set_runtime_status("recording", listen_label)
        self._panel.set_meter_active(True)
        self._capsule.set_state("recording", listen_label)

    @Slot()
    def _on_ptt_cancel(self) -> None:
        if self._is_shutdown or self._state != "recording":
            return
        logger.info("Dictation cancelled via Esc.")
        try:
            self._recorder.cancel()
        except Exception as exc:
            logger.warning("Recorder cancel error: %s", exc)
        self._finish_dictation_cycle(delay_unpause=False)

    @Slot()
    def _on_ptt_release(self) -> None:
        if self._is_shutdown or self._state != "recording":
            return

        try:
            audio = self._recorder.stop()
        except Exception as exc:
            logger.exception("Failed to stop audio capture: %s", exc)
            self._finish_dictation_cycle(delay_unpause=False)
            self._capsule.set_state("error", "录音失败")
            return

        if audio is None or len(audio) < int(_SAMPLE_RATE * _MIN_AUDIO_SECONDS):
            self._finish_dictation_cycle(delay_unpause=False)
            return

        self._begin_transcription(audio, from_auto_sense=False)

    @Slot()
    def _on_vad_speech_start(self) -> None:
        if (
            self._is_shutdown
            or not self._config.auto_sense_enabled
            or self._state != "idle"
        ):
            return
        self._state = "auto_recording"
        self._tray.set_icon_state("recording")
        self._panel.set_runtime_status("recording", "聆听中")
        self._panel.set_meter_active(True)
        self._capsule.set_state("recording", "聆听中")

    @Slot(object)
    def _on_vad_speech_end(self, audio) -> None:
        if self._is_shutdown:
            return
        if not self._config.auto_sense_enabled:
            self._stop_auto_sense()
            return
        if self._state not in ("auto_recording", "idle"):
            return

        # Pause VAD immediately during transcription and paste injection
        self._auto_sense.set_paused(True)

        if audio is None or len(audio) < int(_SAMPLE_RATE * _MIN_AUDIO_SECONDS):
            self._finish_dictation_cycle(delay_unpause=False)
            return

        self._begin_transcription(audio, from_auto_sense=True)

    def _begin_transcription(self, audio, from_auto_sense: bool) -> None:
        self._state = "transcribing"
        self._tray.set_icon_state("loading")
        self._panel.set_runtime_status("recording", "识别中…")
        self._panel.set_meter_active(False)
        self._capsule.set_state("transcribing", "识别中")

        threading.Thread(
            target=self._transcribe_worker,
            args=(audio, from_auto_sense),
            name="asr-worker",
            daemon=True,
        ).start()

    def _transcribe_worker(self, audio, from_auto_sense: bool) -> None:
        try:
            result = self._transcriber.transcribe(audio)
            raw_text = (result.text or "").strip()
            final_text = self._postprocessor.process(raw_text).strip() if raw_text else ""
            self.sig_transcription_done.emit(
                final_text,
                float(result.duration_audio_s),
                float(result.elapsed_s),
                from_auto_sense,
            )
        except Exception as exc:
            logger.exception("Transcription pipeline failed: %s", exc)
            self.sig_transcription_failed.emit(str(exc))

    @Slot(str, float, float, bool)
    def _on_transcription_done(
        self,
        final_text: str,
        audio_dur: float,
        elapsed_s: float,
        from_auto_sense: bool,
    ) -> None:
        if self._is_shutdown:
            return

        # Hide capsule before pasting so screen stays completely clean
        self._capsule.set_state("hidden")

        if not final_text:
            logger.info("No speech recognized (audio=%.2fs, asr=%.0fms).", audio_dur, elapsed_s * 1000)
            self._finish_dictation_cycle(delay_unpause=False)
            return

        self._last_latency_s = elapsed_s
        self._panel.set_last_result(final_text, elapsed_s)

        # Always determine real input-box focus (even when require_input_focus is False)
        if from_auto_sense:
            in_input_box, focus = self._check_input_focus()
            if self._config.require_input_focus and not in_input_box:
                logger.info(
                    "Skipped auto-paste because focus left input box (app=%s, control=%s).",
                    getattr(focus, "app_name", ""),
                    getattr(focus, "control_type", ""),
                )
                self._finish_dictation_cycle(delay_unpause=False)
                return
        else:
            in_input_box = self._ptt_in_input_box

        logger.info(
            "Transcribed %d chars (model=%s, mode=%s, in_input_box=%s, audio=%.2fs, asr=%.0fms).",
            len(final_text),
            self._config.model_name,
            "auto" if from_auto_sense else "ptt",
            in_input_box,
            audio_dur,
            elapsed_s * 1000,
        )
        restore = self._config.restore_clipboard
        threading.Thread(
            target=self._dispatch_and_inject_worker,
            args=(final_text, restore, in_input_box),
            name="action-or-inject",
            daemon=True,
        ).start()

    def _dispatch_and_inject_worker(
        self,
        text: str,
        restore_clipboard: bool,
        in_input_box: bool,
    ) -> None:
        with self._inject_lock:
            text_to_paste = text
            if self._config.action_router_enabled:
                force_command = bool((not in_input_box) and self._config.require_input_focus)
                try:
                    res = self._action_bridge.dispatch(
                        text,
                        in_input_box=in_input_box,
                        force_command=force_command,
                    )
                except Exception as exc:
                    logger.warning("ActionRouterBridge.dispatch failed: %s", exc)
                    res = None

                if res is not None:
                    if res.handled:
                        logger.info(
                            "Voice action handled (route=%s, ok=%s): %s",
                            res.route,
                            res.ok,
                            res.summary,
                        )
                        self.sig_action_handled.emit(res.summary or "指令已执行", res.ok)
                        return
                    if not in_input_box and self._config.require_input_focus:
                        logger.info(
                            "Command mode unmatched outside input box (route=%s); skipping paste.",
                            res.route,
                        )
                        self.sig_action_unmatched_no_focus.emit()
                        return
                    if res.fallback_text:
                        text_to_paste = res.fallback_text
                elif not in_input_box and self._config.require_input_focus:
                    self.sig_action_unmatched_no_focus.emit()
                    return

            try:
                ok = self._injector.inject(text_to_paste, restore_clipboard=restore_clipboard)
                if not ok:
                    logger.warning("TextInjector.inject returned False.")
            except Exception as exc:
                logger.exception("Text injection failed: %s", exc)
            finally:
                self.sig_inject_finished.emit()

    @Slot()
    def _on_inject_finished(self) -> None:
        if self._is_shutdown:
            return
        self._finish_dictation_cycle(delay_unpause=True)

    @Slot(str, bool)
    def _on_action_handled(self, summary: str, ok: bool) -> None:
        if self._is_shutdown:
            return
        self._finish_dictation_cycle(delay_unpause=True)
        msg = summary.strip() or ("指令已执行" if ok else "指令执行失败")
        if ok:
            self._capsule.set_state("info", f"⚡ {msg}", auto_hide_ms=1800)
        else:
            self._capsule.set_state("error", f"⚠ {msg}", auto_hide_ms=1800)

    @Slot()
    def _on_action_unmatched_no_focus(self) -> None:
        if self._is_shutdown:
            return
        self._finish_dictation_cycle(delay_unpause=False)
        self._capsule.set_state("info", "未识别为指令", auto_hide_ms=1300)

    @Slot(str)
    def _on_transcription_failed(self, error_msg: str) -> None:
        if self._is_shutdown:
            return
        logger.error("Transcription failed: %s", error_msg)
        self._finish_dictation_cycle(delay_unpause=False)
        self._capsule.set_state("error", "识别失败，请重试")

    def _finish_dictation_cycle(self, delay_unpause: bool = False) -> None:
        if self._is_shutdown:
            return
        self._state = "idle"
        self._tray.set_icon_state(self._rest_tray_icon())
        self._update_status_header()
        self._capsule.set_rest_state(self._rest_capsule_state())
        self._capsule.set_state(self._rest_capsule_state())

        if not self._config.auto_sense_enabled:
            self._auto_sense_suspended_for_ptt = False
            self._panel.set_meter_active(False)
            self._stop_auto_sense()
            return

        if self._auto_sense_suspended_for_ptt:
            self._auto_sense_suspended_for_ptt = False
            self._start_auto_sense()
            return

        if self._auto_sense_running:
            self._panel.set_meter_active(True)
            if delay_unpause:
                QTimer.singleShot(180, self._unpause_auto_sense_if_idle)
            else:
                self._auto_sense.set_paused(False)
        elif self._transcriber.is_loaded:
            self._start_auto_sense()

    def _unpause_auto_sense_if_idle(self) -> None:
        if (
            not self._is_shutdown
            and self._config.auto_sense_enabled
            and self._auto_sense_running
            and self._state == "idle"
        ):
            self._auto_sense.set_paused(False)

    @Slot(object)
    def _on_mic_selected(self, device_index: int | None) -> None:
        self._config.mic_device = device_index
        save_config(self._config)
        self._sync_all_views()
        self._recorder.set_device(device_index)
        self._auto_sense.set_device(device_index)
        logger.info("Switched microphone device to %s", device_index)
        self._capsule.set_state("info", "已切换麦克风", auto_hide_ms=1300)

    @Slot(str)
    def _on_hotkey_selected(self, hotkey: str) -> None:
        self._config.hotkey = hotkey
        save_config(self._config)
        self._sync_all_views()
        self._hotkey.set_hotkey(hotkey)
        lbl = _hotkey_short_label(hotkey)
        logger.info("Switched PTT hotkey to %s", hotkey)
        self._capsule.set_state("info", f"快捷键已设为 {lbl}", auto_hide_ms=1500)

    @Slot(str)
    def _on_model_selected(self, model_name: str) -> None:
        if model_name == self._config.model_name and self._transcriber.is_loaded:
            return
        if self._state in ("loading", "recording", "auto_recording", "transcribing"):
            self._sync_all_views()
            self._capsule.set_state("info", "请等待当前任务完成", auto_hide_ms=1400)
            return

        self._stop_auto_sense()
        self._config.model_name = model_name
        save_config(self._config)
        self._sync_all_views()

        model_lbl = _model_short_label(model_name)
        self._state = "loading"
        self._tray.set_icon_state("loading")
        self._tray.set_status_text(f"正在加载 {model_lbl}…")
        self._panel.set_runtime_status("loading", f"加载 {model_lbl}…")
        self._capsule.set_rest_state("hidden")
        self._capsule.set_state("loading", f"加载 {model_lbl}…")

        threading.Thread(
            target=self._reload_model_worker,
            args=(model_name,),
            name="asr-reloader",
            daemon=True,
        ).start()

    @Slot(bool)
    def _on_local_clean_toggled(self, enabled: bool) -> None:
        self._config.enable_local_clean = enabled
        save_config(self._config)
        self._sync_all_views()
        self._postprocessor.update_config(self._config)
        logger.info("Local text cleanup toggled: %s", enabled)

    @Slot(bool)
    def _on_llm_polish_toggled(self, enabled: bool) -> None:
        self._config.enable_llm_polish = enabled
        save_config(self._config)
        self._sync_all_views()
        self._postprocessor.update_config(self._config)
        logger.info("LLM polish toggled: %s", enabled)
        if enabled and (not self._config.llm_base_url.strip() or not self._config.llm_api_key.strip()):
            self._capsule.set_state("info", "请在 config.json 填写 LLM API", auto_hide_ms=2200)

    @Slot(bool)
    def _on_restore_clipboard_toggled(self, enabled: bool) -> None:
        self._config.restore_clipboard = enabled
        save_config(self._config)
        self._sync_all_views()
        logger.info("Restore clipboard toggled: %s", enabled)

    @Slot()
    def _on_open_config(self) -> None:
        if not CONFIG_PATH.exists():
            save_config(self._config)
        self._open_in_shell(CONFIG_PATH)

    @Slot()
    def _on_open_logs(self) -> None:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        self._open_in_shell(LOG_DIR)

    @staticmethod
    def _open_in_shell(path: Path) -> None:
        try:
            os.startfile(str(path))
        except Exception as exc:
            logger.warning("Failed to open %s: %s", path, exc)

    @Slot()
    def shutdown(self) -> None:
        if self._is_shutdown:
            return
        self._is_shutdown = True
        self._state = "shutting_down"
        logger.info("Shutting down Voice Dictation.")

        self._stop_auto_sense()

        try:
            self._hotkey.stop()
        except Exception as exc:
            logger.warning("Error stopping hotkey listener: %s", exc)

        try:
            self._recorder.cancel()
        except Exception as exc:
            logger.warning("Error cancelling recorder: %s", exc)

        try:
            self._action_bridge.stop()
        except Exception as exc:
            logger.warning("Error stopping ActionRouterBridge: %s", exc)

        self._capsule.set_rest_state("hidden")
        self._capsule.set_state("hidden")
        self._panel.set_allow_close(True)
        self._panel.close()
        self._tray.hide()
        self._app.quit()


def main() -> int:
    setup_logging()
    args = set(sys.argv[1:])
    start_minimized = bool({"--minimized", "--tray", "--silent"} & args)

    guard = SingleInstanceGuard()
    if not guard.acquire():
        logger.info("Another Voice Dictation instance is already running; raising panel and exiting.")
        if not start_minimized:
            _notify_existing_instance_show_panel()
        return 0

    try:
        app = QApplication(sys.argv)
        app.setApplicationName("Voice Dictation")
        app.setQuitOnLastWindowClosed(False)

        controller = DictationController(app, show_panel_on_start=not start_minimized)

        # Allow Ctrl+C clean exit when launched from terminal / .bat
        def _handle_sigint(signum, frame) -> None:
            controller.shutdown()

        try:
            signal.signal(signal.SIGINT, _handle_sigint)
            sig_timer = QTimer()
            sig_timer.setInterval(400)
            sig_timer.timeout.connect(lambda: None)
            sig_timer.start()
        except Exception:
            pass

        controller.start()
        return app.exec()
    except Exception:
        logger.exception("Unhandled fatal error in Voice Dictation.")
        return 1
    finally:
        guard.release()
