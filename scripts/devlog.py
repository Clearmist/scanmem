"""
    Log what the user does in GameConqueror and what happens then, for scripts/dev.sh

    This is not installed. It hooks into GTK and some classes from the outside, such that the
    program itself only needs log messages where these are not enough.
"""

import functools
import logging
import sys
import threading

import gi
gi.require_version('Gdk', '3.0')
gi.require_version('Gtk', '3.0')
from gi.repository import Gdk
from gi.repository import GLib
from gi.repository import Gtk

import cheatlist
import scanmem

MAX_ROWS = 200
MAX_TEXT = 500
WINDOW_INTERVAL = 200 # in milliseconds

log = logging.getLogger('dev')


def start(path):
    handler = logging.FileHandler(path, encoding='utf-8', errors='backslashreplace')
    handler.setFormatter(logging.Formatter('%(asctime)s.%(msecs)03d %(name)s: %(message)s', '%H:%M:%S'))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    log.debug('Python %s, GTK %d.%d.%d', sys.version.split()[0], Gtk.get_major_version(),
              Gtk.get_minor_version(), Gtk.get_micro_version())
    _log_exceptions()
    _log_widgets()
    _log_backend()
    _log_cheatlist()


# A problem of the log must not become one of the program
def _safe(function):
    @functools.wraps(function)
    def call(*args):
        try:
            function(*args)
        except Exception: # pylint: disable=broad-except
            log.exception('cannot log this')
    return call


# they are still printed as usual
def _log_exceptions():
    old_hook, old_thread_hook = sys.excepthook, threading.excepthook
    def hook(*info):
        log.error('exception', exc_info=info)
        old_hook(*info)
    def thread_hook(args):
        log.error('exception in a thread', exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        old_thread_hook(args)
    sys.excepthook, threading.excepthook = hook, thread_hook


# Widgets. Emission hooks for the signals of all widgets would be easier, but PyGObject destroys
# widgets that are passed to a hook while they are created. The widgets here are finished.

def _get_text(widget):
    for name in ('get_label', 'get_title'):
        text = getattr(widget, name, lambda: None)()
        if isinstance(text, str) and text:
            return text
    if isinstance(widget, Gtk.Container):
        for child in widget.get_children():
            text = _get_text(child)
            if text:
                return text
    return ''


def _describe(widget):
    parts = [type(widget).__name__, Gtk.Buildable.get_name(widget) or '']
    text = _get_text(widget)
    if text and not isinstance(widget, Gtk.TreeView):
        parts.append(repr(text))
    window = widget.get_toplevel()
    if isinstance(window, Gtk.Window) and window is not widget and window.get_title():
        parts.append('in %r' % (window.get_title(),))
    return ' '.join(i for i in parts if i)


# Return the button, list etc. that has this widget
def _get_control(widget):
    control = widget
    while control is not None:
        if isinstance(control, (Gtk.Button, Gtk.MenuItem, Gtk.TreeView, Gtk.Entry, Gtk.ComboBox, Gtk.TextView,
                                Gtk.Expander, Gtk.Scale)):
            return control
        control = control.get_parent()
    return widget


def _get_state(widget):
    if isinstance(widget, Gtk.ToggleButton):
        return 'active=%s' % (widget.get_active(),)
    if isinstance(widget, Gtk.Scale):
        return 'value=%s' % (widget.get_value(),)
    return ''


def _get_position(widget, event):
    if not isinstance(widget, Gtk.TreeView) or event.window != widget.get_bin_window():
        return ''
    position = widget.get_path_at_pos(int(event.x), int(event.y))
    if position is None:
        return 'below the rows'
    return 'row %s, column %r' % (position[0], position[1].get_title())


@_safe
def _log_input(window):
    widget = window.get_focus() if isinstance(window, Gtk.Window) else None
    if isinstance(widget, Gtk.Entry):
        log.debug('input: %s has the text %r', _describe(widget), widget.get_text())


# Text is logged when it is used, so only shortcuts and special keys are needed here
@_safe
def _log_key(event):
    has_modifier = event.state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK)
    name = Gdk.keyval_name(event.keyval) or ''
    if has_modifier or len(name) > 1 and Gdk.keyval_to_unicode(event.keyval) in (0, 8, 9, 13, 27, 127):
        window = Gtk.get_event_widget(event)
        log.debug('key: %s in %r', Gtk.accelerator_name(event.keyval, event.state & Gtk.accelerator_get_default_mod_mask()),
                  window.get_toplevel().get_title() if window is not None else None)
        if name in ('Return', 'KP_Enter', 'Tab'):
            _log_input(window.get_toplevel() if window is not None else None)


@_safe
def _log_click(event):
    widget = Gtk.get_event_widget(event)
    if widget is None:
        return
    _log_input(widget.get_toplevel())
    control = _get_control(widget)
    log.debug('%s: %s %s %s', 'double-click' if event.type == Gdk.EventType.DOUBLE_BUTTON_PRESS
              else 'button %d pressed' % (event.button,), _describe(control), _get_state(control),
              _get_position(control, event))


# menus are used when the button is released
@_safe
def _log_release(event):
    widget = Gtk.get_event_widget(event)
    control = _get_control(widget) if widget is not None else None
    if isinstance(control, (Gtk.MenuItem, Gtk.Scale)):
        log.debug('button %d released: %s %s', event.button, _describe(control), _get_state(control))


def _log_event(event, _data=None):
    if event.type == Gdk.EventType.KEY_PRESS:
        _log_key(event.key)
    elif event.type in (Gdk.EventType.BUTTON_PRESS, Gdk.EventType.DOUBLE_BUTTON_PRESS):
        _log_click(event.button)
    elif event.type == Gdk.EventType.BUTTON_RELEASE:
        _log_release(event.button)
    Gtk.main_do_event(event)


def _log_widgets():
    Gdk.Event.handler_set(_log_event)
    visible = {}
    @_safe
    def update():
        windows = {}
        for window in Gtk.Window.list_toplevels():
            # not e.g. the windows of menus and tooltips
            if window.get_visible() and window.get_window_type() == Gtk.WindowType.TOPLEVEL:
                text = _describe(window)
                if isinstance(window, Gtk.MessageDialog):
                    text += ' %r %r' % (window.get_property('text'), window.get_property('secondary-text'))
                windows[hash(window)] = text
        for key, text in windows.items():
            if visible.get(key) != text:
                log.debug('window: %s', text)
        for key, text in visible.items():
            if key not in windows:
                log.debug('window closed: %s', text)
        visible.clear()
        visible.update(windows)
    def tick():
        update()
        return True
    GLib.timeout_add(WINDOW_INTERVAL, tick)


# The program

# Call `function` with the result and the arguments after each call of a method
def _after(owner, name, function):
    method = getattr(owner, name)
    function = _safe(function)
    @functools.wraps(method)
    def call(*args, **kwargs):
        result = method(*args, **kwargs)
        function(result, *args)
        return result
    setattr(owner, name, call)


def _log_backend():
    writes = {}
    def sent(_result, backend, command, *_args):
        name, _space, rest = command.partition(' ')
        if name in ('dump', 'list', 'lregions'): # to update what is shown
            return
        if name == 'write':
            # locked values are written all the time
            typestr, address, value = (rest.split(' ', 2) + ['', ''])[:3]
            if writes.get(address) == (typestr, value):
                return
            writes[address] = typestr, value
        log.debug('backend: %s -> %d matches', command[:MAX_TEXT], backend.get_match_count())
    _after(scanmem.Scanmem, 'send_command', sent)
    _after(scanmem.Scanmem, 'undo_scan', lambda result, _backend: log.debug('backend: undo scan -> %s', result))


def _log_cheatlist():
    cheat_list = cheatlist.CheatList
    last = {}
    def changed(_result, cheats):
        rows = []
        for entry in cheats.get_all_entries()[:MAX_ROWS]:
            rows.append('  %r %s %s active=%s %s = %s' % (
                entry.description, entry.kind, entry.typestr, entry.is_active,
                cheatlist.format_pointer(entry.address, entry.offsets), entry.value))
        # values change all the time
        key = [row.rpartition(' = ')[0] for row in rows]
        if last.get('rows') != key:
            last['rows'] = key
            log.debug('cheat list, %d rows:\n%s', len(rows), '\n'.join(rows))
    _after(cheat_list, '_report_changes', changed)
    _after(cheat_list, 'set_expression', lambda _result, _list, entry, address, offsets, *_args: log.debug(
        'address of %r: %s, now at %s = %s', entry.description, cheatlist.format_pointer(address, offsets),
        '%X' % (entry.current_address,) if entry.current_address is not None else None, entry.value))
    def selected(_result, cheats, pid):
        target = cheats.target
        log.debug('process %d%s', pid, '' if target is None or target.modules.main is None else ': %s at %X, %d-bit' % (
            target.modules.main.path, target.modules.main.start, 8 * target.pointer_size))
    _after(cheat_list, 'set_process', selected)
    _after(cheat_list, 'load', lambda _result, _list, path: log.debug('load %s', path))
    _after(cheat_list, 'reload', lambda _result, cheats: log.debug('load %s again', cheats.path))
    _after(cheat_list, 'save', lambda result, cheats: log.debug('save %s -> %s', cheats.path, result))
    _after(cheat_list, 'show_errors', lambda _result, _list, errors: log.debug('errors: %s', errors))
