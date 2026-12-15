"""Native borderless WebView2 display window lifecycle and HDMI-reconnect watcher."""

import logging
import os
import threading
import time

from utils.monitors import (
    enable_dpi_awareness,
    get_monitor_list,
    get_window_rect_win32,
    monitor_topology_signature,
    place_borderless_window_win32,
    resolve_display_position,
    show_identify_overlays,
)

logger = logging.getLogger('signage')

SHOWN = 'shown'
MOVED = 'moved'
HEADLESS = 'headless'
FAILED = 'failed'

# WinForms CloseReason names for which the display window must really close
# (instead of hiding) so Windows can shut down / log off or end the task.
SESSION_END_CLOSE_REASONS = frozenset({'WindowsShutDown', 'TaskManagerClosing'})


class DisplayManager:
    """Manages the single native WebView2 display window, monitor switching, and HDMI recovery."""

    def __init__(
        self,
        port,
        storage_dir,
        get_monitor_idx_fn,
        monitor_poll_interval=3.0,
        get_monitors_fn=None,
        place_window_fn=None,
        get_window_rect_fn=None,
        identify_fn=None,
        on_state_change_fn=None,
    ):
        self.port = int(port)
        self.storage_dir = storage_dir
        self._get_monitor_idx_fn = get_monitor_idx_fn
        self._monitor_poll_interval = float(monitor_poll_interval)
        self._get_monitors_fn = get_monitors_fn or get_monitor_list
        self._place_window_fn = place_window_fn or place_borderless_window_win32
        self._get_window_rect_fn = get_window_rect_fn or get_window_rect_win32
        self._identify_fn = identify_fn or show_identify_overlays
        self._on_state_change_fn = on_state_change_fn

        self._lock = threading.RLock()
        self._window = None
        self._native_form = None
        self._visible = False
        self._quitting = False
        self._hide_requested = False
        self._last_topology = None
        self._watcher_stop = threading.Event()
        self._watcher_thread = None

    @property
    def display_url(self):
        return f'http://127.0.0.1:{self.port}/display'

    @property
    def is_gui_active(self):
        with self._lock:
            return self._window is not None

    @property
    def is_visible(self):
        with self._lock:
            return self._window is not None and self._visible

    def set_on_state_change(self, callback):
        """Register a listener invoked when visibility or monitor topology changes (e.g. tray menu refresh)."""
        self._on_state_change_fn = callback

    def _notify_state_change(self):
        cb = self._on_state_change_fn
        if callable(cb):
            try:
                cb()
            except Exception as e:
                logger.debug('on_state_change callback error: %s', e)

    def _resolve_native_form(self):
        """Lazily resolve and cache the underlying WinForms Form once pywebview creates it."""
        form = self._native_form
        if form is None and self._window is not None:
            form = getattr(self._window, 'native', None)
            if form is not None:
                self._native_form = form
        return form

    def _wait_for_native_form(self, timeout=5.0):
        """Wait briefly for pywebview's main thread to finish constructing window.native."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            form = self._resolve_native_form()
            if form is not None:
                return form
            if self._quitting or self._window is None:
                return None
            time.sleep(0.05)
        return self._resolve_native_form()

    def _run_on_ui_thread(self, fn):
        """Marshal a callable onto the WinForms UI thread when required."""
        form = self._resolve_native_form()
        if form is not None and getattr(form, 'InvokeRequired', False):
            invoke = getattr(form, 'Invoke', None)
            if callable(invoke):
                result_box = {}
                error_box = {}

                def _runner():
                    try:
                        result_box['value'] = fn()
                    except Exception as exc:
                        error_box['error'] = exc

                try:
                    import System  # pythonnet .NET namespace on Windows
                    delegate = System.Action(_runner)
                except Exception:
                    delegate = _runner

                invoke(delegate)
                if 'error' in error_box:
                    raise error_box['error']
                return result_box.get('value')
        return fn()

    def _get_hwnd_on_ui_thread(self):
        """Extract the Win32 HWND from the underlying WinForms Form on the UI thread."""
        form = self._resolve_native_form()
        if form is None:
            return None
        handle = getattr(form, 'Handle', None)
        if handle is None:
            return None
        to_int64 = getattr(handle, 'ToInt64', None)
        if callable(to_int64):
            return int(to_int64())
        return int(handle)

    def _apply_placement_on_ui_thread(self, x, y, width, height, ensure_shown=False):
        """Show (if requested) and apply pixel-exact Win32 borderless placement on UI thread."""
        win = self._window
        if win is None:
            return False

        if ensure_shown and not self._visible:
            try:
                win.load_url(self.display_url)
            except Exception as e:
                logger.warning('Failed to load display URL before showing: %s', e)
            win.show()
            self._visible = True

        hwnd = self._get_hwnd_on_ui_thread()
        if hwnd:
            ok = self._place_window_fn(hwnd, x, y, width, height)
            if ok:
                return True
            logger.warning('Win32 placement returned False; falling back to pywebview move/resize')

        try:
            win.move(int(x), int(y))
            if width and height:
                win.resize(int(width), int(height))
            return True
        except Exception as e:
            logger.error('Fallback window move/resize failed: %s', e)
            return False

    def show_on_monitor(self, monitor_idx=None):
        """Show the native display window and move it onto monitor_idx (or saved setting).

        Returns (result_code, (x, y)).
        """
        if monitor_idx is None:
            monitor_idx = self._get_monitor_idx_fn()

        monitors = self._get_monitors_fn()
        x, y, width, height = resolve_display_position(monitor_idx, monitors=monitors)

        with self._lock:
            if self._window is None:
                return HEADLESS, (x, y)
            was_visible = self._visible
            self._last_topology = monitor_topology_signature(monitors)

        # Ensure native form reference is resolved before marshaling so we never run off UI thread.
        self._resolve_native_form()

        try:
            ok = self._run_on_ui_thread(
                lambda: self._apply_placement_on_ui_thread(x, y, width, height, ensure_shown=True)
            )
        except Exception as e:
            logger.error('Failed to place display window: %s', e)
            return FAILED, (x, y)

        if not ok:
            return FAILED, (x, y)

        self._notify_state_change()
        return (MOVED if was_visible else SHOWN), (x, y)

    def move_if_visible(self, monitor_idx=None):
        """Live-switch monitor immediately when the display window is already visible."""
        if not self.is_visible:
            return HEADLESS if not self.is_gui_active else 'hidden', None
        return self.show_on_monitor(monitor_idx=monitor_idx)

    def hide(self):
        """Hide the native display window and blank it so hidden media does not decode."""
        with self._lock:
            if self._window is None:
                return False

        self._resolve_native_form()

        def _do_hide():
            win = self._window
            if win is None:
                return False
            try:
                win.load_url('about:blank')
            except Exception:
                pass
            win.hide()
            self._visible = False
            return True

        try:
            hidden = bool(self._run_on_ui_thread(_do_hide))
        except Exception as e:
            logger.warning('Failed to hide display window: %s', e)
            return False

        if hidden:
            self._notify_state_change()
        return hidden

    def _on_closing(self):
        """Intercept manual close (e.g. Alt+F4): hide instead of killing the server/tray.

        The hide is deferred onto the UI thread's message queue (BeginInvoke) so it
        runs only after every FormClosing handler has seen this close. That lets
        _on_native_form_closing withdraw it when Windows is merely *asking* to end
        the session; if the user then cancels the shutdown, the display keeps playing.
        """
        with self._lock:
            if self._quitting:
                return True
            self._hide_requested = True
        logger.info('Display window close intercepted — hiding display (use tray Quit to exit)')
        if not self._defer_on_ui_thread(self._run_requested_hide):
            self._run_requested_hide()
        return False

    def _run_requested_hide(self):
        with self._lock:
            if not self._hide_requested:
                return
            self._hide_requested = False
        self.hide()

    def _defer_on_ui_thread(self, fn):
        """Queue fn on the WinForms UI thread to run after the current message. False if unavailable."""
        form = self._resolve_native_form()
        begin_invoke = getattr(form, 'BeginInvoke', None) if form is not None else None
        if not callable(begin_invoke):
            return False
        try:
            import System  # pythonnet .NET namespace on Windows
            delegate = System.Action(fn)
        except Exception:
            delegate = fn
        try:
            begin_invoke(delegate)
            return True
        except Exception as e:
            logger.debug('BeginInvoke failed, running immediately: %s', e)
            return False

    def _on_native_form_closing(self, _sender, args):
        """WinForms FormClosing handler that lets Windows shutdown/logoff close the window.

        pywebview's own FormClosing handler runs first and cancels the close
        whenever _on_closing returns False (Alt+F4 -> hide). Its closing event
        does not expose why the form is closing, so without this handler
        WM_QUERYENDSESSION is cancelled too and the app blocks Windows shutdown
        ("This app is preventing you from shutting down"). Handlers run in
        subscription order, so this one sees pywebview's decision and overrides
        it for session end and Task Manager.

        WinForms raises FormClosing for WM_QUERYENDSESSION, which is only a
        query: another app may still veto the shutdown and this process keeps
        running. So no permanent quitting state is set here; the deferred
        Alt+F4 hide is withdrawn and the close is simply not cancelled. A real
        close then ends the pywebview loop and run_application shuts down.
        """
        try:
            reason = str(args.CloseReason)
        except Exception:
            return
        if reason not in SESSION_END_CLOSE_REASONS:
            return
        logger.info('Display window closing for %s — not cancelling', reason)
        with self._lock:
            self._hide_requested = False
        try:
            args.Cancel = False
        except Exception as e:
            logger.warning('Could not un-cancel display close during %s: %s', reason, e)

    def _attach_session_end_handler(self, form):
        if form is None:
            return False

        def _attach():
            form.FormClosing += self._on_native_form_closing
            return True

        try:
            return bool(self._run_on_ui_thread(_attach))
        except Exception as e:
            logger.warning('Could not attach Windows shutdown handler to display window: %s', e)
            return False

    def identify_monitors(self, monitors=None):
        """Show native per-monitor Identify overlays. Returns count or None if detection failed."""
        if monitors is None:
            monitors = self._get_monitors_fn()
        if monitors is None:
            return None
        return self._identify_fn(monitors)

    def check_display_placement_once(self):
        """Single HDMI-reconnect / geometry-drift check tick. Returns True if repositioned."""
        with self._lock:
            if self._quitting or self._window is None:
                return False
            is_vis = self._visible
            prev_topology = self._last_topology

        monitors = self._get_monitors_fn()
        if not monitors:
            return False

        current_topology = monitor_topology_signature(monitors)
        topology_changed = prev_topology is not None and current_topology != prev_topology

        with self._lock:
            self._last_topology = current_topology

        # Even if display is hidden, refresh tray monitor submenu when HDMI topology changes.
        if topology_changed:
            self._notify_state_change()

        if not is_vis:
            return False

        monitor_idx = self._get_monitor_idx_fn()
        target_x, target_y, target_w, target_h = resolve_display_position(monitor_idx, monitors=monitors)

        rect_drifted = False
        try:
            actual_rect = self._run_on_ui_thread(
                lambda: self._get_window_rect_fn(self._get_hwnd_on_ui_thread())
            )
        except Exception:
            actual_rect = None

        if actual_rect is not None and target_w is not None and target_h is not None:
            expected_rect = (int(target_x), int(target_y), int(target_w), int(target_h))
            if actual_rect != expected_rect:
                rect_drifted = True

        if topology_changed or rect_drifted:
            reason = 'display topology change (HDMI reconnect/resize)' if topology_changed else 'window geometry drift'
            logger.info(
                'Repositioning display after %s -> (%s,%s %sx%s)',
                reason, target_x, target_y, target_w, target_h,
            )
            try:
                return bool(
                    self._run_on_ui_thread(
                        lambda: self._apply_placement_on_ui_thread(
                            target_x, target_y, target_w, target_h, ensure_shown=False
                        )
                    )
                )
            except Exception as e:
                logger.error('Failed to reposition display during watcher check: %s', e)
                return False
        return False

    def _watcher_loop(self):
        while not self._watcher_stop.wait(self._monitor_poll_interval):
            try:
                self.check_display_placement_once()
            except Exception as e:
                logger.debug('Monitor watcher tick error: %s', e)

    def start_watcher(self):
        if self._watcher_thread and self._watcher_thread.is_alive():
            return
        self._watcher_stop.clear()
        self._watcher_thread = threading.Thread(
            target=self._watcher_loop,
            name='monitor-watcher',
            daemon=True,
        )
        self._watcher_thread.start()

    def stop_watcher(self):
        self._watcher_stop.set()

    def shutdown(self):
        """Destroy the native WebView2 display window cleanly on app Quit."""
        with self._lock:
            self._quitting = True
            win = self._window
        self.stop_watcher()
        if win is not None:
            try:
                self._run_on_ui_thread(win.destroy)
            except Exception as e:
                logger.debug('Window destroy during shutdown: %s', e)
            with self._lock:
                self._window = None
                self._native_form = None
                self._visible = False

    def run_gui_loop(self, auto_launch=True, on_started=None, webview_mod=None):
        """Start pywebview WebView2 on the main thread.

        Returns True if the GUI loop ran and exited normally, or False if
        pywebview / WebView2 could not start (allowing graceful headless fallback).
        """
        if webview_mod is None:
            if os.name != 'nt':
                logger.info('Non-Windows platform — running in headless server mode')
                return False

            enable_dpi_awareness()
            os.environ.setdefault(
                'WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS',
                '--autoplay-policy=no-user-gesture-required',
            )

            try:
                import webview as webview_mod
            except Exception as e:
                logger.warning('pywebview unavailable (%s) — running in headless server mode', e)
                return False

        os.makedirs(self.storage_dir, exist_ok=True)
        monitors = self._get_monitors_fn()
        monitor_idx = self._get_monitor_idx_fn()
        x, y, width, height = resolve_display_position(monitor_idx, monitors=monitors)

        initial_url = self.display_url if auto_launch else 'about:blank'
        win_kwargs = {
            'title': 'Precious Metals Signage',
            'url': initial_url,
            'x': int(x),
            'y': int(y),
            'width': int(width or 1280),
            'height': int(height or 720),
            'frameless': True,
            'easy_drag': False,
            'background_color': '#000000',
            'hidden': not auto_launch,
        }

        try:
            window = webview_mod.create_window(**win_kwargs)
            window.events.closing += self._on_closing
        except Exception as e:
            logger.error('Failed to create WebView2 window (%s) — falling back to headless mode', e)
            return False

        with self._lock:
            self._window = window
            self._visible = bool(auto_launch)
            self._last_topology = monitor_topology_signature(monitors)

        def _on_webview_started():
            # Wait until pywebview's WinForms BrowserForm is actually created before placing.
            form = self._wait_for_native_form(timeout=5.0)
            self._attach_session_end_handler(form)
            if auto_launch:
                self.show_on_monitor(monitor_idx=self._get_monitor_idx_fn())
            self.start_watcher()
            if callable(on_started):
                try:
                    on_started()
                except Exception as e:
                    logger.error('on_started callback failed: %s', e)

        try:
            webview_mod.start(
                func=_on_webview_started,
                gui='edgechromium',
                private_mode=False,
                storage_path=self.storage_dir,
            )
            return True
        except Exception as e:
            logger.error(
                'WebView2 failed to start (%s) — verify Microsoft Edge WebView2 Runtime is installed; '
                'continuing in headless server mode',
                e,
            )
            self.stop_watcher()
            with self._lock:
                self._window = None
                self._native_form = None
                self._visible = False
            return False
