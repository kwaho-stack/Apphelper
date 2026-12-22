"""Windows 창 목록·정보 (자동 로그인에서 창 찾기·창 지정에 쓴다). ctypes 만 쓴다."""
from __future__ import annotations

import ctypes
import os
import sys
from ctypes import wintypes

GA_ROOT = 2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DIB_RGB_COLORS, BI_RGB = 0, 0


class _Api:
    def __init__(self):
        from .platform_win import BITMAPINFO, gdi32, user32  # 같은 설정(argtypes)을 그대로 쓴다
        self.user32, self.gdi32, self.BITMAPINFO = user32, gdi32, BITMAPINFO
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        u, k = user32, self.kernel32
        u.WindowFromPoint.restype = wintypes.HWND
        u.WindowFromPoint.argtypes = [wintypes.POINT]
        u.GetAncestor.restype = wintypes.HWND
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsIconic.argtypes = [wintypes.HWND]
        u.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        k.OpenProcess.restype = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                 ctypes.POINTER(wintypes.DWORD)]
        k.CloseHandle.argtypes = [wintypes.HANDLE]


_api: _Api | None = None


def api() -> _Api:
    global _api
    if sys.platform != "win32":
        raise OSError("Windows 전용입니다")
    if _api is None:
        _api = _Api()
    return _api


def _exe_name(pid: int) -> str:
    a = api()
    h = a.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if not a.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return ""
        return os.path.basename(buf.value)
    finally:
        a.kernel32.CloseHandle(h)


def _info(hwnd) -> tuple[str, str, wintypes.RECT]:
    a = api()
    pid = wintypes.DWORD()
    a.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    cls = ctypes.create_unicode_buffer(256)
    a.user32.GetClassNameW(hwnd, cls, 256)
    rect = wintypes.RECT()
    a.user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return _exe_name(pid.value), cls.value, rect


def list_windows(include_owned: bool = False) -> list[dict]:
    """보이는 맨 바깥 창 목록: hwnd, exe, cls, title, x, y, w, h, iconic. include_owned 면 대화상자(안내 창)도."""
    a = api()
    a.user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    a.user32.GetWindow.restype = wintypes.HWND
    a.user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    out = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def visit(hwnd, _):
        if a.user32.IsWindowVisible(hwnd) and (include_owned or not a.user32.GetWindow(hwnd, 4)):  # GW_OWNER
            exe, cls, rect = _info(hwnd)
            title = ctypes.create_unicode_buffer(512)
            a.user32.GetWindowTextW(hwnd, title, 512)
            out.append({"hwnd": hwnd, "exe": exe, "cls": cls, "title": title.value, "x": rect.left, "y": rect.top,
                        "w": rect.right - rect.left, "h": rect.bottom - rect.top,
                        "iconic": bool(a.user32.IsIconic(hwnd))})
        return True

    a.user32.EnumWindows(enum_proc(visit), 0)
    return out


def window_info_at(x: int, y: int) -> dict | None:
    """화면 (x, y) 에 있는 맨 바깥 창의 정보 (list_windows 와 같은 형식)."""
    a = api()
    hwnd = a.user32.WindowFromPoint(wintypes.POINT(int(x), int(y)))
    if not hwnd:
        return None
    root = a.user32.GetAncestor(hwnd, GA_ROOT) or hwnd
    for w in list_windows():
        if w["hwnd"] == root:
            return w
    return None
