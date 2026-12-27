"""Native Windows notification icon and the terminal's lifetime controls."""

import ctypes as ct
from ctypes import wintypes as w
import logging
import os
import threading

user = ct.WinDLL("user32", use_last_error=True)
shell = ct.WinDLL("shell32", use_last_error=True)
kernel = ct.WinDLL("kernel32", use_last_error=True)
LRESULT = ct.c_ssize_t
WNDPROC = ct.WINFUNCTYPE(LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
CALLBACK = 0x8001
WM_CLOSE, WM_DESTROY, WM_LBUTTONDBLCLK, WM_RBUTTONUP = 0x10, 2, 0x203, 0x205


class WindowClass(ct.Structure):
    _fields_ = [
        ("style", w.UINT),
        ("proc", WNDPROC),
        ("classExtra", ct.c_int),
        ("winExtra", ct.c_int),
        ("instance", w.HINSTANCE),
        ("icon", w.HICON),
        ("cursor", w.HANDLE),
        ("brush", w.HBRUSH),
        ("menu", w.LPCWSTR),
        ("name", w.LPCWSTR),
    ]


class IconData(ct.Structure):
    _fields_ = [
        ("size", w.DWORD),
        ("hwnd", w.HWND),
        ("uid", w.UINT),
        ("flags", w.UINT),
        ("callback", w.UINT),
        ("icon", w.HICON),
        ("tip", w.WCHAR * 128),
        ("state", w.DWORD),
        ("mask", w.DWORD),
        ("info", w.WCHAR * 256),
        ("timeout", w.UINT),
        ("title", w.WCHAR * 64),
        ("infoflags", w.DWORD),
        ("guid", ct.c_byte * 16),
        ("balloon", w.HICON),
    ]


def bind(lib, fn, returns, *types):
    f = getattr(lib, fn)
    f.restype, f.argtypes = returns, types
    return f


module = bind(kernel, "GetModuleHandleW", w.HMODULE, w.LPCWSTR)
register = bind(user, "RegisterClassW", w.ATOM, ct.POINTER(WindowClass))
unregister = bind(user, "UnregisterClassW", w.BOOL, w.LPCWSTR, w.HINSTANCE)
create = bind(
    user,
    "CreateWindowExW",
    w.HWND,
    w.DWORD,
    w.LPCWSTR,
    w.LPCWSTR,
    w.DWORD,
    ct.c_int,
    ct.c_int,
    ct.c_int,
    ct.c_int,
    w.HWND,
    w.HMENU,
    w.HINSTANCE,
    ct.c_void_p,
)
destroy = bind(user, "DestroyWindow", w.BOOL, w.HWND)
default = bind(user, "DefWindowProcW", LRESULT, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
post = bind(user, "PostMessageW", w.BOOL, w.HWND, w.UINT, w.WPARAM, w.LPARAM)
notify = bind(shell, "Shell_NotifyIconW", w.BOOL, w.DWORD, ct.POINTER(IconData))
load_image = bind(
    user, "LoadImageW", w.HANDLE, w.HINSTANCE, w.LPCWSTR, w.UINT, ct.c_int, ct.c_int, w.UINT
)
destroy_icon = bind(user, "DestroyIcon", w.BOOL, w.HICON)
create_menu = bind(user, "CreatePopupMenu", w.HMENU)
add_menu = bind(user, "AppendMenuW", w.BOOL, w.HMENU, w.UINT, ct.c_size_t, w.LPCWSTR)
destroy_menu = bind(user, "DestroyMenu", w.BOOL, w.HMENU)
foreground = bind(user, "SetForegroundWindow", w.BOOL, w.HWND)
popup = bind(
    user, "TrackPopupMenu", w.UINT, w.HMENU, w.UINT, ct.c_int, ct.c_int, ct.c_int, w.HWND, ct.c_void_p
)
dispatch = bind(user, "DispatchMessageW", LRESULT, ct.POINTER(w.MSG))
get_message = bind(user, "GetMessageW", ct.c_int, ct.POINTER(w.MSG), w.HWND, w.UINT, w.UINT)


class Tray:
    def __init__(self, icon, open_window, check, quit_app):
        self.path = str(icon)
        self.open = open_window
        self.check = check
        self.quit = quit_app
        self.hwnd = None
        self.error = None
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self._thread, name="windows-tray", daemon=True)

    def start(self):
        self.thread.start()
        if not self.ready.wait(8):
            raise RuntimeError("无法创建托盘图标")
        if self.error:
            raise self.error

    def close(self):
        if self.hwnd:
            post(self.hwnd, WM_CLOSE, 0, 0)
        self.thread.join(3)

    def menu(self, hwnd):
        handle = create_menu()
        try:
            add_menu(handle, 0, 1, "打开美国梦")
            add_menu(handle, 0, 2, "检查日线更新")
            add_menu(handle, 0x800, 0, None)
            add_menu(handle, 0, 3, "退出终端")
            point = w.POINT()
            user.GetCursorPos(ct.byref(point))
            foreground(hwnd)
            cmd = popup(handle, 0x182, point.x, point.y, 0, hwnd, None)
            post(hwnd, 0, 0, 0)
            if cmd == 1:
                self.open()
            elif cmd == 2:
                self.check()
            elif cmd == 3:
                self.quit()
        finally:
            destroy_menu(handle)

    def _thread(self):
        instance = module(None)
        name = "US_Dream_Window_" + str(os.getpid())
        restart = user.RegisterWindowMessageW("TaskbarCreated")
        data = IconData()
        icon = None
        atom = None

        @WNDPROC
        def proc(hwnd, msg, wparam, lparam):
            try:
                if msg == CALLBACK:
                    if lparam == WM_LBUTTONDBLCLK:
                        self.open()
                    elif lparam == WM_RBUTTONUP:
                        self.menu(hwnd)
                    return 0
                if msg == restart and data.hwnd:
                    notify(0, ct.byref(data))
                    return 0
                if msg == WM_CLOSE:
                    destroy(hwnd)
                    return 0
                if msg == WM_DESTROY:
                    notify(2, ct.byref(data))
                    self.hwnd = None
                    user.PostQuitMessage(0)
                    return 0
            except Exception:
                logging.exception("托盘操作失败")
            return default(hwnd, msg, wparam, lparam)

        try:
            wc = WindowClass(proc=proc, instance=instance, name=name)
            atom = register(ct.byref(wc))
            if not atom:
                raise ct.WinError(ct.get_last_error())
            hwnd = create(0, name, "美国梦 · 美股终端", 0, 0, 0, 0, 0, None, None, instance, None)
            if not hwnd:
                raise ct.WinError(ct.get_last_error())
            self.hwnd = hwnd
            size = user.GetSystemMetrics(49) or 16
            icon = load_image(None, self.path, 1, size, size, 0x10)
            if not icon:
                raise ct.WinError(ct.get_last_error())
            data = IconData(
                size=ct.sizeof(IconData),
                hwnd=hwnd,
                uid=1,
                flags=7,
                callback=CALLBACK,
                icon=icon,
                tip="美国梦 · 美股终端\n双击打开，右键检查更新或退出",
            )
            if not notify(0, ct.byref(data)):
                raise RuntimeError("无法添加通知区域图标")
            self.ready.set()
            msg = w.MSG()
            while get_message(ct.byref(msg), None, 0, 0) > 0:
                user.TranslateMessage(ct.byref(msg))
                dispatch(ct.byref(msg))
        except Exception as exc:
            self.error = exc
            logging.exception("托盘初始化失败")
        finally:
            if self.hwnd:
                destroy(self.hwnd)
            if icon:
                destroy_icon(icon)
            if atom:
                unregister(name, instance)
            self.ready.set()
