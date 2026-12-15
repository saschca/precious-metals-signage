"""Windows system tray icon (Open Admin / Move Display / Identify / Quit)."""

import logging
import os
import threading
import webbrowser

logger = logging.getLogger('signage')


def create_tray_icon_image(size=64):
    """Draw a gold coin emblem in memory using Pillow (no external .ico asset needed)."""
    from PIL import Image, ImageDraw

    img = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    pad = max(2, size // 16)
    draw.ellipse(
        (pad, pad, size - pad, size - pad),
        fill=(255, 215, 0, 255),
        outline=(184, 134, 11, 255),
        width=max(2, size // 16),
    )
    inner = size // 4
    draw.ellipse(
        (inner, inner, size - inner, size - inner),
        outline=(255, 244, 179, 220),
        width=max(1, size // 24),
    )
    return img


class SignageTray:
    """System tray controller with lazy pystray imports so headless Linux never breaks."""

    def __init__(
        self,
        port,
        get_monitors_fn,
        get_active_monitor_fn,
        on_move_monitor_fn,
        on_toggle_display_fn,
        is_display_visible_fn,
        on_identify_fn,
        on_quit_fn,
        open_url_fn=None,
    ):
        self.port = int(port)
        self._get_monitors_fn = get_monitors_fn
        self._get_active_monitor_fn = get_active_monitor_fn
        self._on_move_monitor_fn = on_move_monitor_fn
        self._on_toggle_display_fn = on_toggle_display_fn
        self._is_display_visible_fn = is_display_visible_fn
        self._on_identify_fn = on_identify_fn
        self._on_quit_fn = on_quit_fn
        self._open_url_fn = open_url_fn or webbrowser.open

        self._icon = None
        self._thread = None

    @property
    def admin_url(self):
        return f'http://localhost:{self.port}/admin'

    def refresh_menu(self):
        """Rebuild the native Windows HMENU when monitor topology, selection, or visibility changes."""
        icon = self._icon
        if icon is not None:
            try:
                icon.update_menu()
            except Exception as e:
                logger.debug('Tray update_menu failed: %s', e)

    def open_admin(self, _icon=None, _item=None):
        logger.info('Tray: Open Admin (%s)', self.admin_url)
        try:
            self._open_url_fn(self.admin_url)
        except Exception as e:
            logger.error('Failed to open admin URL: %s', e)

    def move_to_monitor(self, monitor_idx):
        logger.info('Tray: Move Display -> Monitor %s', monitor_idx + 1)
        try:
            self._on_move_monitor_fn(monitor_idx)
        except Exception as e:
            logger.error('Tray Move Display failed: %s', e)
        finally:
            self.refresh_menu()

    def toggle_display(self, _icon=None, _item=None):
        logger.info('Tray: Toggle Display visibility')
        try:
            self._on_toggle_display_fn()
        except Exception as e:
            logger.error('Tray Toggle Display failed: %s', e)
        finally:
            self.refresh_menu()

    def identify_monitors(self, _icon=None, _item=None):
        logger.info('Tray: Identify Monitors')
        try:
            self._on_identify_fn()
        except Exception as e:
            logger.error('Tray Identify Monitors failed: %s', e)

    def quit_app(self, _icon=None, _item=None):
        logger.info('Tray: Quit requested')
        self.stop()
        try:
            self._on_quit_fn()
        except Exception as e:
            logger.error('Tray Quit callback failed: %s', e)

    def build_menu_spec(self):
        """Return a pure-data menu specification (easy to unit-test without pystray)."""
        monitors = self._get_monitors_fn() or []
        active_idx = self._get_active_monitor_fn()
        visible = bool(self._is_display_visible_fn())

        monitor_items = []
        for m in monitors:
            idx = int(m['index'])
            primary_tag = ' [Primary]' if m.get('is_primary') else ''
            label = f'Monitor {idx + 1} \u2014 {m["width"]}x{m["height"]} ({m["name"]}){primary_tag}'
            monitor_items.append({
                'label': label,
                'monitor_index': idx,
                'checked': idx == active_idx,
            })

        return {
            'open_admin': {'label': 'Open Admin', 'default': True},
            'move_display': {'label': 'Move Display', 'monitors': monitor_items},
            'toggle_display': {'label': 'Hide Display' if visible else 'Show Display'},
            'identify': {'label': 'Identify Monitors'},
            'quit': {'label': 'Quit'},
        }

    def _build_pystray_menu(self, pystray_mod):
        Menu = pystray_mod.Menu
        MenuItem = pystray_mod.MenuItem

        # pystray inspects co_argcount and raises ValueError for actions with more
        # than two parameters, defaulted ones included, so bind the target index
        # in a closure instead of a `target=idx` default argument.
        def _move_action(target):
            def _action(_icon, _item):
                self.move_to_monitor(target)
            return _action

        def _checked(target):
            def _is_checked(_item):
                return self._get_active_monitor_fn() == target
            return _is_checked

        def _monitor_submenu_items():
            spec = self.build_menu_spec()['move_display']['monitors']
            if not spec:
                return [MenuItem('No monitors detected', None, enabled=False)]
            items = []
            for entry in spec:
                idx = entry['monitor_index']
                items.append(
                    MenuItem(
                        entry['label'],
                        _move_action(idx),
                        checked=_checked(idx),
                        radio=True,
                    )
                )
            return items

        return Menu(
            MenuItem('Open Admin', self.open_admin, default=True),
            MenuItem('Move Display', Menu(_monitor_submenu_items)),
            MenuItem(
                lambda _it: 'Hide Display' if self._is_display_visible_fn() else 'Show Display',
                self.toggle_display,
            ),
            MenuItem('Identify Monitors', self.identify_monitors),
            Menu.SEPARATOR,
            MenuItem('Quit', self.quit_app),
        )

    def start(self, pystray_mod=None):
        """Start the Windows system tray icon on a background daemon thread."""
        if pystray_mod is None:
            if os.name != 'nt':
                logger.info('System tray skipped on non-Windows platform')
                return False
            try:
                import pystray as pystray_mod
            except Exception as e:
                logger.warning('pystray unavailable (%s) — running without system tray', e)
                return False

        try:
            image = create_tray_icon_image(64)
            menu = self._build_pystray_menu(pystray_mod)
            self._icon = pystray_mod.Icon('PreciousMetalsSignage', image, 'Precious Metals Signage', menu)
        except Exception as e:
            logger.error('Failed to initialize system tray icon: %s', e)
            return False

        self._thread = threading.Thread(target=self._run_icon, name='system-tray', daemon=True)
        self._thread.start()
        logger.info('Windows system tray icon started')
        return True

    def _run_icon(self):
        try:
            if self._icon is not None:
                self._icon.run()
        except Exception as e:
            logger.error('System tray icon exited with error: %s', e)

    def stop(self):
        icon = self._icon
        self._icon = None
        if icon is not None:
            try:
                icon.stop()
            except Exception as e:
                logger.debug('Error stopping tray icon: %s', e)
