"""DPI-aware Win32 monitor enumeration, borderless placement, and native Identify overlays."""

import ctypes
import logging
import os
import threading
import time

logger = logging.getLogger('signage')

# Win32 constants
DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
MONITORINFOF_PRIMARY = 0x00000001
CCHDEVICENAME = 32

GWL_STYLE = -16
WS_POPUP = 0x80000000
WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
WS_MINIMIZEBOX = 0x00020000
WS_MAXIMIZEBOX = 0x00010000
WS_SYSMENU = 0x00080000
WS_CHROME_MASK = WS_CAPTION | WS_THICKFRAME | WS_MINIMIZEBOX | WS_MAXIMIZEBOX | WS_SYSMENU

WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOACTIVATE = 0x08000000

HWND_TOP = 0
SWP_NOSIZE = 0x0001
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

WM_DESTROY = 0x0002
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_TIMER = 0x0113

DT_CENTER = 0x00000001
DT_VCENTER = 0x00000004
DT_SINGLELINE = 0x00000020
DT_END_ELLIPSIS = 0x00008000
TRANSPARENT = 1
FW_BOLD = 700
FW_NORMAL = 400
DEFAULT_CHARSET = 1
OUT_DEFAULT_PRECIS = 0
CLIP_DEFAULT_PRECIS = 0
CLEARTYPE_QUALITY = 5
DEFAULT_PITCH = 0
SW_SHOWNOACTIVATE = 4

ERROR_CLASS_ALREADY_EXISTS = 1410
IDENTIFY_CLASS_NAME = 'PreciousMetalsIdentifyOverlay'
IDENTIFY_TIMER_ID = 1

_dpi_initialized = False
_identify_lock = threading.Lock()
_active_identify_hwnds = []
_identify_class_registered = False
_identify_wndproc_ref = None  # keep ctypes callback alive for process lifetime
_identify_window_data = {}    # hwnd -> dict(number, title, subtitle)


def enable_dpi_awareness():
    """Enable Per-Monitor V2 DPI awareness on Windows before GUI/monitor queries."""
    global _dpi_initialized
    if _dpi_initialized:
        return True
    if os.name != 'nt':
        _dpi_initialized = True
        return False

    try:
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        set_ctx = getattr(user32, 'SetProcessDpiAwarenessContext', None)
        if set_ctx is not None:
            set_ctx.argtypes = [ctypes.c_void_p]
            set_ctx.restype = ctypes.c_bool
            if set_ctx(ctypes.c_void_p(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2)):
                _dpi_initialized = True
                logger.info('DPI awareness set: Per-Monitor V2')
                return True
    except Exception as e:
        logger.debug('SetProcessDpiAwarenessContext unavailable: %s', e)

    try:
        shcore = ctypes.WinDLL('shcore', use_last_error=True)
        shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
        shcore.SetProcessDpiAwareness.restype = ctypes.c_long
        # 2 = PROCESS_PER_MONITOR_DPI_AWARE; S_OK (0) or E_ACCESSDENIED (already set)
        hr = shcore.SetProcessDpiAwareness(2)
        if hr in (0, -2147024891):
            _dpi_initialized = True
            logger.info('DPI awareness set: Per-Monitor (shcore)')
            return True
    except Exception as e:
        logger.debug('SetProcessDpiAwareness unavailable: %s', e)

    try:
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        user32.SetProcessDPIAware.restype = ctypes.c_bool
        user32.SetProcessDPIAware()
        _dpi_initialized = True
        logger.info('DPI awareness set: System DPI Aware (fallback)')
        return True
    except Exception as e:
        logger.warning('Could not set Windows DPI awareness: %s', e)
        return False


def sort_and_index_monitors(raw_monitors):
    """Sort monitors deterministically (primary first, then x, y, device_name) and assign indices."""
    ordered = sorted(
        raw_monitors,
        key=lambda m: (
            not bool(m.get('is_primary', False)),
            int(m.get('x', 0)),
            int(m.get('y', 0)),
            str(m.get('device_name') or m.get('name') or ''),
        ),
    )
    result = []
    for idx, m in enumerate(ordered):
        device_name = str(m.get('device_name') or m.get('name') or f'Monitor {idx + 1}')
        name = str(m.get('name') or device_name)
        result.append({
            'index': idx,
            'name': name,
            'device_name': device_name,
            'width': int(m['width']),
            'height': int(m['height']),
            'x': int(m['x']),
            'y': int(m['y']),
            'is_primary': bool(m.get('is_primary', False)),
        })
    return result


def monitor_topology_signature(monitors):
    """Build a comparable tuple describing current monitor layout for HDMI-reconnect detection."""
    if not monitors:
        return ()
    return tuple(
        (
            m.get('device_name', ''),
            int(m.get('x', 0)),
            int(m.get('y', 0)),
            int(m.get('width', 0)),
            int(m.get('height', 0)),
            bool(m.get('is_primary', False)),
        )
        for m in monitors
    )


def _get_friendly_monitor_name_win32(user32, device_name):
    """Resolve friendly display string via EnumDisplayDevicesW, falling back to device_name."""
    from ctypes import wintypes

    class DISPLAY_DEVICEW(ctypes.Structure):
        _fields_ = [
            ('cb', wintypes.DWORD),
            ('DeviceName', wintypes.WCHAR * 32),
            ('DeviceString', wintypes.WCHAR * 128),
            ('StateFlags', wintypes.DWORD),
            ('DeviceID', wintypes.WCHAR * 128),
            ('DeviceKey', wintypes.WCHAR * 128),
        ]

    try:
        enum_dev = user32.EnumDisplayDevicesW
        enum_dev.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DISPLAY_DEVICEW), wintypes.DWORD]
        enum_dev.restype = wintypes.BOOL

        dd = DISPLAY_DEVICEW()
        dd.cb = ctypes.sizeof(DISPLAY_DEVICEW)
        if enum_dev(device_name, 0, ctypes.byref(dd), 0):
            friendly = (dd.DeviceString or '').strip()
            if friendly:
                return friendly
    except Exception:
        pass
    return device_name


def _enumerate_monitors_win32():
    """Enumerate physical monitors via Win32 EnumDisplayMonitors + GetMonitorInfoW."""
    from ctypes import wintypes

    enable_dpi_awareness()
    user32 = ctypes.WinDLL('user32', use_last_error=True)

    class RECT(ctypes.Structure):
        _fields_ = [
            ('left', wintypes.LONG),
            ('top', wintypes.LONG),
            ('right', wintypes.LONG),
            ('bottom', wintypes.LONG),
        ]

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ('cbSize', wintypes.DWORD),
            ('rcMonitor', RECT),
            ('rcWork', RECT),
            ('dwFlags', wintypes.DWORD),
            ('szDevice', wintypes.WCHAR * CCHDEVICENAME),
        ]

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(RECT),
        wintypes.LPARAM,
    )

    user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(RECT),
        MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    user32.EnumDisplayMonitors.restype = wintypes.BOOL
    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL

    raw = []

    def _callback(hmonitor, _hdc, _lprect, _lparam):
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            r = info.rcMonitor
            device_name = info.szDevice or ''
            friendly = _get_friendly_monitor_name_win32(user32, device_name)
            raw.append({
                'name': friendly or device_name,
                'device_name': device_name,
                'x': int(r.left),
                'y': int(r.top),
                'width': int(r.right - r.left),
                'height': int(r.bottom - r.top),
                'is_primary': bool(info.dwFlags & MONITORINFOF_PRIMARY),
            })
        return True

    cb = MONITORENUMPROC(_callback)
    if not user32.EnumDisplayMonitors(None, None, cb, 0):
        raise OSError(f'EnumDisplayMonitors failed (err={ctypes.get_last_error()})')

    return sort_and_index_monitors(raw)


def _enumerate_monitors_screeninfo():
    """Optional non-Windows fallback using screeninfo if installed."""
    try:
        from screeninfo import get_monitors as si_get_monitors
    except ImportError:
        return None

    raw = []
    for i, m in enumerate(si_get_monitors()):
        raw.append({
            'name': m.name or f'Monitor {i + 1}',
            'device_name': m.name or f'Monitor {i + 1}',
            'x': int(m.x),
            'y': int(m.y),
            'width': int(m.width),
            'height': int(m.height),
            'is_primary': bool(getattr(m, 'is_primary', False)),
        })
    return sort_and_index_monitors(raw)


def get_monitor_list():
    """Return a normalized, deterministically sorted list of monitors, or None if unavailable."""
    try:
        if os.name == 'nt':
            return _enumerate_monitors_win32()
        return _enumerate_monitors_screeninfo()
    except Exception as e:
        logger.error('Monitor detection failed: %s', e)
        return None


_UNSET = object()


def resolve_display_position(monitor_idx, monitors=_UNSET):
    """Return (x, y, width, height) for the selected monitor index.

    Never returns coordinates outside every detected monitor. Falls back to
    monitor 0 when monitor_idx is out of range, or (0, 0, None, None) when
    monitor detection is unavailable.
    """
    if monitors is _UNSET:
        monitors = get_monitor_list()

    if not monitors:
        logger.warning(
            'Monitor detection unavailable — targeting 0,0 on the primary screen. '
            'Select the correct monitor in the admin panel.'
        )
        return 0, 0, None, None

    if not isinstance(monitor_idx, int) or not (0 <= monitor_idx < len(monitors)):
        m = monitors[0]
        logger.warning(
            'Saved monitor index %s is out of range (%s monitor(s) detected) — '
            'falling back to Monitor 1 (%s) at %s,%s',
            monitor_idx, len(monitors), m['name'], m['x'], m['y'],
        )
        return m['x'], m['y'], m['width'], m['height']

    m = monitors[monitor_idx]
    logger.info(
        'Display target: Monitor %s (%s) at %s,%s size %sx%s',
        monitor_idx + 1, m['name'], m['x'], m['y'], m['width'], m['height'],
    )
    return m['x'], m['y'], m['width'], m['height']


def get_window_rect_win32(hwnd, user32=None):
    """Return (x, y, width, height) for a Win32 HWND, or None on failure/non-Windows."""
    if not hwnd or (user32 is None and os.name != 'nt'):
        return None

    class RECT(ctypes.Structure):
        _fields_ = [
            ('left', ctypes.c_long),
            ('top', ctypes.c_long),
            ('right', ctypes.c_long),
            ('bottom', ctypes.c_long),
        ]

    try:
        if user32 is None:
            user32 = ctypes.WinDLL('user32', use_last_error=True)
            user32.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(RECT)]
            user32.GetWindowRect.restype = ctypes.c_bool
        rect = RECT()
        if not user32.GetWindowRect(ctypes.c_void_p(int(hwnd)), ctypes.byref(rect)):
            return None
        return (
            int(rect.left),
            int(rect.top),
            int(rect.right - rect.left),
            int(rect.bottom - rect.top),
        )
    except Exception as e:
        logger.debug('GetWindowRect failed for hwnd=%s: %s', hwnd, e)
        return None


def place_borderless_window_win32(hwnd, x, y, width, height, user32=None):
    """Apply borderless WS_POPUP style and pixel-exact double SetWindowPos placement.

    Calling SetWindowPos twice handles cross-DPI moves where Windows emits
    WM_DPICHANGED after the first move and alters the window size.
    """
    if not hwnd or (user32 is None and os.name != 'nt'):
        return False

    try:
        if user32 is None:
            user32 = ctypes.WinDLL('user32', use_last_error=True)
            is_64 = ctypes.sizeof(ctypes.c_void_p) == 8
            get_wl = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
            set_wl = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW
            get_wl.argtypes = [ctypes.c_void_p, ctypes.c_int]
            get_wl.restype = ctypes.c_ssize_t
            set_wl.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
            set_wl.restype = ctypes.c_ssize_t
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p,
                ctypes.c_void_p,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.c_uint,
            ]
            user32.SetWindowPos.restype = ctypes.c_bool
        else:
            is_64 = hasattr(user32, 'GetWindowLongPtrW')
            get_wl = user32.GetWindowLongPtrW if is_64 else user32.GetWindowLongW
            set_wl = user32.SetWindowLongPtrW if is_64 else user32.SetWindowLongW

        hwnd_ptr = ctypes.c_void_p(int(hwnd))
        style = int(get_wl(hwnd_ptr, GWL_STYLE))
        new_style = (style & ~WS_CHROME_MASK) | WS_POPUP
        if new_style != style:
            set_wl(hwnd_ptr, GWL_STYLE, new_style)

        flags = SWP_FRAMECHANGED | SWP_SHOWWINDOW | SWP_NOACTIVATE
        if width is None or height is None:
            flags |= SWP_NOSIZE
            w, h = 0, 0
        else:
            w, h = int(width), int(height)

        # Double SetWindowPos guarantees exact physical geometry across mixed-DPI monitors.
        ok1 = bool(user32.SetWindowPos(hwnd_ptr, ctypes.c_void_p(HWND_TOP), int(x), int(y), w, h, flags))
        ok2 = bool(user32.SetWindowPos(hwnd_ptr, ctypes.c_void_p(HWND_TOP), int(x), int(y), w, h, flags))
        return ok1 and ok2
    except Exception as e:
        logger.error('Win32 window placement failed (hwnd=%s): %s', hwnd, e)
        return False


def compute_identify_overlay_rect(monitor):
    """Calculate centered overlay geometry (x, y, width, height) for a monitor."""
    mw = max(200, int(monitor['width']))
    mh = max(160, int(monitor['height']))
    ow = min(520, max(200, mw - 40))
    oh = min(320, max(160, mh - 40))
    ox = int(monitor['x']) + (mw - ow) // 2
    oy = int(monitor['y']) + (mh - oh) // 2
    return ox, oy, ow, oh


def _close_active_identify_overlays_win32(user32):
    """Ask any currently open Identify overlay windows to close."""
    with _identify_lock:
        hwnds = list(_active_identify_hwnds)
        _active_identify_hwnds.clear()
    for hwnd in hwnds:
        try:
            user32.PostMessageW(ctypes.c_void_p(hwnd), WM_CLOSE, 0, 0)
        except Exception:
            pass


def _run_identify_overlays_win32(monitors, duration_sec):
    """Create native borderless topmost GDI overlay cards on every monitor for duration_sec."""
    global _identify_class_registered, _identify_wndproc_ref
    from ctypes import wintypes

    enable_dpi_awareness()
    user32 = ctypes.WinDLL('user32', use_last_error=True)
    gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    _close_active_identify_overlays_win32(user32)

    WNDPROC = ctypes.WINFUNCTYPE(
        ctypes.c_ssize_t,
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )

    class RECT(ctypes.Structure):
        _fields_ = [
            ('left', wintypes.LONG),
            ('top', wintypes.LONG),
            ('right', wintypes.LONG),
            ('bottom', wintypes.LONG),
        ]

    class PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ('hdc', wintypes.HDC),
            ('fErase', wintypes.BOOL),
            ('rcPaint', RECT),
            ('fRestore', wintypes.BOOL),
            ('fIncUpdate', wintypes.BOOL),
            ('rgbReserved', wintypes.BYTE * 32),
        ]

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ('cbSize', wintypes.UINT),
            ('style', wintypes.UINT),
            ('lpfnWndProc', WNDPROC),
            ('cbClsExtra', ctypes.c_int),
            ('cbWndExtra', ctypes.c_int),
            ('hInstance', wintypes.HINSTANCE),
            ('hIcon', wintypes.HICON),
            ('hCursor', wintypes.HCURSOR),
            ('hbrBackground', wintypes.HBRUSH),
            ('lpszMenuName', wintypes.LPCWSTR),
            ('lpszClassName', wintypes.LPCWSTR),
            ('hIconSm', wintypes.HICON),
        ]

    class MSG(ctypes.Structure):
        _fields_ = [
            ('hwnd', wintypes.HWND),
            ('message', wintypes.UINT),
            ('wParam', wintypes.WPARAM),
            ('lParam', wintypes.LPARAM),
            ('time', wintypes.DWORD),
            ('pt', wintypes.POINT),
        ]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = ctypes.c_ssize_t

    def _rgb(r, g, b):
        return r | (g << 8) | (b << 16)

    def _wndproc(hwnd, msg, wparam, lparam):
        if msg == WM_PAINT:
            ps = PAINTSTRUCT()
            hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
            if hdc:
                try:
                    rc = RECT()
                    user32.GetClientRect(hwnd, ctypes.byref(rc))
                    bg_brush = gdi32.CreateSolidBrush(_rgb(17, 17, 17))
                    border_brush = gdi32.CreateSolidBrush(_rgb(255, 215, 0))
                    try:
                        user32.FillRect(hdc, ctypes.byref(rc), border_brush)
                        inner = RECT(rc.left + 4, rc.top + 4, rc.right - 4, rc.bottom - 4)
                        user32.FillRect(hdc, ctypes.byref(inner), bg_brush)
                    finally:
                        gdi32.DeleteObject(bg_brush)
                        gdi32.DeleteObject(border_brush)

                    info = _identify_window_data.get(int(hwnd), {})
                    num_text = str(info.get('number', '?'))
                    sub_text = str(info.get('subtitle', ''))

                    gdi32.SetBkMode(hdc, TRANSPARENT)
                    gdi32.SetTextColor(hdc, _rgb(255, 255, 255))

                    num_font = gdi32.CreateFontW(
                        -140, 0, 0, 0, FW_BOLD, 0, 0, 0,
                        DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                        CLEARTYPE_QUALITY, DEFAULT_PITCH, 'Segoe UI',
                    )
                    old_font = gdi32.SelectObject(hdc, num_font)
                    num_rect = RECT(rc.left + 16, rc.top + 18, rc.right - 16, rc.bottom - 88)
                    user32.DrawTextW(hdc, num_text, -1, ctypes.byref(num_rect), DT_CENTER | DT_VCENTER | DT_SINGLELINE)
                    gdi32.SelectObject(hdc, old_font)
                    gdi32.DeleteObject(num_font)

                    gdi32.SetTextColor(hdc, _rgb(200, 200, 200))
                    sub_font = gdi32.CreateFontW(
                        -22, 0, 0, 0, FW_NORMAL, 0, 0, 0,
                        DEFAULT_CHARSET, OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS,
                        CLEARTYPE_QUALITY, DEFAULT_PITCH, 'Segoe UI',
                    )
                    old_font = gdi32.SelectObject(hdc, sub_font)
                    sub_rect = RECT(rc.left + 20, rc.bottom - 76, rc.right - 20, rc.bottom - 20)
                    user32.DrawTextW(
                        hdc, sub_text, -1, ctypes.byref(sub_rect),
                        DT_CENTER | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS,
                    )
                    gdi32.SelectObject(hdc, old_font)
                    gdi32.DeleteObject(sub_font)
                finally:
                    user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0

        if msg == WM_TIMER or msg == WM_CLOSE:
            user32.KillTimer(hwnd, IDENTIFY_TIMER_ID)
            user32.DestroyWindow(hwnd)
            return 0

        if msg == WM_DESTROY:
            _identify_window_data.pop(int(hwnd), None)
            with _identify_lock:
                if int(hwnd) in _active_identify_hwnds:
                    _active_identify_hwnds.remove(int(hwnd))
                remaining = len(_active_identify_hwnds)
            if remaining == 0:
                user32.PostQuitMessage(0)
            return 0

        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    hinstance = kernel32.GetModuleHandleW(None)
    with _identify_lock:
        if not _identify_class_registered:
            _identify_wndproc_ref = WNDPROC(_wndproc)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = _identify_wndproc_ref
            wc.hInstance = hinstance
            wc.lpszClassName = IDENTIFY_CLASS_NAME
            atom = user32.RegisterClassExW(ctypes.byref(wc))
            if not atom and ctypes.get_last_error() != ERROR_CLASS_ALREADY_EXISTS:
                logger.error('RegisterClassExW failed for Identify overlay (err=%s)', ctypes.get_last_error())
                return
            _identify_class_registered = True

    created = []
    ex_style = WS_EX_TOPMOST | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE
    duration_ms = max(500, int(duration_sec * 1000))

    for m in monitors:
        ox, oy, ow, oh = compute_identify_overlay_rect(m)
        hwnd = user32.CreateWindowExW(
            ex_style,
            IDENTIFY_CLASS_NAME,
            f'Monitor {m["index"] + 1}',
            WS_POPUP,
            ox, oy, ow, oh,
            None, None, hinstance, None,
        )
        if not hwnd:
            continue
        primary_tag = ' (Primary)' if m.get('is_primary') else ''
        subtitle = f'{m["width"]}x{m["height"]} \u2014 {m["name"]}{primary_tag}'
        _identify_window_data[int(hwnd)] = {
            'number': m['index'] + 1,
            'subtitle': subtitle,
        }
        created.append(int(hwnd))
        user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        user32.UpdateWindow(hwnd)
        user32.SetTimer(hwnd, IDENTIFY_TIMER_ID, duration_ms, None)

    if not created:
        return

    with _identify_lock:
        _active_identify_hwnds.extend(created)

    msg = MSG()
    deadline = time.monotonic() + duration_sec + 2.0
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
        if time.monotonic() > deadline:
            break


def show_identify_overlays(monitors, duration_sec=3.0):
    """Launch non-blocking native per-monitor Identify overlays on Windows.

    Returns the number of monitors targeted. On non-Windows systems, logs and
    returns len(monitors) cleanly without launching external browsers.
    """
    if not monitors:
        return 0
    if os.name != 'nt':
        logger.info('Native Identify overlay skipped on non-Windows platform (%s monitor(s))', len(monitors))
        return len(monitors)

    t = threading.Thread(
        target=_run_identify_overlays_win32,
        args=(list(monitors), float(duration_sec)),
        name='identify-overlays',
        daemon=True,
    )
    t.start()
    logger.info('Native Identify overlays displayed on %s monitor(s)', len(monitors))
    return len(monitors)
