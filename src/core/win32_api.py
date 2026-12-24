"""
Couche Win32 API 64-bit stricte pour Fusdo Manager.

Garanties système :
- Déclarations argtypes / restype 64-bit complètes sur toutes les fonctions appelées
- Zéro Thread ID figé à l'import : lecture dynamique de GetCurrentThreadId() dans le thread appelant
- Bascule de focus Windows 11 sans jamais attacher le thread GUI Tkinter ni chaîner deux clients Unity
- Timer haute résolution (1 ms) borné dans un context manager ref-compté (0 % actif au repos)
- Relâchement matériel complet des modificateurs (wScan + KEYEVENTF_EXTENDEDKEY + masque anti-menu Alt)
- Structures et primitives natives pour Win32 Raw Input (WM_INPUT) sur HWND_MESSAGE
"""

from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import os
import threading
import time
from typing import Any, Dict, Optional, Tuple

from ..utils.logger import get_logger

logger = get_logger("win32_api")

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

try:
    winmm = ctypes.WinDLL("winmm", use_last_error=True)
except OSError:
    winmm = None

try:
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
except OSError:
    dwmapi = None

# Type 64-bit signé pour LRESULT
LRESULT = ctypes.c_ssize_t

# --- Constantes Win32 ---
GA_ROOT = 2
SW_RESTORE = 9
MONITOR_DEFAULTTONEAREST = 2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
TOKEN_QUERY = 0x0008
TOKEN_ELEVATION_CLASS = 20
ERROR_ACCESS_DENIED = 5

HWND_MESSAGE = wintypes.HWND(-3)

WM_INPUT = 0x00FF
WM_HOTKEY = 0x0312
WM_APP = 0x8000

RID_INPUT = 0x10000003
RIM_TYPEMOUSE = 0
RIM_TYPEKEYBOARD = 1
RIDEV_REMOVE = 0x00000001
RIDEV_INPUTSINK = 0x00000100
RI_MOUSE_LEFT_BUTTON_DOWN = 0x0001
RI_MOUSE_LEFT_BUTTON_UP = 0x0002
RI_KEY_BREAK = 0x0001

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
MAPVK_VK_TO_VSC = 0

VK_LBUTTON = 0x01
VK_TAB = 0x09
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_MENU = 0x12
VK_SPACE = 0x20
VK_LSHIFT = 0xA0
VK_RSHIFT = 0xA1
VK_LCONTROL = 0xA2
VK_RCONTROL = 0xA3
VK_LMENU = 0xA4
VK_RMENU = 0xA5
# Touche virtuelle non assignée utilisée par les outils Win32 (ex: AutoHotkey #MenuMaskKey)
# pour empêcher DefWindowProc d'activer la barre de menu (SC_KEYMENU) au relâchement de Alt.
VK_MENU_MASK = 0xE8

# Signature magique injectée dans dwExtraInfo pour identifier nos propres clics SendInput
FUSDO_EXTRA_INFO = 0x46555344

EXTENDED_VKS = frozenset({VK_RCONTROL, VK_RMENU})

# Paires (spécifiques gauche/droite) puis touches simples pour éviter les doublons KEYUP
SPECIFIC_MODIFIER_GROUPS: Tuple[Tuple[int, int, int], ...] = (
    (VK_CONTROL, VK_LCONTROL, VK_RCONTROL),
    (VK_SHIFT, VK_LSHIFT, VK_RSHIFT),
    (VK_MENU, VK_LMENU, VK_RMENU),
)
SINGLE_MODIFIER_VKS: Tuple[int, ...] = (VK_TAB, VK_SPACE)

WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)


# --- Structures Win32 64-bit ---
class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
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
    _fields_ = [
        ("type", wintypes.DWORD),
        ("u", _INPUT_UNION),
    ]


class MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


class RAWINPUTDEVICE(ctypes.Structure):
    _fields_ = [
        ("usUsagePage", wintypes.USHORT),
        ("usUsage", wintypes.USHORT),
        ("dwFlags", wintypes.DWORD),
        ("hwndTarget", wintypes.HWND),
    ]


class RAWINPUTHEADER(ctypes.Structure):
    _fields_ = [
        ("dwType", wintypes.DWORD),
        ("dwSize", wintypes.DWORD),
        ("hDevice", wintypes.HANDLE),
        ("wParam", wintypes.WPARAM),
    ]


class RAWMOUSE(ctypes.Structure):
    _fields_ = [
        ("usFlags", wintypes.USHORT),
        ("_pad", wintypes.USHORT),
        ("usButtonFlags", wintypes.USHORT),
        ("usButtonData", wintypes.USHORT),
        ("ulRawButtons", wintypes.ULONG),
        ("lLastX", wintypes.LONG),
        ("lLastY", wintypes.LONG),
        ("ulExtraInformation", wintypes.ULONG),
    ]


class RAWKEYBOARD(ctypes.Structure):
    _fields_ = [
        ("MakeCode", wintypes.USHORT),
        ("Flags", wintypes.USHORT),
        ("Reserved", wintypes.USHORT),
        ("VKey", wintypes.USHORT),
        ("Message", wintypes.UINT),
        ("ExtraInformation", wintypes.ULONG),
    ]


class _RAWINPUT_UNION(ctypes.Union):
    _fields_ = [
        ("mouse", RAWMOUSE),
        ("keyboard", RAWKEYBOARD),
    ]


class RAWINPUT(ctypes.Structure):
    _fields_ = [
        ("header", RAWINPUTHEADER),
        ("data", _RAWINPUT_UNION),
    ]


# --- Déclarations strictes des signatures Win32 64-bit ---
if hasattr(user32, "SetProcessDpiAwarenessContext"):
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL

if hasattr(user32, "SetProcessDPIAware"):
    user32.SetProcessDPIAware.argtypes = []
    user32.SetProcessDPIAware.restype = wintypes.BOOL

if hasattr(user32, "GetDpiForSystem"):
    user32.GetDpiForSystem.argtypes = []
    user32.GetDpiForSystem.restype = wintypes.UINT

user32.GetForegroundWindow.argtypes = []
user32.GetForegroundWindow.restype = wintypes.HWND

user32.IsWindow.argtypes = [wintypes.HWND]
user32.IsWindow.restype = wintypes.BOOL

user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.IsWindowVisible.restype = wintypes.BOOL

user32.IsIconic.argtypes = [wintypes.HWND]
user32.IsIconic.restype = wintypes.BOOL

user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
user32.GetWindowTextLengthW.restype = ctypes.c_int

user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int

user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetClassNameW.restype = ctypes.c_int

user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD

user32.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
user32.EnumWindows.restype = wintypes.BOOL

user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClientRect.restype = wintypes.BOOL

user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
user32.ClientToScreen.restype = wintypes.BOOL

user32.WindowFromPoint.argtypes = [wintypes.POINT]
user32.WindowFromPoint.restype = wintypes.HWND

user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetAncestor.restype = wintypes.HWND

user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
user32.GetCursorPos.restype = wintypes.BOOL

user32.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
user32.SetCursorPos.restype = wintypes.BOOL

user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
user32.AttachThreadInput.restype = wintypes.BOOL

user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
user32.ShowWindow.restype = wintypes.BOOL

user32.BringWindowToTop.argtypes = [wintypes.HWND]
user32.BringWindowToTop.restype = wintypes.BOOL

user32.SetForegroundWindow.argtypes = [wintypes.HWND]
user32.SetForegroundWindow.restype = wintypes.BOOL

user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
user32.GetAsyncKeyState.restype = wintypes.SHORT

user32.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
user32.MapVirtualKeyW.restype = wintypes.UINT

user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
user32.SendInput.restype = wintypes.UINT

user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.MonitorFromWindow.restype = wintypes.HMONITOR

user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
user32.GetMonitorInfoW.restype = wintypes.BOOL

user32.CreateWindowExW.argtypes = [
    wintypes.DWORD,
    wintypes.LPCWSTR,
    wintypes.LPCWSTR,
    wintypes.DWORD,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    ctypes.c_int,
    wintypes.HWND,
    wintypes.HANDLE,
    wintypes.HANDLE,
    wintypes.LPVOID,
]
user32.CreateWindowExW.restype = wintypes.HWND

user32.DestroyWindow.argtypes = [wintypes.HWND]
user32.DestroyWindow.restype = wintypes.BOOL

user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.DefWindowProcW.restype = LRESULT

user32.RegisterRawInputDevices.argtypes = [ctypes.POINTER(RAWINPUTDEVICE), wintypes.UINT, wintypes.UINT]
user32.RegisterRawInputDevices.restype = wintypes.BOOL

user32.GetRawInputData.argtypes = [
    wintypes.LPARAM,
    wintypes.UINT,
    wintypes.LPVOID,
    ctypes.POINTER(wintypes.UINT),
    wintypes.UINT,
]
user32.GetRawInputData.restype = wintypes.UINT

user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
user32.RegisterHotKey.restype = wintypes.BOOL

user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
user32.UnregisterHotKey.restype = wintypes.BOOL

user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
user32.GetMessageW.restype = ctypes.c_int

user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
user32.PostMessageW.restype = wintypes.BOOL

kernel32.GetCurrentThreadId.argtypes = []
kernel32.GetCurrentThreadId.restype = wintypes.DWORD

kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE

kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CloseHandle.restype = wintypes.BOOL

kernel32.QueryFullProcessImageNameW.argtypes = [
    wintypes.HANDLE,
    wintypes.DWORD,
    wintypes.LPWSTR,
    ctypes.POINTER(wintypes.DWORD),
]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

kernel32.GetCurrentProcess.argtypes = []
kernel32.GetCurrentProcess.restype = wintypes.HANDLE

advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
advapi32.OpenProcessToken.restype = wintypes.BOOL

advapi32.GetTokenInformation.argtypes = [
    wintypes.HANDLE,
    ctypes.c_int,
    wintypes.LPVOID,
    wintypes.DWORD,
    ctypes.POINTER(wintypes.DWORD),
]
advapi32.GetTokenInformation.restype = wintypes.BOOL

if winmm is not None:
    winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
    winmm.timeBeginPeriod.restype = wintypes.UINT
    winmm.timeEndPeriod.argtypes = [wintypes.UINT]
    winmm.timeEndPeriod.restype = wintypes.UINT

if dwmapi is not None and hasattr(dwmapi, "DwmSetWindowAttribute"):
    dwmapi.DwmSetWindowAttribute.argtypes = [
        wintypes.HWND,
        wintypes.DWORD,
        wintypes.LPCVOID,
        wintypes.DWORD,
    ]
    dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long


def enable_dpi_awareness() -> None:
    """Active le mode Per-Monitor DPI Aware V2 sous Windows 10/11."""
    if hasattr(user32, "SetProcessDpiAwarenessContext"):
        if user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    if hasattr(user32, "SetProcessDPIAware"):
        user32.SetProcessDPIAware()


enable_dpi_awareness()


def apply_dark_titlebar(hwnd: int) -> None:
    """Active la barre de titre sombre native Windows 11 sur une fenêtre."""
    if not hwnd or dwmapi is None or not hasattr(dwmapi, "DwmSetWindowAttribute"):
        return
    val = ctypes.c_int(1)
    dwmapi.DwmSetWindowAttribute(
        wintypes.HWND(hwnd),
        DWMWA_USE_IMMERSIVE_DARK_MODE,
        ctypes.byref(val),
        ctypes.sizeof(val),
    )


# --- Timer haute résolution borné (0 % actif au repos) ---
_timer_lock = threading.Lock()
_timer_refcount = 0


@contextmanager
def high_res_timer():
    """
    Active `timeBeginPeriod(1)` uniquement pendant l'exécution d'une réplication,
    puis restaure immédiatement la résolution par défaut du noyau Windows (15,6 ms).
    """
    global _timer_refcount
    if winmm is not None:
        with _timer_lock:
            if _timer_refcount == 0:
                winmm.timeBeginPeriod(1)
            _timer_refcount += 1
    try:
        yield
    finally:
        if winmm is not None:
            with _timer_lock:
                _timer_refcount = max(0, _timer_refcount - 1)
                if _timer_refcount == 0:
                    winmm.timeEndPeriod(1)


# --- Primitives Fenêtres & Processus ---
def get_foreground_window() -> int:
    """Retourne le HWND de la fenêtre actuellement au premier plan."""
    return int(user32.GetForegroundWindow() or 0)


def get_window_text(hwnd: int) -> str:
    """Retourne le titre de la fenêtre."""
    length = user32.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buff = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(hwnd, buff, length + 1)
    return buff.value


def get_window_class_name(hwnd: int) -> str:
    """Retourne le nom de la classe Win32 de la fenêtre."""
    buff = ctypes.create_unicode_buffer(256)
    length = user32.GetClassNameW(hwnd, buff, 256)
    return buff.value if length > 0 else ""


def get_window_process_name(hwnd: int) -> str:
    """Retourne le nom de l'exécutable associé au HWND sans ouvrir de handle inutilement."""
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == 0:
        return ""

    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h_proc:
        return ""

    try:
        size = wintypes.DWORD(512)
        buff = ctypes.create_unicode_buffer(512)
        if kernel32.QueryFullProcessImageNameW(h_proc, 0, buff, ctypes.byref(size)):
            return os.path.basename(buff.value)
        return ""
    finally:
        kernel32.CloseHandle(h_proc)


def _is_process_elevated(h_proc: int) -> bool:
    """Indique si le processus tourne en administrateur (accès au jeton refusé = plus privilégié que nous)."""
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(h_proc, TOKEN_QUERY, ctypes.byref(token)):
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        elevated = wintypes.DWORD()
        size = wintypes.DWORD()
        ok = advapi32.GetTokenInformation(
            token, TOKEN_ELEVATION_CLASS, ctypes.byref(elevated), ctypes.sizeof(elevated), ctypes.byref(size)
        )
        return bool(ok and elevated.value)
    finally:
        kernel32.CloseHandle(token)


def needs_admin_for_window(hwnd: int) -> bool:
    """True si la fenêtre tourne en administrateur alors que Fusdo Manager non (Windows bloque alors les clics)."""
    if _is_process_elevated(kernel32.GetCurrentProcess()):
        return False
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if pid.value == 0:
        return False
    h_proc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not h_proc:
        return ctypes.get_last_error() == ERROR_ACCESS_DENIED
    try:
        return _is_process_elevated(h_proc)
    finally:
        kernel32.CloseHandle(h_proc)


def get_client_rect(hwnd: int) -> Optional[Dict[str, int]]:
    """Retourne le rectangle client en coordonnées écran physiques."""
    rect = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        return None

    pt = wintypes.POINT(0, 0)
    if not user32.ClientToScreen(hwnd, ctypes.byref(pt)):
        return None

    width = rect.right - rect.left
    height = rect.bottom - rect.top
    return {
        "x": pt.x,
        "y": pt.y,
        "width": width,
        "height": height,
        "right": pt.x + width,
        "bottom": pt.y + height,
    }


def get_window_at_point(x: int, y: int) -> int:
    """Retourne le HWND racine situé sous les coordonnées écran (x, y)."""
    pt = wintypes.POINT(int(x), int(y))
    hwnd = user32.WindowFromPoint(pt)
    if not hwnd:
        return 0
    root = user32.GetAncestor(hwnd, GA_ROOT)
    return int(root if root else hwnd)


def get_cursor_position() -> Tuple[int, int]:
    """Retourne la position physique actuelle du curseur (x, y)."""
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return int(pt.x), int(pt.y)


def set_cursor_position(x: int, y: int) -> None:
    """Positionne le curseur physique aux coordonnées écran spécifiées."""
    user32.SetCursorPos(int(x), int(y))


def is_key_pressed(vk: int) -> bool:
    """Indique si la touche virtuelle `vk` est actuellement enfoncée."""
    return bool(user32.GetAsyncKeyState(vk) & 0x8000)


def bring_window_to_top(hwnd: int) -> bool:
    """
    Bascule `hwnd` au premier plan sous Windows 11 de manière sûre :
    1. Chemin direct SetForegroundWindow (zéro couplage de file d'entrée).
    2. Déverrouillage du Foreground Lock via un événement SendInput neutre (dx=0, dy=0).
    3. Secours minimaliste : attache uniquement le thread appelant (`GetCurrentThreadId()`,
       sans fenêtre GUI) au seul `fg_thread` pendant l'appel instantané, sans aucun sleep
       et sans jamais chaîner le thread Tkinter ni deux processus Unity entre eux.
    """
    if not hwnd or not user32.IsWindow(hwnd):
        return False

    fg_hwnd = user32.GetForegroundWindow()
    if fg_hwnd == hwnd and not user32.IsIconic(hwnd):
        return True

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)

    user32.SetForegroundWindow(hwnd)
    if user32.GetForegroundWindow() == hwnd:
        return True

    # Déverrouillage standard du Foreground Lock Windows 11 par input neutre
    noop = INPUT()
    noop.type = INPUT_MOUSE
    noop.u.mi.dwFlags = MOUSEEVENTF_MOVE
    noop.u.mi.dwExtraInfo = FUSDO_EXTRA_INFO
    user32.SendInput(1, ctypes.byref(noop), ctypes.sizeof(INPUT))

    user32.BringWindowToTop(hwnd)
    user32.SetForegroundWindow(hwnd)
    if user32.GetForegroundWindow() == hwnd:
        return True

    # Secours strict sur le thread worker courant uniquement (jamais le thread GUI)
    cur_tid = kernel32.GetCurrentThreadId()
    fg_hwnd = user32.GetForegroundWindow()
    fg_thread = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0

    attached = False
    try:
        if fg_thread and fg_thread != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_thread, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(cur_tid, fg_thread, False)

    return bool(user32.GetForegroundWindow() == hwnd)


def _fill_key_input(entry: INPUT, vk: int, key_up: bool) -> None:
    entry.type = INPUT_KEYBOARD
    entry.u.ki.wVk = vk
    entry.u.ki.wScan = user32.MapVirtualKeyW(vk, MAPVK_VK_TO_VSC)
    flags = KEYEVENTF_KEYUP if key_up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    entry.u.ki.dwFlags = flags
    entry.u.ki.dwExtraInfo = FUSDO_EXTRA_INFO


def release_all_modifiers() -> None:
    """
    Relâche atomiquement uniquement les touches modificatrices réellement enfoncées :
    - Renseigne systématiquement le scan code matériel (`MapVirtualKeyW`)
    - Ajoute `KEYEVENTF_EXTENDEDKEY` pour `VK_RCONTROL` et `VK_RMENU` (`AltGr` AZERTY)
    - Insère une frappe masque silencieuse (`VK_MENU_MASK = 0xE8`) avant le relâchement de `Alt`
      pour empêcher Windows (`DefWindowProc`) d'activer la barre de menu (`SC_KEYMENU`).
    """
    pressed_vks = []
    has_alt = False

    for generic_vk, left_vk, right_vk in SPECIFIC_MODIFIER_GROUPS:
        left_down = is_key_pressed(left_vk)
        right_down = is_key_pressed(right_vk)
        if left_down:
            pressed_vks.append(left_vk)
        if right_down:
            pressed_vks.append(right_vk)
        if not left_down and not right_down and is_key_pressed(generic_vk):
            pressed_vks.append(left_vk)
        if generic_vk == VK_MENU and (left_down or right_down or is_key_pressed(generic_vk)):
            has_alt = True

    for vk in SINGLE_MODIFIER_VKS:
        if is_key_pressed(vk):
            pressed_vks.append(vk)

    if not pressed_vks:
        return

    extra_mask = 2 if has_alt else 0
    total = extra_mask + len(pressed_vks)
    inputs = (INPUT * total)()
    idx = 0

    if has_alt:
        _fill_key_input(inputs[0], VK_MENU_MASK, key_up=False)
        _fill_key_input(inputs[1], VK_MENU_MASK, key_up=True)
        idx = 2

    for vk in pressed_vks:
        _fill_key_input(inputs[idx], vk, key_up=True)
        idx += 1

    sent = user32.SendInput(total, inputs, ctypes.sizeof(INPUT))
    if sent != total:
        logger.debug("SendInput(release_all_modifiers) partiel: %d/%d (err=%d)", sent, total, ctypes.get_last_error())


def send_hardware_click(
    screen_x: int,
    screen_y: int,
    hold_ms: float = 8.0,
    pre_delay_s: float = 0.001,
) -> bool:
    """
    Exécute un clic matériel marqué (`FUSDO_EXTRA_INFO`) reconnu nativement par Unity.
    Retourne False si Windows (ex: isolation UIPI sans droits Admin) a rejeté l'injection.
    """
    user32.SetCursorPos(int(screen_x), int(screen_y))
    if pre_delay_s > 0:
        time.sleep(pre_delay_s)

    down = INPUT()
    down.type = INPUT_MOUSE
    down.u.mi.dwFlags = MOUSEEVENTF_LEFTDOWN
    down.u.mi.dwExtraInfo = FUSDO_EXTRA_INFO
    sent_down = user32.SendInput(1, ctypes.byref(down), ctypes.sizeof(INPUT))

    if hold_ms > 0:
        time.sleep(hold_ms / 1000.0)

    up = INPUT()
    up.type = INPUT_MOUSE
    up.u.mi.dwFlags = MOUSEEVENTF_LEFTUP
    up.u.mi.dwExtraInfo = FUSDO_EXTRA_INFO
    sent_up = user32.SendInput(1, ctypes.byref(up), ctypes.sizeof(INPUT))

    if sent_down != 1 or sent_up != 1:
        err = ctypes.get_last_error()
        logger.warning(
            "SendInput(send_hardware_click) bloqué (%d/1 down, %d/1 up, err=%d) — vérifiez les droits Administrateur (UIPI).",
            sent_down,
            sent_up,
            err,
        )
        return False
    return True


def classify_resolution(width: int, height: int) -> str:
    """Identifie le format standard de l'écran (FHD, QHD, 4K, etc.)."""
    w, h = max(width, height), min(width, height)
    if w >= 3800 and h >= 2100:
        return f"4K UHD ({w}x{h})"
    if w >= 2500 and h >= 1400:
        return f"QHD ({w}x{h})"
    if w >= 1900 and h >= 1050:
        return f"FHD ({w}x{h})"
    if w >= 1200 and h >= 700:
        return f"HD ({w}x{h})"
    return f"{w}x{h}"


def get_window_monitor_info(hwnd: int) -> Optional[Dict[str, Any]]:
    """Récupère les dimensions et le format du moniteur hébergeant la fenêtre."""
    h_monitor = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
    if not h_monitor:
        return None
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if user32.GetMonitorInfoW(h_monitor, ctypes.byref(mi)):
        width = mi.rcMonitor.right - mi.rcMonitor.left
        height = mi.rcMonitor.bottom - mi.rcMonitor.top
        return {
            "width": width,
            "height": height,
            "format": classify_resolution(width, height),
            "left": mi.rcMonitor.left,
            "top": mi.rcMonitor.top,
            "right": mi.rcMonitor.right,
            "bottom": mi.rcMonitor.bottom,
        }
    return None
