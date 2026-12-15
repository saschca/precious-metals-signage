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


if __name__ == '__main__':
    unittest.main()
