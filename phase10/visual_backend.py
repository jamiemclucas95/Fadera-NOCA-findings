"""Real Windows UI Automation read-only backend & compact ``read_daw()`` helper.

Design guarantees:
- Stdlib-only: uses only ``ctypes``, ``contextlib``, ``dataclasses``,
  ``ntpath``, ``sys``, and ``time``.
- Zero side effects on import: no Win32, COM, or UI Automation calls run at
  module import time or in offline unit tests.
- Strictly read-only: uses only ``IUIAutomation`` read properties and
  ``IUIAutomationTreeWalker`` navigation. Never changes focus, never invokes
  controls, never writes values, never captures screenshots or pixel buffers,
  and never makes network calls.
- DAW allowlist barrier: filters foreground and top-level windows strictly by
  verified Ableton Live and FL Studio process executable names (excluding
  helper/indexer/crash-reporter executables) BEFORE reading any window title
  or UI Automation element. Unrelated apps (including Fadera itself, browsers,
  chat apps, editors, terminals, and password managers) are never read.
- Background-visible support: ``read_daw()`` works even when Fadera or another
  window is in the foreground and Ableton Live or FL Studio is visible behind it.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
from dataclasses import dataclass
import ntpath
import sys
import time
from typing import Any, Callable, Iterator

try:
    from . import visual_read as vr
except ImportError:
    import visual_read as vr


# ---------------------------------------------------------------------------
# Official Windows SDK constants & verified COM vtable layout
# (Verified against Windows SDK 10.0.26100.0\um\UIAutomationClient.h)
# ---------------------------------------------------------------------------

CLSID_CUIAUTOMATION_STR = "ff48dba4-60ef-4201-aa87-54103eef594e"
IID_IUIAUTOMATION_STR = "30cbe57d-d9d0-452a-ab13-7ac5ac4825ee"

S_OK = 0
S_FALSE = 1
COINIT_APARTMENTTHREADED = 0x2
CLSCTX_INPROC_SERVER = 0x1
RPC_E_CHANGED_MODE = 0x80010106
RPC_E_CHANGED_MODE_SIGNED = -0x7FFEFEDA  # -2147417850
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_CLOAKED = 14

# Read-only vtable slot indices (zero write/focus/invoke slots referenced).
UI_AUTOMATION_VTBL = {
    "QueryInterface": 0,
    "AddRef": 1,
    "Release": 2,
    "ElementFromHandle": 6,
    "GetFocusedElement": 8,
    "get_ControlViewWalker": 14,
    "get_RawViewWalker": 16,
    "CreateTrueCondition": 21,
}

ELEMENT_VTBL = {
    "QueryInterface": 0,
    "AddRef": 1,
    "Release": 2,
    "FindAll": 6,
    "get_CurrentProcessId": 20,
    "get_CurrentControlType": 21,
    "get_CurrentName": 23,
    "get_CurrentHasKeyboardFocus": 26,
    "get_CurrentIsEnabled": 28,
    "get_CurrentClassName": 30,
    "get_CurrentNativeWindowHandle": 36,
    "get_CurrentIsOffscreen": 38,
    "get_CurrentBoundingRectangle": 43,
}

TREE_WALKER_VTBL = {
    "QueryInterface": 0,
    "AddRef": 1,
    "Release": 2,
    "GetParentElement": 3,
    "GetFirstChildElement": 4,
    "GetNextSiblingElement": 6,
}

ELEMENT_ARRAY_VTBL = {
    "QueryInterface": 0,
    "AddRef": 1,
    "Release": 2,
    "get_Length": 3,
    "GetElement": 4,
}

# Standard UIA ControlTypeId -> role string recognized by visual_read.py
UIA_CONTROL_TYPES: dict[int, str] = {
    50000: "button",
    50001: "control",
    50002: "checkbox",
    50003: "combobox",
    50004: "text",
    50005: "hyperlink",
    50006: "image",
    50007: "listitem",
    50008: "list",
    50009: "menu",
    50010: "toolbar",
    50011: "menuitem",
    50012: "progressbar",
    50013: "radiobutton",
    50014: "scrollbar",
    50015: "slider",
    50016: "spinner",
    50017: "statusbar",
    50018: "tab",
    50019: "tabitem",
    50020: "text",
    50021: "toolbar",
    50022: "tooltip",
    50023: "tree",
    50024: "treeitem",
    50025: "group",
    50026: "group",
    50027: "slider",
    50028: "list",
    50029: "listitem",
    50030: "pane",
    50031: "splitbutton",
    50032: "window",
    50033: "pane",
    50034: "group",
    50035: "label",
    50036: "list",
    50037: "label",
    50038: "separator",
    50039: "group",
    50040: "toolbar",
}


class GUID(ctypes.Structure):
    """Windows COM GUID structure with pure-Python string parser."""

    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, text: str) -> GUID:
        clean = text.strip().strip("{}").replace("-", "")
        if len(clean) != 32:
            raise ValueError(f"Invalid GUID string: {text!r}")
        raw = bytes.fromhex(clean)
        data1 = int.from_bytes(raw[0:4], "big")
        data2 = int.from_bytes(raw[4:6], "big")
        data3 = int.from_bytes(raw[6:8], "big")
        data4 = (ctypes.c_ubyte * 8).from_buffer_copy(raw[8:16])
        return cls(data1, data2, data3, data4)

    def to_string(self) -> str:
        tail = bytes(self.Data4).hex()
        return (
            f"{self.Data1:08x}-{self.Data2:04x}-{self.Data3:04x}-"
            f"{tail[0:4]}-{tail[4:16]}"
        )


CLSID_CUIAUTOMATION = GUID.from_string(CLSID_CUIAUTOMATION_STR)
IID_IUIAUTOMATION = GUID.from_string(IID_IUIAUTOMATION_STR)


@dataclass(frozen=True)
class WindowRef:
    """Minimal identity reference for a top-level or foreground window.

    ``exe_path`` is used only internally for DAW allowlist checks and is never
    included in output strings.
    """

    hwnd: int
    pid: int
    exe_name: str
    exe_path: str = ""
    class_name: str = ""
    visible: bool = True
    minimized: bool = False
    cloaked: bool = False
    title: str = ""

    def to_window_meta(self, *, title: str = "") -> vr.WindowMeta:
        return vr.WindowMeta(
            hwnd=self.hwnd,
            pid=self.pid,
            exe_name=self.exe_name,
            class_name=self.class_name,
            title=title,
            exe_path="",
        )


def _exe_basename(path_or_name: str) -> str:
    if not isinstance(path_or_name, str):
        return ""
    cleaned = path_or_name.strip()
    if not cleaned:
        return ""
    return ntpath.basename(cleaned.replace("/", "\\")).strip()


def _normalize_host(host: str | None) -> tuple[str | None, bool]:
    """Return ``(normalized_host, valid)``. ``None``/``'auto'`` allows either DAW."""
    if host is None:
        return None, True
    if not isinstance(host, str):
        return None, False
    key = host.strip().casefold().replace("-", "_")
    if not key or key == "auto":
        return None, True
    if key in ("ableton", "ableton_live", "ableton live", "live"):
        return "ableton", True
    if key in ("fl", "fl_studio", "fl studio", "fl64"):
        return "fl", True
    return None, False


def is_changed_mode_hr(hr: int) -> bool:
    """True when ``CoInitializeEx`` reports ``RPC_E_CHANGED_MODE``."""
    return (hr & 0xFFFFFFFF) == RPC_E_CHANGED_MODE


def _should_uninitialize_com(hr: int) -> bool:
    return hr in (S_OK, S_FALSE)


def _is_ref_eligible(ref: Any, *, host_filter: str | None, require_main_class: bool) -> str | None:
    """Verify a ``WindowRef`` or ``WindowMeta`` passes visibility + DAW allowlist."""
    if ref is None:
        return None
    if getattr(ref, "visible", True) is False:
        return None
    if getattr(ref, "minimized", False) is True:
        return None
    if getattr(ref, "cloaked", False) is True:
        return None

    meta = ref.to_window_meta() if isinstance(ref, WindowRef) else ref
    matched = vr.match_daw_host(meta, require_main_class=require_main_class)
    if matched is None:
        return None
    if host_filter is not None and matched != host_filter:
        return None
    return matched


def _is_daw_main_window(ref: WindowRef, matched_host: str) -> bool:
    cls_low = (ref.class_name or "").strip().casefold()
    if matched_host == "fl":
        return cls_low == "tfruityloopsmainform"
    if cls_low in ("#32770", "tdialog") or cls_low.startswith("juce_"):
        return False
    return True


def _require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("WindowsUIABackend requires Windows (win32).")


def _win_func_type(restype: Any, *argtypes: Any) -> Any:
    return ctypes.WINFUNCTYPE(restype, *argtypes)


def _com_method(com_ptr: ctypes.c_void_p, slot: int, restype: Any, *argtypes: Any) -> Callable[..., Any]:
    if not com_ptr or not com_ptr.value:
        raise ValueError("Null COM pointer")
    vtbl_ptr = ctypes.cast(com_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn_addr = vtbl_ptr[slot]
    if not fn_addr:
        raise ValueError(f"Null COM vtable slot {slot}")
    proto = _win_func_type(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(com_ptr: ctypes.c_void_p | None) -> None:
    if com_ptr is not None and getattr(com_ptr, "value", None):
        try:
            release = _com_method(com_ptr, 2, ctypes.c_ulong)
            release(com_ptr)
        except Exception:
            pass


def _read_bstr_prop(oleaut32: Any, elem_ptr: ctypes.c_void_p, slot: int) -> str:
    bstr = ctypes.c_void_p()
    getter = _com_method(elem_ptr, slot, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p))
    hr = getter(elem_ptr, ctypes.byref(bstr))
    if hr != S_OK or not bstr.value:
        return ""
    try:
        return ctypes.wstring_at(bstr.value)
    finally:
        oleaut32.SysFreeString(bstr)


def _read_int_prop(elem_ptr: ctypes.c_void_p, slot: int) -> int:
    val = ctypes.c_int(0)
    getter = _com_method(elem_ptr, slot, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
    hr = getter(elem_ptr, ctypes.byref(val))
    return int(val.value) if hr == S_OK else 0


def _read_bool_prop(elem_ptr: ctypes.c_void_p, slot: int) -> bool:
    val = ctypes.c_int(0)
    getter = _com_method(elem_ptr, slot, ctypes.c_long, ctypes.POINTER(ctypes.c_int))
    hr = getter(elem_ptr, ctypes.byref(val))
    return bool(val.value) if hr == S_OK else False


@contextmanager
def _com_uia_session() -> Iterator[tuple[ctypes.c_void_p, Any]]:
    """Initialize COM apartment, create ``IUIAutomation``, and release cleanly."""
    _require_windows()
    ole32 = ctypes.windll.ole32
    oleaut32 = ctypes.windll.oleaut32
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    oleaut32.SysFreeString.restype = None
    oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]

    hr = int(ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED))
    should_uninit = _should_uninitialize_com(hr)
    if not should_uninit and not is_changed_mode_hr(hr):
        raise RuntimeError(f"CoInitializeEx failed with HRESULT 0x{hr & 0xFFFFFFFF:08x}")

    uia = ctypes.c_void_p()
    try:
        clsid = CLSID_CUIAUTOMATION
        iid = IID_IUIAUTOMATION
        hr_create = int(
            ole32.CoCreateInstance(
                ctypes.byref(clsid),
                None,
                CLSCTX_INPROC_SERVER,
                ctypes.byref(iid),
                ctypes.byref(uia),
            )
        )
        if hr_create != S_OK or not uia.value:
            raise RuntimeError(f"CoCreateInstance(CUIAutomation) failed: 0x{hr_create & 0xFFFFFFFF:08x}")
        yield uia, oleaut32
    finally:
        _com_release(uia)
        if should_uninit:
            ole32.CoUninitialize()


class WindowsUIABackend:
    """Real Win32 + Windows UI Automation (COM) read-only backend.

    Implements both low-level read-only methods (``get_foreground_window``,
    ``list_top_level_windows``, ``get_focused_element``, ``element_from_handle``,
    ``list_child_elements``) and the full ``visual_read.UIABackend`` protocol
    (``read_window_title``, ``read_focused_dialog``, ``list_plugin_windows``,
    ``read_window_tree``).
    """

    def __init__(self) -> None:
        self._dwm_checked = False
        self._dwm_attr: Any = None

    def _is_window_cloaked(self, hwnd: int) -> bool:
        if not self._dwm_checked:
            self._dwm_checked = True
            try:
                dwmapi = ctypes.windll.dwmapi
                self._dwm_attr = dwmapi.DwmGetWindowAttribute
            except Exception:
                self._dwm_attr = None
        if self._dwm_attr is None:
            return False
        from ctypes import wintypes

        cloaked = ctypes.c_int(0)
        try:
            hr = int(
                self._dwm_attr(
                    wintypes.HWND(hwnd),
                    ctypes.c_uint32(DWMWA_CLOAKED),
                    ctypes.byref(cloaked),
                    ctypes.sizeof(cloaked),
                )
            )
            return hr == S_OK and cloaked.value != 0
        except Exception:
            return False

    def _query_process_exe_path(self, pid: int) -> str:
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return ""
        try:
            buf_len = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(buf_len.value)
            ok = kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len))
            return buf.value if ok else ""
        finally:
            kernel32.CloseHandle(handle)

    def _inspect_hwnd_meta(self, hwnd: int) -> WindowRef | None:
        """Read ONLY hwnd/pid/exe_path/class_name/visibility (never window title)."""
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        if not hwnd:
            return None
        pid_val = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid_val))
        pid = int(pid_val.value)
        if pid <= 0:
            return None

        exe_path = self._query_process_exe_path(pid)
        if not exe_path:
            return None

        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(wintypes.HWND(hwnd), cls_buf, 256)
        visible = bool(user32.IsWindowVisible(wintypes.HWND(hwnd)))
        minimized = bool(user32.IsIconic(wintypes.HWND(hwnd)))
        cloaked = self._is_window_cloaked(hwnd) if visible else False

        return WindowRef(
            hwnd=int(hwnd),
            pid=pid,
            exe_name=_exe_basename(exe_path),
            exe_path=exe_path,
            class_name=cls_buf.value,
            visible=visible,
            minimized=minimized,
            cloaked=cloaked,
            title="",
        )

    def get_foreground_window(self) -> WindowRef | None:
        _require_windows()
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow())
        if not hwnd:
            return None
        return self._inspect_hwnd_meta(hwnd)

    def list_top_level_windows(self, host: str | None = None) -> list[WindowRef]:
        """Enumerate visible, non-cloaked, non-minimized verified DAW windows ONLY."""
        _require_windows()
        from ctypes import wintypes

        host_filter, valid = _normalize_host(host)
        if not valid:
            return []

        user32 = ctypes.windll.user32
        results: list[WindowRef] = []
        enum_proc_type = _win_func_type(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def _callback(hwnd_val: int, _lparam: int) -> bool:
            try:
                hwnd = int(hwnd_val)
                if not user32.IsWindowVisible(wintypes.HWND(hwnd)):
                    return True
                if user32.IsIconic(wintypes.HWND(hwnd)):
                    return True
                ref = self._inspect_hwnd_meta(hwnd)
                if _is_ref_eligible(ref, host_filter=host_filter, require_main_class=False) is None:
                    return True
                assert ref is not None
                results.append(ref)
            except Exception:
                return True
            return True

        cb = enum_proc_type(_callback)
        user32.EnumWindows(cb, 0)
        return results

    def read_window_title(self, meta: WindowRef | vr.WindowMeta) -> str:
        """Read window caption ONLY after verifying ``meta`` belongs to an allowlisted DAW."""
        _require_windows()
        if _is_ref_eligible(meta, host_filter=None, require_main_class=False) is None:
            return ""
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        length = int(user32.GetWindowTextLengthW(wintypes.HWND(meta.hwnd)))
        if length <= 0:
            return ""
        length = min(length, 512)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(wintypes.HWND(meta.hwnd), buf, length + 1)
        return buf.value

    def _is_verified_daw_pid(self, pid: int) -> bool:
        if pid <= 0:
            return False
        exe_path = self._query_process_exe_path(pid)
        return bool(exe_path) and (vr.is_ableton_exe(exe_path) or vr.is_fl_exe(exe_path))

    def _snapshot_element(
        self,
        oleaut32: Any,
        elem_ptr: ctypes.c_void_p,
        *,
        allowed_pid: int | None = None,
    ) -> vr.UIANode | None:
        pid = _read_int_prop(elem_ptr, ELEMENT_VTBL["get_CurrentProcessId"])
        if allowed_pid is not None and pid != allowed_pid:
            return None
        if allowed_pid is None and not self._is_verified_daw_pid(pid):
            return None

        ctrl_type = _read_int_prop(elem_ptr, ELEMENT_VTBL["get_CurrentControlType"])
        role = UIA_CONTROL_TYPES.get(ctrl_type, "group")
        name = _read_bstr_prop(oleaut32, elem_ptr, ELEMENT_VTBL["get_CurrentName"])
        cls_name = _read_bstr_prop(oleaut32, elem_ptr, ELEMENT_VTBL["get_CurrentClassName"])
        enabled = _read_bool_prop(elem_ptr, ELEMENT_VTBL["get_CurrentIsEnabled"])
        focused = _read_bool_prop(elem_ptr, ELEMENT_VTBL["get_CurrentHasKeyboardFocus"])
        return vr.UIANode(
            role=role,
            name=name,
            class_name=cls_name,
            pid=pid,
            enabled=enabled,
            focused=focused,
        )

    def get_focused_element(self, *, allowed_pid: int | None = None) -> vr.UIANode | None:
        """Read focused UIA element ONLY if its PID is an allowlisted DAW."""
        _require_windows()
        with _com_uia_session() as (uia, oleaut32):
            elem = ctypes.c_void_p()
            get_focused = _com_method(
                uia,
                UI_AUTOMATION_VTBL["GetFocusedElement"],
                ctypes.c_long,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = get_focused(uia, ctypes.byref(elem))
            if hr != S_OK or not elem.value:
                return None
            try:
                return self._snapshot_element(oleaut32, elem, allowed_pid=allowed_pid)
            finally:
                _com_release(elem)

    def element_from_handle(self, hwnd: int) -> vr.UIANode | None:
        """Read top-level UIA element ONLY if ``hwnd`` belongs to a verified DAW process."""
        _require_windows()
        ref = self._inspect_hwnd_meta(hwnd)
        if _is_ref_eligible(ref, host_filter=None, require_main_class=False) is None:
            return None
        assert ref is not None
        from ctypes import wintypes

        with _com_uia_session() as (uia, oleaut32):
            elem = ctypes.c_void_p()
            from_hwnd = _com_method(
                uia,
                UI_AUTOMATION_VTBL["ElementFromHandle"],
                ctypes.c_long,
                wintypes.HWND,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = from_hwnd(uia, wintypes.HWND(hwnd), ctypes.byref(elem))
            if hr != S_OK or not elem.value:
                return None
            try:
                return self._snapshot_element(oleaut32, elem, allowed_pid=ref.pid)
            finally:
                _com_release(elem)

    def list_child_elements(
        self,
        hwnd: int,
        *,
        max_nodes: int = 250,
        max_depth: int = 6,
        deadline: float | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> vr.UIANode | None:
        """Walk UIA subtree under a verified DAW ``hwnd`` with strict node/depth/time bounds."""
        _require_windows()
        ref = self._inspect_hwnd_meta(hwnd)
        if _is_ref_eligible(ref, host_filter=None, require_main_class=False) is None:
            return None
        assert ref is not None
        from ctypes import wintypes

        eff_deadline = deadline if deadline is not None else (clock() + 1.0)
        with _com_uia_session() as (uia, oleaut32):
            root_ptr = ctypes.c_void_p()
            from_hwnd = _com_method(
                uia,
                UI_AUTOMATION_VTBL["ElementFromHandle"],
                ctypes.c_long,
                wintypes.HWND,
                ctypes.POINTER(ctypes.c_void_p),
            )
            hr = from_hwnd(uia, wintypes.HWND(hwnd), ctypes.byref(root_ptr))
            if hr != S_OK or not root_ptr.value:
                return None

            walker_ptr = ctypes.c_void_p()
            try:
                get_walker = _com_method(
                    uia,
                    UI_AUTOMATION_VTBL["get_ControlViewWalker"],
                    ctypes.c_long,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr_w = get_walker(uia, ctypes.byref(walker_ptr))
                if hr_w != S_OK or not walker_ptr.value:
                    return self._snapshot_element(oleaut32, root_ptr, allowed_pid=ref.pid)

                get_first = _com_method(
                    walker_ptr,
                    TREE_WALKER_VTBL["GetFirstChildElement"],
                    ctypes.c_long,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                get_next = _com_method(
                    walker_ptr,
                    TREE_WALKER_VTBL["GetNextSiblingElement"],
                    ctypes.c_long,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                )

                visited = [0]

                def _walk(elem_ptr: ctypes.c_void_p, depth: int) -> vr.UIANode | None:
                    if visited[0] >= max_nodes or clock() >= eff_deadline:
                        return None
                    snap = self._snapshot_element(oleaut32, elem_ptr, allowed_pid=ref.pid)
                    if snap is None:
                        return None
                    visited[0] += 1
                    if depth >= max_depth or visited[0] >= max_nodes or clock() >= eff_deadline:
                        return snap

                    children: list[vr.UIANode] = []
                    child_ptr = ctypes.c_void_p()
                    if get_first(walker_ptr, elem_ptr, ctypes.byref(child_ptr)) == S_OK and child_ptr.value:
                        cur = child_ptr
                        while cur.value and visited[0] < max_nodes and clock() < eff_deadline:
                            nxt = ctypes.c_void_p()
                            hr_n = -1
                            try:
                                cnode = _walk(cur, depth + 1)
                                if cnode is not None:
                                    children.append(cnode)
                                hr_n = get_next(walker_ptr, cur, ctypes.byref(nxt))
                            finally:
                                _com_release(cur)
                            if hr_n != S_OK or not nxt.value:
                                break
                            cur = nxt
                        else:
                            _com_release(cur)
                    return vr.UIANode(
                        role=snap.role,
                        name=snap.name,
                        class_name=snap.class_name,
                        pid=snap.pid,
                        enabled=snap.enabled,
                        focused=snap.focused,
                        children=tuple(children),
                    )

                return _walk(root_ptr, 0)
            finally:
                _com_release(walker_ptr)
                _com_release(root_ptr)

    # -- visual_read.UIABackend protocol methods --

    def read_window_tree(self, daw_meta: vr.WindowMeta) -> vr.UIANode | None:
        return self.list_child_elements(daw_meta.hwnd)

    def read_focused_dialog(
        self, daw_meta: vr.WindowMeta
    ) -> tuple[vr.WindowMeta, vr.UIANode | None] | None:
        host = vr.match_daw_host(daw_meta)
        if host is None:
            return None
        for ref in self.list_top_level_windows(host=host):
            if ref.pid != daw_meta.pid or ref.hwnd == daw_meta.hwnd:
                continue
            cls_low = (ref.class_name or "").strip().casefold()
            if cls_low in ("#32770", "tdialog", "tdialogform", "tmessagedialog"):
                title = self.read_window_title(ref)
                tree = self.list_child_elements(ref.hwnd, max_nodes=48, max_depth=3)
                return ref.to_window_meta(title=title), tree
        return None

    def list_plugin_windows(
        self, daw_meta: vr.WindowMeta
    ) -> list[tuple[vr.WindowMeta, vr.UIANode | None]]:
        host = vr.match_daw_host(daw_meta)
        if host is None:
            return []
        plugins: list[tuple[vr.WindowMeta, vr.UIANode | None]] = []
        for ref in self.list_top_level_windows(host=host):
            if ref.pid != daw_meta.pid or ref.hwnd == daw_meta.hwnd:
                continue
            if _is_daw_main_window(ref, host):
                continue
            cls_low = (ref.class_name or "").strip().casefold()
            if cls_low in ("#32770", "tdialog", "tdialogform", "tmessagedialog"):
                continue
            title = self.read_window_title(ref)
            tree = self.list_child_elements(ref.hwnd, max_nodes=40, max_depth=3)
            plugins.append((ref.to_window_meta(title=title), tree))
        return plugins


def _to_window_ref(obj: Any) -> WindowRef:
    if isinstance(obj, WindowRef):
        return obj
    return WindowRef(
        hwnd=obj.hwnd,
        pid=obj.pid,
        exe_name=obj.exe_name,
        exe_path=getattr(obj, "exe_path", ""),
        class_name=getattr(obj, "class_name", ""),
        visible=getattr(obj, "visible", True),
        minimized=getattr(obj, "minimized", False),
        cloaked=getattr(obj, "cloaked", False),
    )


def _pick_target_daw_window(
    backend: Any,
    host_filter: str | None,
) -> tuple[WindowRef | None, str | None, str]:
    """Select the foreground DAW if eligible, else topmost background-visible DAW."""
    fg = backend.get_foreground_window()
    fg_host = _is_ref_eligible(fg, host_filter=host_filter, require_main_class=True)
    if fg is not None and fg_host is not None:
        return _to_window_ref(fg), fg_host, "foreground"

    # Foreground is Fadera or another unrelated app — never read its title or text!
    try:
        candidates = backend.list_top_level_windows(host=host_filter)
    except TypeError:
        candidates = backend.list_top_level_windows()

    fallback: tuple[WindowRef, str] | None = None
    for raw_ref in candidates or ():
        matched = _is_ref_eligible(raw_ref, host_filter=host_filter, require_main_class=False)
        if matched is None:
            continue
        ref = _to_window_ref(raw_ref)
        if _is_daw_main_window(ref, matched):
            return ref, matched, "background_visible"
        if fallback is None:
            fallback = (ref, matched)

    if fallback is not None:
        return fallback[0], fallback[1], "background_visible"
    return None, None, "not_found"


def _format_summary(
    *,
    host: str,
    visibility: str,
    surface: str,
    scrubbed_title: str,
    dialog: dict[str, Any] | None,
    plugins: list[dict[str, Any]],
    max_chars: int = 300,
) -> str:
    daw_name = vr.HOST_DISPLAY_NAMES[host]
    parts = [f"{daw_name} ({visibility}, surface={surface})"]
    if scrubbed_title:
        parts.append(f"title={scrubbed_title}")
    if dialog is not None:
        parts.append(f"dialog={dialog['name']} ({dialog['control_count']} controls)")
    if plugins:
        names = ", ".join(p["title"] for p in plugins[:3])
        extra = f" +{len(plugins) - 3} more" if len(plugins) > 3 else ""
        parts.append(f"plugins={len(plugins)} [{names}{extra}]")
    summary = " | ".join(parts)
    if len(summary) > max_chars:
        summary = summary[: max(1, max_chars - 3)].rstrip() + "..."
    return summary


def read_daw(
    host: str | None = None,
    *,
    enabled: bool = False,
    max_nodes: int = 250,
    max_depth: int = 6,
    timeout_s: float = 1.0,
    max_chars: int = 300,
    backend: Any | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> str:
    """Read a compact, scrubbed status string for a visible Ableton Live or FL Studio window.

    Works both when the DAW is foreground and when Fadera (or another app) is
    foreground while the DAW remains visible behind it. Never reads titles or
    UI elements of unrelated apps or helper executables.
    """
    if enabled is not True:
        return "Visual DAW reading disabled (opt-in required)."

    host_filter, valid = _normalize_host(host)
    if not valid:
        return "Unsupported DAW host (expected 'ableton', 'fl', or None)."

    eff_backend = backend
    if eff_backend is None:
        if sys.platform != "win32":
            return "Visual DAW reading unavailable on non-Windows platform."
        eff_backend = WindowsUIABackend()

    limits = vr.ReadLimits(max_nodes=max_nodes, max_depth=max_depth, timeout_s=timeout_s)
    deadline = clock() + limits.timeout_s

    try:
        target, matched_host, visibility = _pick_target_daw_window(eff_backend, host_filter)
    except Exception as exc:
        return f"Visual DAW reading unavailable ({type(exc).__name__})."

    if target is None or matched_host is None:
        label = vr.HOST_DISPLAY_NAMES[host_filter] if host_filter else "Ableton Live or FL Studio"
        return f"No visible {label} window found."

    raw_title = ""
    try:
        if hasattr(eff_backend, "read_window_title"):
            raw_title = eff_backend.read_window_title(target) or ""
    except Exception:
        raw_title = ""

    daw_meta = target.to_window_meta(title=raw_title)
    scrubbed_title = vr.scrub_text(
        raw_title,
        host=matched_host,
        max_len=limits.max_text_len,
        is_title=True,
    )

    stats = vr._WalkStats()
    tree = None
    try:
        if hasattr(eff_backend, "read_window_tree"):
            tree = eff_backend.read_window_tree(daw_meta)
    except Exception:
        tree = None

    _controls, text_hints, stats = vr._walk_tree(
        tree,
        host=matched_host,
        limits=limits,
        deadline=deadline,
        clock=clock,
        max_emit=limits.max_controls,
        stats=stats,
    )

    dialog_entry = None
    try:
        if hasattr(eff_backend, "read_focused_dialog"):
            dialog_entry = eff_backend.read_focused_dialog(daw_meta)
    except Exception:
        dialog_entry = None

    dialog_info, _dialog_status = vr._extract_dialog(
        dialog_entry,
        daw_meta=daw_meta,
        host=matched_host,
        limits=limits,
        deadline=deadline,
        clock=clock,
        stats=stats,
    )

    plugin_entries = None
    try:
        if hasattr(eff_backend, "list_plugin_windows"):
            plugin_entries = eff_backend.list_plugin_windows(daw_meta)
    except Exception:
        plugin_entries = None

    plugins, _ignored = vr._extract_plugins(
        plugin_entries,
        daw_meta=daw_meta,
        host=matched_host,
        limits=limits,
        deadline=deadline,
        clock=clock,
        stats=stats,
    )

    # Navigation controls describe destinations, not the current view.
    if tree is not None:
        nodes=[tree]
        panels=[]
        for n in nodes:
            if len(nodes)<max_nodes:nodes.extend(n.children[:max_nodes-len(nodes)])
            if n.role.lower() in ('group','pane','document','window','dialog','table','list','datagrid') and n.pid in (None,daw_meta.pid):
                panels.append(n.name.casefold())
        text_hints=panels
    surface = vr.detect_surface(
        matched_host,
        daw_meta.class_name,
        scrubbed_title,
        text_hints,
        has_plugins=bool(plugins),
    )

    return _format_summary(
        host=matched_host,
        visibility=visibility,
        surface=surface,
        scrubbed_title=scrubbed_title,
        dialog=dialog_info,
        plugins=plugins,
        max_chars=max_chars,
    )


# ---------------------------------------------------------------------------
# Opt-in plugin-only capture client & stdlib Win32 PrintWindow PNG backend
# ---------------------------------------------------------------------------

_DESKTOP_SHELL_CLASSES = frozenset({
    "progman",
    "workerw",
    "shell_traywnd",
    "shell_secondarytraywnd",
    "#32769",
    "dwm",
})

_NON_PLUGIN_DAW_CLASSES = frozenset({
    "tfruityloopsmainform",
    "tmixerform",
    "tpianorollform",
    "tplaylistform",
    "tchannelrackform",
    "tsettingsform",
    "tstepseqform",
    "tbrowserform",
    "tform",
    "abletonwindow",
})

_EXTRA_PRIVATE_TITLE_RE = None
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_VALID_PNG_BIT_DEPTHS = {
    0: frozenset({1, 2, 4, 8, 16}),
    2: frozenset({8, 16}),
    3: frozenset({1, 2, 4, 8}),
    4: frozenset({8, 16}),
    6: frozenset({8, 16}),
}
_MAX_PNG_CHUNKS = 4096
_ALLOWED_PNG_CHUNKS = frozenset((
    b'IHDR', b'PLTE', b'IDAT', b'IEND',
    b'tRNS', b'gAMA', b'cHRM', b'sRGB', b'pHYs', b'bKGD', b'sBIT',
))
_METADATA_PNG_CHUNKS = frozenset((b'tEXt', b'zTXt', b'iTXt', b'eXIf'))
_MAX_CAPTURE_PIXELS = 16_777_216

PW_RENDERFULLCONTENT = 0x00000002
_BI_RGB = 0
_DIB_RGB_COLORS = 0
_HGDI_ERROR_VALUES = frozenset({-1, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF})


class _BITMAPINFOHEADER(ctypes.Structure):
    """Win32 BITMAPINFOHEADER layout (40 bytes)."""

    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class _RGBQUAD(ctypes.Structure):
    """Win32 RGBQUAD layout (4 bytes)."""

    _fields_ = [
        ("rgbBlue", ctypes.c_ubyte),
        ("rgbGreen", ctypes.c_ubyte),
        ("rgbRed", ctypes.c_ubyte),
        ("rgbReserved", ctypes.c_ubyte),
    ]


class _BITMAPINFO(ctypes.Structure):
    """Win32 BITMAPINFO layout."""

    _fields_ = [
        ("bmiHeader", _BITMAPINFOHEADER),
        ("bmiColors", _RGBQUAD * 1),
    ]


class _RECT(ctypes.Structure):
    """Win32 RECT layout (16 bytes)."""

    _fields_ = [
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("bottom", ctypes.c_int32),
    ]


@dataclass(frozen=True)
class PluginCapturePolicy:
    """Strict bounds for explicit disposable or user-consented plugin-only captures."""

    min_width: int = 120
    min_height: int = 80
    max_width: int = 1280
    max_height: int = 900
    max_area: int = 900_000
    max_monitor_coverage: float = 0.65
    max_monitor_axis_ratio: float = 0.90
    max_png_bytes: int = 2_097_152
    min_title_len: int = 2
    max_title_len: int = 80

    def __post_init__(self) -> None:
        for name in (
            "min_width",
            "min_height",
            "max_width",
            "max_height",
            "max_area",
            "max_png_bytes",
            "min_title_len",
            "max_title_len",
        ):
            val = getattr(self, name)
            if type(val) is not int or val <= 0:
                raise ValueError(f"{name} must be a positive int")
        if self.min_width > self.max_width or self.min_height > self.max_height:
            raise ValueError("min dimensions must be <= max dimensions")
        if self.min_title_len > self.max_title_len:
            raise ValueError("min_title_len must be <= max_title_len")
        for name in ("max_monitor_coverage", "max_monitor_axis_ratio"):
            val = getattr(self, name)
            if type(val) not in (int, float) or not (0.0 < float(val) < 1.0):
                raise ValueError(f"{name} must be strictly between 0 and 1")


def _capture_refusal(
    status: str,
    reason: str,
    *,
    enabled: bool = False,
    disposable_test: bool = False,
    user_consent: bool = False,
) -> dict[str, Any]:
    return {
        "status": status,
        "enabled": enabled is True,
        "disposable_test": disposable_test is True,
        "user_consent": user_consent is True,
        "read_only": True,
        "uploaded": False,
        "upload_allowed": False,
        "network_calls": 0,
        "desktop_captured": False,
        "png_bytes": None,
        "reason": reason,
    }


def _is_valid_hwnd(value: Any) -> bool:
    return type(value) is int and value > 0


def _is_private_or_sensitive_plugin_title(title: str) -> bool:
    import re

    global _EXTRA_PRIVATE_TITLE_RE
    if _EXTRA_PRIVATE_TITLE_RE is None:
        _EXTRA_PRIVATE_TITLE_RE = re.compile(
            r"(?i)(?:"
            r"\b(?:login|log\s*in|sign\s*in|signin|logout|sign\s*out|"
            r"account|billing|checkout|payment|authenticator|inbox|"
            r"remote\s*desktop|windows\s*security|vault|keepass|bitwarden|"
            r"lastpass|1password|dashlane|session\s*id|cookie|jwt|oauth|"
            r"secret|token|password|credential|private)\b|"
            r"\b[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}\b|"
            r"@|\\|/|[a-z]:|"
            r"https?://|www\."
            r")"
        )
    if vr.is_sensitive_text(title):
        return True
    if _EXTRA_PRIVATE_TITLE_RE.search(title):
        return True
    if vr._DAW_FILE_RE.search(title):
        return True
    return False


def _normalize_plugin_title(text: str) -> str:
    return " ".join(text.strip().split()).casefold()


def _validate_plugin_title(
    raw_title: Any,
    expected_title: Any,
    *,
    host: str,
    policy: PluginCapturePolicy,
) -> tuple[str | None, str | None]:
    if not isinstance(raw_title, str) or not isinstance(expected_title, str):
        return None, "missing_or_invalid_title"
    stripped = " ".join(raw_title.strip().split())
    exp_stripped = " ".join(expected_title.strip().split())
    if not stripped or len(stripped) < policy.min_title_len or len(stripped) > policy.max_title_len:
        return None, "empty_or_invalid_title"
    if not exp_stripped or len(exp_stripped) < policy.min_title_len or len(exp_stripped) > policy.max_title_len:
        return None, "empty_or_invalid_title"
    if not stripped.isprintable() or not exp_stripped.isprintable():
        return None, "private_or_sensitive_title"
    if _is_private_or_sensitive_plugin_title(stripped) or _is_private_or_sensitive_plugin_title(exp_stripped):
        return None, "private_or_sensitive_title"
    scrubbed = vr.scrub_text(stripped, host=host, max_len=policy.max_title_len, is_title=True)
    if not scrubbed or any(tok in scrubbed for tok in ("[redacted]", "[path]", "[file]", "[project]")):
        return None, "private_or_sensitive_title"
    if _normalize_plugin_title(stripped) != _normalize_plugin_title(exp_stripped):
        return None, "title_mismatch"
    return scrubbed, None


def _is_plugin_window_class(class_name: Any, host: str) -> tuple[bool, str]:
    if not isinstance(class_name, str):
        return False, "main_or_non_plugin_window"
    cls_low = class_name.strip().casefold()
    if not cls_low:
        return False, "main_or_non_plugin_window"
    if cls_low in _DESKTOP_SHELL_CLASSES:
        return False, "desktop_window_refused"
    if cls_low in _NON_PLUGIN_DAW_CLASSES or cls_low in vr._DIALOG_CLASS_NAMES:
        return False, "main_or_non_plugin_window"
    if host == "ableton" and cls_low.startswith(("ableton", "a live")):
        return False, "main_or_non_plugin_window"
    if not any(hint in cls_low for hint in vr._PLUGIN_CLASS_HINTS):
        return False, "main_or_non_plugin_window"
    return True, ""


def _validate_capture_bounds(
    bounds: Any,
    monitor_bounds: Any,
    policy: PluginCapturePolicy,
) -> tuple[tuple[int, int, int, int] | None, float, str | None]:
    """Validate plugin bounds strictly inside ``monitor_bounds``.

    Negative coordinates are permitted when they lie inside the explicit
    ``monitor_bounds`` (e.g., secondary monitors positioned left of or above
    the primary monitor origin).
    """
    if not isinstance(bounds, (tuple, list)) or len(bounds) != 4:
        return None, 0.0, "invalid_bounds"
    if not isinstance(monitor_bounds, (tuple, list)) or len(monitor_bounds) != 4:
        return None, 0.0, "invalid_monitor_bounds"
    if any(type(v) is not int for v in bounds):
        return None, 0.0, "invalid_bounds"
    if any(type(v) is not int for v in monitor_bounds):
        return None, 0.0, "invalid_monitor_bounds"

    left, top, right, bottom = bounds
    ml, mt, mr, mb = monitor_bounds
    mw, mh = mr - ml, mb - mt
    if mw <= 0 or mh <= 0:
        return None, 0.0, "invalid_monitor_bounds"
    w, h = right - left, bottom - top
    if w <= 0 or h <= 0:
        return None, 0.0, "collapsed_bounds"
    if left < ml or top < mt or right > mr or bottom > mb:
        return None, 0.0, "bounds_outside_monitor"
    if w < policy.min_width or h < policy.min_height:
        return None, 0.0, "bounds_too_small"
    if w > policy.max_width or h > policy.max_height or (w * h) > policy.max_area:
        return None, 0.0, "oversized_bounds"

    coverage = (w * h) / (mw * mh)
    if (
        coverage >= policy.max_monitor_coverage
        or (w / mw) >= policy.max_monitor_axis_ratio
        or (h / mh) >= policy.max_monitor_axis_ratio
    ):
        return None, 0.0, "full_monitor_bounds_refused"

    return (left, top, right, bottom), coverage, None


def _validate_plugin_png(
    data: Any,
    *,
    expected_width: int,
    expected_height: int,
    max_bytes: int,
) -> tuple[bool, str, int, int]:
    import struct
    import zlib

    if type(data) is not bytes:
        return False, "invalid_png_type", 0, 0
    if not data:
        return False, "empty_png", 0, 0
    if len(data) > max_bytes:
        return False, "png_too_large", 0, 0
    if not data.startswith(_PNG_SIGNATURE):
        return False, "not_a_png", 0, 0

    offset = len(_PNG_SIGNATURE)
    total = len(data)
    saw_ihdr = False
    saw_idat = False
    saw_iend = False
    width = 0
    height = 0
    chunks = 0

    while offset < total:
        chunks += 1
        if chunks > _MAX_PNG_CHUNKS or offset + 12 > total:
            return False, "corrupt_png", 0, 0
        length = struct.unpack_from(">I", data, offset)[0]
        chunk_type = data[offset + 4 : offset + 8]
        data_start = offset + 8
        data_end = data_start + length
        crc_end = data_end + 4
        if crc_end > total:
            return False, "corrupt_png", 0, 0
        if chunk_type in _METADATA_PNG_CHUNKS:
            return False, "disallowed_png_metadata_chunk", 0, 0
        if chunk_type not in _ALLOWED_PNG_CHUNKS:
            return False, "disallowed_png_chunk", 0, 0
        chunk_data = data[data_start:data_end]
        stored_crc = struct.unpack_from(">I", data, data_end)[0]
        calc_crc = zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF
        if stored_crc != calc_crc:
            return False, "png_crc_mismatch", 0, 0

        if not saw_ihdr:
            if chunk_type != b"IHDR" or length != 13:
                return False, "invalid_png_header", 0, 0
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(
                ">IIBBBBB", chunk_data
            )
            allowed_depths = _VALID_PNG_BIT_DEPTHS.get(color_type)
            if (
                width <= 0
                or height <= 0
                or allowed_depths is None
                or bit_depth not in allowed_depths
                or comp != 0
                or filt != 0
                or interlace not in (0, 1)
            ):
                return False, "invalid_png_header", 0, 0
            saw_ihdr = True
        elif chunk_type == b"IHDR":
            return False, "corrupt_png", 0, 0
        elif chunk_type == b"IDAT":
            saw_idat = True
        elif chunk_type == b"IEND":
            if length != 0:
                return False, "corrupt_png", 0, 0
            saw_iend = True
            offset = crc_end
            break

        offset = crc_end

    if not saw_ihdr or not saw_idat or not saw_iend or offset != total:
        return False, "corrupt_png", 0, 0
    if width != expected_width or height != expected_height:
        return False, "png_dimension_mismatch", width, height
    return True, "", width, height


def encode_bgra_to_png(bgra_bytes: bytes | bytearray | memoryview, width: int, height: int) -> bytes:
    """Encode a top-down 32-bpp BGRA buffer to an 8-bit RGB PNG using stdlib only.

    Alpha is stripped so the emitted PNG uses color type 2 (RGB truecolor) with
    filter byte 0 on each scanline.
    """
    import struct
    import zlib

    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("width and height must be positive integers")
    if width * height > _MAX_CAPTURE_PIXELS:
        raise ValueError("capture dimensions exceed safety pixel limit")
    if isinstance(bgra_bytes, memoryview):
        raw = bgra_bytes.tobytes()
    elif isinstance(bgra_bytes, (bytes, bytearray)):
        raw = bytes(bgra_bytes)
    else:
        raise TypeError("bgra_bytes must be bytes, bytearray, or memoryview")

    expected = width * height * 4
    if len(raw) != expected:
        raise ValueError(f"Expected {expected} BGRA bytes for {width}x{height}, got {len(raw)}")

    row_bgra = width * 4
    row_rgb = width * 3
    scanlines = bytearray(height * (1 + row_rgb))
    rgb_buf = bytearray(row_rgb)
    for y in range(height):
        src_off = y * row_bgra
        row = raw[src_off : src_off + row_bgra]
        rgb_buf[0::3] = row[2::4]
        rgb_buf[1::3] = row[1::4]
        rgb_buf[2::3] = row[0::4]
        dst_off = y * (1 + row_rgb)
        scanlines[dst_off] = 0
        scanlines[dst_off + 1 : dst_off + 1 + row_rgb] = rgb_buf

    def _chunk(chunk_type: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(scanlines), level=6)
    return _PNG_SIGNATURE + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _configure_real_user32(user32: Any) -> None:
    from ctypes import wintypes

    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowDC.argtypes = [wintypes.HWND]
    user32.GetWindowDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    user32.PrintWindow.restype = wintypes.BOOL


def _configure_real_gdi32(gdi32: Any) -> None:
    from ctypes import wintypes

    gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    gdi32.CreateCompatibleDC.restype = wintypes.HDC
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(_BITMAPINFO),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    gdi32.SelectObject.restype = wintypes.HGDIOBJ
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    gdi32.DeleteDC.argtypes = [wintypes.HDC]
    gdi32.DeleteDC.restype = wintypes.BOOL


def win32_print_plugin_window_png(
    hwnd: int,
    width: int,
    height: int,
    *,
    user32: Any | None = None,
    gdi32: Any | None = None,
    desktop_hwnd: int | None = None,
    policy: PluginCapturePolicy | None = None,
) -> bytes:
    """Capture a single plugin HWND via ``PrintWindow(PW_RENDERFULLCONTENT)`` to RGB PNG.

    Strict guarantees:
    - Refuses ``hwnd <= 0``, ``bool``, non-int, or ``hwnd == desktop_hwnd``.
    - Uses ``GetWindowRect`` and ``GetWindowDC(hwnd)`` strictly on the plugin
      HWND (never ``0`` and never any desktop handle).
    - Renders into a top-down 32-bpp ``BI_RGB`` DIB section with
      ``PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT)`` and raises honestly
      if ``PrintWindow`` returns ``0`` (zero fallback to desktop screen grab).
    - Restores ``SelectObject`` and releases ``DeleteObject`` / ``DeleteDC`` /
      ``ReleaseDC`` in ``finally``.
    - Zero execution on import; accepts injectable mocked ``user32`` / ``gdi32``.
    """
    if not _is_valid_hwnd(hwnd):
        raise ValueError("Target HWND must be a positive integer (never 0 or bool).")
    if desktop_hwnd is not None:
        if type(desktop_hwnd) is not int or desktop_hwnd < 0:
            raise ValueError("desktop_hwnd must be a non-negative integer or None.")
        if hwnd == desktop_hwnd:
            raise ValueError("Capturing the desktop HWND is strictly forbidden.")
    if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
        raise ValueError("width and height must be positive integers.")
    if width * height > _MAX_CAPTURE_PIXELS:
        raise ValueError("capture dimensions exceed safety pixel limit.")
    if policy is not None:
        if width < policy.min_width or height < policy.min_height:
            raise ValueError("Requested capture size is smaller than policy minimum.")
        if width > policy.max_width or height > policy.max_height or (width * height) > policy.max_area:
            raise ValueError("Requested capture size exceeds policy maximum.")

    user32_is_real = user32 is None
    gdi32_is_real = gdi32 is None
    if user32_is_real or gdi32_is_real:
        _require_windows()
    eff_user32 = ctypes.windll.user32 if user32_is_real else user32
    eff_gdi32 = ctypes.windll.gdi32 if gdi32_is_real else gdi32
    if user32_is_real:
        _configure_real_user32(eff_user32)
    if gdi32_is_real:
        _configure_real_gdi32(eff_gdi32)

    if user32_is_real:
        from ctypes import wintypes

        hwnd_arg: Any = wintypes.HWND(hwnd)
    else:
        hwnd_arg = hwnd

    rect = _RECT()
    if not eff_user32.GetWindowRect(hwnd_arg, ctypes.byref(rect)):
        raise RuntimeError("GetWindowRect failed for target plugin HWND.")
    if rect.right <= rect.left or rect.bottom <= rect.top:
        raise ValueError("Target plugin window has collapsed bounds.")

    expected_bytes = width * height * 4
    window_dc: Any = None
    mem_dc: Any = None
    dib_bitmap: Any = None
    prev_obj: Any = None
    selected = False

    try:
        window_dc = eff_user32.GetWindowDC(hwnd_arg)
        if not window_dc:
            raise RuntimeError("GetWindowDC failed for target plugin HWND.")

        mem_dc = eff_gdi32.CreateCompatibleDC(window_dc)
        if not mem_dc:
            raise RuntimeError("CreateCompatibleDC failed.")

        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = _BI_RGB
        bmi.bmiHeader.biSizeImage = expected_bytes

        bits_ptr = ctypes.c_void_p()
        dib_bitmap = eff_gdi32.CreateDIBSection(
            mem_dc,
            ctypes.byref(bmi),
            _DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not dib_bitmap or not bits_ptr.value:
            raise RuntimeError("CreateDIBSection failed.")

        prev_obj = eff_gdi32.SelectObject(mem_dc, dib_bitmap)
        if not prev_obj or prev_obj in _HGDI_ERROR_VALUES:
            raise RuntimeError("SelectObject failed.")
        selected = True

        rendered = eff_user32.PrintWindow(hwnd_arg, mem_dc, PW_RENDERFULLCONTENT)
        if not rendered:
            raise RuntimeError(
                "PrintWindow(PW_RENDERFULLCONTENT) returned 0; refusing desktop fallback."
            )

        bgra_bytes = ctypes.string_at(bits_ptr.value, expected_bytes)
    finally:
        if selected and mem_dc and prev_obj:
            try:
                eff_gdi32.SelectObject(mem_dc, prev_obj)
            except Exception:
                pass
        if dib_bitmap:
            try:
                eff_gdi32.DeleteObject(dib_bitmap)
            except Exception:
                pass
        if mem_dc:
            try:
                eff_gdi32.DeleteDC(mem_dc)
            except Exception:
                pass
        if window_dc:
            try:
                eff_user32.ReleaseDC(hwnd_arg, window_dc)
            except Exception:
                pass

    return encode_bgra_to_png(bgra_bytes, width, height)


def capture_plugin_window(
    *,
    target: WindowRef | None,
    main_daw: WindowRef | vr.WindowMeta | None,
    bounds: tuple[int, int, int, int] | None,
    monitor_bounds: tuple[int, int, int, int] | None,
    expected_title: str | None,
    desktop_hwnd: int | None = None,
    enabled: bool = False,
    disposable_test: bool = False,
    user_consent: bool = False,
    capture_backend: Callable[[int, tuple[int, int, int, int]], bytes] | None = None,
    policy: PluginCapturePolicy | None = None,
) -> dict[str, Any]:
    """Explicit opt-in, plugin-only local capture client.

    Strict fail-closed guarantees:
    - Requires ``enabled is True`` AND either ``disposable_test is True`` or
      ``user_consent is True``.
    - Zero network, zero cloud client, zero automatic upload.
    - Requires a ``WindowRef`` target carrying explicit visibility, minimized,
      and cloaked flags so state checks cannot be bypassed.
    - Never captures the entire desktop, non-DAW processes, DAW helper
      executables, main DAW windows, dialogs, cloaked/minimized/hidden windows,
      collapsed/non-finite/out-of-monitor/oversized/full-monitor bounds, or
      empty/mismatched/private/sensitive titles.
    - Permits negative secondary-monitor origins strictly within explicit
      ``monitor_bounds``.
    - Never performs live Win32 capture unless an explicit ``capture_backend``
      callable is injected; validates returned bytes are a tightly cropped,
      CRC-valid PNG matching the requested plugin bounds.
    """
    if enabled is not True or (disposable_test is not True and user_consent is not True):
        return _capture_refusal(
            "opt_in_required",
            "Plugin-only capture requires enabled=True and either disposable_test=True or user_consent=True.",
            enabled=enabled,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    eff_policy = policy if policy is not None else PluginCapturePolicy()
    if not callable(capture_backend):
        return _capture_refusal(
            "backend_unavailable",
            "An explicit injectable capture_backend is required.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    if target is None or not isinstance(target, WindowRef):
        return _capture_refusal(
            "invalid_target",
            "Valid plugin WindowRef with explicit visibility flags is required.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )
    if main_daw is None or not isinstance(main_daw, (WindowRef, vr.WindowMeta)):
        return _capture_refusal(
            "missing_main_daw",
            "Verified main DAW window reference is required.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    if not _is_valid_hwnd(target.hwnd):
        return _capture_refusal(
            "desktop_window_refused",
            "Target HWND is invalid or refers to the desktop.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )
    if desktop_hwnd is not None:
        if type(desktop_hwnd) is not int or desktop_hwnd < 0:
            return _capture_refusal(
                "desktop_window_refused",
                "Invalid desktop HWND reference.",
                enabled=True,
                disposable_test=disposable_test,
                user_consent=user_consent,
            )
        if target.hwnd == desktop_hwnd:
            return _capture_refusal(
                "desktop_window_refused",
                "Capturing the desktop window is strictly forbidden.",
                enabled=True,
                disposable_test=disposable_test,
                user_consent=user_consent,
            )
    if not _is_valid_hwnd(main_daw.hwnd):
        return _capture_refusal(
            "missing_main_daw",
            "Main DAW HWND must be a positive integer.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    main_ref = _to_window_ref(main_daw)

    cls_low = (target.class_name or "").strip().casefold()
    if cls_low in _DESKTOP_SHELL_CLASSES:
        return _capture_refusal(
            "desktop_window_refused",
            "Capturing desktop/shell windows is strictly forbidden.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    if target.visible is not True:
        return _capture_refusal(
            "window_hidden",
            "Target plugin window is not visible.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )
    if target.minimized is not False:
        return _capture_refusal(
            "window_minimized",
            "Target plugin window is minimized.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )
    if target.cloaked is not False:
        return _capture_refusal(
            "window_cloaked",
            "Target plugin window is cloaked.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    main_host = vr.match_daw_host(main_ref.to_window_meta(), require_main_class=True)
    target_host = vr.match_daw_host(target.to_window_meta(), require_main_class=False)
    if main_host is None or target_host is None or target_host != main_host:
        return _capture_refusal(
            "non_daw_window",
            "Target is not a verified allowlisted DAW plugin process.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )
    if target.pid != main_ref.pid:
        return _capture_refusal(
            "non_daw_window",
            "Target plugin PID does not match the verified main DAW PID.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    if target.hwnd == main_ref.hwnd:
        return _capture_refusal(
            "main_daw_window_refused",
            "Capturing the main full-DAW window is strictly forbidden.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )
    if target_host == "fl" and _is_daw_main_window(target, target_host):
        return _capture_refusal(
            "main_daw_window_refused",
            "Capturing the main FL Studio window is strictly forbidden.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    is_plugin_cls, cls_err = _is_plugin_window_class(target.class_name, target_host)
    if not is_plugin_cls:
        return _capture_refusal(
            cls_err,
            "Target window class is not an allowlisted floating plugin window.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    safe_title, title_err = _validate_plugin_title(
        target.title,
        expected_title,
        host=target_host,
        policy=eff_policy,
    )
    if title_err is not None or safe_title is None:
        return _capture_refusal(
            title_err or "empty_or_invalid_title",
            "Plugin window title is empty, mismatched, private, or sensitive.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    valid_bounds, coverage, bounds_err = _validate_capture_bounds(
        bounds,
        monitor_bounds,
        eff_policy,
    )
    if bounds_err is not None or valid_bounds is None:
        return _capture_refusal(
            bounds_err or "invalid_bounds",
            "Plugin window bounds failed strict geometry and monitor-coverage limits.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    left, top, right, bottom = valid_bounds
    req_w, req_h = right - left, bottom - top
    try:
        png_bytes = capture_backend(target.hwnd, valid_bounds)
    except Exception as exc:
        return _capture_refusal(
            "capture_failed",
            f"Injected capture backend failed: {type(exc).__name__}",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    ok_png, png_err, png_w, png_h = _validate_plugin_png(
        png_bytes,
        expected_width=req_w,
        expected_height=req_h,
        max_bytes=eff_policy.max_png_bytes,
    )
    if not ok_png:
        return _capture_refusal(
            png_err,
            "Captured bytes failed strict PNG header, CRC, size, or bounds validation.",
            enabled=True,
            disposable_test=disposable_test,
            user_consent=user_consent,
        )

    return {
        "status": "ok",
        "enabled": True,
        "disposable_test": disposable_test is True,
        "user_consent": user_consent is True,
        "read_only": True,
        "uploaded": False,
        "upload_allowed": False,
        "network_calls": 0,
        "desktop_captured": False,
        "host": target_host,
        "daw": vr.HOST_DISPLAY_NAMES[target_host],
        "plugin_title": safe_title,
        "class_name": vr._scrub_class_name(target.class_name),
        "bounds": {
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
            "width": req_w,
            "height": req_h,
        },
        "monitor_coverage": round(coverage, 4),
        "png_bytes": png_bytes,
        "png_size_bytes": len(png_bytes),
        "png_width": png_w,
        "png_height": png_h,
    }
