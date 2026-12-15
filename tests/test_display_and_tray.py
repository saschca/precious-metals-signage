import unittest
from unittest import mock

from utils.display_manager import DisplayManager, HEADLESS, MOVED, SHOWN
from utils.monitors import (
    GWL_STYLE,
    SWP_NOSIZE,
    WS_CAPTION,
    WS_POPUP,
    WS_THICKFRAME,
    compute_identify_overlay_rect,
    place_borderless_window_win32,
    sort_and_index_monitors,
)
from utils.tray import SignageTray, create_tray_icon_image


try:  # pystray is a Windows-only requirement; use it when present for a contract test
    from pystray._base import Menu as _RealMenu, MenuItem as _RealMenuItem
    _REAL_PYSTRAY_MENU = (_RealMenuItem, _RealMenu)
except Exception:
    _REAL_PYSTRAY_MENU = None


def _strict_fake_pystray():
    """Fake pystray module that enforces pystray 0.19's callback arity rules.

    pystray's MenuItem raises ValueError when an action has more than two
    positional parameters (defaulted ones included), and Menu evaluates a single
    callable argument lazily as the item source.
    """

    def _argcount(fn):
        code = getattr(fn, '__code__', None)
        if code is None:
            return 0
        return code.co_argcount - (1 if hasattr(fn, '__self__') else 0)

    class FakeMenuItem:
        def __init__(self, text, action=None, **kwargs):
            if callable(action) and not isinstance(action, FakeMenu) and _argcount(action) > 2:
                raise ValueError(action)
            checked = kwargs.get('checked')
            if callable(checked) and _argcount(checked) > 1:
                raise ValueError(checked)
            self.text = text
            self.action = action
            self.kwargs = kwargs

    class FakeMenu:
        SEPARATOR = object()

        def __init__(self, *items):
            self._items = items

        @property
        def items(self):
            if len(self._items) == 1 and callable(self._items[0]) and not isinstance(self._items[0], FakeMenuItem):
                return self._items[0]()
            return self._items

    fake = mock.Mock()
    fake.Menu = FakeMenu
    fake.MenuItem = FakeMenuItem
    return fake


class FakeHandle:
    def __init__(self, value):
        self._value = value

    def ToInt64(self):
        return self._value


class FakeWinFormsForm:
    def __init__(self, hwnd=4242, invoke_required=True):
        self.Handle = FakeHandle(hwnd)
        self.InvokeRequired = invoke_required
        self.invoke_calls = 0

    def Invoke(self, fn):
        self.invoke_calls += 1
        fn()


class FakeWebViewWindow:
    def __init__(self, form=None):
        self.native = form or FakeWinFormsForm()
        self.urls = []
        self.show_calls = 0
        self.hide_calls = 0
        self.destroy_calls = 0

    def load_url(self, url):
        self.urls.append(url)

    def show(self):
        self.show_calls += 1

    def hide(self):
        self.hide_calls += 1

    def destroy(self):
        self.destroy_calls += 1


class MonitorUtilsTests(unittest.TestCase):
    def test_sort_and_index_monitors_puts_primary_first_then_left_to_right(self):
        raw = [
            {'name': 'Right TV', 'device_name': r'\\.\DISPLAY3', 'x': 1920, 'y': 0, 'width': 1920, 'height': 1080, 'is_primary': False},
            {'name': 'Left Screen', 'device_name': r'\\.\DISPLAY2', 'x': -1920, 'y': 0, 'width': 1920, 'height': 1080, 'is_primary': False},
            {'name': 'Primary Counter', 'device_name': r'\\.\DISPLAY1', 'x': 0, 'y': 0, 'width': 2560, 'height': 1440, 'is_primary': True},
        ]
        sorted_monitors = sort_and_index_monitors(raw)
        self.assertEqual([m['name'] for m in sorted_monitors], ['Primary Counter', 'Left Screen', 'Right TV'])
        self.assertEqual([m['index'] for m in sorted_monitors], [0, 1, 2])

    def test_place_borderless_window_strips_chrome_and_calls_setwindowpos_twice(self):
        user32 = mock.Mock()
        user32.GetWindowLongPtrW.return_value = WS_CAPTION | WS_THICKFRAME
        user32.SetWindowPos.return_value = True

        ok = place_borderless_window_win32(999, 2560, 0, 1920, 1080, user32=user32)
        self.assertTrue(ok)

        # Style updated to WS_POPUP with chrome stripped
        user32.SetWindowLongPtrW.assert_called_once()
        applied_style = user32.SetWindowLongPtrW.call_args[0][2]
        self.assertTrue(applied_style & WS_POPUP)
        self.assertFalse(applied_style & WS_CAPTION)
        self.assertFalse(applied_style & WS_THICKFRAME)

        # Double SetWindowPos for cross-DPI correctness
        self.assertEqual(user32.SetWindowPos.call_count, 2)
        for call_args in user32.SetWindowPos.call_args_list:
            args = call_args[0]
            self.assertEqual(args[2:6], (2560, 0, 1920, 1080))
            self.assertFalse(args[6] & SWP_NOSIZE)

    def test_place_borderless_window_uses_swp_nosize_when_dimensions_unknown(self):
        user32 = mock.Mock()
        user32.GetWindowLongPtrW.return_value = WS_POPUP
        user32.SetWindowPos.return_value = True

        ok = place_borderless_window_win32(999, 0, 0, None, None, user32=user32)
        self.assertTrue(ok)
        flags = user32.SetWindowPos.call_args[0][6]
        self.assertTrue(flags & SWP_NOSIZE)

    def test_resolve_display_position_logs_repeats_at_debug_only(self):
        from utils import monitors as monitors_mod

        mons = sort_and_index_monitors([
            {'name': 'Main', 'device_name': 'D1', 'x': 0, 'y': 0, 'width': 1920, 'height': 1080, 'is_primary': True},
            {'name': 'TV', 'device_name': 'D2', 'x': 1920, 'y': 0, 'width': 1920, 'height': 1080, 'is_primary': False},
        ])
        monitors_mod._last_target_log_key = None
        logger = monitors_mod.logger
        old_level = logger.level
        logger.setLevel('DEBUG')
        try:
            with self.assertLogs(logger, level='DEBUG') as cm:
                for _ in range(10):  # HDMI watcher: same target every tick
                    monitors_mod.resolve_display_position(1, monitors=mons)
                monitors_mod.resolve_display_position(0, monitors=mons)       # target changed
                monitors_mod.resolve_display_position(1, monitors=mons[:1])  # TV off -> fallback warning
                monitors_mod.resolve_display_position(1, monitors=mons[:1])  # repeat fallback
        finally:
            logger.setLevel(old_level)

        levels = [r.levelname for r in cm.records]
        self.assertEqual(levels[:10], ['INFO'] + ['DEBUG'] * 9)
        self.assertEqual(levels[10:], ['INFO', 'WARNING', 'DEBUG'])

    def test_compute_identify_overlay_rect_centers_on_monitor(self):
        m = {'x': -1920, 'y': 100, 'width': 1920, 'height': 1080}
        ox, oy, ow, oh = compute_identify_overlay_rect(m)
        self.assertEqual((ow, oh), (520, 320))
        self.assertEqual(ox, -1920 + (1920 - 520) // 2)
        self.assertEqual(oy, 100 + (1080 - 320) // 2)


class DisplayManagerTests(unittest.TestCase):
    MONITORS_TWO = [
        {'index': 0, 'name': 'Primary', 'device_name': r'\\.\DISPLAY1', 'width': 2560, 'height': 1440, 'x': 0, 'y': 0, 'is_primary': True},
        {'index': 1, 'name': 'Showroom TV', 'device_name': r'\\.\DISPLAY2', 'width': 1920, 'height': 1080, 'x': 2560, 'y': 0, 'is_primary': False},
    ]
    MONITORS_ONE = [
        {'index': 0, 'name': 'Primary', 'device_name': r'\\.\DISPLAY1', 'width': 2560, 'height': 1440, 'x': 0, 'y': 0, 'is_primary': True},
    ]

    def test_headless_show_returns_headless_with_resolved_coordinates(self):
        dm = DisplayManager(
            port=5000,
            storage_dir='/tmp/webview-test',
            get_monitor_idx_fn=lambda: 1,
            get_monitors_fn=lambda: self.MONITORS_TWO,
        )
        result, pos = dm.show_on_monitor()
        self.assertEqual(result, HEADLESS)
        self.assertEqual(pos, (2560, 0))

    def test_show_move_hide_and_closing_intercept_marshal_to_ui_thread(self):
        placements = []
        form = FakeWinFormsForm(hwnd=7777, invoke_required=True)
        win = FakeWebViewWindow(form=form)

        dm = DisplayManager(
            port=5000,
            storage_dir='/tmp/webview-test',
            get_monitor_idx_fn=lambda: 1,
            get_monitors_fn=lambda: self.MONITORS_TWO,
            place_window_fn=lambda hwnd, x, y, w, h: placements.append((hwnd, x, y, w, h)) or True,
        )
        dm._window = win
        dm._native_form = form
        dm._visible = False

        # First show: loads /display, calls show(), places on Monitor 2 via UI thread Invoke
        res1, pos1 = dm.show_on_monitor()
        self.assertEqual(res1, SHOWN)
        self.assertEqual(pos1, (2560, 0))
        self.assertEqual(win.show_calls, 1)
        self.assertEqual(win.urls[-1], 'http://127.0.0.1:5000/display')
        self.assertEqual(placements[-1], (7777, 2560, 0, 1920, 1080))
        self.assertGreater(form.invoke_calls, 0)

        # Live switch to Monitor 1 while visible
        res2, pos2 = dm.move_if_visible(monitor_idx=0)
        self.assertEqual(res2, MOVED)
        self.assertEqual(pos2, (0, 0))
        self.assertEqual(placements[-1], (7777, 0, 0, 2560, 1440))

        # Manual close (Alt+F4) is intercepted and hides window instead of destroying
        allow_close = dm._on_closing()
        self.assertFalse(allow_close)
        self.assertEqual(win.hide_calls, 1)
        self.assertEqual(win.urls[-1], 'about:blank')
        self.assertFalse(dm.is_visible)

        # Shutdown destroys window cleanly
        dm.shutdown()
        self.assertEqual(win.destroy_calls, 1)

    def test_windows_shutdown_overrides_pywebview_close_cancel(self):
        class FakeEvent:
            def __init__(self):
                self.handlers = []

            def __iadd__(self, handler):
                self.handlers.append(handler)
                return self

        class FakeCloseArgs:
            def __init__(self, reason):
                self.CloseReason = reason  # str() of a pythonnet enum is its member name
                self.Cancel = False

        class QueueingForm(FakeWinFormsForm):
            """WinForms form whose BeginInvoke queues work until the current message finishes."""

            def __init__(self):
                super().__init__(hwnd=1, invoke_required=False)
                self.FormClosing = FakeEvent()
                self.queued = []

            def BeginInvoke(self, fn):
                self.queued.append(fn)

            def pump(self):
                while self.queued:
                    self.queued.pop(0)()

        form = QueueingForm()
        win = FakeWebViewWindow(form=form)
        dm = DisplayManager(port=5000, storage_dir='/tmp/webview-test', get_monitor_idx_fn=lambda: 1,
                            get_monitors_fn=lambda: self.MONITORS_TWO, place_window_fn=lambda *a: True)
        dm._window = win
        dm._native_form = form
        dm._visible = True

        self.assertTrue(dm._attach_session_end_handler(form))
        self.assertEqual(form.FormClosing.handlers, [dm._on_native_form_closing])

        def close_window(reason):
            """Simulate WinForms: pywebview's FormClosing handler first, then ours, then the message loop."""
            args = FakeCloseArgs(reason)
            if dm._on_closing() is False:  # pywebview: closing handler returned False -> Cancel
                args.Cancel = True
            for handler in form.FormClosing.handlers:
                handler(form, args)
            form.pump()
            return args

        # Alt+F4: cancelled and hidden, after the handlers ran
        user_close = close_window('UserClosing')
        self.assertTrue(user_close.Cancel, 'Alt+F4 must still only hide the display')
        self.assertEqual(win.hide_calls, 1)
        self.assertFalse(dm.is_visible)

        dm.show_on_monitor()
        self.assertTrue(dm.is_visible)

        # Shutdown *query*: close not cancelled, display not hidden, no permanent quitting state
        query = close_window('WindowsShutDown')
        self.assertFalse(query.Cancel, 'WindowsShutDown must not be cancelled')
        self.assertEqual(win.hide_calls, 1, 'shutdown query must not blank the display')
        self.assertTrue(dm.is_visible)
        self.assertFalse(dm._quitting)

        # Another app vetoed the shutdown and we keep running: Alt+F4 still only hides
        again = close_window('UserClosing')
        self.assertTrue(again.Cancel)
        self.assertEqual(win.hide_calls, 2)

        tm = close_window('TaskManagerClosing')
        self.assertFalse(tm.Cancel, 'Task Manager End task must be allowed to close the window')

        # A form without FormClosing (non-WinForms backend) is tolerated
        self.assertFalse(dm._attach_session_end_handler(FakeWinFormsForm(invoke_required=False)))
        self.assertFalse(dm._attach_session_end_handler(None))

    def test_hdmi_reconnect_and_geometry_drift_recovery(self):
        placements = []
        current_monitors = [self.MONITORS_TWO]
        current_rect = [(2560, 0, 1920, 1080)]
        win = FakeWebViewWindow(form=FakeWinFormsForm(hwnd=8888, invoke_required=False))

        dm = DisplayManager(
            port=5000,
            storage_dir='/tmp/webview-test',
            get_monitor_idx_fn=lambda: 1,
            get_monitors_fn=lambda: current_monitors[0],
            place_window_fn=lambda hwnd, x, y, w, h: (
                placements.append((hwnd, x, y, w, h)),
                current_rect.__setitem__(0, (x, y, w, h)),
                True,
            )[-1],
            get_window_rect_fn=lambda _hwnd: current_rect[0],
        )
        dm._window = win
        dm._native_form = win.native
        dm.show_on_monitor(1)
        placements.clear()

        # Steady state: no reposition needed
        self.assertFalse(dm.check_display_placement_once())
        self.assertEqual(placements, [])

        # Showroom TV HDMI unplugged -> falls back safely onto Primary Monitor 1
        current_monitors[0] = self.MONITORS_ONE
        self.assertTrue(dm.check_display_placement_once())
        self.assertEqual(placements[-1], (8888, 0, 0, 2560, 1440))

        # Showroom TV HDMI reconnected -> automatically snaps right back onto Monitor 2!
        current_monitors[0] = self.MONITORS_TWO
        self.assertTrue(dm.check_display_placement_once())
        self.assertEqual(placements[-1], (8888, 2560, 0, 1920, 1080))

        # Geometry drift (e.g. Windows DPI resize shifted window) -> automatically restored
        current_rect[0] = (2560, 0, 1280, 720)
        self.assertTrue(dm.check_display_placement_once())
        self.assertEqual(placements[-1], (8888, 2560, 0, 1920, 1080))

    def test_identify_monitors_delegates_to_native_overlay_function(self):
        seen = []
        dm = DisplayManager(
            port=5000,
            storage_dir='/tmp/webview-test',
            get_monitor_idx_fn=lambda: 0,
            get_monitors_fn=lambda: self.MONITORS_TWO,
            identify_fn=lambda mons: seen.extend(mons) or len(mons),
        )
        count = dm.identify_monitors()
        self.assertEqual(count, 2)
        self.assertEqual(len(seen), 2)


class TrayTests(unittest.TestCase):
    def test_create_tray_icon_image_returns_rgba_pillow_image(self):
        img = create_tray_icon_image(64)
        self.assertEqual(img.size, (64, 64))
        self.assertEqual(img.mode, 'RGBA')

    def test_tray_menu_spec_and_actions(self):
        monitors = [
            {'index': 0, 'name': 'Counter', 'width': 1920, 'height': 1080, 'is_primary': True},
            {'index': 1, 'name': 'Showroom TV', 'width': 3840, 'height': 2160, 'is_primary': False},
        ]
        events = []
        visible = [True]

        tray = SignageTray(
            port=5000,
            get_monitors_fn=lambda: monitors,
            get_active_monitor_fn=lambda: 1,
            on_move_monitor_fn=lambda idx: events.append(('move', idx)),
            on_toggle_display_fn=lambda: (visible.__setitem__(0, not visible[0]), events.append(('toggle', visible[0]))),
            is_display_visible_fn=lambda: visible[0],
            on_identify_fn=lambda: events.append(('identify',)),
            on_quit_fn=lambda: events.append(('quit',)),
            open_url_fn=lambda url: events.append(('open', url)),
        )

        spec = tray.build_menu_spec()
        self.assertEqual(spec['open_admin']['label'], 'Open Admin')
        self.assertEqual(spec['toggle_display']['label'], 'Hide Display')
        self.assertEqual(len(spec['move_display']['monitors']), 2)
        self.assertIn('[Primary]', spec['move_display']['monitors'][0]['label'])
        self.assertFalse(spec['move_display']['monitors'][0]['checked'])
        self.assertTrue(spec['move_display']['monitors'][1]['checked'])

        tray.open_admin()
        tray.move_to_monitor(0)
        tray.toggle_display()
        self.assertEqual(tray.build_menu_spec()['toggle_display']['label'], 'Show Display')
        tray.identify_monitors()
        tray.quit_app()

        self.assertEqual(events, [
            ('open', 'http://localhost:5000/admin'),
            ('move', 0),
            ('toggle', False),
            ('identify',),
            ('quit',),
        ])

    def test_tray_menu_callbacks_meet_pystray_arity_contract(self):
        """Every action takes <= 2 positional params and checked takes 1, as pystray requires."""
        moves = []
        fake_pystray = _strict_fake_pystray()
        tray = SignageTray(
            port=5000,
            get_monitors_fn=lambda: [
                {'index': 0, 'name': 'Main', 'width': 1920, 'height': 1080, 'is_primary': True},
                {'index': 1, 'name': 'TV', 'width': 1920, 'height': 1080, 'is_primary': False},
            ],
            get_active_monitor_fn=lambda: 1,
            on_move_monitor_fn=moves.append,
            on_toggle_display_fn=lambda: None,
            is_display_visible_fn=lambda: True,
            on_identify_fn=lambda: None,
            on_quit_fn=lambda: None,
        )
        menu = tray._build_pystray_menu(fake_pystray)
        move_submenu = [i for i in menu.items if getattr(i, 'text', None) == 'Move Display'][0].action
        monitor_items = list(move_submenu.items)  # evaluates the lazy submenu like pystray does
        self.assertEqual(len(monitor_items), 2)

        monitor_items[0].action(None, None)
        self.assertEqual(moves, [0])
        self.assertFalse(monitor_items[0].kwargs['checked'](None))
        self.assertTrue(monitor_items[1].kwargs['checked'](None))

    @unittest.skipUnless(_REAL_PYSTRAY_MENU is not None, 'pystray is not installed')
    def test_tray_menu_builds_with_real_pystray_menu_items(self):
        moves = []
        MenuItem, Menu = _REAL_PYSTRAY_MENU
        real = mock.Mock()
        real.MenuItem = MenuItem
        real.Menu = Menu
        tray = SignageTray(
            port=5000,
            get_monitors_fn=lambda: [
                {'index': 0, 'name': 'Main', 'width': 1920, 'height': 1080, 'is_primary': True},
                {'index': 1, 'name': 'TV', 'width': 1920, 'height': 1080, 'is_primary': False},
            ],
            get_active_monitor_fn=lambda: 1,
            on_move_monitor_fn=moves.append,
            on_toggle_display_fn=lambda: None,
            is_display_visible_fn=lambda: True,
            on_identify_fn=lambda: None,
            on_quit_fn=lambda: None,
        )
        menu = tray._build_pystray_menu(real)
        move_item = [i for i in menu.items if getattr(i, 'text', None) == 'Move Display'][0]
        monitor_items = list(move_item.submenu.items)
        self.assertEqual(len(monitor_items), 2)
        monitor_items[1](None)  # pystray calls MenuItem(icon) on click
        self.assertEqual(moves, [1])
        self.assertTrue(monitor_items[1].checked)

    def test_tray_refreshes_native_hmenu_on_actions_and_topology_changes(self):
        fake_icon = mock.Mock()

        fake_pystray = _strict_fake_pystray()
        fake_pystray.Icon.return_value = fake_icon

        tray = SignageTray(
            port=5000,
            get_monitors_fn=lambda: [{'index': 0, 'name': 'Primary', 'width': 1920, 'height': 1080, 'is_primary': True}],
            get_active_monitor_fn=lambda: 0,
            on_move_monitor_fn=lambda _idx: None,
            on_toggle_display_fn=lambda: None,
            is_display_visible_fn=lambda: True,
            on_identify_fn=lambda: None,
            on_quit_fn=lambda: None,
        )
        self.assertTrue(tray.start(pystray_mod=fake_pystray))
        tray._thread.join(timeout=2.0)

        tray.move_to_monitor(0)
        tray.toggle_display()
        self.assertEqual(fake_icon.update_menu.call_count, 2)

        # Also wire to DisplayManager topology watcher
        current_monitors = [[{'index': 0, 'name': 'Primary', 'device_name': 'D1', 'width': 1920, 'height': 1080, 'x': 0, 'y': 0, 'is_primary': True}]]
        win = FakeWebViewWindow(form=FakeWinFormsForm(hwnd=5555, invoke_required=False))
        dm = DisplayManager(
            port=5000,
            storage_dir='/tmp/webview-test',
            get_monitor_idx_fn=lambda: 0,
            get_monitors_fn=lambda: current_monitors[0],
            place_window_fn=lambda *a: True,
            get_window_rect_fn=lambda _h: (0, 0, 1920, 1080),
            on_state_change_fn=tray.refresh_menu,
        )
        dm._window = win
        dm._native_form = win.native
        dm._visible = False
        dm._last_topology = ()

        # HDMI monitor plugged in even while display hidden -> triggers tray.refresh_menu()
        dm.check_display_placement_once()
        self.assertEqual(fake_icon.update_menu.call_count, 3)


class IdentifyAndGuiLoopTests(unittest.TestCase):
    def test_identify_win32_sets_64bit_prototypes_and_per_run_destroy_lifecycle(self):
        from utils import monitors as mon_mod

        # Reset module identify state cleanly for test
        mon_mod._identify_class_registered = False
        mon_mod._active_identify_runs.clear()
        mon_mod._identify_window_data.clear()

        user32 = mock.Mock()
        gdi32 = mock.Mock()
        kernel32 = mock.Mock()
        kernel32.GetModuleHandleW.return_value = 0x00007FF700000000
        user32.RegisterClassExW.return_value = 1

        next_hwnd = [0x0000000100001000]
        created_hwnds = []
        captured_wndproc = []

        def fake_register(wc_ptr):
            captured_wndproc.append(wc_ptr._obj.lpfnWndProc)
            return 1

        def fake_create(*_args):
            h = next_hwnd[0]
            next_hwnd[0] += 0x100
            created_hwnds.append(h)
            return h

        user32.RegisterClassExW.side_effect = fake_register
        user32.CreateWindowExW.side_effect = fake_create
        user32.GetMessageW.return_value = 0  # exit loop immediately after setup

        monitors = [
            {'index': 0, 'name': 'Primary', 'width': 1920, 'height': 1080, 'x': 0, 'y': 0, 'is_primary': True},
            {'index': 1, 'name': 'TV', 'width': 1920, 'height': 1080, 'x': 1920, 'y': 0, 'is_primary': False},
        ]

        # Simulate a second run closing the first run: ensure PostQuitMessage only fires
        # after ALL windows belonging to that run are destroyed.
        def fake_get_message(_msg_ptr, _hwnd, _fmin, _fmax):
            wndproc = captured_wndproc[0]
            # Simulate second run posting WM_CLOSE to both windows
            mon_mod._close_active_identify_overlays_win32(user32)
            self.assertEqual(user32.PostMessageW.call_count, 2)
            # Destroy window 1 -> still 1 remaining, must NOT quit yet
            wndproc(created_hwnds[0], mon_mod.WM_DESTROY, 0, 0)
            self.assertEqual(user32.PostQuitMessage.call_count, 0)
            # Destroy window 2 -> 0 remaining, MUST quit now
            wndproc(created_hwnds[1], mon_mod.WM_DESTROY, 0, 0)
            self.assertEqual(user32.PostQuitMessage.call_count, 1)
            return 0

        user32.GetMessageW.side_effect = fake_get_message

        mon_mod._run_identify_overlays_win32(monitors, 1.0, user32=user32, gdi32=gdi32, kernel32=kernel32)

        # Verify explicit 64-bit argtypes/restype were declared on key Win32/GDI functions
        self.assertIsNotNone(kernel32.GetModuleHandleW.restype)
        self.assertIsNotNone(user32.CreateWindowExW.restype)
        self.assertIsNotNone(gdi32.CreateSolidBrush.restype)
        self.assertIsNotNone(gdi32.CreateFontW.restype)
        self.assertIsNotNone(gdi32.SelectObject.restype)
        self.assertEqual(len(mon_mod._active_identify_runs), 0)
        self.assertEqual(len(mon_mod._identify_window_data), 0)

    def test_run_gui_loop_waits_for_native_form_and_falls_back_on_webview_error(self):
        import tempfile
        import threading
        import time

        form = FakeWinFormsForm(hwnd=9191, invoke_required=True)

        class DelayedNativeWindow(FakeWebViewWindow):
            def __init__(self):
                super().__init__(form=None)
                self.native = None  # simulates BrowserForm not yet created when func() starts
                self.events = mock.Mock()
                self.events.closing = mock.MagicMock()

        win = DelayedNativeWindow()
        placements = []

        class FakeWebviewMod:
            def create_window(self, **_kwargs):
                return win

            def start(self, func=None, **_kwargs):
                # Populate win.native asynchronously after 50ms to exercise _wait_for_native_form
                def _populate():
                    time.sleep(0.05)
                    win.native = form
                threading.Thread(target=_populate, daemon=True).start()
                func()

        with tempfile.TemporaryDirectory() as tmp:
            dm = DisplayManager(
                port=5000,
                storage_dir=tmp,
                get_monitor_idx_fn=lambda: 0,
                get_monitors_fn=lambda: DisplayManagerTests.MONITORS_ONE,
                place_window_fn=lambda hwnd, x, y, w, h: placements.append((hwnd, x, y, w, h)) or True,
            )
            ok = dm.run_gui_loop(auto_launch=True, webview_mod=FakeWebviewMod())
            dm.stop_watcher()
            self.assertTrue(ok)
            self.assertEqual(placements[-1], (9191, 0, 0, 2560, 1440))
            self.assertGreater(form.invoke_calls, 0, 'Placement must marshal via form.Invoke once native form is ready')

            # Failure fallback when WebView2 Runtime raises
            failing_webview = mock.Mock()
            failing_webview.create_window.return_value = DelayedNativeWindow()
            failing_webview.start.side_effect = RuntimeError('WebView2 runtime missing')
            dm2 = DisplayManager(
                port=5000,
                storage_dir=tmp,
                get_monitor_idx_fn=lambda: 0,
                get_monitors_fn=lambda: DisplayManagerTests.MONITORS_ONE,
            )
            self.assertFalse(dm2.run_gui_loop(auto_launch=True, webview_mod=failing_webview))
            self.assertFalse(dm2.is_gui_active)


if __name__ == '__main__':
    unittest.main()
