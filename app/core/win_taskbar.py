from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes as wt
from typing import Optional

_IS_WIN = sys.platform.startswith("win")

# ITaskbarList3::SetProgressState flags
TBPF_NOPROGRESS    = 0x0
TBPF_INDETERMINATE = 0x1
TBPF_NORMAL        = 0x2
TBPF_ERROR         = 0x4
TBPF_PAUSED        = 0x8

# FlashWindowEx flags
FLASHW_STOP       = 0x0
FLASHW_CAPTION    = 0x1
FLASHW_TRAY       = 0x2
FLASHW_ALL        = FLASHW_CAPTION | FLASHW_TRAY
FLASHW_TIMER      = 0x4
FLASHW_TIMERNOFG  = 0xC


if _IS_WIN:
    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wt.DWORD),
            ("Data2", wt.WORD),
            ("Data3", wt.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]


    class _FLASHWINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize",    wt.UINT),
            ("hwnd",      wt.HWND),
            ("dwFlags",   wt.DWORD),
            ("uCount",    wt.UINT),
            ("dwTimeout", wt.DWORD),
        ]


    _CLSID_TaskbarList = _GUID(
        0x56FDF344, 0xFD6D, 0x11D0,
        (ctypes.c_ubyte * 8)(0x95, 0x8A, 0x00, 0x60, 0x97, 0xC9, 0xA0, 0x90),
    )

    _IID_ITaskbarList3 = _GUID(
        0xEA1AFB91, 0x9E28, 0x4B86,
        (ctypes.c_ubyte * 8)(0x90, 0xE9, 0x9E, 0x9F, 0x8A, 0x5E, 0xEF, 0xAF),
    )

    _CLSCTX_INPROC_SERVER = 0x1

    _ole32   = ctypes.windll.ole32
    _user32  = ctypes.windll.user32
    _shell32 = ctypes.windll.shell32

    _CoCreateInstance = _ole32.CoCreateInstance
    _CoCreateInstance.argtypes = [
        ctypes.POINTER(_GUID),
        ctypes.c_void_p,
        wt.DWORD,
        ctypes.POINTER(_GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    _CoCreateInstance.restype = ctypes.HRESULT

    _FlashWindowEx = _user32.FlashWindowEx
    _FlashWindowEx.argtypes = [ctypes.POINTER(_FLASHWINFO)]
    _FlashWindowEx.restype  = wt.BOOL

    # PCWSTR -> HRESULT; sets the taskbar grouping ID so Windows doesn't bucket us under python.exe
    try:
        _SetAppID = _shell32.SetCurrentProcessExplicitAppUserModelID
        _SetAppID.argtypes = [wt.LPCWSTR]
        _SetAppID.restype  = ctypes.HRESULT

    except AttributeError:
        _SetAppID = None


def set_app_user_model_id(app_id: str) -> None:
    if not _IS_WIN or _SetAppID is None:
        return

    try:
        _SetAppID(app_id)

    except Exception:
        pass


class WinTaskbar:
    def __init__(self) -> None:
        self._available = False
        self._taskbar: Optional[ctypes.c_void_p] = None
        self._hr_inited = False
        self._last_progress: tuple[int, int, int] | None = None

        if not _IS_WIN:
            return

        try:
            ptr = ctypes.c_void_p()
            hr = _CoCreateInstance(
                ctypes.byref(_CLSID_TaskbarList),
                None,
                _CLSCTX_INPROC_SERVER,
                ctypes.byref(_IID_ITaskbarList3),
                ctypes.byref(ptr),
            )

            if hr == 0 and ptr.value:
                self._taskbar = ptr
                self._available = True

        except Exception:
            self._available = False

    def _vtable(self):
        if not self._taskbar:
            return None

        vt_ptr = ctypes.cast(self._taskbar, ctypes.POINTER(ctypes.c_void_p))[0]

        return ctypes.cast(vt_ptr, ctypes.POINTER(ctypes.c_void_p))

    def _ensure_inited(self) -> bool:
        if not self._available:
            return False
        if self._hr_inited:
            return True

        # ITaskbarList::HrInit, vtable slot 3
        fn_type = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p)

        try:
            vt = self._vtable()
            if vt is None:
                return False

            hr = fn_type(vt[3])(self._taskbar)
            self._hr_inited = (hr == 0)

        except Exception:
            self._hr_inited = False

        return self._hr_inited

    def set_progress(self, hwnd: int, completed: int, total: int, *, state: int = TBPF_NORMAL) -> None:
        if not self._ensure_inited() or not hwnd:
            return

        completed = max(0, int(completed))
        total = max(0, int(total))

        if total <= 0:
            self.clear_progress(hwnd)
            return

        completed = min(completed, total)
        key = (int(hwnd), completed, total, state)

        if self._last_progress == key:
            return

        try:
            vt = self._vtable()
            if vt is None:
                return

            # SetProgressState (slot 10) before SetProgressValue (slot 9) so the bar appears
            fn_state = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, wt.HWND, ctypes.c_int)
            fn_state(vt[10])(self._taskbar, wt.HWND(hwnd), state)

            fn_val = ctypes.WINFUNCTYPE(
                ctypes.HRESULT, ctypes.c_void_p, wt.HWND,
                ctypes.c_ulonglong, ctypes.c_ulonglong,
            )
            fn_val(vt[9])(self._taskbar, wt.HWND(hwnd), completed, total)

            self._last_progress = key

        except Exception:
            pass

    def clear_progress(self, hwnd: int) -> None:
        if not self._ensure_inited() or not hwnd:
            return

        key = (int(hwnd), 0, 0, TBPF_NOPROGRESS)

        if self._last_progress == key:
            return

        try:
            vt = self._vtable()
            if vt is None:
                return

            fn_state = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p, wt.HWND, ctypes.c_int)
            fn_state(vt[10])(self._taskbar, wt.HWND(hwnd), TBPF_NOPROGRESS)

            self._last_progress = key

        except Exception:
            pass

    def flash(self, hwnd: int, *, count: int = 3) -> None:
        if not _IS_WIN or not hwnd:
            return

        try:
            info = _FLASHWINFO(
                cbSize=ctypes.sizeof(_FLASHWINFO),
                hwnd=wt.HWND(hwnd),
                # TIMERNOFG flashes only if the window is not foreground - no noise when user is looking at it
                dwFlags=FLASHW_ALL | FLASHW_TIMERNOFG,
                uCount=max(1, int(count)),
                dwTimeout=0,
            )
            _FlashWindowEx(ctypes.byref(info))

        except Exception:
            pass
