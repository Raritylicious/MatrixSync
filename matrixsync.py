import ctypes
from ctypes import wintypes
import datetime
import json
import os
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk
import winreg

import hid
import pystray
from PIL import Image, ImageDraw

VID = 0x4D58
NOSTATION_PID = 0x5748
USAGE_PAGE = 0xFF60

FALLBACK_NAMES = {
    0x5748: "NOSTATION",
    0x4E80: "MY-2K 80",
    0x1999: "MY-2K 1999",
}

TEXT_MODE = 0x00                       # Mode byte for default/custom text mode on MY-2K boards
COMMIT_MODE = 0x01                     # Mode byte used to force clock/calendar refresh (0x01 = Clock / Mode 2)
REFRESH_REQUIRED_MODES = (0x02, 0x03)  # NOSTATION Mode 3 (0x02) and Mode 4 (0x03) need Mode 2 bounce to refresh date
COMMIT_HOLD_SEC = 0.5                  # Default seconds to hold COMMIT_MODE on NOSTATION before restoring previous mode
COMMIT_HOLD_OPTIONS = [0.5, 0.4, 0.3, 0.2, 0.1]
RECONNECT_SYNC_DELAY_MS = 1500         # Wait after USB reconnect so board OLED/HID init completes
PROBE_TIMEOUT_MS = 150                 # HID read timeout when probing 0x3A support
RESYNC_INTERVAL_MINUTES = [0, 15, 30, 60, 180, 360, 720, 1440]  # Periodic background re-sync intervals in minutes (0 = None)
DEFAULT_RESYNC_INTERVAL_MINUTES = 30

APP_NAME = "MatrixSync"
MUTEX_NAME = "Local\\MatrixSync_SingleInstance_Mutex"
LISTENER_CLASS = "MatrixSyncPowerListenerClass"
LISTENER_TITLE = "MatrixSyncPowerListener"

REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
CONFIG_DIR = os.path.join(os.getenv("APPDATA", os.path.expanduser("~")), APP_NAME)
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")

TRANSLATIONS = {
    "en": {
        "resync_timer": "Re-sync Timer",
        "resync_hint": "(Syncs time intermittently)",
        "sync_refresh": "Sync Refreshrate",
        "sync_refresh_hint": "(For NOSTATION screen mode 3 and 4)",
        "interval_0": "None",
        "interval_15": "15 minutes",
        "interval_30": "30 minutes",
        "interval_60": "1 hour",
        "interval_180": "3 hours",
        "interval_360": "6 hours",
        "interval_720": "12 hours",
        "interval_1440": "24 hours",
        "sync_btn": "Sync Time",
        "ready": "Ready.",
        "syncing": "Syncing...",
        "syncing_one": "Syncing {name}...",
        "startup": "Start program on startup",
        "minimized": "Start Minimized",
        "sync_on_start": "Sync time on program start",
        "resync_wake": "Re-sync after sleep/hibernation",
        "aux_ok": "[Auxiliary Detected]",
        "aux_bad": "[Unsupported/Damaged]",
        "no_devices": "No Matrix boards detected. Check USB connection.",
        "all_off": "All detected Matrix boards are toggled off.",
        "synced": "Synced: {ts} ({summary})",
        "sync_failed": "Sync failed: {exc}",
        "sync_failed_one": "Sync failed ({name}): {exc}",
        "not_found": "{name} not found.",
        "switched_text": "{name}: switched to Text mode.",
        "mode_failed": "{name} mode change failed: {exc}",
        "mode_off": "Off",
        "mode_num": "Mode {n}",
        "tray_open": "Open",
        "tray_sync": "Sync Time",
        "tray_exit": "Exit",
    },
    "zh": {
        "resync_timer": "定时同步",
        "resync_hint": "(间歇性自动同步)",
        "sync_refresh": "同步刷新率",
        "sync_refresh_hint": "(仅适用于 NOSTATION 屏幕模式 3 和 4)",
        "interval_0": "无",
        "interval_15": "15 分钟",
        "interval_30": "30 分钟",
        "interval_60": "1 小时",
        "interval_180": "3 小时",
        "interval_360": "6 小时",
        "interval_720": "12 小时",
        "interval_1440": "24 小时",
        "sync_btn": "同步时间",
        "ready": "就绪。",
        "syncing": "正在同步...",
        "syncing_one": "正在同步 {name}...",
        "startup": "开机自动启动",
        "minimized": "启动时最小化到托盘",
        "sync_on_start": "启动程序时自动同步",
        "resync_wake": "休眠/唤醒后重新同步",
        "aux_ok": "[已检测到副屏]",
        "aux_bad": "[不支持/异常]",
        "no_devices": "未检测到 Matrix 键盘，请检查 USB 连接。",
        "all_off": "已检测到的 Matrix 键盘均已关闭同步。",
        "synced": "已同步: {ts} ({summary})",
        "sync_failed": "同步失败: {exc}",
        "sync_failed_one": "同步失败 ({name}): {exc}",
        "not_found": "未找到 {name}。",
        "switched_text": "{name}: 已切换至文本模式。",
        "mode_failed": "{name} 切换模式失败: {exc}",
        "mode_off": "关闭",
        "mode_num": "模式 {n}",
        "tray_open": "打开",
        "tray_sync": "同步时间",
        "tray_exit": "退出",
    },
}

# Win32 Power, Device, Session & IPC Constants
WM_POWERBROADCAST = 0x0218
PBT_APMRESUMESUSPEND = 0x0007
PBT_APMRESUMEAUTOMATIC = 0x0012
WM_DEVICECHANGE = 0x0219
DBT_DEVNODES_CHANGED = 0x0007
WM_WTSSESSION_CHANGE = 0x02B1
WTS_SESSION_UNLOCK = 0x0008
WM_SHOW_EXISTING = 0x0401  # WM_USER + 1
NOTIFY_FOR_THIS_SESSION = 0
DEVICE_NOTIFY_WINDOW_HANDLE = 0x00000000
ERROR_ALREADY_EXISTS = 183

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(
    LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HANDLE),
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
    ]


class ToggleSwitch(tk.Canvas):
    """Clean pill-style on/off slider switch for Tkinter."""

    def __init__(self, parent, variable: tk.BooleanVar, command=None, width=44, height=22):
        bg = ttk.Style().lookup("TFrame", "background") or parent.winfo_toplevel().cget("bg")
        super().__init__(
            parent,
            width=width,
            height=height,
            bg=bg,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self.variable = variable
        self.command = command
        self._width = width
        self._height = height
        self.bind("<Button-1>", self._toggle)
        self.draw()

    def _toggle(self, _event=None):
        self.variable.set(not self.variable.get())
        self.draw()
        if self.command:
            self.command()

    def draw(self):
        self.delete("all")
        on = self.variable.get()
        w, h = self._width, self._height
        r = h // 2
        track_color = "#0078D4" if on else "#B0B5BD"

        # Pill track
        self.create_oval(0, 0, h, h, fill=track_color, outline="")
        self.create_oval(w - h, 0, w, h, fill=track_color, outline="")
        self.create_rectangle(r, 0, w - r, h, fill=track_color, outline="")

        # Circular knob
        pad = 3
        knob_d = h - pad * 2
        x0 = (w - pad - knob_d) if on else pad
        self.create_oval(x0, pad, x0 + knob_d, pad + knob_d, fill="#FFFFFF", outline="")


def resource_path(relative_path: str) -> str:
    """Resolve bundled PyInstaller assets or local script-directory files."""
    base_path = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_path, relative_path)


def acquire_single_instance():
    """Return mutex handle if this is the first instance; otherwise wake existing window and return None."""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE

    mutex = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        user32 = ctypes.windll.user32
        user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowW.restype = wintypes.HWND
        user32.PostMessageW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        ]
        user32.PostMessageW.restype = wintypes.BOOL

        existing_hwnd = user32.FindWindowW(LISTENER_CLASS, LISTENER_TITLE)
        if existing_hwnd:
            user32.PostMessageW(existing_hwnd, WM_SHOW_EXISTING, 0, 0)
        if mutex:
            kernel32.CloseHandle(mutex)
        return None
    return mutex


class WindowsPowerListener:
    """Hidden top-level Win32 window for Sleep/Wake, USB Hot-Plug, Unlock, and Single-Instance wake."""

    def __init__(self, on_wake_callback, on_show_callback, on_device_change_callback):
        self.on_wake_callback = on_wake_callback
        self.on_show_callback = on_show_callback
        self.on_device_change_callback = on_device_change_callback
        self.hwnd = None
        self._wnd_proc = None
        self._thread = threading.Thread(target=self._run_loop, daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        if self.hwnd:
            ctypes.windll.user32.PostMessageW(self.hwnd, 0x0012, 0, 0)  # WM_QUIT

    def _run_loop(self):
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        wtsapi32 = ctypes.windll.wtsapi32

        user32.DefWindowProcW.argtypes = [
            wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
        ]
        user32.DefWindowProcW.restype = LRESULT

        kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        user32.RegisterClassW.restype = wintypes.ATOM

        user32.CreateWindowExW.argtypes = [
            wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
            wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
        ]
        user32.CreateWindowExW.restype = wintypes.HWND

        user32.RegisterSuspendResumeNotification.argtypes = [
            wintypes.HANDLE, wintypes.DWORD
        ]
        user32.RegisterSuspendResumeNotification.restype = wintypes.HANDLE

        user32.UnregisterSuspendResumeNotification.argtypes = [wintypes.HANDLE]
        user32.UnregisterSuspendResumeNotification.restype = wintypes.BOOL

        wtsapi32.WTSRegisterSessionNotification.argtypes = [
            wintypes.HWND, wintypes.DWORD
        ]
        wtsapi32.WTSRegisterSessionNotification.restype = wintypes.BOOL

        wtsapi32.WTSUnRegisterSessionNotification.argtypes = [wintypes.HWND]
        wtsapi32.WTSUnRegisterSessionNotification.restype = wintypes.BOOL

        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_POWERBROADCAST and wparam in (
                PBT_APMRESUMEAUTOMATIC,
                PBT_APMRESUMESUSPEND,
            ):
                self.on_wake_callback()
            elif msg == WM_WTSSESSION_CHANGE and wparam == WTS_SESSION_UNLOCK:
                self.on_wake_callback()
            elif msg == WM_DEVICECHANGE and wparam == DBT_DEVNODES_CHANGED:
                self.on_device_change_callback()
            elif msg == WM_SHOW_EXISTING:
                self.on_show_callback()
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wnd_proc = WNDPROC(wnd_proc)
        hinstance = kernel32.GetModuleHandleW(None)

        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wnd_proc
        wc.hInstance = hinstance
        wc.lpszClassName = LISTENER_CLASS
        user32.RegisterClassW(ctypes.byref(wc))

        self.hwnd = user32.CreateWindowExW(
            0, LISTENER_CLASS, LISTENER_TITLE, 0,
            0, 0, 0, 0, 0, 0, hinstance, None,
        )
        if not self.hwnd:
            return

        power_notify = user32.RegisterSuspendResumeNotification(
            self.hwnd, DEVICE_NOTIFY_WINDOW_HANDLE
        )
        wts_registered = wtsapi32.WTSRegisterSessionNotification(
            self.hwnd, NOTIFY_FOR_THIS_SESSION
        )

        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

        if wts_registered:
            wtsapi32.WTSUnRegisterSessionNotification(self.hwnd)
        if power_notify:
            user32.UnregisterSuspendResumeNotification(power_notify)
        user32.DestroyWindow(self.hwnd)


def get_exe_path():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    return f'"{sys.executable}" "{os.path.abspath(__file__)}"'


def is_startup_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_READ) as key:
            winreg.QueryValueEx(key, APP_NAME)
            return True
    except FileNotFoundError:
        return False


def set_startup(enable: bool):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
        if enable:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, get_exe_path())
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def default_enabled_for_pid(pid: int) -> bool:
    """NOSTATION defaults to ON; MY-2K and other Matrix boards default to OFF."""
    return pid == NOSTATION_PID


def load_config():
    defaults = {
        "language": "en",
        "start_minimized": False,
        "sync_on_start": True,
        "resync_on_wake": True,
        "resync_interval_minutes": DEFAULT_RESYNC_INTERVAL_MINUTES,
        "commit_hold_sec": COMMIT_HOLD_SEC,
        "enabled_devices": {},
    }
    first_run = not os.path.exists(CONFIG_FILE)

    if first_run:
        set_startup(True)
        save_config(defaults)
        return defaults

    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("language") in TRANSLATIONS:
            defaults["language"] = data["language"]
        for key in ("start_minimized", "sync_on_start", "resync_on_wake"):
            if key in data:
                defaults[key] = bool(data[key])
        if data.get("resync_interval_minutes") in RESYNC_INTERVAL_MINUTES:
            defaults["resync_interval_minutes"] = int(data["resync_interval_minutes"])
        elif "resync_interval_hours" in data:
            try:
                migrated_min = int(round(float(data["resync_interval_hours"]) * 60))
                if migrated_min in RESYNC_INTERVAL_MINUTES:
                    defaults["resync_interval_minutes"] = migrated_min
            except (TypeError, ValueError):
                pass
        if "commit_hold_sec" in data:
            try:
                val = round(float(data["commit_hold_sec"]), 1)
                if val in COMMIT_HOLD_OPTIONS:
                    defaults["commit_hold_sec"] = val
            except (TypeError, ValueError):
                pass
        if isinstance(data.get("enabled_devices"), dict):
            defaults["enabled_devices"] = {
                str(k).upper(): bool(v) for k, v in data["enabled_devices"].items()
            }
        else:
            migrated = {}
            if "sync_my2k_80" in data:
                migrated["4E80"] = bool(data["sync_my2k_80"])
            if "sync_my2k_1999" in data:
                migrated["1999"] = bool(data["sync_my2k_1999"])
            defaults["enabled_devices"] = migrated
    except (OSError, json.JSONDecodeError):
        pass

    return defaults


def save_config(cfg: dict):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def create_tray_icon_image():
    icon_path = resource_path("matrixsync.ico")
    if os.path.exists(icon_path):
        try:
            return Image.open(icon_path).convert("RGBA")
        except OSError:
            pass

    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.ellipse((4, 4, 60, 60), fill=(30, 34, 42, 255), outline=(240, 240, 240, 255), width=4)
    draw.line((32, 32, 32, 16), fill=(255, 255, 255, 255), width=4)
    draw.line((32, 32, 46, 32), fill=(100, 190, 255, 255), width=4)
    draw.ellipse((28, 28, 36, 36), fill=(255, 255, 255, 255))
    return img


def read_current_mode(device: hid.device, timeout_ms: int = 300):
    """Query current screen mode via AMK command 0x3A. Returns mode byte or None."""
    device.write([0x00, 0xFD, 0x3A] + [0x00] * 30)
    for _ in range(3):
        resp = device.read(64, timeout_ms)
        if not resp:
            break
        if len(resp) >= 4 and resp[0] == 0xFD and resp[1] == 0x3A:
            if resp[2] == 0xAA:
                return resp[3]
            return None
    return None


def probe_aux_support(paths: list) -> bool:
    """Return True if the device ACKs AMK command 0x3A (get screen mode)."""
    for path in paths:
        device = hid.device()
        try:
            device.open_path(path)
            if read_current_mode(device, timeout_ms=PROBE_TIMEOUT_MS) is not None:
                return True
        except Exception:
            continue
        finally:
            try:
                device.close()
            except Exception:
                pass
    return False


def discover_matrix_devices():
    """
    Enumerate all connected Matrix Lab HID devices (VID 0x4D58) exposing Usage Page 0xFF60
    and probe each for AMK auxiliary/screen mode support (0x3A).
    """
    grouped = {}
    for dev in hid.enumerate(VID, 0):
        if dev.get("usage_page") != USAGE_PAGE:
            continue
        pid = dev.get("product_id", 0)
        path = dev.get("path")
        if not pid or not path:
            continue

        if pid not in grouped:
            raw_name = (dev.get("product_string") or "").strip()
            name = raw_name or FALLBACK_NAMES.get(pid, f"Matrix Board (0x{pid:04X})")
            grouped[pid] = {
                "pid": pid,
                "pid_key": f"{pid:04X}",
                "name": name,
                "paths": [],
                "aux_supported": False,
            }
        if path not in grouped[pid]["paths"]:
            grouped[pid]["paths"].append(path)

    for info in grouped.values():
        info["aux_supported"] = probe_aux_support(info["paths"])

    return sorted(
        grouped.values(),
        key=lambda d: (0 if d["pid"] == NOSTATION_PID else 1, d["name"].lower(), d["pid"]),
    )


def get_paths_for_pid(pid: int) -> list:
    paths = []
    for dev in hid.enumerate(VID, pid):
        if dev.get("usage_page") == USAGE_PAGE:
            path = dev.get("path")
            if path and path not in paths:
                paths.append(path)
    return paths


def build_time_payload(now: datetime.datetime):
    year_hi = (now.year >> 8) & 0xFF
    year_lo = now.year & 0xFF
    weekday = now.isoweekday()
    return [
        0x00, 0xFD, 0x37,
        year_hi, year_lo,
        now.month, now.day, weekday,
        now.hour, now.minute, now.second
    ] + [0x00] * 22


def build_mode_payload(mode: int):
    return [0x00, 0xFD, 0x3B, mode & 0xFF] + [0x00] * 29


def sync_hid_paths(
    paths: list,
    time_payload: list,
    post_time_delay: float = 0.1,
    restore_mode: bool = False,
    commit_hold_sec: float = COMMIT_HOLD_SEC,
):
    """
    Sync RTC via 0x37.
    When restore_mode=True (NOSTATION), reads the current mode via 0x3A first;
    only bounces through COMMIT_MODE (Mode 2) and restores prev_mode if the board
    is in Mode 3 (0x02) or Mode 4 (0x03) so calendar year/date refresh cleanly.
    When restore_mode=False (MY-2K boards), switches to COMMIT_MODE (Clock).
    """
    commit_payload = build_mode_payload(COMMIT_MODE)
    last_mode = None

    for path in paths:
        device = hid.device()
        try:
            device.open_path(path)
            prev_mode = None
            if restore_mode:
                prev_mode = read_current_mode(device)
                if prev_mode is not None:
                    last_mode = prev_mode

            device.write(time_payload)

            if restore_mode:
                if prev_mode in REFRESH_REQUIRED_MODES:
                    time.sleep(post_time_delay)
                    device.write(commit_payload)
                    time.sleep(commit_hold_sec)
                    device.write(build_mode_payload(prev_mode))
            else:
                time.sleep(post_time_delay)
                device.write(commit_payload)
        finally:
            device.close()

    return last_mode


def set_device_mode_by_pid(pid: int, name: str, mode: int):
    try:
        paths = get_paths_for_pid(pid)
        if not paths:
            return False, "not_found", {"name": name}
        payload = build_mode_payload(mode)
        for path in paths:
            device = hid.device()
            try:
                device.open_path(path)
                device.write(payload)
            finally:
                device.close()
        return True, "switched_text", {"name": name}
    except Exception as exc:
        return False, "mode_failed", {"name": name, "exc": str(exc)}


def sync_single_device_by_pid(pid: int, name: str, commit_hold_sec: float = COMMIT_HOLD_SEC):
    try:
        paths = get_paths_for_pid(pid)
        if not paths:
            return False, "not_found", {"name": name}
        now = datetime.datetime.now()
        time_payload = build_time_payload(now)
        is_nostation = pid == NOSTATION_PID
        prev_mode = sync_hid_paths(
            paths,
            time_payload,
            post_time_delay=0.2 if is_nostation else 0.1,
            restore_mode=is_nostation,
            commit_hold_sec=commit_hold_sec,
        )
        ts = now.strftime("%Y-%m-%d %H:%M:%S")
        entries = [(name, prev_mode if is_nostation else None)]
        return True, "synced", {"ts": ts, "entries": entries}
    except Exception as exc:
        return False, "sync_failed_one", {"name": name, "exc": str(exc)}


def sync_enabled_devices(enabled_map: dict, commit_hold_sec: float = COMMIT_HOLD_SEC):
    try:
        devices = discover_matrix_devices()
        if not devices:
            return False, "no_devices", {}, devices

        now = datetime.datetime.now()
        time_payload = build_time_payload(now)
        entries = []

        for dev in devices:
            default_on = default_enabled_for_pid(dev["pid"])
            if not enabled_map.get(dev["pid_key"], default_on):
                continue

            is_nostation = dev["pid"] == NOSTATION_PID
            prev_mode = sync_hid_paths(
                dev["paths"],
                time_payload,
                post_time_delay=0.2 if is_nostation else 0.1,
                restore_mode=is_nostation,
                commit_hold_sec=commit_hold_sec,
            )
            entries.append((dev["name"], prev_mode if is_nostation else None))

        if not entries:
            return False, "all_off", {}, devices

        ts = now.strftime("%Y-%m-%d %H:%M:%S")
        return True, "synced", {"ts": ts, "entries": entries}, devices
    except Exception as exc:
        return False, "sync_failed", {"exc": str(exc)}, None


class App:
    WINDOW_WIDTH = 550
    BASE_HEIGHT = 316
    ROW_HEIGHT = 30

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("MatrixSync")
        self.root.geometry(f"{self.WINDOW_WIDTH}x{self.BASE_HEIGHT}")
        self.root.resizable(False, False)

        icon_path = resource_path("matrixsync.ico")
        if os.path.exists(icon_path):
            try:
                self.root.iconbitmap(icon_path)
            except tk.TclError:
                pass

        self.config = load_config()
        self.lang = self.config["language"]
        self.resync_interval_minutes = self.config["resync_interval_minutes"]
        self.commit_hold_sec = self.config["commit_hold_sec"]
        self._pending_wake_job = None
        self._pending_device_job = None
        self._pending_reconnect_job = None
        self._pending_periodic_job = None
        self._pending_reconnect_devices = {}
        self._connected_pids = set()
        self._sync_lock = threading.Lock()
        self._rendered_signature = None
        self._last_devices = []
        self._device_vars = {}
        self._status_state = ("ready", {})

        self.status_var = tk.StringVar(value=self.tr("ready"))
        self.startup_var = tk.BooleanVar(value=is_startup_enabled())
        self.minimized_var = tk.BooleanVar(value=self.config["start_minimized"])
        self.sync_on_start_var = tk.BooleanVar(value=self.config["sync_on_start"])
        self.resync_wake_var = tk.BooleanVar(value=self.config["resync_on_wake"])
        self.resync_timer_var = tk.StringVar()
        self.commit_hold_var = tk.StringVar()

        style = ttk.Style()
        style.configure("Big.TButton", font=("Segoe UI", 11, "bold"), padding=(10, 12))

        frame = ttk.Frame(root, padding=16)
        frame.pack(fill="both", expand=True)

        # Top bar: stacked Re-sync Timer + Sync Refreshrate (left), Language switcher (top-right)
        top_bar = ttk.Frame(frame)
        top_bar.pack(fill="x", pady=(0, 10))

        left_controls = ttk.Frame(top_bar)
        left_controls.pack(side="left", anchor="n")

        timer_row = ttk.Frame(left_controls)
        timer_row.pack(anchor="w")

        self.lbl_resync_timer = ttk.Label(timer_row, text=self.tr("resync_timer"))
        self.lbl_resync_timer.pack(side="left")

        self.resync_combo = ttk.Combobox(
            timer_row,
            textvariable=self.resync_timer_var,
            state="readonly",
            width=10,
        )
        self.resync_combo.pack(side="left", padx=(6, 6))
        self.resync_combo.bind("<<ComboboxSelected>>", self.on_resync_interval_change)

        self.lbl_resync_hint = ttk.Label(
            timer_row,
            text=self.tr("resync_hint"),
            font=("Segoe UI", 8),
            foreground="#6B7280",
        )
        self.lbl_resync_hint.pack(side="left")

        refresh_row = ttk.Frame(left_controls)
        refresh_row.pack(anchor="w", pady=(6, 0))

        self.lbl_sync_refresh = ttk.Label(refresh_row, text=self.tr("sync_refresh"))
        self.lbl_sync_refresh.pack(side="left")

        self.refresh_combo = ttk.Combobox(
            refresh_row,
            textvariable=self.commit_hold_var,
            state="readonly",
            width=6,
        )
        self.refresh_combo.pack(side="left", padx=(6, 6))
        self.refresh_combo.bind("<<ComboboxSelected>>", self.on_commit_hold_change)

        self.lbl_sync_refresh_hint = ttk.Label(
            refresh_row,
            text=self.tr("sync_refresh_hint"),
            font=("Segoe UI", 8),
            foreground="#6B7280",
        )
        self.lbl_sync_refresh_hint.pack(side="left")

        lang_box = tk.Frame(top_bar, bg="#D1D5DB", bd=1)
        lang_box.pack(side="right", anchor="n")

        self.btn_en = tk.Button(
            lang_box,
            text="English",
            relief="flat",
            bd=0,
            padx=10,
            pady=3,
            cursor="hand2",
            command=lambda: self.set_language("en"),
        )
        self.btn_en.pack(side="left")

        self.btn_zh = tk.Button(
            lang_box,
            text="中文",
            relief="flat",
            bd=0,
            padx=12,
            pady=3,
            cursor="hand2",
            command=lambda: self.set_language("zh"),
        )
        self.btn_zh.pack(side="left")

        self.sync_btn = ttk.Button(
            frame,
            text=self.tr("sync_btn"),
            style="Big.TButton",
            command=self.run_sync,
        )
        self.sync_btn.pack(fill="x", pady=(0, 10))

        ttk.Label(frame, textvariable=self.status_var, wraplength=self.WINDOW_WIDTH - 40).pack(
            pady=(0, 12)
        )

        self.chk_startup = ttk.Checkbutton(
            frame,
            text=self.tr("startup"),
            variable=self.startup_var,
            command=self.on_startup_toggle,
        )
        self.chk_startup.pack(anchor="w", pady=2)

        self.chk_minimized = ttk.Checkbutton(
            frame,
            text=self.tr("minimized"),
            variable=self.minimized_var,
            command=self.on_config_toggle,
        )
        self.chk_minimized.pack(anchor="w", pady=2)

        self.chk_sync_start = ttk.Checkbutton(
            frame,
            text=self.tr("sync_on_start"),
            variable=self.sync_on_start_var,
            command=self.on_config_toggle,
        )
        self.chk_sync_start.pack(anchor="w", pady=2)

        self.chk_resync_wake = ttk.Checkbutton(
            frame,
            text=self.tr("resync_wake"),
            variable=self.resync_wake_var,
            command=self.on_config_toggle,
        )
        self.chk_resync_wake.pack(anchor="w", pady=2)

        self.separator = ttk.Separator(frame, orient="horizontal")
        self.devices_frame = ttk.Frame(frame)

        self._update_lang_buttons()
        self._refresh_resync_combo()
        self._refresh_hold_combo()

        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.root.bind("<Unmap>", self.on_unmap)

        # System tray icon (dynamic labels follow active language)
        self.tray_icon = pystray.Icon(
            APP_NAME,
            create_tray_icon_image(),
            "MatrixSync",
            menu=pystray.Menu(
                pystray.MenuItem(lambda _: self.tr("tray_open"), self._tray_open, default=True),
                pystray.MenuItem(lambda _: self.tr("tray_sync"), self._tray_sync),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem(lambda _: self.tr("tray_exit"), self._tray_exit),
            ),
        )
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

        # Native Win32 Sleep/Wake + USB Hot-Plug + Unlock + Single-Instance listener
        self.power_listener = WindowsPowerListener(
            self.on_system_wake,
            self.on_existing_instance_ping,
            self.on_device_change,
        )
        self.power_listener.start()

        # Initial device scan (do not fire reconnect sync on cold start)
        self.refresh_devices_async(trigger_reconnect_sync=False)

        # Start periodic re-sync timer if enabled
        self.schedule_periodic_sync()

        # Clock-jump fallback watcher
        threading.Thread(target=self.wake_watcher, daemon=True).start()

        if not self.minimized_var.get():
            self.root.deiconify()

        if self.sync_on_start_var.get():
            self.root.after(2000, self.run_sync)

    def tr(self, key: str, **kwargs) -> str:
        table = TRANSLATIONS.get(self.lang, TRANSLATIONS["en"])
        template = table.get(key, TRANSLATIONS["en"].get(key, key))
        return template.format(**kwargs) if kwargs else template

    def _refresh_resync_combo(self):
        labels = [self.tr(f"interval_{m}") for m in RESYNC_INTERVAL_MINUTES]
        self.resync_combo["values"] = labels
        idx = RESYNC_INTERVAL_MINUTES.index(self.resync_interval_minutes)
        self.resync_combo.current(idx)

    def _refresh_hold_combo(self):
        labels = [f"{sec:.1f}s" for sec in COMMIT_HOLD_OPTIONS]
        self.refresh_combo["values"] = labels
        idx = COMMIT_HOLD_OPTIONS.index(self.commit_hold_sec)
        self.refresh_combo.current(idx)

    def on_resync_interval_change(self, _event=None):
        idx = self.resync_combo.current()
        if 0 <= idx < len(RESYNC_INTERVAL_MINUTES):
            self.resync_interval_minutes = RESYNC_INTERVAL_MINUTES[idx]
            self.config["resync_interval_minutes"] = self.resync_interval_minutes
            save_config(self.config)
            self.schedule_periodic_sync()
        self.resync_combo.selection_clear()

    def on_commit_hold_change(self, _event=None):
        idx = self.refresh_combo.current()
        if 0 <= idx < len(COMMIT_HOLD_OPTIONS):
            self.commit_hold_sec = COMMIT_HOLD_OPTIONS[idx]
            self.config["commit_hold_sec"] = self.commit_hold_sec
            save_config(self.config)
        self.refresh_combo.selection_clear()

    def schedule_periodic_sync(self):
        if self._pending_periodic_job is not None:
            self.root.after_cancel(self._pending_periodic_job)
            self._pending_periodic_job = None

        if self.resync_interval_minutes > 0:
            delay_ms = self.resync_interval_minutes * 60 * 1000
            self._pending_periodic_job = self.root.after(delay_ms, self._execute_periodic_sync)

    def _execute_periodic_sync(self):
        self._pending_periodic_job = None
        if self.resync_interval_minutes > 0:
            self.run_sync()

    def _format_status(self, key: str, data: dict) -> str:
        if key == "synced":
            labels = []
            for name, prev_mode in data["entries"]:
                if prev_mode is None:
                    labels.append(name)
                elif prev_mode == 5:
                    labels.append(f"{name} ({self.tr('mode_off')})")
                else:
                    labels.append(f"{name} ({self.tr('mode_num', n=prev_mode + 1)})")
            return self.tr("synced", ts=data["ts"], summary=", ".join(labels))
        return self.tr(key, **data)

    def set_status_state(self, key: str, data: dict = None):
        data = data or {}
        self._status_state = (key, data)
        self.status_var.set(self._format_status(key, data))

    def _update_lang_buttons(self):
        active_cfg = {
            "bg": "#0078D4",
            "fg": "#FFFFFF",
            "activebackground": "#006CBE",
            "activeforeground": "#FFFFFF",
            "font": ("Segoe UI", 9, "bold"),
        }
        inactive_cfg = {
            "bg": "#F3F4F6",
            "fg": "#374151",
            "activebackground": "#E5E7EB",
            "activeforeground": "#111827",
            "font": ("Segoe UI", 9, "normal"),
        }
        self.btn_en.configure(**(active_cfg if self.lang == "en" else inactive_cfg))
        self.btn_zh.configure(**(active_cfg if self.lang == "zh" else inactive_cfg))

    def set_language(self, lang: str):
        if lang not in TRANSLATIONS or lang == self.lang:
            return
        self.lang = lang
        self.config["language"] = lang
        save_config(self.config)

        self._update_lang_buttons()
        self.lbl_resync_timer.configure(text=self.tr("resync_timer"))
        self.lbl_resync_hint.configure(text=self.tr("resync_hint"))
        self.lbl_sync_refresh.configure(text=self.tr("sync_refresh"))
        self.lbl_sync_refresh_hint.configure(text=self.tr("sync_refresh_hint"))
        self._refresh_resync_combo()
        self.sync_btn.configure(text=self.tr("sync_btn"))
        self.chk_startup.configure(text=self.tr("startup"))
        self.chk_minimized.configure(text=self.tr("minimized"))
        self.chk_sync_start.configure(text=self.tr("sync_on_start"))
        self.chk_resync_wake.configure(text=self.tr("resync_wake"))

        key, data = self._status_state
        self.status_var.set(self._format_status(key, data))

        # Re-render device rows so status tags switch language immediately
        self._rendered_signature = None
        self.refresh_devices(self._last_devices, trigger_reconnect_sync=False)

        try:
            self.tray_icon.update_menu()
        except Exception:
            pass

    def refresh_devices_async(self, trigger_reconnect_sync: bool = False):
        def _probe_worker():
            with self._sync_lock:
                devices = discover_matrix_devices()
            self.root.after(
                0,
                lambda d=devices: self.refresh_devices(
                    d, trigger_reconnect_sync=trigger_reconnect_sync
                ),
            )

        threading.Thread(target=_probe_worker, daemon=True).start()

    def refresh_devices(self, devices=None, trigger_reconnect_sync: bool = False):
        if devices is None:
            self.refresh_devices_async(trigger_reconnect_sync=trigger_reconnect_sync)
            return

        self._last_devices = devices
        current_pids = {d["pid_key"] for d in devices}
        newly_connected = [d for d in devices if d["pid_key"] not in self._connected_pids]
        self._connected_pids = current_pids

        if trigger_reconnect_sync and newly_connected:
            enabled_map = self.config["enabled_devices"]
            queued = False
            for dev in newly_connected:
                if enabled_map.get(dev["pid_key"], default_enabled_for_pid(dev["pid"])):
                    self._pending_reconnect_devices[dev["pid_key"]] = (dev["pid"], dev["name"])
                    queued = True
            if queued:
                self.schedule_reconnect_sync()

        signature = (
            self.lang,
            tuple((d["pid_key"], d["name"], d["aux_supported"]) for d in devices),
        )
        if signature == self._rendered_signature:
            return
        self._rendered_signature = signature

        for child in self.devices_frame.winfo_children():
            child.destroy()
        self._device_vars.clear()

        if not devices:
            self.separator.pack_forget()
            self.devices_frame.pack_forget()
            self.root.geometry(f"{self.WINDOW_WIDTH}x{self.BASE_HEIGHT}")
            return

        self.separator.pack(fill="x", pady=(12, 10))
        self.devices_frame.pack(fill="x")

        enabled_map = self.config["enabled_devices"]
        for idx, dev in enumerate(devices):
            pid = dev["pid"]
            pid_key = dev["pid_key"]
            name = dev["name"]
            aux_ok = dev["aux_supported"]
            var = tk.BooleanVar(value=enabled_map.get(pid_key, default_enabled_for_pid(pid)))
            self._device_vars[pid_key] = var

            row = ttk.Frame(self.devices_frame)
            pad_bottom = 0 if idx == len(devices) - 1 else 8
            row.pack(fill="x", pady=(0, pad_bottom))

            ttk.Label(row, text=name).pack(side="left")

            tag_text = self.tr("aux_ok") if aux_ok else self.tr("aux_bad")
            tag_color = "#107C10" if aux_ok else "#C42B1C"
            ttk.Label(row, text=tag_text, foreground=tag_color).pack(side="left", padx=(6, 0))

            ToggleSwitch(
                row,
                variable=var,
                command=lambda p=pid, k=pid_key, n=name, v=var: self.on_device_toggle(p, k, n, v),
            ).pack(side="right")

        new_height = self.BASE_HEIGHT + 24 + len(devices) * self.ROW_HEIGHT
        self.root.geometry(f"{self.WINDOW_WIDTH}x{new_height}")

    def schedule_reconnect_sync(self):
        if self._pending_reconnect_job is not None:
            self.root.after_cancel(self._pending_reconnect_job)
        self._pending_reconnect_job = self.root.after(
            RECONNECT_SYNC_DELAY_MS, self._execute_reconnect_sync
        )

    def _execute_reconnect_sync(self):
        self._pending_reconnect_job = None
        pending = dict(self._pending_reconnect_devices)
        self._pending_reconnect_devices.clear()
        if not pending:
            return

        enabled_map = dict(self.config["enabled_devices"])
        hold_sec = self.commit_hold_sec
        targets = [
            (pid, name)
            for pid_key, (pid, name) in pending.items()
            if enabled_map.get(pid_key, default_enabled_for_pid(pid))
        ]
        if not targets:
            return

        def _worker():
            with self._sync_lock:
                for pid, name in targets:
                    self.root.after(0, lambda n=name: self.set_status_state("syncing_one", {"name": n}))
                    _, key, data = sync_single_device_by_pid(pid, name, commit_hold_sec=hold_sec)
                    self.root.after(0, lambda k=key, d=data: self.set_status_state(k, d))

        threading.Thread(target=_worker, daemon=True).start()

    def on_device_change(self):
        self.root.after(0, self.schedule_device_refresh)

    def schedule_device_refresh(self):
        if self._pending_device_job is not None:
            self.root.after_cancel(self._pending_device_job)
        self._pending_device_job = self.root.after(400, self._execute_device_refresh)

    def _execute_device_refresh(self):
        self._pending_device_job = None
        self.refresh_devices_async(trigger_reconnect_sync=True)

    def on_device_toggle(self, pid: int, pid_key: str, name: str, var: tk.BooleanVar):
        is_on = var.get()
        self.config["enabled_devices"][pid_key] = is_on
        save_config(self.config)

        if is_on:
            hold_sec = self.commit_hold_sec

            def _sync_one():
                with self._sync_lock:
                    self.root.after(0, lambda: self.set_status_state("syncing_one", {"name": name}))
                    _, key, data = sync_single_device_by_pid(pid, name, commit_hold_sec=hold_sec)
                    self.root.after(0, lambda k=key, d=data: self.set_status_state(k, d))

            threading.Thread(target=_sync_one, daemon=True).start()
        elif pid != NOSTATION_PID:
            def _revert_text():
                with self._sync_lock:
                    _, key, data = set_device_mode_by_pid(pid, name, TEXT_MODE)
                    self.root.after(0, lambda k=key, d=data: self.set_status_state(k, d))

            threading.Thread(target=_revert_text, daemon=True).start()

    def run_sync(self):
        self.schedule_periodic_sync()
        enabled_snapshot = dict(self.config["enabled_devices"])
        hold_sec = self.commit_hold_sec

        def _worker():
            if not self._sync_lock.acquire(blocking=False):
                return
            try:
                self.root.after(0, lambda: self.set_status_state("syncing"))
                _, key, data, devices = sync_enabled_devices(
                    enabled_snapshot, commit_hold_sec=hold_sec
                )
                self.root.after(0, lambda k=key, d=data: self.set_status_state(k, d))
                if devices is not None:
                    self.root.after(0, lambda d=devices: self.refresh_devices(d))
            finally:
                self._sync_lock.release()

        threading.Thread(target=_worker, daemon=True).start()

    def on_system_wake(self):
        if self.resync_wake_var.get():
            self.root.after(0, self.schedule_wake_sync)

    def on_existing_instance_ping(self):
        self.root.after(0, self.show_window)

    def schedule_wake_sync(self):
        if not self.resync_wake_var.get():
            return
        if self._pending_wake_job is not None:
            self.root.after_cancel(self._pending_wake_job)
        self._pending_wake_job = self.root.after(5000, self._execute_wake_sync)

    def _execute_wake_sync(self):
        self._pending_wake_job = None
        if self.resync_wake_var.get():
            self.run_sync()

    def on_startup_toggle(self):
        set_startup(self.startup_var.get())

    def on_config_toggle(self):
        self.config["start_minimized"] = self.minimized_var.get()
        self.config["sync_on_start"] = self.sync_on_start_var.get()
        self.config["resync_on_wake"] = self.resync_wake_var.get()
        save_config(self.config)

    def on_unmap(self, event):
        if event.widget is self.root and self.root.state() == "iconic":
            self.root.after(10, self.hide_to_tray)

    def hide_to_tray(self):
        self.root.withdraw()

    def show_window(self):
        self.refresh_devices_async(trigger_reconnect_sync=False)
        self.root.deiconify()
        self.root.state("normal")
        self.root.lift()
        self.root.focus_force()

    def _tray_open(self, icon=None, item=None):
        self.root.after(0, self.show_window)

    def _tray_sync(self, icon=None, item=None):
        self.root.after(0, self.run_sync)

    def _tray_exit(self, icon=None, item=None):
        self.power_listener.stop()
        self.tray_icon.stop()
        self.root.after(0, self.root.destroy)

    def wake_watcher(self):
        last_tick = time.time()
        while True:
            time.sleep(10)
            now = time.time()
            if now - last_tick > 25 and self.resync_wake_var.get():
                self.root.after(0, self.schedule_wake_sync)
            last_tick = now


if __name__ == "__main__":
    _instance_mutex = acquire_single_instance()
    if not _instance_mutex:
        sys.exit(0)

    root = tk.Tk()
    root.withdraw()
    App(root)
    root.mainloop()