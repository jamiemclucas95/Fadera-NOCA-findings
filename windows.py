"""Win32 window discovery reference; not a UIA root parity replacement."""
import ctypes
import sys
from ctypes import wintypes

def visible_windows():
    if sys.platform != 'win32':
        raise OSError('Windows required')
    u = ctypes.WinDLL('user32', use_last_error=True)
    callback_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    u.EnumWindows.argtypes = [callback_type, wintypes.LPARAM]
    u.EnumWindows.restype = wintypes.BOOL
    for name in ('IsWindowVisible', 'IsIconic'):
        fn = getattr(u, name)
        fn.argtypes = [wintypes.HWND]
        fn.restype = wintypes.BOOL
    u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    u.GetWindowThreadProcessId.restype = wintypes.DWORD
    rows = []
    @callback_type
    def visit(hwnd, _):
        if u.IsWindowVisible(hwnd) and not u.IsIconic(hwnd):
            pid = wintypes.DWORD()
            if u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) and pid.value:
                rows.append({'hwnd': int(hwnd), 'pid': pid.value})
        return True
    if not u.EnumWindows(visit, 0):
        raise ctypes.WinError(ctypes.get_last_error())
    return rows
