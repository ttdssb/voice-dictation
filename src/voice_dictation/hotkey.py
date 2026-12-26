"""Windows global Push-to-Talk hotkey engine using pure ctypes WH_KEYBOARD_LL.

Zero external dependencies. Runs a dedicated daemon thread with a Win32 message
loop (`GetMessageW`) and dispatches callbacks asynchronously on a separate
worker thread so the low-level keyboard hook never blocks Windows input.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import queue
import threading
from typing import Callable

logger = logging.getLogger(__name__)

# Public hotkey registry consumed by tray UI & config
HOTKEY_OPTIONS: dict[str, str] = {
    "right_alt": "Right Alt (默认)",
    "right_ctrl": "Right Ctrl",
    "f2": "F2",
    "f8": "F8",
    "caps_lock": "CapsLock",
}

TOGGLE_HOTKEY_OPTIONS: dict[str, str] = {
    "f9": "F9 (默认)",
    "f10": "F10",
    "f11": "F11",
    "f12": "F12",
    "scroll_lock": "ScrollLock",
    "pause": "Pause",
    "": "禁用",
}

# Win32 virtual key codes
VK_PAUSE = 0x13
VK_CAPITAL = 0x14
VK_ESCAPE = 0x1B
VK_INSERT = 0x2D
VK_F1 = 0x70
VK_F2 = 0x71
VK_F3 = 0x72
VK_F4 = 0x73
VK_F5 = 0x74
VK_F6 = 0x75
VK_F7 = 0x76
VK_F8 = 0x77
VK_F9 = 0x78
VK_F10 = 0x79
VK_F11 = 0x7A
VK_F12 = 0x7B
VK_SCROLL = 0x91
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5

_HOTKEY_VK_MAP: dict[str, int] = {
    "right_alt": VK_RMENU,
    "right_ctrl": VK_RCONTROL,
    "f2": VK_F2,
    "f8": VK_F8,
    "caps_lock": VK_CAPITAL,
}

_TOGGLE_VK_MAP: dict[str, int] = {
    **_HOTKEY_VK_MAP,
    "f1": VK_F1,
    "f3": VK_F3,
    "f4": VK_F4,
    "f5": VK_F5,
    "f6": VK_F6,
    "f7": VK_F7,
    "f9": VK_F9,
    "f10": VK_F10,
    "f11": VK_F11,
    "f12": VK_F12,
    "scroll_lock": VK_SCROLL,
    "pause": VK_PAUSE,
    "insert": VK_INSERT,
}

# Win32 hook & message constants
WH_KEYBOARD_LL = 13
HC_ACTION = 0

WM_QUIT = 0x0012
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105

PM_NOREMOVE = 0x0000

LLKHF_LOWER_IL_INJECTED = 0x00000002
LLKHF_INJECTED = 0x00000010
_INJECTED_MASK = LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED

# Explicit pointer-sized Win32 types safe on both x64 and x86 Windows
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
HHOOK = ctypes.c_void_p
HINSTANCE = ctypes.c_void_p
HMODULE = ctypes.c_void_p
HWND = ctypes.c_void_p
ULONG_PTR = ctypes.c_size_t

HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, WPARAM, LPARAM)


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [
        ("vkCode", wintypes.DWORD),
        ("scanCode", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class POINT(ctypes.Structure):
    _fields_ = [
        ("x", wintypes.LONG),
        ("y", wintypes.LONG),
    ]


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", HWND),
        ("message", wintypes.UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", wintypes.DWORD),
        ("pt", POINT),
    ]


# Private WinDLL handles to avoid mutating global ctypes.windll argtypes
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, HINSTANCE, wintypes.DWORD]
_user32.SetWindowsHookExW.restype = HHOOK

_user32.UnhookWindowsHookEx.argtypes = [HHOOK]
_user32.UnhookWindowsHookEx.restype = wintypes.BOOL

_user32.CallNextHookEx.argtypes = [HHOOK, ctypes.c_int, WPARAM, LPARAM]
_user32.CallNextHookEx.restype = LRESULT

_user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), HWND, wintypes.UINT, wintypes.UINT]
_user32.GetMessageW.restype = wintypes.BOOL

_user32.PeekMessageW.argtypes = [
    ctypes.POINTER(MSG),
    HWND,
    wintypes.UINT,
    wintypes.UINT,
    wintypes.UINT,
]
_user32.PeekMessageW.restype = wintypes.BOOL

_user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
_user32.TranslateMessage.restype = wintypes.BOOL

_user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
_user32.DispatchMessageW.restype = LRESULT

_user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, WPARAM, LPARAM]
_user32.PostThreadMessageW.restype = wintypes.BOOL

_kernel32.GetCurrentThreadId.argtypes = []
_kernel32.GetCurrentThreadId.restype = wintypes.DWORD

_kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
_kernel32.GetModuleHandleW.restype = HMODULE


class GlobalHotkeyListener:
    """Global Windows Push-to-Talk hotkey listener backed by WH_KEYBOARD_LL.

    Features:
    - Distinguishes Right Alt (`VK_RMENU`) from Left Alt (`VK_LMENU`), and
      Right Ctrl (`VK_RCONTROL`) from Left Ctrl (`VK_LCONTROL`).
    - Suppresses the active PTT key's keydown/keyup messages (preventing
      `Right Alt` from focusing app menu bars or `CapsLock` from toggling).
    - Ignores injected events (`LLKHF_INJECTED`) so synthetic `SendInput`
      keystrokes never loop or trigger dictation.
    - Deduplicates key-repeat events while held.
    - Supports `Escape` while PTT is held to cancel without firing `on_release`.
    - Dispatches all callbacks on a separate worker thread so the hook returns
      in microseconds and Windows never drops it.
    """

    def __init__(
        self,
        hotkey: str = "right_alt",
        on_press: Callable[[], None] | None = None,
        on_release: Callable[[], None] | None = None,
        on_cancel: Callable[[], None] | None = None,
        toggle_hotkey: str | None = "f9",
        on_toggle_auto_sense: Callable[[], None] | None = None,
    ) -> None:
        if hotkey not in _HOTKEY_VK_MAP:
            raise ValueError(
                f"Unsupported hotkey {hotkey!r}. Valid options: {list(_HOTKEY_VK_MAP)}"
            )

        norm_toggle, toggle_vk = self._parse_toggle_hotkey(toggle_hotkey)

        self._hotkey: str = hotkey
        self._target_vk: int = _HOTKEY_VK_MAP[hotkey]
        self._toggle_hotkey: str = norm_toggle
        self._toggle_vk: int | None = toggle_vk
        self._on_press = on_press
        self._on_release = on_release
        self._on_cancel = on_cancel
        self._on_toggle_auto_sense = on_toggle_auto_sense

        self._state_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()

        self._is_pressed: bool = False
        self._cancelled: bool = False
        self._suppress_esc_up: bool = False
        self._toggle_pressed: bool = False

        self._running: bool = False
        self._hook_handle: int | None = None
        self._hook_thread_id: int | None = None
        self._hook_proc_ref: HOOKPROC | None = None
        self._hook_thread: threading.Thread | None = None
        self._dispatch_thread: threading.Thread | None = None
        self._event_queue: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._ready_event = threading.Event()
        self._start_error: Exception | None = None

    @staticmethod
    def _parse_toggle_hotkey(hotkey: str | None) -> tuple[str, int | None]:
        if hotkey is None:
            return "", None
        norm = hotkey.strip().lower()
        if norm in ("", "none", "off"):
            return "", None
        if norm not in _TOGGLE_VK_MAP:
            raise ValueError(
                f"Unsupported toggle hotkey {hotkey!r}. Valid options: {list(_TOGGLE_VK_MAP)}"
            )
        return norm, _TOGGLE_VK_MAP[norm]

    @property
    def hotkey(self) -> str:
        with self._state_lock:
            return self._hotkey

    @property
    def toggle_hotkey(self) -> str:
        with self._state_lock:
            return self._toggle_hotkey

    @property
    def is_running(self) -> bool:
        with self._lifecycle_lock:
            return self._running

    def start(self) -> None:
        """Start the low-level keyboard hook and callback dispatcher threads."""
        with self._lifecycle_lock:
            if self._running:
                return

            with self._state_lock:
                self._is_pressed = False
                self._cancelled = False
                self._suppress_esc_up = False
                self._toggle_pressed = False

            self._event_queue = queue.SimpleQueue()
            self._ready_event = threading.Event()
            self._start_error = None
            self._hook_handle = None
            self._hook_thread_id = None

            self._dispatch_thread = threading.Thread(
                target=self._dispatch_loop,
                name="HotkeyDispatchThread",
                daemon=True,
            )
            self._dispatch_thread.start()

            self._hook_thread = threading.Thread(
                target=self._hook_loop,
                name="Win32KeyboardHookThread",
                daemon=True,
            )
            self._hook_thread.start()

            if not self._ready_event.wait(timeout=3.0):
                self._cleanup_after_failed_start()
                raise RuntimeError("Timed out starting Win32 keyboard hook thread.")

            if self._start_error is not None:
                err = self._start_error
                self._cleanup_after_failed_start()
                raise err

            self._running = True
            logger.info("GlobalHotkeyListener started (hotkey=%s)", self._hotkey)

    def _cleanup_after_failed_start(self) -> None:
        self._event_queue.put(None)
        if self._dispatch_thread is not None:
            self._dispatch_thread.join(timeout=1.0)
            self._dispatch_thread = None
        if self._hook_thread is not None:
            self._hook_thread.join(timeout=1.0)
            self._hook_thread = None

    def stop(self) -> None:
        """Cleanly stop the hook loop, unhook WH_KEYBOARD_LL, and join threads."""
        with self._lifecycle_lock:
            if not self._running:
                return

            hook_tid = self._hook_thread_id
            hook_thread = self._hook_thread
            dispatch_thread = self._dispatch_thread

            if hook_tid is not None:
                if not _user32.PostThreadMessageW(hook_tid, WM_QUIT, 0, 0):
                    err = ctypes.get_last_error()
                    logger.warning("PostThreadMessageW(WM_QUIT) failed (err=%s)", err)

            if hook_thread is not None and hook_thread is not threading.current_thread():
                hook_thread.join(timeout=3.0)
                if hook_thread.is_alive():
                    logger.warning("Hook thread did not exit within timeout; forcing unhook.")
                    if self._hook_handle:
                        _user32.UnhookWindowsHookEx(self._hook_handle)
                        self._hook_handle = None

            self._event_queue.put(None)
            if (
                dispatch_thread is not None
                and dispatch_thread is not threading.current_thread()
            ):
                dispatch_thread.join(timeout=2.0)

            with self._state_lock:
                self._is_pressed = False
                self._cancelled = False
                self._suppress_esc_up = False
                self._toggle_pressed = False

            self._hook_thread = None
            self._dispatch_thread = None
            self._hook_thread_id = None
            self._hook_proc_ref = None
            self._running = False
            logger.info("GlobalHotkeyListener stopped.")

    def set_hotkey(self, hotkey: str) -> None:
        """Thread-safely switch the active PTT hotkey without restarting the hook."""
        if hotkey not in _HOTKEY_VK_MAP:
            raise ValueError(
                f"Unsupported hotkey {hotkey!r}. Valid options: {list(_HOTKEY_VK_MAP)}"
            )

        should_cancel = False
        with self._state_lock:
            if hotkey == self._hotkey:
                return
            if self._is_pressed:
                # Reset active press so recording is never left stuck open
                self._is_pressed = False
                self._cancelled = False
                self._suppress_esc_up = False
                should_cancel = True
            self._hotkey = hotkey
            self._target_vk = _HOTKEY_VK_MAP[hotkey]

        if should_cancel and self._running:
            self._event_queue.put("cancel")

        logger.info("GlobalHotkeyListener switched hotkey to %s", hotkey)

    def set_toggle_hotkey(self, hotkey: str | None) -> None:
        """Thread-safely switch (or disable) the Auto-Sense toggle hotkey."""
        norm_toggle, toggle_vk = self._parse_toggle_hotkey(hotkey)
        with self._state_lock:
            self._toggle_hotkey = norm_toggle
            self._toggle_vk = toggle_vk
            self._toggle_pressed = False
        logger.info(
            "GlobalHotkeyListener switched toggle hotkey to %s",
            norm_toggle or "(disabled)",
        )

    def __enter__(self) -> GlobalHotkeyListener:
        self.start()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.stop()

    def _hook_loop(self) -> None:
        self._hook_thread_id = int(_kernel32.GetCurrentThreadId())

        # Ensure this thread's Win32 message queue exists before signaling ready
        init_msg = MSG()
        _user32.PeekMessageW(ctypes.byref(init_msg), None, 0, 0, PM_NOREMOVE)

        hook_proc = HOOKPROC(self._low_level_keyboard_proc)
        # Keep a strong reference alive for the full lifetime of the hook
        self._hook_proc_ref = hook_proc

        hook_handle = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, hook_proc, None, 0)
        if not hook_handle:
            # Fallback to current process module handle if NULL was rejected
            h_mod = _kernel32.GetModuleHandleW(None)
            hook_handle = _user32.SetWindowsHookExW(WH_KEYBOARD_LL, hook_proc, h_mod, 0)

        if not hook_handle:
            err = ctypes.get_last_error()
            self._start_error = OSError(
                f"SetWindowsHookExW(WH_KEYBOARD_LL) failed with Win32 error {err}"
            )
            self._ready_event.set()
            return

        self._hook_handle = hook_handle
        self._ready_event.set()

        msg = MSG()
        try:
            while True:
                res = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res == 0:
                    # WM_QUIT received
                    break
                if res == -1:
                    err = ctypes.get_last_error()
                    logger.error("GetMessageW returned -1 (Win32 error %s)", err)
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self._hook_handle:
                _user32.UnhookWindowsHookEx(self._hook_handle)
                self._hook_handle = None

    def _low_level_keyboard_proc(
        self, n_code: int, w_param: int, l_param: int
    ) -> int:
        if n_code != HC_ACTION or not l_param:
            return _user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

        try:
            kb = ctypes.cast(l_param, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents

            # Never intercept or loop on synthetic/injected keystrokes (e.g. SendInput)
            if kb.flags & _INJECTED_MASK:
                return _user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            is_keydown = w_param in (WM_KEYDOWN, WM_SYSKEYDOWN)
            is_keyup = w_param in (WM_KEYUP, WM_SYSKEYUP)
            if not is_keydown and not is_keyup:
                return _user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

            vk = int(kb.vkCode)
            suppress = False
            event_to_emit: str | None = None

            with self._state_lock:
                if vk == self._target_vk:
                    if is_keydown:
                        suppress = True
                        if not self._is_pressed:
                            self._is_pressed = True
                            self._cancelled = False
                            event_to_emit = "press"
                        # Key repeats while held are suppressed & deduplicated
                    elif is_keyup:
                        if self._is_pressed:
                            suppress = True
                            was_cancelled = self._cancelled
                            self._is_pressed = False
                            self._cancelled = False
                            if not was_cancelled:
                                event_to_emit = "release"
                        # If _is_pressed is False, we did not suppress keydown
                        # (e.g. key was held before hook started); pass orphan keyup through.
                elif self._toggle_vk is not None and vk == self._toggle_vk:
                    if is_keydown:
                        suppress = True
                        if not self._toggle_pressed:
                            self._toggle_pressed = True
                            event_to_emit = "toggle"
                        # Ignore key repeats while toggle key is held
                    elif is_keyup:
                        if self._toggle_pressed:
                            suppress = True
                            self._toggle_pressed = False
                        # Orphan keyup when not pressed passes through cleanly
                elif vk == VK_ESCAPE:
                    if is_keydown and self._is_pressed:
                        suppress = True
                        self._suppress_esc_up = True
                        if not self._cancelled:
                            self._cancelled = True
                            event_to_emit = "cancel"
                    elif is_keyup and self._suppress_esc_up:
                        suppress = True
                        self._suppress_esc_up = False

            if event_to_emit is not None:
                self._event_queue.put(event_to_emit)

            if suppress:
                return 1
        except Exception:
            logger.exception("Unhandled error inside WH_KEYBOARD_LL callback")

        return _user32.CallNextHookEx(self._hook_handle, n_code, w_param, l_param)

    def _dispatch_loop(self) -> None:
        while True:
            event = self._event_queue.get()
            if event is None:
                break
            try:
                if event == "press" and self._on_press is not None:
                    self._on_press()
                elif event == "release" and self._on_release is not None:
                    self._on_release()
                elif event == "cancel" and self._on_cancel is not None:
                    self._on_cancel()
                elif event == "toggle" and self._on_toggle_auto_sense is not None:
                    self._on_toggle_auto_sense()
            except Exception:
                logger.exception("Error in GlobalHotkeyListener callback (%s)", event)


def _smoke_test() -> None:
    """Quick standalone verification of struct sizes and hook lifecycle."""
    assert ctypes.sizeof(KBDLLHOOKSTRUCT) == (
        24 if ctypes.sizeof(ctypes.c_void_p) == 8 else 20
    ), f"Unexpected KBDLLHOOKSTRUCT size: {ctypes.sizeof(KBDLLHOOKSTRUCT)}"

    listener = GlobalHotkeyListener(hotkey="right_alt", toggle_hotkey="f9")
    listener.start()
    assert listener.is_running
    assert listener.hotkey == "right_alt"
    assert listener.toggle_hotkey == "f9"

    for key in ("right_ctrl", "f2", "f8", "caps_lock", "right_alt"):
        listener.set_hotkey(key)
        assert listener.hotkey == key

    for tkey in ("f10", "scroll_lock", "", "f9"):
        listener.set_toggle_hotkey(tkey)
        assert listener.toggle_hotkey == tkey

    listener.stop()
    assert not listener.is_running
    print("hotkey.py smoke test PASSED")


if __name__ == "__main__":
    _smoke_test()
