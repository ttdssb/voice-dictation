"""Fast, non-focus-stealing Windows text-input focus detector.

Combines Win32 foreground/caret/class inspection with pure-ctypes Windows
UI Automation (IUIAutomation2 + BuildCache) so it requires zero extra
dependencies, runs in ~1-3 ms on typical windows, never steals focus, and
never crashes on elevated, UWP, Electron/Chromium, or hung windows.
"""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
from ctypes import POINTER, Structure, Union, byref, c_int, c_long, c_short, c_ubyte, c_ulong, c_ushort, c_void_p, c_wchar_p
from ctypes import wintypes
import logging
import os
import sys
import threading
import uuid

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Public result type
# ---------------------------------------------------------------------------


@dataclass
class FocusCheckResult:
    """Result of checking whether keyboard focus is inside a text input box."""

    is_input_box: bool
    reason: str
    app_name: str
    control_type: str


# ---------------------------------------------------------------------------
# Win32 / COM constants
# ---------------------------------------------------------------------------

_GWL_STYLE = -16
_ES_READONLY = 0x0800
_ES_PASSWORD = 0x0020
_GUI_CARETBLINKING = 0x00000001
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

_COINIT_MULTITHREADED = 0x0
_CLSCTX_INPROC_SERVER = 0x1
_RPC_E_CHANGED_MODE = 0x80010106

_VT_BOOL = 11

# UI Automation Property IDs
_UIA_PROCESS_ID_PROP = 30002
_UIA_CONTROL_TYPE_PROP = 30003
_UIA_IS_KEYBOARD_FOCUSABLE_PROP = 30009
_UIA_IS_ENABLED_PROP = 30010
_UIA_AUTOMATION_ID_PROP = 30011
_UIA_CLASS_NAME_PROP = 30012
_UIA_IS_PASSWORD_PROP = 30019
_UIA_FRAMEWORK_ID_PROP = 30024
_UIA_IS_TEXT_PATTERN_AVAIL_PROP = 30040
_UIA_IS_VALUE_PATTERN_AVAIL_PROP = 30043
_UIA_VALUE_IS_READ_ONLY_PROP = 30046
_UIA_IS_TEXT_PATTERN2_AVAIL_PROP = 30119
_UIA_IS_TEXT_EDIT_PATTERN_AVAIL_PROP = 30148

# UI Automation Pattern IDs
_UIA_VALUE_PATTERN_ID = 10002

# UI Automation ControlType IDs
_UIA_CONTROL_TYPE_NAMES: dict[int, str] = {
    50000: "Button",
    50001: "Calendar",
    50002: "CheckBox",
    50003: "ComboBox",
    50004: "Edit",
    50005: "Hyperlink",
    50006: "Image",
    50007: "ListItem",
    50008: "List",
    50009: "Menu",
    50010: "MenuBar",
    50011: "MenuItem",
    50012: "ProgressBar",
    50013: "RadioButton",
    50014: "ScrollBar",
    50015: "Slider",
    50016: "Spinner",
    50017: "StatusBar",
    50018: "Tab",
    50019: "TabItem",
    50020: "Text",
    50021: "ToolBar",
    50022: "ToolTip",
    50023: "Tree",
    50024: "TreeItem",
    50025: "Custom",
    50026: "Group",
    50027: "Thumb",
    50028: "DataGrid",
    50029: "DataItem",
    50030: "Document",
    50031: "SplitButton",
    50032: "Window",
    50033: "Pane",
    50034: "Header",
    50035: "HeaderItem",
    50036: "Table",
    50037: "TitleBar",
    50038: "Separator",
    50039: "SemanticZoom",
    50040: "AppBar",
}

_UIA_CT_COMBOBOX = 50003
_UIA_CT_EDIT = 50004
_UIA_CT_DOCUMENT = 50030

_UIA_EXPLICIT_NON_INPUT_CTS = frozenset(
    {
        50000,  # Button
        50001,  # Calendar
        50002,  # CheckBox
        50005,  # Hyperlink
        50006,  # Image
        50007,  # ListItem
        50008,  # List
        50009,  # Menu
        50010,  # MenuBar
        50011,  # MenuItem
        50012,  # ProgressBar
        50013,  # RadioButton
        50014,  # ScrollBar
        50015,  # Slider
        50016,  # Spinner
        50017,  # StatusBar
        50018,  # Tab
        50019,  # TabItem
        50020,  # Text (static label)
        50021,  # ToolBar
        50022,  # ToolTip
        50023,  # Tree
        50024,  # TreeItem
        50027,  # Thumb
        50031,  # SplitButton
        50034,  # Header
        50035,  # HeaderItem
        50037,  # TitleBar
        50038,  # Separator
        50039,  # SemanticZoom
        50040,  # AppBar
    }
)

# Explicit non-input Windows shell classes
_DESKTOP_CLASSES = frozenset({"progman", "workerw"})
_TASKBAR_CLASSES = frozenset(
    {
        "shell_traywnd",
        "shell_secondarytraywnd",
        "notifyiconoverflowwindow",
        "dv2controlhost",
        "mstasklistwclass",
        "mstaskswclass",
    }
)
_LOCK_APPS = frozenset({"lockapp.exe", "logonui.exe"})
_SHELL_OVERLAY_APPS = frozenset(
    {
        "startmenuexperiencehost.exe",
        "searchhost.exe",
        "searchapp.exe",
        "shellexperiencehost.exe",
        "textinputhost.exe",
    }
)
_SHELL_OVERLAY_CLASSES = frozenset(
    {
        "windows.ui.core.corewindow",
        "xamlexplorerhostislandwindow",
        "toplevelwindowforoverflowxamlisland",
        "shell_inputswitchtoplevelwindow",
    }
)

# Classic Win32 text editor window classes
_CLASSIC_EDIT_EXACT = frozenset(
    {
        "edit",
        "scintilla",
        "tedit",
        "tmemo",
        "thundertextbox",
        "thunderrt6textbox",
        "_wwg",
    }
)
_CLASSIC_EDIT_PREFIXES = ("richedit", "riched")
_TERMINAL_CLASSES = frozenset(
    {
        "consolewindowclass",
        "cascadia_hosting_window_class",
    }
)

# COM GUIDs for Windows UI Automation
_CLSID_CUI_AUTOMATION8 = "{e22ad333-b25f-460c-83d0-0581107395c9}"
_CLSID_CUI_AUTOMATION = "{ff48dba4-60ef-4201-aa87-54103eef594e}"
_IID_IUI_AUTOMATION2 = "{34723aff-0c9d-49d0-9896-7ab52df8cd8a}"
_IID_IUI_AUTOMATION = "{30cbe57d-d9d0-452a-ab13-7ac5ac4825ee}"
_IID_IUI_AUTOMATION_VALUE_PATTERN = "{a94cd8b1-0844-4cd6-9d2d-640537ab39e9}"

# Verified vtable slots (from Windows 11 UIAutomationCore.dll TypeLib)
_VT_RELEASE = 2
# IUIAutomation / IUIAutomation2
_VT_UIA_GET_FOCUSED_ELEMENT = 8
_VT_UIA_GET_FOCUSED_ELEMENT_BUILD_CACHE = 12
_VT_UIA_CREATE_CACHE_REQUEST = 20
_VT_UIA2_PUT_AUTO_SET_FOCUS = 59
_VT_UIA2_PUT_CONNECTION_TIMEOUT = 61
_VT_UIA2_PUT_TRANSACTION_TIMEOUT = 63
# IUIAutomationCacheRequest
_VT_CACHE_ADD_PROPERTY = 3
_VT_CACHE_PUT_TREE_SCOPE = 7
_VT_CACHE_PUT_ELEMENT_MODE = 11
# IUIAutomationElement
_VT_ELEM_GET_CACHED_PROPERTY_VALUE = 12
_VT_ELEM_GET_CURRENT_PATTERN_AS = 14
_VT_ELEM_CACHED_PROCESS_ID = 52
_VT_ELEM_CACHED_CONTROL_TYPE = 53
_VT_ELEM_CACHED_IS_KEYBOARD_FOCUSABLE = 59
_VT_ELEM_CACHED_IS_ENABLED = 60
_VT_ELEM_CACHED_CLASS_NAME = 62
_VT_ELEM_CACHED_IS_PASSWORD = 67
_VT_ELEM_CACHED_FRAMEWORK_ID = 72
# IUIAutomationValuePattern
_VT_VALPAT_CURRENT_IS_READ_ONLY = 5


# ---------------------------------------------------------------------------
# ctypes Win32 & COM structures
# ---------------------------------------------------------------------------


class _GUID(Structure):
    _fields_ = [
        ("Data1", c_ulong),
        ("Data2", c_ushort),
        ("Data3", c_ushort),
        ("Data4", c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, guid_str: str) -> _GUID:
        return cls.from_buffer_copy(uuid.UUID(guid_str).bytes_le)


class _VARIANT_UNION(Union):
    _fields_ = [
        ("lVal", c_long),
        ("boolVal", c_short),
        ("bstrVal", c_void_p),
        ("punkVal", c_void_p),
        ("_pad", c_void_p * 2),
    ]


class _VARIANT(Structure):
    _fields_ = [
        ("vt", c_ushort),
        ("wReserved1", c_ushort),
        ("wReserved2", c_ushort),
        ("wReserved3", c_ushort),
        ("u", _VARIANT_UNION),
    ]


class _GUITHREADINFO(Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


# ---------------------------------------------------------------------------
# Win32 / COM API bindings (initialized once on win32)
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _ole32 = ctypes.WinDLL("ole32", use_last_error=True)
    _oleaut32 = ctypes.WinDLL("oleaut32", use_last_error=True)

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND

    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, c_int]
    _user32.GetClassNameW.restype = c_int

    _user32.GetGUIThreadInfo.argtypes = [wintypes.DWORD, POINTER(_GUITHREADINFO)]
    _user32.GetGUIThreadInfo.restype = wintypes.BOOL

    _user32.GetWindowLongW.argtypes = [wintypes.HWND, c_int]
    _user32.GetWindowLongW.restype = c_long

    _user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    _user32.IsWindowEnabled.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE

    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL

    _ole32.CoInitializeEx.argtypes = [c_void_p, c_ulong]
    _ole32.CoInitializeEx.restype = c_long

    _ole32.CoUninitialize.argtypes = []
    _ole32.CoUninitialize.restype = None

    _ole32.CoCreateInstance.argtypes = [
        POINTER(_GUID),
        c_void_p,
        c_ulong,
        POINTER(_GUID),
        POINTER(c_void_p),
    ]
    _ole32.CoCreateInstance.restype = c_long

    _oleaut32.VariantInit.argtypes = [POINTER(_VARIANT)]
    _oleaut32.VariantInit.restype = None

    _oleaut32.VariantClear.argtypes = [POINTER(_VARIANT)]
    _oleaut32.VariantClear.restype = c_long

    _oleaut32.SysFreeString.argtypes = [c_void_p]
    _oleaut32.SysFreeString.restype = None

    _CLSID_UIA8_G = _GUID.from_str(_CLSID_CUI_AUTOMATION8)
    _CLSID_UIA_G = _GUID.from_str(_CLSID_CUI_AUTOMATION)
    _IID_UIA2_G = _GUID.from_str(_IID_IUI_AUTOMATION2)
    _IID_UIA_G = _GUID.from_str(_IID_IUI_AUTOMATION)
    _IID_VALPAT_G = _GUID.from_str(_IID_IUI_AUTOMATION_VALUE_PATTERN)

    # Pre-built WINFUNCTYPE prototypes (avoids per-call prototype allocation)
    _FN_RELEASE = ctypes.WINFUNCTYPE(c_ulong, c_void_p)
    _FN_PUT_BOOL = ctypes.WINFUNCTYPE(c_long, c_void_p, c_int)
    _FN_PUT_DWORD = ctypes.WINFUNCTYPE(c_long, c_void_p, c_ulong)
    _FN_PUT_INT = ctypes.WINFUNCTYPE(c_long, c_void_p, c_int)
    _FN_GET_INT = ctypes.WINFUNCTYPE(c_long, c_void_p, POINTER(c_int))
    _FN_GET_BSTR = ctypes.WINFUNCTYPE(c_long, c_void_p, POINTER(c_void_p))
    _FN_CREATE_OBJ = ctypes.WINFUNCTYPE(c_long, c_void_p, POINTER(c_void_p))
    _FN_FOCUSED_CACHED = ctypes.WINFUNCTYPE(c_long, c_void_p, c_void_p, POINTER(c_void_p))
    _FN_GET_PROP = ctypes.WINFUNCTYPE(c_long, c_void_p, c_int, POINTER(_VARIANT))
    _FN_GET_PAT_AS = ctypes.WINFUNCTYPE(
        c_long, c_void_p, c_int, POINTER(_GUID), POINTER(c_void_p)
    )
else:  # pragma: no cover - non-Windows fallback
    _user32 = _kernel32 = _ole32 = _oleaut32 = None


def _vt_fn(ptr: c_void_p, slot: int, proto):
    """Look up a COM vtable slot and bind it to a WINFUNCTYPE prototype."""
    vtbl = ctypes.cast(ptr, POINTER(c_void_p))[0]
    fn_addr = ctypes.cast(vtbl, POINTER(c_void_p))[slot]
    return proto(fn_addr)


def _com_release(ptr: c_void_p | None) -> None:
    """Safely call IUnknown::Release on a non-null COM pointer."""
    if not ptr or not ptr.value:
        return
    try:
        _vt_fn(ptr, _VT_RELEASE, _FN_RELEASE)(ptr)
    except Exception:
        pass


def _read_bstr_and_free(bstr_ptr: c_void_p) -> str:
    """Convert a COM BSTR pointer to Python str and free it."""
    if not bstr_ptr.value:
        return ""
    try:
        return ctypes.wstring_at(bstr_ptr.value)
    finally:
        try:
            _oleaut32.SysFreeString(bstr_ptr)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Thread-local UIA client & cache request
# ---------------------------------------------------------------------------


@dataclass
class _UiaFocusInfo:
    process_id: int
    control_type_id: int
    control_type_name: str
    is_keyboard_focusable: bool | None
    is_enabled: bool | None
    is_password: bool | None
    class_name: str
    framework_id: str
    is_value_pattern: bool | None
    value_is_read_only: bool | None
    is_text_pattern: bool | None
    is_text_pattern2: bool | None
    is_text_edit_pattern: bool | None


class _ThreadLocalUiaClient:
    """Per-thread COM IUIAutomation2 + reusable CacheRequest wrapper.

    Each thread owns its own COM initialization state and IUIAutomation pointer,
    avoiding cross-apartment marshaling errors and STA/MTA deadlocks.
    """

    def __init__(self, timeout_ms: int = 200) -> None:
        self._timeout_ms = max(25, int(timeout_ms))
        self._uia: c_void_p | None = None
        self._cache_req: c_void_p | None = None
        self._com_owned = False
        self._init_failed = False

    def _ensure_initialized(self) -> bool:
        if self._uia is not None and self._cache_req is not None:
            return True
        if self._init_failed or sys.platform != "win32":
            return False

        hr = _ole32.CoInitializeEx(None, _COINIT_MULTITHREADED)
        hr_u32 = hr & 0xFFFFFFFF
        if hr >= 0:
            # S_OK or S_FALSE: this call added a COM init reference for this thread.
            self._com_owned = True
        elif hr_u32 == _RPC_E_CHANGED_MODE:
            # Thread already initialized COM (e.g. Qt GUI thread as STA); usable as-is.
            self._com_owned = False
        else:
            logger.debug("CoInitializeEx failed (hr=0x%08x)", hr_u32)
            self._init_failed = True
            return False

        uia = c_void_p()
        is_uia2 = False
        hr = _ole32.CoCreateInstance(
            byref(_CLSID_UIA8_G),
            None,
            _CLSCTX_INPROC_SERVER,
            byref(_IID_UIA2_G),
            byref(uia),
        )
        if hr >= 0 and uia.value:
            is_uia2 = True
        else:
            # Fallback to classic IUIAutomation
            hr = _ole32.CoCreateInstance(
                byref(_CLSID_UIA_G),
                None,
                _CLSCTX_INPROC_SERVER,
                byref(_IID_UIA_G),
                byref(uia),
            )
            if hr < 0 or not uia.value:
                logger.debug("CoCreateInstance(CUIAutomation) failed (hr=0x%08x)", hr & 0xFFFFFFFF)
                self._init_failed = True
                return False

        if is_uia2:
            try:
                # Never auto-focus elements; bound RPC timeouts so hung windows never stall us.
                _vt_fn(uia, _VT_UIA2_PUT_AUTO_SET_FOCUS, _FN_PUT_BOOL)(uia, 0)
                _vt_fn(uia, _VT_UIA2_PUT_CONNECTION_TIMEOUT, _FN_PUT_DWORD)(uia, self._timeout_ms)
                _vt_fn(uia, _VT_UIA2_PUT_TRANSACTION_TIMEOUT, _FN_PUT_DWORD)(uia, self._timeout_ms)
            except Exception:
                logger.debug("Failed configuring IUIAutomation2 timeouts", exc_info=True)

        cache_req = c_void_p()
        hr = _vt_fn(uia, _VT_UIA_CREATE_CACHE_REQUEST, _FN_CREATE_OBJ)(uia, byref(cache_req))
        if hr < 0 or not cache_req.value:
            _com_release(uia)
            self._init_failed = True
            return False

        try:
            # TreeScope_Element = 1, AutomationElementMode_Full = 1
            _vt_fn(cache_req, _VT_CACHE_PUT_TREE_SCOPE, _FN_PUT_INT)(cache_req, 1)
            _vt_fn(cache_req, _VT_CACHE_PUT_ELEMENT_MODE, _FN_PUT_INT)(cache_req, 1)
            add_prop = _vt_fn(cache_req, _VT_CACHE_ADD_PROPERTY, _FN_PUT_INT)
            for prop_id in (
                _UIA_PROCESS_ID_PROP,
                _UIA_CONTROL_TYPE_PROP,
                _UIA_IS_KEYBOARD_FOCUSABLE_PROP,
                _UIA_IS_ENABLED_PROP,
                _UIA_CLASS_NAME_PROP,
                _UIA_IS_PASSWORD_PROP,
                _UIA_FRAMEWORK_ID_PROP,
                _UIA_IS_TEXT_PATTERN_AVAIL_PROP,
                _UIA_IS_VALUE_PATTERN_AVAIL_PROP,
                _UIA_VALUE_IS_READ_ONLY_PROP,
                _UIA_IS_TEXT_PATTERN2_AVAIL_PROP,
                _UIA_IS_TEXT_EDIT_PATTERN_AVAIL_PROP,
            ):
                add_prop(cache_req, prop_id)
        except Exception:
            _com_release(cache_req)
            _com_release(uia)
            self._init_failed = True
            return False

        self._uia = uia
        self._cache_req = cache_req
        return True

    @staticmethod
    def _get_cached_bool_prop(elem: c_void_p, prop_id: int) -> bool | None:
        var = _VARIANT()
        _oleaut32.VariantInit(byref(var))
        try:
            hr = _vt_fn(elem, _VT_ELEM_GET_CACHED_PROPERTY_VALUE, _FN_GET_PROP)(
                elem, prop_id, byref(var)
            )
            if hr >= 0 and var.vt == _VT_BOOL:
                return bool(var.u.boolVal)
            return None
        finally:
            _oleaut32.VariantClear(byref(var))

    @staticmethod
    def _get_value_pattern_readonly(elem: c_void_p) -> bool | None:
        pat = c_void_p()
        hr = _vt_fn(elem, _VT_ELEM_GET_CURRENT_PATTERN_AS, _FN_GET_PAT_AS)(
            elem, _UIA_VALUE_PATTERN_ID, byref(_IID_VALPAT_G), byref(pat)
        )
        if hr < 0 or not pat.value:
            return None
        try:
            ro = c_int()
            hr2 = _vt_fn(pat, _VT_VALPAT_CURRENT_IS_READ_ONLY, _FN_GET_INT)(pat, byref(ro))
            if hr2 >= 0:
                return bool(ro.value)
            return None
        finally:
            _com_release(pat)

    def get_focused_info(self) -> _UiaFocusInfo | None:
        if not self._ensure_initialized():
            return None

        elem = c_void_p()
        hr = _vt_fn(self._uia, _VT_UIA_GET_FOCUSED_ELEMENT_BUILD_CACHE, _FN_FOCUSED_CACHED)(
            self._uia, self._cache_req, byref(elem)
        )
        if hr < 0 or not elem.value:
            return None

        try:
            pid = c_int(0)
            ct = c_int(0)
            kf = c_int(0)
            en = c_int(0)
            pw = c_int(0)

            _vt_fn(elem, _VT_ELEM_CACHED_PROCESS_ID, _FN_GET_INT)(elem, byref(pid))
            _vt_fn(elem, _VT_ELEM_CACHED_CONTROL_TYPE, _FN_GET_INT)(elem, byref(ct))
            hr_kf = _vt_fn(elem, _VT_ELEM_CACHED_IS_KEYBOARD_FOCUSABLE, _FN_GET_INT)(elem, byref(kf))
            hr_en = _vt_fn(elem, _VT_ELEM_CACHED_IS_ENABLED, _FN_GET_INT)(elem, byref(en))
            hr_pw = _vt_fn(elem, _VT_ELEM_CACHED_IS_PASSWORD, _FN_GET_INT)(elem, byref(pw))

            cls_bstr = c_void_p()
            class_name = ""
            if _vt_fn(elem, _VT_ELEM_CACHED_CLASS_NAME, _FN_GET_BSTR)(elem, byref(cls_bstr)) >= 0:
                class_name = _read_bstr_and_free(cls_bstr)

            fw_bstr = c_void_p()
            framework_id = ""
            if _vt_fn(elem, _VT_ELEM_CACHED_FRAMEWORK_ID, _FN_GET_BSTR)(elem, byref(fw_bstr)) >= 0:
                framework_id = _read_bstr_and_free(fw_bstr)

            is_val = self._get_cached_bool_prop(elem, _UIA_IS_VALUE_PATTERN_AVAIL_PROP)
            val_ro = self._get_cached_bool_prop(elem, _UIA_VALUE_IS_READ_ONLY_PROP)
            is_txt = self._get_cached_bool_prop(elem, _UIA_IS_TEXT_PATTERN_AVAIL_PROP)
            is_txt2 = self._get_cached_bool_prop(elem, _UIA_IS_TEXT_PATTERN2_AVAIL_PROP)
            is_txt_edit = self._get_cached_bool_prop(elem, _UIA_IS_TEXT_EDIT_PATTERN_AVAIL_PROP)

            # Some providers expose ValuePattern without populating ValueIsReadOnly property directly.
            if is_val is True and val_ro is None:
                val_ro = self._get_value_pattern_readonly(elem)

            ct_id = int(ct.value)
            ct_name = _UIA_CONTROL_TYPE_NAMES.get(ct_id, f"ControlType({ct_id})")

            return _UiaFocusInfo(
                process_id=int(pid.value),
                control_type_id=ct_id,
                control_type_name=ct_name,
                is_keyboard_focusable=bool(kf.value) if hr_kf >= 0 else None,
                is_enabled=bool(en.value) if hr_en >= 0 else None,
                is_password=bool(pw.value) if hr_pw >= 0 else None,
                class_name=class_name,
                framework_id=framework_id,
                is_value_pattern=is_val,
                value_is_read_only=val_ro,
                is_text_pattern=is_txt,
                is_text_pattern2=is_txt2,
                is_text_edit_pattern=is_txt_edit,
            )
        except Exception:
            logger.debug("Error reading UIA focused element properties", exc_info=True)
            return None
        finally:
            _com_release(elem)

    def close(self) -> None:
        if self._cache_req is not None:
            _com_release(self._cache_req)
            self._cache_req = None
        if self._uia is not None:
            _com_release(self._uia)
            self._uia = None
        if self._com_owned:
            self._com_owned = False
            try:
                if _ole32 is not None:
                    _ole32.CoUninitialize()
            except Exception:
                pass

    def __del__(self) -> None:  # pragma: no cover - best-effort thread cleanup
        try:
            self.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Win32 helper utilities
# ---------------------------------------------------------------------------


def _get_window_class(hwnd: int) -> str:
    if not hwnd or _user32 is None:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    length = _user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
    return buf.value[:length] if length > 0 else ""


def _is_classic_edit_class(class_name: str) -> bool:
    low = class_name.strip().lower()
    if not low:
        return False
    if low in _CLASSIC_EDIT_EXACT:
        return True
    return any(low.startswith(prefix) for prefix in _CLASSIC_EDIT_PREFIXES)


def _is_terminal_class(class_name: str) -> bool:
    return class_name.strip().lower() in _TERMINAL_CLASSES


def _check_classic_edit_flags(hwnd: int, class_name: str) -> tuple[bool, str]:
    """Check Win32 style flags on classic Edit/RichEdit controls."""
    if not hwnd or _user32 is None:
        return True, "win32_edit_class"
    if not _user32.IsWindowEnabled(wintypes.HWND(hwnd)):
        return False, "win32_disabled"
    low = class_name.strip().lower()
    if low == "edit" or any(low.startswith(p) for p in _CLASSIC_EDIT_PREFIXES):
        style = _user32.GetWindowLongW(wintypes.HWND(hwnd), _GWL_STYLE)
        if style & _ES_PASSWORD:
            return False, "win32_password_field"
        if style & _ES_READONLY:
            return False, "win32_edit_readonly"
    return True, "win32_edit_class"


# ---------------------------------------------------------------------------
# InputFocusGuard
# ---------------------------------------------------------------------------


class InputFocusGuard:
    """Thread-safe detector for whether Windows keyboard focus is inside a text input."""

    def __init__(self, uia_timeout_ms: int = 200) -> None:
        self._uia_timeout_ms = max(25, int(uia_timeout_ms))
        self._tls = threading.local()
        self._pid_cache: dict[int, str] = {}
        self._pid_cache_lock = threading.Lock()

    def _get_uia_client(self) -> _ThreadLocalUiaClient:
        client = getattr(self._tls, "uia_client", None)
        if client is None:
            client = _ThreadLocalUiaClient(timeout_ms=self._uia_timeout_ms)
            self._tls.uia_client = client
        return client

    def _get_process_name(self, pid: int) -> str:
        if pid <= 0 or _kernel32 is None:
            return ""
        with self._pid_cache_lock:
            cached = self._pid_cache.get(pid)
            if cached is not None:
                return cached

        name = ""
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if handle:
            try:
                buf_len = wintypes.DWORD(512)
                buf = ctypes.create_unicode_buffer(buf_len.value)
                if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, byref(buf_len)):
                    name = os.path.basename(buf.value)
            finally:
                _kernel32.CloseHandle(handle)

        with self._pid_cache_lock:
            if len(self._pid_cache) > 256:
                self._pid_cache.clear()
            if name:
                self._pid_cache[pid] = name
        return name

    def is_text_input_focused(self) -> FocusCheckResult:
        """Return whether the current Windows focus is inside an editable text input box.

        Fast (~0.2-3 ms typical, <25 ms), thread-safe, never steals focus, and
        gracefully handles elevated, UWP, Electron/Chromium, and shell windows.
        """
        if sys.platform != "win32" or _user32 is None:
            return FocusCheckResult(
                is_input_box=True,
                reason="non_windows_fallback",
                app_name="",
                control_type="Unknown",
            )

        try:
            return self._check_windows_focus()
        except Exception as exc:
            logger.debug("InputFocusGuard unexpected error: %s", exc, exc_info=True)
            return FocusCheckResult(
                is_input_box=False,
                reason=f"check_error:{type(exc).__name__}",
                app_name="",
                control_type="Unknown",
            )

    def _check_windows_focus(self) -> FocusCheckResult:
        fg_hwnd = int(_user32.GetForegroundWindow() or 0)
        if not fg_hwnd:
            return FocusCheckResult(
                is_input_box=False,
                reason="no_foreground_window",
                app_name="",
                control_type="None",
            )

        fg_pid_dw = wintypes.DWORD(0)
        fg_tid = int(_user32.GetWindowThreadProcessId(wintypes.HWND(fg_hwnd), byref(fg_pid_dw)) or 0)
        fg_pid = int(fg_pid_dw.value)
        fg_class = _get_window_class(fg_hwnd)
        fg_class_low = fg_class.lower()
        app_name = self._get_process_name(fg_pid)
        app_low = app_name.lower()

        # 1. Explicit non-input rejects: Desktop, Taskbar, Lock screen.
        if fg_class_low in _DESKTOP_CLASSES:
            return FocusCheckResult(
                is_input_box=False,
                reason="desktop_window",
                app_name=app_name,
                control_type=fg_class,
            )
        if fg_class_low in _TASKBAR_CLASSES:
            return FocusCheckResult(
                is_input_box=False,
                reason="taskbar_window",
                app_name=app_name,
                control_type=fg_class,
            )
        if app_low in _LOCK_APPS:
            return FocusCheckResult(
                is_input_box=False,
                reason="lock_screen",
                app_name=app_name,
                control_type=fg_class,
            )

        is_shell_overlay = (app_low in _SHELL_OVERLAY_APPS) or (
            fg_class_low in _SHELL_OVERLAY_CLASSES
        )

        # 2. Win32 GetGUIThreadInfo: focused child HWND, caret presence, and class inspection.
        hwnd_focus = 0
        hwnd_caret = 0
        caret_blinking = False
        focus_class = ""
        if fg_tid:
            gui_info = _GUITHREADINFO()
            gui_info.cbSize = ctypes.sizeof(_GUITHREADINFO)
            if _user32.GetGUIThreadInfo(fg_tid, byref(gui_info)):
                hwnd_focus = int(gui_info.hwndFocus or 0)
                hwnd_caret = int(gui_info.hwndCaret or 0)
                caret_blinking = bool(gui_info.flags & _GUI_CARETBLINKING)
                if hwnd_focus:
                    focus_class = _get_window_class(hwnd_focus)

        win32_has_caret = (hwnd_caret != 0) or caret_blinking

        # Fast-path for classic Win32 Edit / RichEdit / Scintilla controls (non-overlay).
        if not is_shell_overlay and focus_class and _is_classic_edit_class(focus_class):
            ok, reason = _check_classic_edit_flags(hwnd_focus, focus_class)
            return FocusCheckResult(
                is_input_box=ok,
                reason=reason,
                app_name=app_name,
                control_type=focus_class,
            )

        # 3. Windows UI Automation (handles Electron/Chromium, VS Code, Antigravity,
        #    WeChat, Win11 Notepad, Windows Terminal, Start/Search boxes, Office, Qt).
        uia_info = self._get_uia_client().get_focused_info()
        if uia_info is not None:
            if not app_name and uia_info.process_id > 0:
                app_name = self._get_process_name(uia_info.process_id)
                app_low = app_name.lower()
                if app_low in _LOCK_APPS:
                    return FocusCheckResult(
                        is_input_box=False,
                        reason="lock_screen",
                        app_name=app_name,
                        control_type=uia_info.control_type_name,
                    )

            return self._evaluate_uia(
                uia_info=uia_info,
                app_name=app_name,
                fg_class=fg_class,
                focus_class=focus_class,
                win32_has_caret=win32_has_caret,
                is_shell_overlay=is_shell_overlay,
            )

        # 4. Fallback when UIA is unavailable (e.g. elevated/Admin window under UIPI).
        if is_shell_overlay:
            return FocusCheckResult(
                is_input_box=False,
                reason="shell_overlay_no_edit",
                app_name=app_name,
                control_type=focus_class or fg_class,
            )

        if _is_terminal_class(fg_class) or _is_terminal_class(focus_class):
            return FocusCheckResult(
                is_input_box=True,
                reason="win32_terminal_fallback",
                app_name=app_name,
                control_type=focus_class or fg_class,
            )

        if win32_has_caret:
            return FocusCheckResult(
                is_input_box=True,
                reason="win32_caret_fallback",
                app_name=app_name,
                control_type=focus_class or fg_class,
            )

        return FocusCheckResult(
            is_input_box=False,
            reason="uia_unavailable_no_caret",
            app_name=app_name,
            control_type=focus_class or fg_class,
        )

    @staticmethod
    def _evaluate_uia(
        uia_info: _UiaFocusInfo,
        app_name: str,
        fg_class: str,
        focus_class: str,
        win32_has_caret: bool,
        is_shell_overlay: bool,
    ) -> FocusCheckResult:
        ct = uia_info.control_type_id
        ct_name = uia_info.control_type_name

        # Universal disqualifiers
        if uia_info.is_enabled is False:
            return FocusCheckResult(False, "uia_disabled", app_name, ct_name)
        if uia_info.is_password is True:
            return FocusCheckResult(False, "uia_password_field", app_name, ct_name)
        if uia_info.is_keyboard_focusable is False:
            return FocusCheckResult(False, "uia_not_keyboard_focusable", app_name, ct_name)
        if ct in _UIA_EXPLICIT_NON_INPUT_CTS:
            return FocusCheckResult(False, "uia_non_input_control", app_name, ct_name)

        # Start / Search / Shell overlays: strictly require an editable Edit/Document control.
        if is_shell_overlay:
            if ct == _UIA_CT_EDIT and uia_info.value_is_read_only is not True:
                return FocusCheckResult(True, "uia_shell_edit", app_name, ct_name)
            if (
                ct == _UIA_CT_DOCUMENT
                and uia_info.value_is_read_only is not True
                and (uia_info.is_text_edit_pattern is True or uia_info.value_is_read_only is False)
            ):
                return FocusCheckResult(True, "uia_shell_document_edit", app_name, ct_name)
            return FocusCheckResult(False, "shell_overlay_no_edit", app_name, ct_name)

        # 1) Edit (50004): text boxes, search bars, VS Code/Antigravity/Chrome inputs, WeChat edit
        if ct == _UIA_CT_EDIT:
            if uia_info.value_is_read_only is True:
                return FocusCheckResult(False, "uia_edit_readonly", app_name, ct_name)
            return FocusCheckResult(True, "uia_edit", app_name, ct_name)

        # 2) ComboBox (50003): only text-editable combo boxes (e.g. ARIA contenteditable
        #    comboboxes like Antigravity/Chromium search inputs with TextPattern or caret;
        #    reject dropdown-only selectors such as Qt QComboBox(editable=False) / HTML <select>).
        if ct == _UIA_CT_COMBOBOX:
            if uia_info.value_is_read_only is True:
                return FocusCheckResult(False, "uia_combobox_readonly", app_name, ct_name)
            if (
                uia_info.is_text_edit_pattern is True
                or uia_info.is_text_pattern is True
                or uia_info.is_text_pattern2 is True
                or win32_has_caret
            ):
                return FocusCheckResult(True, "uia_combobox_editable", app_name, ct_name)
            return FocusCheckResult(False, "uia_combobox_not_editable", app_name, ct_name)

        # 3) Document (50030): Notepad, Word, Terminal, contenteditable vs read-only browser page
        if ct == _UIA_CT_DOCUMENT:
            # Read-only browser pages (Chrome/Edge/Electron) expose ValueIsReadOnly=True.
            if uia_info.value_is_read_only is True:
                return FocusCheckResult(False, "uia_document_readonly", app_name, ct_name)
            if uia_info.is_text_edit_pattern is True:
                return FocusCheckResult(True, "uia_document_text_edit", app_name, ct_name)
            if uia_info.value_is_read_only is False:
                return FocusCheckResult(True, "uia_document_writable", app_name, ct_name)
            if win32_has_caret:
                return FocusCheckResult(True, "uia_document_caret", app_name, ct_name)
            if uia_info.is_text_pattern is True or uia_info.is_text_pattern2 is True:
                # Chromium read-only web documents that omit ValuePattern shouldn't trigger unless
                # they are terminal/editor surfaces; accept Document with TextPattern when not readonly.
                return FocusCheckResult(True, "uia_document_text_pattern", app_name, ct_name)
            return FocusCheckResult(False, "uia_document_not_editable", app_name, ct_name)

        # 4) Custom / Pane / Group / Window controls (e.g. DirectUI, Qt, Electron custom editors,
        #    Windows Terminal TermControl)
        if uia_info.is_text_edit_pattern is True and uia_info.value_is_read_only is not True:
            return FocusCheckResult(True, "uia_text_edit_pattern", app_name, ct_name)

        if (
            uia_info.is_value_pattern is True
            and uia_info.value_is_read_only is False
            and (uia_info.is_text_pattern is True or win32_has_caret)
        ):
            return FocusCheckResult(True, "uia_editable_pattern", app_name, ct_name)

        if win32_has_caret and uia_info.value_is_read_only is not True:
            return FocusCheckResult(True, "win32_caret_active", app_name, ct_name)

        if _is_terminal_class(fg_class) or _is_terminal_class(focus_class):
            return FocusCheckResult(True, "win32_terminal_window", app_name, ct_name)

        return FocusCheckResult(False, "uia_not_input_control", app_name, ct_name)
