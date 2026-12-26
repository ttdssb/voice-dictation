"""Integration tests for voice-dictation <-> voice-action-router ActionRouterBridge."""

from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock

import httpx

VOICE_DICTATION_DIR = Path(__file__).resolve().parents[1]
VOICE_ROUTER_DIR = VOICE_DICTATION_DIR.parent / "voice-action-router"

for _src in (VOICE_DICTATION_DIR / "src", VOICE_ROUTER_DIR / "src"):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

# Use offscreen Qt platform for headless smoke tests if no QApplication exists yet
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from voice_dictation.action_bridge import ActionDispatchResult, ActionRouterBridge
from voice_dictation.config import AppConfig, CONFIG_PATH, _coerce_config, load_config
from voice_dictation.focus_guard import FocusCheckResult
from voice_dictation.postprocess import TextPostProcessor


def _get_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class TestConfigBackwardCompatibility(unittest.TestCase):
    def test_real_config_json_preserves_settings_and_adds_action_router_defaults(
        self,
    ) -> None:
        if not CONFIG_PATH.exists():
            self.skipTest(f"Optional local config not present at {CONFIG_PATH}")
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        cfg = load_config()

        # Real persisted settings must stay intact
        self.assertEqual(cfg.mic_device, raw.get("mic_device"))
        self.assertEqual(cfg.model_name, raw.get("model_name"))
        self.assertEqual(cfg.auto_sense_enabled, raw.get("auto_sense_enabled"))
        self.assertEqual(cfg.require_input_focus, raw.get("require_input_focus"))

        # New action_router_* defaults populated cleanly
        self.assertTrue(cfg.action_router_enabled)
        self.assertEqual(cfg.action_router_url, "http://127.0.0.1:18765")
        self.assertTrue(cfg.action_router_auto_start)
        self.assertEqual(Path(cfg.action_router_dir).resolve(), VOICE_ROUTER_DIR.resolve())
        self.assertAlmostEqual(cfg.action_router_timeout_s, 4.5, places=3)
        self.assertFalse(cfg.action_router_llm_in_input_box)

    def test_coerce_config_validates_action_router_fields(self) -> None:
        cfg = _coerce_config(
            {
                "action_router_enabled": "false",
                "action_router_auto_start": "0",
                "action_router_llm_in_input_box": "true",
                "action_router_timeout_s": "999",
                "action_router_url": "   ",
                "action_router_dir": "",
            }
        )
        self.assertFalse(cfg.action_router_enabled)
        self.assertFalse(cfg.action_router_auto_start)
        self.assertTrue(cfg.action_router_llm_in_input_box)
        self.assertEqual(cfg.action_router_timeout_s, 30.0)
        self.assertEqual(cfg.action_router_url, "http://127.0.0.1:18765")
        self.assertEqual(Path(cfg.action_router_dir).resolve(), VOICE_ROUTER_DIR.resolve())


class TestActionRouterBridgeEndToEnd(unittest.TestCase):
    """End-to-end tests against a live ephemeral voice-action-router server (port=0, dry_run=True)."""

    @classmethod
    def setUpClass(cls) -> None:
        from voice_action_router import ActionRouter, LLMToolPlanner, RouterConfig
        from voice_action_router.server import create_server

        cls.llm_calls = 0

        def _counting_llm_handler(request: httpx.Request) -> httpx.Response:
            cls.llm_calls += 1
            body = json.loads(request.content.decode("utf-8"))
            user_text = body["messages"][-1]["content"]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call_dictate",
                                        "type": "function",
                                        "function": {
                                            "name": "dictate_text",
                                            "arguments": json.dumps(
                                                {"text": user_text}, ensure_ascii=False
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )

        cls._mock_http = httpx.Client(
            transport=httpx.MockTransport(_counting_llm_handler)
        )
        router_cfg = RouterConfig(
            llm_base_url="https://mock-llm.local/v1",
            llm_api_key="test-key",
            dry_run=True,
            play_feedback_beep=False,
        )
        planner = LLMToolPlanner(router_cfg, client=cls._mock_http)
        cls._router = ActionRouter(config=router_cfg, planner=planner)
        cls._server = create_server(cls._router, host="127.0.0.1", port=0)
        host, port = cls._server.server_address[:2]
        cls.base_url = f"http://{host}:{port}"
        cls._thread = threading.Thread(
            target=cls._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        cls._thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._server.shutdown()
        cls._server.server_close()
        cls._thread.join(timeout=3.0)
        cls._router.close()
        cls._mock_http.close()

    def setUp(self) -> None:
        type(self).llm_calls = 0
        self.cfg = AppConfig(
            action_router_enabled=True,
            action_router_url=self.base_url,
            action_router_auto_start=False,
            action_router_llm_in_input_box=False,
        )
        self.bridge = ActionRouterBridge(self.cfg)

    def tearDown(self) -> None:
        self.bridge.stop()

    def test_in_input_box_command_fast_path_handled_without_llm(self) -> None:
        res = self.bridge.dispatch("下一首。", in_input_box=True, dry_run=True)
        self.assertIsInstance(res, ActionDispatchResult)
        self.assertTrue(res.handled)
        self.assertTrue(res.ok)
        self.assertEqual(res.route, "fast_path")
        self.assertEqual(type(self).llm_calls, 0)

    def test_in_input_box_prose_passes_through_without_calling_llm(self) -> None:
        res = self.bridge.dispatch(
            "今天把接口重构一下。", in_input_box=True, dry_run=True
        )
        self.assertFalse(res.handled)
        self.assertEqual(res.route, "dictation_passthrough")
        self.assertEqual(res.fallback_text, "今天把接口重构一下。")
        self.assertEqual(type(self).llm_calls, 0)

    def test_postprocessor_to_bridge_cjk_alnum_spaced_command(self) -> None:
        pp = TextPostProcessor(AppConfig())
        processed = pp.process("B站搜React教程。")
        res = self.bridge.dispatch(processed, in_input_box=True, dry_run=True)
        self.assertTrue(res.handled, f"Expected handled=True for {processed!r}, got {res}")
        self.assertTrue(res.ok)
        self.assertEqual(res.route, "fast_path")
        self.assertEqual(type(self).llm_calls, 0)

    def test_outside_input_box_agent_command_handled(self) -> None:
        res = self.bridge.dispatch(
            "新建对话，帮我写个贪吃蛇。",
            in_input_box=False,
            force_command=True,
            dry_run=True,
        )
        self.assertTrue(res.handled)
        self.assertTrue(res.ok)
        self.assertEqual(res.route, "fast_path")
        self.assertIn("贪吃蛇", res.summary)

    def test_outside_input_box_unmatched_prose_calls_llm_and_returns_unhandled(
        self,
    ) -> None:
        res = self.bridge.dispatch(
            "随便聊聊今天天气。",
            in_input_box=False,
            force_command=True,
            dry_run=True,
        )
        self.assertFalse(res.handled)
        # Outside input box allow_llm=True so planner is consulted once
        self.assertEqual(type(self).llm_calls, 1)

    def test_external_server_reused_and_not_killed_on_stop(self) -> None:
        cfg_ext = AppConfig(
            action_router_url=self.base_url,
            action_router_auto_start=True,
            action_router_dir=str(VOICE_ROUTER_DIR),
        )
        ext_bridge = ActionRouterBridge(cfg_ext)
        self.assertTrue(ext_bridge.ensure_started())
        self.assertFalse(ext_bridge.manages_process)
        ext_bridge.stop()

        # External server MUST still be alive!
        with httpx.Client(trust_env=False, timeout=2.0) as client:
            resp = client.get(f"{self.base_url}/health")
            self.assertEqual(resp.status_code, 200)

    def test_offline_server_fails_open_without_exception(self) -> None:
        dead_port = _get_free_port()
        cfg_off = AppConfig(
            action_router_url=f"http://127.0.0.1:{dead_port}",
            action_router_auto_start=False,
            action_router_timeout_s=0.6,
        )
        with ActionRouterBridge(cfg_off) as offline:
            self.assertFalse(offline.is_alive(timeout_s=0.3))
            res = offline.dispatch("下一首。", in_input_box=True, dry_run=True)
            self.assertFalse(res.handled)
            self.assertFalse(res.ok)
            self.assertEqual(res.route, "offline")
            self.assertEqual(res.fallback_text, "下一首。")


class TestManagedSubprocessLifecycle(unittest.TestCase):
    def test_ensure_started_spawns_and_stop_terminates_cleanly(self) -> None:
        free_port = _get_free_port()
        base_url = f"http://127.0.0.1:{free_port}"
        cfg = AppConfig(
            action_router_url=base_url,
            action_router_auto_start=True,
            action_router_dir=str(VOICE_ROUTER_DIR),
            action_router_timeout_s=4.5,
        )
        bridge = ActionRouterBridge(cfg)
        try:
            started = bridge.ensure_started()
            self.assertTrue(started, f"ensure_started() failed for {base_url}")
            self.assertTrue(bridge.manages_process)

            # Direct GET /health -> 200 OK
            with httpx.Client(trust_env=False, timeout=2.0) as client:
                r = client.get(f"{base_url}/health")
                self.assertEqual(r.status_code, 200)
                data = r.json()
                self.assertEqual(data["status"], "ok")
                self.assertEqual(data["tools_count"], 7)

            # Dispatch a dry_run command to the spawned process
            res = bridge.dispatch("下一首。", in_input_box=True, dry_run=True)
            self.assertTrue(res.handled)
            self.assertTrue(res.ok)
            self.assertEqual(res.route, "fast_path")
        finally:
            bridge.stop()

        self.assertFalse(bridge.manages_process)

        # Verify spawned server is truly terminated and port is released
        deadline = time.monotonic() + 2.0
        rebound = False
        while time.monotonic() < deadline:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.bind(("127.0.0.1", free_port))
                    rebound = True
                    break
            except OSError:
                time.sleep(0.1)
        self.assertTrue(rebound, f"Port {free_port} was not released after bridge.stop()")


class TestQtTrayAndControllerSmoke(unittest.TestCase):
    def test_imports_tray_and_controller_smart_focus_and_non_paste(self) -> None:
        from PySide6.QtWidgets import QApplication
        from voice_dictation.app import DictationController
        from voice_dictation.tray import DictationTray

        app = QApplication.instance() or QApplication([])

        # 1. DictationTray smoke test: action_router_toggled signal & menu item
        cfg = AppConfig(action_router_enabled=True, require_input_focus=True)
        tray = DictationTray(config=cfg, get_devices=lambda: [])
        try:
            actions = [a.text() for a in tray.contextMenu().actions() if a.text()]
            self.assertIn("仅在输入框内触发 (焦点保护)", actions)
            self.assertIn("语音动作路由 (开软件/放歌/控Agent)", actions)
            idx_focus = actions.index("仅在输入框内触发 (焦点保护)")
            idx_router = actions.index("语音动作路由 (开软件/放歌/控Agent)")
            self.assertEqual(idx_router, idx_focus + 1)

            toggled_values: list[bool] = []
            tray.action_router_toggled.connect(toggled_values.append)
            tray._act_action_router.setChecked(False)
            self.assertEqual(toggled_values, [False])

            cfg.action_router_enabled = True
            tray.sync_config(cfg)
            self.assertTrue(tray._act_action_router.isChecked())
        finally:
            tray.hide()
            tray.deleteLater()

        # 2. DictationController smoke test: Smart Focus + non-paste outside input box
        ctrl = DictationController(app)
        try:
            self.assertIsInstance(ctrl._action_bridge, ActionRouterBridge)
            self.assertTrue(hasattr(ctrl, "sig_action_handled"))
            self.assertTrue(hasattr(ctrl, "sig_action_unmatched_no_focus"))

            # Mock hardware/OS side effects for safe deterministic verification
            ctrl._state = "idle"
            ctrl._transcriber = MagicMock(is_loaded=True)
            ctrl._recorder = MagicMock()
            ctrl._capsule = MagicMock()
            ctrl._tray = MagicMock()
            ctrl._injector = MagicMock()
            ctrl._focus_guard = MagicMock()
            ctrl._focus_guard.is_text_input_focused.return_value = FocusCheckResult(
                is_input_box=False,
                app_name="explorer.exe",
                control_type="PaneControl",
                reason="desktop",
            )

            # A. PTT outside input box with action_router_enabled=True -> enters command mode!
            ctrl._config.require_input_focus = True
            ctrl._config.action_router_enabled = True
            ctrl._on_ptt_press()
            self.assertEqual(ctrl._state, "recording")
            self.assertFalse(ctrl._ptt_in_input_box)
            ctrl._recorder.start.assert_called_once()
            ctrl._capsule.set_state.assert_called_with("recording", "指令模式 · 聆听中")

            # B. PTT outside input box with action_router_enabled=False -> blocked!
            ctrl._state = "idle"
            ctrl._recorder.reset_mock()
            ctrl._capsule.reset_mock()
            ctrl._config.action_router_enabled = False
            ctrl._on_ptt_press()
            self.assertEqual(ctrl._state, "idle")
            ctrl._recorder.start.assert_not_called()
            ctrl._capsule.set_state.assert_called_with(
                "info", "请先点击输入框", auto_hide_ms=1500
            )

            # C. _dispatch_and_inject_worker: unmatched outside input box NEVER pastes!
            ctrl._config.action_router_enabled = True
            ctrl._action_bridge = MagicMock()
            ctrl._action_bridge.dispatch.return_value = ActionDispatchResult(
                handled=False,
                ok=True,
                summary="未识别",
                route="unhandled",
                fallback_text=None,
            )
            unmatched_fired: list[bool] = []
            ctrl.sig_action_unmatched_no_focus.connect(lambda: unmatched_fired.append(True))
            ctrl._dispatch_and_inject_worker("随便聊聊今天天气。", True, False)
            app.processEvents()
            ctrl._injector.inject.assert_not_called()
            self.assertEqual(unmatched_fired, [True])

            # D. _dispatch_and_inject_worker: handled command emits sig_action_handled and NEVER pastes!
            handled_events: list[tuple[str, bool]] = []
            ctrl.sig_action_handled.connect(lambda s, ok: handled_events.append((s, ok)))
            ctrl._action_bridge.dispatch.return_value = ActionDispatchResult(
                handled=True,
                ok=True,
                summary="已执行：下一首",
                route="fast_path",
            )
            ctrl._dispatch_and_inject_worker("下一首。", True, True)
            app.processEvents()
            ctrl._injector.inject.assert_not_called()
            self.assertEqual(handled_events, [("已执行：下一首", True)])

            # E. _dispatch_and_inject_worker: unmatched inside input box DOES paste!
            ctrl._action_bridge.dispatch.return_value = ActionDispatchResult(
                handled=False,
                ok=True,
                summary="",
                route="dictation_passthrough",
                fallback_text="今天把接口重构一下。",
            )
            ctrl._injector.inject.return_value = True
            ctrl._dispatch_and_inject_worker("今天把接口重构一下。", True, True)
            ctrl._injector.inject.assert_called_once_with(
                "今天把接口重构一下。", restore_clipboard=True
            )

            # F. Real in_input_box detection even when require_input_focus=False!
            ctrl._config.require_input_focus = False
            ctrl._config.action_router_enabled = True
            ctrl._state = "idle"
            ctrl._recorder.reset_mock()
            ctrl._capsule.reset_mock()
            ctrl._panel = MagicMock()
            ctrl._on_ptt_press()
            self.assertEqual(ctrl._state, "recording")
            self.assertFalse(
                ctrl._ptt_in_input_box,
                "Must detect real in_input_box=False even when require_input_focus=False!",
            )
            ctrl._capsule.set_state.assert_called_with("recording", "指令模式 · 聆听中")

            # Auto-Sense path with require_input_focus=False also passes real in_input_box=False
            ctrl._action_bridge.reset_mock()
            ctrl._injector.reset_mock()
            ctrl._action_bridge.dispatch.return_value = ActionDispatchResult(
                handled=False,
                ok=True,
                summary="",
                route="dictation_passthrough",
                fallback_text="全局自由听写内容。",
            )
            ctrl._dispatch_and_inject_worker("全局自由听写内容。", True, False)
            ctrl._action_bridge.dispatch.assert_called_once_with(
                "全局自由听写内容。",
                in_input_box=False,
                force_command=False,
            )
            # Because require_input_focus=False, unhandled text pastes normally
            ctrl._injector.inject.assert_called_once_with(
                "全局自由听写内容。", restore_clipboard=True
            )
        finally:
            ctrl._is_shutdown = True
            ctrl._action_bridge.stop()
            app.processEvents()


class TestDesktopShortcutAndObsidianIcon(unittest.TestCase):
    def test_obsidian_ico_valid(self) -> None:
        ico_path = VOICE_DICTATION_DIR / "assets" / "voice_assistant.ico"

        # 1. Valid multi-resolution PNG-in-ICO
        self.assertTrue(ico_path.is_file(), f"Missing icon at {ico_path}")
        raw = ico_path.read_bytes()
        self.assertGreater(len(raw), 5000)
        reserved, ico_type, count = struct.unpack_from("<HHH", raw, 0)
        self.assertEqual((reserved, ico_type), (0, 1))
        self.assertGreaterEqual(count, 5)
        frame_sizes: list[int] = []
        for idx in range(count):
            w, h, _, _, _, _, bsize, boff = struct.unpack_from(
                "<BBBBHHII", raw, 6 + idx * 16
            )
            width = w or 256
            height = h or 256
            self.assertEqual(width, height)
            self.assertEqual(raw[boff : boff + 8], b"\x89PNG\r\n\x1a\n")
            self.assertGreater(bsize, 0)
            frame_sizes.append(width)
        self.assertIn(32, frame_sizes)
        self.assertIn(48, frame_sizes)
        self.assertIn(256, frame_sizes)

        # 2. Optional local desktop shortcut check (if installed on this machine)
        desktop_dir = Path.home() / "Desktop"
        for shortcut_name in ("语音助手.lnk", "AI 语音输入.lnk"):
            candidate = desktop_dir / shortcut_name
            if candidate.is_file():
                self.assertGreater(candidate.stat().st_size, 100)


if __name__ == "__main__":
    unittest.main(verbosity=2)
