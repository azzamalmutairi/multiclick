#!/usr/bin/env python3
"""Multiclick — a per-button click multiplier for Linux (X11).

For each mouse button (left / right / middle) you can turn on a multiplier and
pick a count N. When that button is physically pressed, the OS delivers ONE
native click and Multiclick fires the remaining (N - 1) clicks of the same
button via xdotool. One press therefore becomes N clicks (turbo / rapid-fire).

Raw button presses are read from the mouse with python-evdev. The synthetic
clicks are injected through XTEST (xdotool), which evdev does not observe, so
there is no feedback loop.

The target mouse is chosen by its name (as shown by `xinput list --name-only`
or `multiclick --list-devices`). Configure it once with `--set-device`, via the
MULTICLICK_DEVICE environment variable, or with `--device` for a single run.
"""

import argparse
import json
import os
import subprocess

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk, Gdk, GLib

# Fallback device name if the user has not configured one yet. Override it with
# `multiclick --set-device "Your Mouse"`, the MULTICLICK_DEVICE env var, or
# `--device`. Find the exact name with `multiclick --list-devices`.
DEFAULT_DEVICE = 'PixArt Gaming Mouse'

CONFIG_DIR = os.path.join(
    os.environ.get('XDG_CONFIG_HOME') or os.path.expanduser('~/.config'),
    'multiclick',
)
CONFIG_FILE = os.path.join(CONFIG_DIR, 'config.json')

CLICK_GAP_MS = 20   # gap between the synthesized extra clicks
MIN_COUNT = 2
MAX_COUNT = 50
DEFAULT_COUNT = 5

BUTTONS = ('left', 'right', 'middle')
XDO_BTN = {'left': 1, 'middle': 2, 'right': 3}
# Bilingual labels: Arabic name for a button (used in the status line).
AR_NAME = {'left': 'يسار', 'right': 'يمين', 'middle': 'أوسط'}


def _default_buttons():
    return {b: {'enabled': False, 'count': DEFAULT_COUNT} for b in BUTTONS}


def _default_config():
    return {'device': DEFAULT_DEVICE, 'buttons': _default_buttons()}


def load_config():
    cfg = _default_config()
    try:
        with open(CONFIG_FILE) as f:
            s = json.load(f)
    except Exception:
        return cfg

    device = s.get('device')
    if isinstance(device, str) and device.strip():
        cfg['device'] = device.strip()

    btns = s.get('buttons', {})
    if isinstance(btns, dict):
        for b in BUTTONS:
            entry = btns.get(b)
            if not isinstance(entry, dict):
                continue
            cfg['buttons'][b]['enabled'] = bool(entry.get('enabled', False))
            try:
                c = int(entry.get('count', DEFAULT_COUNT))
            except (TypeError, ValueError):
                c = DEFAULT_COUNT
            cfg['buttons'][b]['count'] = min(MAX_COUNT, max(MIN_COUNT, c))
    return cfg


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    data = {
        'device': cfg.get('device', DEFAULT_DEVICE),
        'buttons': {b: {'enabled': bool(cfg['buttons'][b]['enabled']),
                        'count': int(cfg['buttons'][b]['count'])}
                    for b in BUTTONS},
    }
    with open(CONFIG_FILE, 'w') as f:
        json.dump(data, f, indent=2)


def list_input_devices():
    """Return device names as reported by xinput (needs no special permissions)."""
    try:
        out = subprocess.check_output(
            ['xinput', 'list', '--name-only'],
            text=True, stderr=subprocess.DEVNULL,
        )
    except Exception:
        return []
    return [ln for ln in out.splitlines() if ln.strip()]


def mouse_present(name):
    """True if a device matching `name` is currently listed by xinput."""
    return any(name == ln or name in ln for ln in list_input_devices())


def resolve_device(cli_device, cfg):
    """Pick the device name: CLI arg > env var > config file > default."""
    if cli_device:
        return cli_device
    env = os.environ.get('MULTICLICK_DEVICE')
    if env and env.strip():
        return env.strip()
    if cfg.get('device'):
        return cfg['device']
    return DEFAULT_DEVICE


class ClickMultiplier:
    """Watches the configured mouse for button presses and multiplies them.

    A physical press is click #1; for an enabled button with count N we schedule
    the remaining (N - 1) clicks via xdotool. XTEST events are invisible to
    evdev, so the synthetic clicks do not retrigger us.
    """

    def __init__(self, device):
        self.device = device
        self.dev = None
        self.watch_id = 0
        self.error = None   # None | 'evdev-missing' | 'permission' | 'not-found'
        self.cfg = _default_buttons()

    def set_config(self, buttons):
        self.cfg = {b: {'enabled': bool(buttons[b]['enabled']),
                        'count': int(buttons[b]['count'])} for b in BUTTONS}
        need = any(self.cfg[b]['enabled'] for b in BUTTONS)
        if need and not self.dev:
            self._open()
        elif not need and self.dev:
            self._close()
            self.error = None

    def _open(self):
        self.error = None
        try:
            from evdev import InputDevice, list_devices, ecodes
        except Exception:
            self.error = 'evdev-missing'
            return

        found = None
        for path in list_devices():
            try:
                dev = InputDevice(path)
            except PermissionError:
                self.error = 'permission'
                continue
            except Exception:
                continue
            try:
                has_buttons = ecodes.BTN_LEFT in dev.capabilities().get(
                    ecodes.EV_KEY, [])
            except Exception:
                has_buttons = False
            if dev.name == self.device and has_buttons:
                found = dev
                break
            dev.close()

        if not found:
            self.dev = None
            if not self.error:
                self.error = 'not-found'
            return

        self.dev = found
        self.watch_id = GLib.io_add_watch(self.dev.fd, GLib.IO_IN, self._on_event)

    def _close(self):
        if self.watch_id:
            GLib.source_remove(self.watch_id)
            self.watch_id = 0
        if self.dev:
            try:
                self.dev.close()
            except Exception:
                pass
            self.dev = None

    def _multiply(self, name):
        count = self.cfg[name]['count']
        btn = XDO_BTN[name]
        for i in range(1, count):
            def fire(b=btn):
                subprocess.Popen(
                    ['xdotool', 'click', str(b)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
                return False
            GLib.timeout_add(i * CLICK_GAP_MS, fire)

    def _on_event(self, fd, condition):
        from evdev import ecodes
        code_to_name = {
            ecodes.BTN_LEFT: 'left',
            ecodes.BTN_RIGHT: 'right',
            ecodes.BTN_MIDDLE: 'middle',
        }
        try:
            for event in self.dev.read():
                if event.type != ecodes.EV_KEY:
                    continue
                if event.value != 1:   # only act on press-down
                    continue
                name = code_to_name.get(event.code)
                if name is None:
                    continue
                if self.cfg[name]['enabled'] and self.cfg[name]['count'] > 1:
                    self._multiply(name)
        except BlockingIOError:
            pass
        except OSError:
            # device went away (mouse unplugged) — drop the watch
            self._close()
            self.error = 'not-found'
            return False
        return True


CSS = b"""
window { background: #1a1d24; }
label { color: #e6e8ee; }
.title { font-size: 20px; font-weight: 700; }
.subtitle { color: #8b93a7; font-size: 12px; }
.mode-row {
  background: #242833;
  border-radius: 14px;
  padding: 12px 16px;
}
.mode-row.on { background: #2a3550; }
.mode-title { font-size: 15px; font-weight: 600; }
.mode-hint { color: #8b93a7; font-size: 11px; }
.status-ok { color: #4ade80; font-size: 12px; }
.status-off { color: #8b93a7; font-size: 12px; }
.status-err { color: #f87171; font-size: 12px; }
.reset-btn {
  background: #2a2f3d;
  color: #e6e8ee;
  border: none;
  border-radius: 10px;
  padding: 8px 14px;
  font-size: 13px;
}
.reset-btn:hover { background: #353b4d; }
spinbutton {
  background: #1a1d24;
  color: #e6e8ee;
  border-radius: 8px;
  min-height: 28px;
}
spinbutton entry { color: #e6e8ee; }
switch slider { background: #e6e8ee; }
switch { background: #3a3f4d; }
switch:checked { background: #4f7cff; }
"""


class App(Gtk.Window):
    def __init__(self, config, device):
        super().__init__(title='Multiclick · مضاعِف الضغطات')
        self.set_default_size(400, 400)
        self.set_resizable(False)
        self.set_position(Gtk.WindowPosition.CENTER)
        self.set_default_direction(Gtk.TextDirection.RTL)

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

        self.device = device
        self.config = config
        self.cfg = config['buttons']
        self.mult = ClickMultiplier(device)
        self.rows = {}

        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        outer.set_margin_top(18); outer.set_margin_bottom(18)
        outer.set_margin_start(20); outer.set_margin_end(20)
        self.add(outer)

        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        t = Gtk.Label(label='مضاعِف الضغطات · Multiclick', xalign=0)
        t.get_style_context().add_class('title')
        s = Gtk.Label(label=self.device, xalign=0)
        s.get_style_context().add_class('subtitle')
        header.pack_start(t, False, False, 0)
        header.pack_start(s, False, False, 0)
        outer.pack_start(header, False, False, 0)

        titles = {
            'left': '🖱️  زر اليسار · Left',
            'right': '🖱️  زر اليمين · Right',
            'middle': '🖱️  الزر الأوسط · Middle',
        }
        for b in BUTTONS:
            outer.pack_start(self._make_row(b, titles[b]), False, False, 0)

        bottom = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.status = Gtk.Label(label='', xalign=0)
        bottom.pack_start(self.status, True, True, 0)
        reset = Gtk.Button(label='إيقاف الكل · Stop all')
        reset.get_style_context().add_class('reset-btn')
        reset.connect('clicked', self.on_reset)
        bottom.pack_end(reset, False, False, 0)
        outer.pack_end(bottom, False, False, 0)

        self.connect('destroy', Gtk.main_quit)
        self.apply_and_status()

    def _make_row(self, name, title):
        active = self.cfg[name]['enabled']
        count = self.cfg[name]['count']

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        row.get_style_context().add_class('mode-row')
        if active:
            row.get_style_context().add_class('on')

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        l1 = Gtk.Label(label=title, xalign=0)
        l1.get_style_context().add_class('mode-title')
        hint = Gtk.Label(label=self._hint_text(count), xalign=0)
        hint.get_style_context().add_class('mode-hint')
        text.pack_start(l1, False, False, 0)
        text.pack_start(hint, False, False, 0)
        row.pack_start(text, True, True, 0)

        spin = Gtk.SpinButton.new_with_range(MIN_COUNT, MAX_COUNT, 1)
        spin.set_value(count)
        spin.set_valign(Gtk.Align.CENTER)
        spin.connect('value-changed', self.on_spin, name)
        row.pack_end(spin, False, False, 0)

        sw = Gtk.Switch()
        sw.set_active(active)
        sw.set_valign(Gtk.Align.CENTER)
        sw.connect('notify::active', self.on_switch, name)
        row.pack_end(sw, False, False, 0)

        self.rows[name] = {'row': row, 'switch': sw, 'spin': spin, 'hint': hint}
        return row

    def _hint_text(self, n):
        return 'ضغطة واحدة ← %d ضغطات · 1 press → %d clicks' % (n, n)

    def on_switch(self, sw, _p, name):
        active = sw.get_active()
        ctx = self.rows[name]['row'].get_style_context()
        if active:
            ctx.add_class('on')
        else:
            ctx.remove_class('on')
        self.cfg[name]['enabled'] = active
        self.apply_and_status()

    def on_spin(self, spin, name):
        n = int(spin.get_value())
        self.cfg[name]['count'] = n
        self.rows[name]['hint'].set_text(self._hint_text(n))
        self.apply_and_status()

    def on_reset(self, _b):
        for b in BUTTONS:
            self.rows[b]['switch'].set_active(False)

    def _set_status(self, text, cls):
        ctx = self.status.get_style_context()
        for c in ('status-ok', 'status-off', 'status-err'):
            ctx.remove_class(c)
        self.status.set_text(text)
        ctx.add_class(cls)

    def apply_and_status(self):
        self.config['device'] = self.device
        self.config['buttons'] = self.cfg
        save_config(self.config)

        if not mouse_present(self.device):
            self.mult.set_config(_default_buttons())
            self._set_status('الماوس غير متصل · Mouse not connected', 'status-err')
            return

        self.mult.set_config(self.cfg)

        enabled = [b for b in BUTTONS if self.cfg[b]['enabled']]
        if not enabled:
            self._set_status('معطّل · Disabled', 'status-off')
            return

        err = self.mult.error
        if err == 'permission':
            self._set_status(
                "يلزم صلاحية (أضِف المستخدم لمجموعة input) · "
                "Permission needed (add user to 'input' group)", 'status-err')
            return
        if err == 'evdev-missing':
            self._set_status(
                'python-evdev غير مثبّت · python-evdev is not installed',
                'status-err')
            return
        if err == 'not-found':
            self._set_status(
                'لم يُعثر على الجهاز · Device not found', 'status-err')
            return

        parts = ['%s×%d' % (AR_NAME[b], self.cfg[b]['count']) for b in enabled]
        self._set_status('✓ مفعّل · Enabled: ' + '، '.join(parts), 'status-ok')


def main():
    parser = argparse.ArgumentParser(
        prog='multiclick',
        description='Per-button click multiplier for a Linux (X11) mouse.',
    )
    parser.add_argument(
        '--device', metavar='NAME',
        help='use this mouse (by name) for this run only')
    parser.add_argument(
        '--set-device', metavar='NAME',
        help='save this mouse name to the config file and exit')
    parser.add_argument(
        '--list-devices', action='store_true',
        help='list input device names (use one of these as --device) and exit')
    args = parser.parse_args()

    if args.list_devices:
        names = list_input_devices()
        if names:
            print('\n'.join(names))
        else:
            print('No devices found (is xinput installed and X running?)')
        return

    cfg = load_config()

    if args.set_device:
        cfg['device'] = args.set_device
        save_config(cfg)
        print('Saved device: %s' % args.set_device)
        return

    device = resolve_device(args.device, cfg)
    cfg['device'] = device
    App(cfg, device).show_all()
    Gtk.main()


if __name__ == '__main__':
    main()
