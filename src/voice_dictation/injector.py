"""Windows clipboard-preserving auto-paste text injector using pure ctypes.

Writes UTF-16LE text to the Win32 clipboard (`CF_UNICODETEXT`), clears any
stuck modifier keys that could corrupt pasting, dispatches an atomic `Ctrl+V`
via `SendInput`, and optionally restores the user's previous clipboard content
once the target application has read it.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import threading
import time

logger = logging.getLogger(__name__)

# Clipboard constants
CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002

# SendInput constants
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
INPUT_HARDWARE = 2

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002

MAPVK_VK_TO_VSC = 0

# Virtual key codes
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_V = 0x56
VK_LWIN = 0x5B
VK_RWIN = 0x5C
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5

# Modifiers that would corrupt Ctrl+V if accidentally held down
_CONFLICTING_MODIFIERS: tuple[tuple[int, bool], ...] = (
    (VK_RMENU, True),
    (VK_LMENU, False),
    (VK_LSHIFT, False),
    (VK_RSHIFT, True),
    (VK_LWIN, True),
    (VK_RWIN, True),
)

# Explicit pointer-sized Win32 types safe on x64 and x86 Windows
ULONG_PTR = ctypes.c_size_t
HWND = ctypes.c_void_p
HANDLE = ctypes.c_void_p
HGLOBAL = ctypes.c_void_p


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    _anonymous_ = ("_u",)
    _fields_ = [
        ("type", wintypes.DWORD),
        ("_u", _INPUT_UNION),
    ]


# Private WinDLL handles to avoid mutating global ctypes.windll prototypes
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_user32.OpenClipboard.argtypes = [HWND]
_user32.OpenClipboard.restype = wintypes.BOOL

_user32.CloseClipboard.argtypes = []
_user32.CloseClipboard.restype = wintypes.BOOL

_user32.EmptyClipboard.argtypes = []
_user32.EmptyClipboard.restype = wintypes.BOOL

_user32.CountClipboardFormats.argtypes = []
_user32.CountClipboardFormats.restype = ctypes.c_int

_user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
_user32.IsClipboardFormatAvailable.restype = wintypes.BOOL

_user32.GetClipboardData.argtypes = [wintypes.UINT]
_user32.GetClipboardData.restype = HANDLE

_user32.SetClipboardData.argtypes = [wintypes.UINT, HANDLE]
_user32.SetClipboardData.restype = HANDLE

_user32.GetClipboardSequenceNumber.argtypes = []
_user32.GetClipboardSequenceNumber.restype = wintypes.DWORD

_user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
_user32.GetAsyncKeyState.restype = ctypes.c_short

_user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
_user32.MapVirtualKeyW.restype = wintypes.UINT

_user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
_user32.SendInput.restype = wintypes.UINT

_kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
_kernel32.GlobalAlloc.restype = HGLOBAL

_kernel32.GlobalLock.argtypes = [HGLOBAL]
_kernel32.GlobalLock.restype = ctypes.c_void_p

_kernel32.GlobalUnlock.argtypes = [HGLOBAL]
_kernel32.GlobalUnlock.restype = wintypes.BOOL

_kernel32.GlobalFree.argtypes = [HGLOBAL]
_kernel32.GlobalFree.restype = HGLOBAL

_kernel32.GlobalSize.argtypes = [HGLOBAL]
_kernel32.GlobalSize.restype = ctypes.c_size_t


class TextInjector:
    """Injects text into the active Windows input via clipboard + Ctrl+V."""

    def __init__(
        self,
        open_retries: int = 15,
        retry_delay_s: float = 0.015,
        pre_paste_delay_s: float = 0.025,
        restore_delay_s: float = 0.22,
    ) -> None:
        self._open_retries = max(1, int(open_retries))
        self._retry_delay_s = float(retry_delay_s)
        self._pre_paste_delay_s = float(pre_paste_delay_s)
        self._restore_delay_s = float(restore_delay_s)
        self._lock = threading.Lock()

    def _open_clipboard_with_retry(self) -> bool:
        for attempt in range(self._open_retries):
            if _user32.OpenClipboard(None):
                return True
            if attempt + 1 < self._open_retries:
                time.sleep(self._retry_delay_s)
        err = ctypes.get_last_error()
        logger.warning(
            "Failed to open Windows clipboard after %d attempts (Win32 error %s)",
            self._open_retries,
            err,
        )
        return False

    @staticmethod
    def _read_clipboard_text_locked() -> str | None:
        """Read CF_UNICODETEXT while the clipboard is already open."""
        if not _user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return None

        handle = _user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None

        ptr = _kernel32.GlobalLock(handle)
        if not ptr:
            return None

        try:
            byte_size = int(_kernel32.GlobalSize(handle))
            if byte_size <= 0:
                return ""
            even_size = byte_size - (byte_size % 2)
            raw = ctypes.string_at(ptr, even_size)
            decoded = raw.decode("utf-16-le", errors="replace")
            return decoded.split("\x00", 1)[0]
        finally:
            _kernel32.GlobalUnlock(handle)

    @staticmethod
    def _write_clipboard_text_locked(text: str) -> bool:
        """Write UTF-16LE null-terminated text while the clipboard is already open."""
        encoded = text.encode("utf-16-le") + b"\x00\x00"

        if not _user32.EmptyClipboard():
            err = ctypes.get_last_error()
            logger.warning("EmptyClipboard failed (Win32 error %s)", err)
            return False

        h_mem = _kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not h_mem:
            err = ctypes.get_last_error()
            logger.warning("GlobalAlloc(%d) failed (Win32 error %s)", len(encoded), err)
            return False

        ptr = _kernel32.GlobalLock(h_mem)
        if not ptr:
            err = ctypes.get_last_error()
            _kernel32.GlobalFree(h_mem)
            logger.warning("GlobalLock failed (Win32 error %s)", err)
            return False

        try:
            ctypes.memmove(ptr, encoded, len(encoded))
        finally:
            _kernel32.GlobalUnlock(h_mem)

        if not _user32.SetClipboardData(CF_UNICODETEXT, h_mem):
            err = ctypes.get_last_error()
            _kernel32.GlobalFree(h_mem)
            logger.warning("SetClipboardData failed (Win32 error %s)", err)
            return False

        # Ownership of h_mem transfers to the OS once SetClipboardData succeeds.
        return True

    def get_clipboard_text(self) -> str | None:
        """Safely read current Unicode text from the Windows clipboard."""
        if not self._open_clipboard_with_retry():
            return None
        try:
            return self._read_clipboard_text_locked()
        finally:
            _user32.CloseClipboard()

    def set_clipboard_text(self, text: str) -> bool:
        """Safely write Unicode text to the Windows clipboard."""
        if not self._open_clipboard_with_retry():
            return False
        try:
            return self._write_clipboard_text_locked(text)
        finally:
            _user32.CloseClipboard()

    @staticmethod
    def _make_key_input(vk: int, key_up: bool = False, extended: bool = False) -> INPUT:
        flags = 0
        if extended:
            flags |= KEYEVENTF_EXTENDEDKEY
        if key_up:
            flags |= KEYEVENTF_KEYUP
        scan = int(_user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)) & 0xFFFF
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(
            wVk=vk,
            wScan=scan,
            dwFlags=flags,
            time=0,
            dwExtraInfo=0,
        )
        return inp

    def _release_conflicting_modifiers(self) -> None:
        """Release any stuck Alt/Shift/Win modifiers so Ctrl+V is never corrupted."""
        release_inputs: list[INPUT] = []
        for vk, is_ext in _CONFLICTING_MODIFIERS:
            if _user32.GetAsyncKeyState(vk) & 0x8000:
                release_inputs.append(
                    self._make_key_input(vk, key_up=True, extended=is_ext)
                )

        if not release_inputs:
            return

        arr = (INPUT * len(release_inputs))(*release_inputs)
        sent = int(_user32.SendInput(len(release_inputs), arr, ctypes.sizeof(INPUT)))
        if sent != len(release_inputs):
            logger.warning(
                "Modifier release SendInput sent %d/%d events (Win32 error %s)",
                sent,
                len(release_inputs),
                ctypes.get_last_error(),
            )
        time.sleep(0.01)

    def send_ctrl_v(self) -> bool:
        """Send an atomic Ctrl+V chord via Win32 SendInput."""
        self._release_conflicting_modifiers()

        events = (INPUT * 4)(
            self._make_key_input(VK_CONTROL, key_up=False),
            self._make_key_input(VK_V, key_up=False),
            self._make_key_input(VK_V, key_up=True),
            self._make_key_input(VK_CONTROL, key_up=True),
        )
        sent = int(_user32.SendInput(4, events, ctypes.sizeof(INPUT)))
        if sent != 4:
            err = ctypes.get_last_error()
            logger.warning(
                "SendInput(Ctrl+V) sent %d/4 events (Win32 error %s)", sent, err
            )
            return False
        return True

    def _restore_clipboard_if_unchanged(
        self,
        expected_text: str,
        expected_seq: int,
        previous_text: str | None,
        was_empty: bool,
    ) -> None:
        if previous_text is None and not was_empty:
            return

        # Fast path: if another app already updated the clipboard, do not overwrite it.
        if int(_user32.GetClipboardSequenceNumber()) != expected_seq:
            return

        if not self._open_clipboard_with_retry():
            return

        try:
            current_text = self._read_clipboard_text_locked()
            if current_text != expected_text:
                return

            if previous_text is not None:
                self._write_clipboard_text_locked(previous_text)
            elif was_empty:
                _user32.EmptyClipboard()
        finally:
            _user32.CloseClipboard()

    def inject(
        self,
        text: str,
        restore_clipboard: bool = True,
        *,
        send_paste: bool = True,
    ) -> bool:
        """Paste `text` into the currently focused window via clipboard + Ctrl+V.

        Args:
            text: Text to paste. Returns `False` immediately if empty.
            restore_clipboard: If True, waits briefly for the target app to read
                the clipboard and then restores the original clipboard text only
                if the clipboard still holds `text`.
            send_paste: Defaults to True. Can be set to False in automated tests
                to verify clipboard save/write/restore without sending Ctrl+V.
        """
        if not text:
            return False

        with self._lock:
            previous_text: str | None = None
            was_empty = False

            if not self._open_clipboard_with_retry():
                return False

            try:
                if restore_clipboard:
                    was_empty = int(_user32.CountClipboardFormats()) == 0
                    if not was_empty:
                        previous_text = self._read_clipboard_text_locked()

                if not self._write_clipboard_text_locked(text):
                    return False
            finally:
                _user32.CloseClipboard()

            seq_after_set = int(_user32.GetClipboardSequenceNumber())

            if self._pre_paste_delay_s > 0:
                time.sleep(self._pre_paste_delay_s)

            paste_ok = True
            if send_paste:
                paste_ok = self.send_ctrl_v()

            if restore_clipboard:
                if self._restore_delay_s > 0:
                    time.sleep(self._restore_delay_s)
                self._restore_clipboard_if_unchanged(
                    expected_text=text,
                    expected_seq=seq_after_set,
                    previous_text=previous_text,
                    was_empty=was_empty,
                )

            return paste_ok


def _smoke_test() -> None:
    """Standalone smoke test verifying INPUT struct size and safe clipboard round-trip."""
    expected_size = 40 if ctypes.sizeof(ctypes.c_void_p) == 8 else 28
    actual_size = ctypes.sizeof(INPUT)
    assert actual_size == expected_size, (
        f"INPUT struct size mismatch: expected {expected_size}, got {actual_size}"
    )

    injector = TextInjector(pre_paste_delay_s=0.01, restore_delay_s=0.05)

    # Empty text must return False without touching clipboard
    assert injector.inject("", restore_clipboard=True, send_paste=False) is False

    # Capture real user clipboard state first so we never disturb it
    had_text_before = injector.get_clipboard_text()
    try:
        sentinel = "__voice_dictation_smoke_original_中文测试__"
        payload = "__voice_dictation_smoke_injected_PyTorch_RTX5070__"

        assert injector.set_clipboard_text(sentinel)
        assert injector.get_clipboard_text() == sentinel

        # Inject without firing Ctrl+V into active window, verifying restore works
        ok = injector.inject(payload, restore_clipboard=True, send_paste=False)
        assert ok is True
        assert injector.get_clipboard_text() == sentinel, (
            f"Clipboard was not restored! Got: {injector.get_clipboard_text()!r}"
        )

        # Verify restore does NOT clobber if clipboard changed before restore
        assert injector.set_clipboard_text(sentinel)
        assert injector.set_clipboard_text(payload)
        seq = int(_user32.GetClipboardSequenceNumber())
        user_copied = "__user_copied_something_else__"
        assert injector.set_clipboard_text(user_copied)
        injector._restore_clipboard_if_unchanged(payload, seq, sentinel, False)
        assert injector.get_clipboard_text() == user_copied
    finally:
        # Always restore user's original clipboard text if they had one
        if had_text_before is not None:
            injector.set_clipboard_text(had_text_before)
        else:
            if injector._open_clipboard_with_retry():
                try:
                    _user32.EmptyClipboard()
                finally:
                    _user32.CloseClipboard()

    print(f"injector.py smoke test PASSED (sizeof(INPUT) == {actual_size})")


if __name__ == "__main__":
    _smoke_test()
