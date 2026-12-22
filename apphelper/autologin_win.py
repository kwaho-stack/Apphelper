"""자동 로그인의 Windows 동작: 창 찾기·열기·앞으로 가져오기, 클릭, 글자 입력(SendInput 유니코드).

글자는 한/영 상태와 상관없이 그대로 들어가도록 유니코드 입력으로 보낸다.
관리자 권한으로 실행된 프로그램(일부 보안 프로그램)에는 Windows 가 일반 프로그램의 입력을 막으므로,
그런 경우 Apphelper 도 관리자 권한으로 실행해야 한다.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import time
from ctypes import wintypes

from . import wincapture
from .core.autologin import LoginTarget, Win

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP, KEYEVENTF_UNICODE = 0x2, 0x4
VK = {"tab": 0x09, "enter": 0x0D, "ctrl": 0x11, "a": 0x41, "alt": 0x12}
SW_RESTORE, SW_MAXIMIZE = 9, 3
SWP_NOZORDER, SWP_NOACTIVATE = 0x4, 0x10
MONITOR_DEFAULTTONEAREST = 2
DWMWA_EXTENDED_FRAME_BOUNDS = 9


class MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT),
                ("dwFlags", wintypes.DWORD)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class _U(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


def matches(w: dict, t: LoginTarget) -> bool:
    if t.exe and w["exe"].lower() != t.exe.lower():
        return False
    if t.title and t.title.lower() not in w["title"].lower():
        return False
    return bool(t.exe or t.title)


class WinLoginOps:
    def __init__(self, backend):
        self.backend = backend
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        self.user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user32.BringWindowToTop.argtypes = [wintypes.HWND]
        self.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]

    # 창
    def find(self, t: LoginTarget) -> Win | None:
        found = [w for w in wincapture.list_windows() if matches(w, t)]
        if not found:
            return None
        w = min(found, key=lambda w: (w["iconic"], -w["w"] * w["h"]))  # 최소화 안 된 큰 창 우선
        return Win(w["hwnd"], w["x"], w["y"], w["iconic"])

    def launch(self, t: LoginTarget) -> None:
        if t.kind == "web":
            if t.path:
                subprocess.Popen([t.path, t.url] if t.url else [t.path])
            else:
                os.startfile(t.url)  # 기본 브라우저
        else:
            os.startfile(t.path)  # .exe·바로가기(.lnk) 모두, 관리자 권한이 필요한 프로그램은 확인 창이 뜬다

    def focus(self, w: Win) -> Win:
        if w.iconic:
            self.user32.ShowWindow(w.hwnd, SW_RESTORE)
            time.sleep(0.3)
        # 다른 프로그램을 앞으로 가져오려면 Alt 를 한 번 눌렀다 떼는 것이 가장 확실하다
        self._keys([(VK["alt"], 0), (VK["alt"], KEYEVENTF_KEYUP)])
        self.user32.SetForegroundWindow(w.hwnd)
        self.user32.BringWindowToTop(w.hwnd)
        time.sleep(0.2)
        return self._current(w)

    def _current(self, w: Win) -> Win:
        for info in wincapture.list_windows():
            if info["hwnd"] == w.hwnd:
                return Win(w.hwnd, info["x"], info["y"], info["iconic"])
        return w

    def arrange(self, w: Win, layout: str) -> Win:
        """Win+→ / Win+← 처럼 화면(작업 영역)의 오른쪽·왼쪽 절반, 또는 최대화. 늘 같은 결과가 되도록 직접 배치한다."""
        u = self.user32
        u.IsZoomed.argtypes = [wintypes.HWND]
        u.MonitorFromWindow.restype = wintypes.HANDLE
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, wintypes.UINT]
        if layout == "max":
            u.ShowWindow(w.hwnd, SW_MAXIMIZE)
            time.sleep(0.3)
            return self._current(w)
        if u.IsZoomed(w.hwnd):
            u.ShowWindow(w.hwnd, SW_RESTORE)
            time.sleep(0.2)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        u.GetMonitorInfoW(u.MonitorFromWindow(w.hwnd, MONITOR_DEFAULTTONEAREST), ctypes.byref(mi))
        work = mi.rcWork
        half = (work.right - work.left) // 2
        x = work.left + (half if layout == "right" else 0)
        # Windows 10/11 창에는 보이지 않는 테두리가 있어, 보이는 부분이 딱 절반이 되도록 보정한다
        rect, frame = wintypes.RECT(), wintypes.RECT()
        u.GetWindowRect(w.hwnd, ctypes.byref(rect))
        dl = dt = dr = db = 0
        try:
            dwm = ctypes.WinDLL("dwmapi")
            if dwm.DwmGetWindowAttribute(w.hwnd, DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(frame),
                                         ctypes.sizeof(frame)) == 0:
                dl, dt = frame.left - rect.left, frame.top - rect.top
                dr, db = rect.right - frame.right, rect.bottom - frame.bottom
        except OSError:
            pass
        u.SetWindowPos(w.hwnd, None, x - dl, work.top - dt, half + dl + dr, (work.bottom - work.top) + dt + db,
                       SWP_NOZORDER | SWP_NOACTIVATE)
        time.sleep(0.3)
        return self._current(w)

    # 로그인 후 동작
    def find_dialog(self, t: LoginTarget, title: str) -> Win | None:
        """같은 프로그램의, 제목에 title 이 들어간 창(대화상자 포함)."""
        for w in wincapture.list_windows(include_owned=True):
            if (not t.exe or w["exe"].lower() == t.exe.lower()) and title and title in w["title"]:
                return Win(w["hwnd"], w["x"], w["y"], w["iconic"])
        return None

    def color(self, x: int, y: int):
        from .core.crash import average_color
        try:
            return tuple(int(round(v)) for v in average_color(self.backend, x, y, 3))
        except (ValueError, OSError):
            return None

    def shrink_width(self, w: Win) -> Win:
        """창을 화면 왼쪽 끝에 붙여 세로는 꽉 채우고, 가로는 그 프로그램이 허락하는 최소 길이로 줄인다.

        최대화 상태에서는 크기를 바꿀 수 없어 먼저 '이전 크기로'를 한 뒤, 너비 1 로 맞추면 Windows 가 그 창의
        최소 너비로 맞춰 준다. 프로그램이 그래도 안 줄어들면 오른쪽 가장자리를 마우스로 왼쪽 끝까지 끈다.
        """
        u = self.user32
        u.IsZoomed.argtypes = [wintypes.HWND]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, wintypes.UINT]
        u.MonitorFromWindow.restype = wintypes.HANDLE
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MONITORINFO)]
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        u.GetMonitorInfoW(u.MonitorFromWindow(w.hwnd, MONITOR_DEFAULTTONEAREST), ctypes.byref(mi))
        work = mi.rcWork
        if u.IsZoomed(w.hwnd):
            u.ShowWindow(w.hwnd, SW_RESTORE)
            time.sleep(0.3)
        before = wintypes.RECT()
        u.GetWindowRect(w.hwnd, ctypes.byref(before))
        u.SetWindowPos(w.hwnd, None, work.left, work.top, 1, work.bottom - work.top, SWP_NOZORDER | SWP_NOACTIVATE)
        time.sleep(0.3)
        after = wintypes.RECT()
        u.GetWindowRect(w.hwnd, ctypes.byref(after))
        if after.right - after.left >= before.right - before.left - 5 and after.right - after.left > 200:
            self._drag_right_edge(after, work.left)  # 프로그램이 SetWindowPos 너비를 무시함 → 손으로 끄는 것처럼
        return self._current(w)

    def _drag_right_edge(self, rect, to_x: int) -> None:
        u = self.user32
        y = (rect.top + rect.bottom) // 2
        x = rect.right - 4  # 오른쪽 가장자리 (크기 조절 손잡이)
        u.SetCursorPos(x, y)
        time.sleep(0.1)
        u.mouse_event(0x0002, 0, 0, 0, 0)  # 왼쪽 버튼 누름
        for step in range(1, 21):
            u.SetCursorPos(int(x - (x - to_x) * step / 20), y)
            time.sleep(0.02)
        u.mouse_event(0x0004, 0, 0, 0, 0)  # 뗌
        time.sleep(0.3)

    # 입력
    def click(self, x: int, y: int) -> None:
        self.backend.click(x, y)

    def _keys(self, seq) -> None:
        arr = (INPUT * len(seq))()
        for i, (vk, flags) in enumerate(seq):
            arr[i].type = INPUT_KEYBOARD
            arr[i].u.ki = KEYBDINPUT(vk, 0, flags, 0, 0)
        self.user32.SendInput(len(seq), arr, ctypes.sizeof(INPUT))

    def select_all(self) -> None:
        self._keys([(VK["ctrl"], 0), (VK["a"], 0), (VK["a"], KEYEVENTF_KEYUP), (VK["ctrl"], KEYEVENTF_KEYUP)])
        time.sleep(0.05)

    def type_text(self, text: str) -> None:
        for ch in text:
            arr = (INPUT * 2)()
            for i, flags in enumerate((KEYEVENTF_UNICODE, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)):
                arr[i].type = INPUT_KEYBOARD
                arr[i].u.ki = KEYBDINPUT(0, ord(ch), flags, 0, 0)
            self.user32.SendInput(2, arr, ctypes.sizeof(INPUT))
            time.sleep(0.02)

    def key(self, name: str) -> None:
        vk = VK[name]
        self._keys([(vk, 0), (vk, KEYEVENTF_KEYUP)])
        time.sleep(0.05)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)
