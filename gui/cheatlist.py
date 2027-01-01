"""
    The cheat list of the main window, and what its scripts can do

    This program is free software: you can redistribute it and/or modify
    it under the terms of the GNU General Public License as published by
    the Free Software Foundation, either version 3 of the License, or
    (at your option) any later version.

    This program is distributed in the hope that it will be useful,
    but WITHOUT ANY WARRANTY; without even the implied warranty of
    MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
    GNU General Public License for more details.

    You should have received a copy of the GNU General Public License
    along with this program.  If not, see <http://www.gnu.org/licenses/>.
"""

import json
import math
import os
import re
import threading
import traceback

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk
from gi.repository import Gdk
from gi.repository import GLib
from gi.repository import GObject
from gi.repository import Pango

import autoasm
import ctlua
import library
import misc
import processlist
from cheattable import (CheatTable, Entry, TableError, FILE_TYPES, GROUP, MAX_DEPTH, MAX_LENGTH, SCRIPT, VALUE,
                        clean_text)
from pointerwindow import PointerWindow
from scripteditor import PanelEditor, ScriptEditor
from target import (Target, TargetError, format_pointer, has_bad_module_offset, has_bad_offset_character,
                    is_module_address, is_plain_offset, is_pointer, upper_numbers)

REFRESH_INTERVAL = 4 # look for new modules at every fourth update
UNREADABLE = '??'
SCRIPT_VALUE = '<script>' # shown as the value of a script, like in Cheat Engine
MAX_SHOWN_COMMANDS = 12 # in the message about unsupported commands
MAX_MESSAGE_WIDTH = 60  # in characters
SPINNER_INTERVAL = 60   # in milliseconds, GTK shows one turn of a spinner in 12 steps

# columns of the model
COL_ACTIVE, COL_DESCRIPTION, COL_ADDRESS, COL_TYPE, COL_VALUE, COL_NOTES, COL_ENTRY = range(7)

NEW_SCRIPT = '''[ENABLE]


[DISABLE]

'''

# The colors are transparent, so they fit light and dark themes
UNSUPPORTED_CSS = b"""
.unsupported-command {
    background-color: rgba(224, 27, 36, 0.15);
    border: 1px dashed rgba(224, 27, 36, 0.7);
    border-radius: 6px;
    padding: 4px 10px;
}
"""


class ExpressionBuffer(Gtk.EntryBuffer):
    """
    The text of an input for an address or offsets

    is_bad: function that tells whether a text is not acceptable. The initial text is not checked.
    typed: the text with the case that the user typed. The start of a name can look like a number.
    """
    def __init__(self, text, is_bad):
        super().__init__()
        self.typed = text
        self._is_bad = is_bad
        Gtk.EntryBuffer.do_insert_text(self, 0, text, len(text))

    # GTK beeps if nothing is inserted
    def do_insert_text(self, position, text, length):
        text = text[:length]
        typed = self.typed[:position] + text + self.typed[position:]
        if self._is_bad(typed) and not self._is_bad(self.typed):
            return 0
        self.typed = typed
        return Gtk.EntryBuffer.do_insert_text(self, position, text, len(text))

    def do_delete_text(self, position, length):
        self.typed = self.typed[:position] + self.typed[position + length:]
        return Gtk.EntryBuffer.do_delete_text(self, position, length)


class AddressForm():
    """
    The inputs for an address and its offsets, with the address that they lead to and an explanation

    The widgets belong to the dialog that uses them.
    """
    def __init__(self, cheats, address_input, offsets_input, result, hint):
        self._list = cheats
        self.address_input = address_input
        self.offsets_input = offsets_input
        self.result = result
        self.hint = hint
        hint.set_text(_('The address can be a hexadecimal number, a symbol of a script, or a '
                        'module-relative place in a file.\n\n'
                        'Hexadecimal: 7F3A1B2C\n'
                        'Symbol: playerBase\n'
                        'Module-relative: game.exe+1A2B\n\n'
                        'Adding offsets makes this a pointer. The first offset is added to the pointer at the '
                        'address, the second offset to the pointer that is found there. Separate offsets with '
                        'commas.'))
        for entry, is_bad in ((address_input, has_bad_module_offset), (offsets_input, has_bad_offset_character)):
            entry.set_buffer(ExpressionBuffer(entry.get_text(), is_bad))
            entry.connect('changed', self._upper_numbers_cb)
        address_input.connect('changed', self.update)
        offsets_input.connect('changed', self.update)
        self.update()

    def _upper_numbers_cb(self, entry):
        buffer = entry.get_buffer()
        typed = buffer.typed
        text = ','.join(upper_numbers(i) for i in typed.split(',')) # offsets are separated by commas
        if text != entry.get_text():
            position = entry.get_position()
            entry.set_text(text)
            entry.set_position(position)
            buffer.typed = typed

    def get_input(self):
        """
        Returns the address as text and a list of offsets, which starts with the last one as in the files
        """
        offsets = [i.strip() for i in self.offsets_input.get_text().split(',') if i.strip()]
        return self.address_input.get_text().strip(), offsets[::-1]

    def evaluate(self):
        """
        Returns the resulting address. Raises TargetError.
        """
        address, offsets = self.get_input()
        if self._list.target is not None:
            return self._list.target.evaluate(address, offsets)
        if offsets or not is_plain_offset(address):
            raise TargetError(_('Please select a process'))
        try:
            return misc.parse_hex(address)
        except ValueError as e:
            raise TargetError(str(e)) from None

    def update(self, *_args):
        text = ''
        if self.get_input()[0]:
            try:
                text = '%X' % (self.evaluate(),)
            except TargetError as e:
                text = str(e)
        self.result.set_text(text)


class UnsupportedMessage(str):
    """
    The error of a script that uses commands that Game Conqueror does not have
    """
    def __new__(cls, commands, description, line=0):
        title = _('Unsupported unsafe command.')
        command = ', '.join(commands[:MAX_SHOWN_COMMANDS])
        if len(commands) > MAX_SHOWN_COMMANDS:
            command = _('%s and %d more') % (command, len(commands) - MAX_SHOWN_COMMANDS)
        if line:
            description = _('%s (line %d)') % (description, line)
        self = super().__new__(cls, '\n'.join((title, command, description)))
        self.rows = ((_('Error:'), title), (_('Command:'), command), (_('Line:'), description))
        return self


class LuaHost():
    """
    What the Lua code of tables can do. It may be called by a worker thread.
    """
    def __init__(self, cheatlist):
        self._list = cheatlist
        self._gc = cheatlist.gc
        self._failed_pid = None

    def _on_main(self, function, *args):
        return self._list.on_main(function, *args)

    # Messages

    def show_message(self, text):
        self._on_main(self._list.show_message, text)

    def show_error(self, text):
        self._on_main(self._list.show_error, text)

    def print_text(self, text):
        print(text, flush=True)

    # Timers

    def start_timer(self, interval, function):
        def tick():
            # scripts and scans are not interrupted, and messages stay alone
            if self._gc.is_scanning or self._list.has_dialog:
                return True
            return function()
        return GLib.timeout_add(interval, tick)

    def stop_timer(self, handle):
        # it does not exist anymore if this is called by its own function
        if GLib.MainContext.default().find_source_by_id(handle):
            GLib.source_remove(handle)

    # Processes

    def get_target(self):
        if self._list.target is None:
            raise TargetError(_('Please select a process'))
        return self._list.target

    def get_pid(self):
        return self._gc.pid

    def find_process(self, name):
        return processlist.find_process(name)

    def open_process(self, pid):
        if pid == self._gc.pid:
            return True
        try:
            with open('/proc/%d/maps' % (pid,)) as f:
                f.read(1)
        except OSError:
            if self._failed_pid != pid: # timers try again and again
                self._failed_pid = pid
                self.show_error(_('Cannot retrieve memory maps of that process, maybe it has '
                                  'exited (crashed), or you don\'t have enough privileges'))
            return False
        self._on_main(self._gc.select_process, pid, processlist.read_cmdline(pid))
        return self._gc.pid == pid

    # Memory

    def get_symbol_names(self):
        return sorted(name for name, _address in self.get_target().symbols.values()) if self._list.target else []

    def write_memory(self, address, data):
        self.get_target()
        if data:
            self._gc.write_value(address, 'bytearray', ' '.join('%02x' % (i,) for i in data))
        return self.get_target().read(address, len(data)) is not None

    def auto_assemble(self, text):
        with self._gc.command_lock:
            autoasm.AutoAssembler(self.get_target(), self._list.get_lua_function(None)).execute(text)

    # Entries

    def get_entries(self):
        return [i for entry in self._on_main(self._list.collect_entries) for i in entry.walk()]

    def is_active(self, entry):
        return entry.is_active

    def set_active(self, entry, value):
        errors = []
        self._list.set_active(entry, value, errors)
        if errors:
            raise TargetError('\n'.join(errors))

    def disable_without_execute(self, entries):
        self._on_main(self._list.reset_entries, entries)

    def get_value(self, entry):
        def get():
            self._list.read_entry(entry)
            return self._list.get_shown_value(entry)
        return self._on_main(get)

    def set_value(self, entry, value):
        self._on_main(self._list.set_value_text, entry, value)

    def set_description(self, entry, text):
        entry.description = text
        self._on_main(self._list.show_entry, entry)
        self._on_main(self._list._changed)

    def get_address(self, entry):
        self._list.read_entry(entry)
        return entry.current_address


class ActiveRenderer(Gtk.CellRendererToggle):
    """
    A checkbox, or a spinner at the same place. With two renderers GTK would give no space to the
    one that was hidden when it calculated the width of the column.

    pulse: the step of the spinner, None for the checkbox
    """
    def __init__(self):
        super().__init__()
        self.pulse = None
        self._spinner = Gtk.CellRendererSpinner(active=True)

    def do_render(self, cr, widget, background_area, cell_area, flags):
        if self.pulse is None:
            Gtk.CellRendererToggle.do_render(self, cr, widget, background_area, cell_area, flags)
            return
        self._spinner.set_property('pulse', self.pulse)
        self._spinner.render(cr, widget, background_area, cell_area, flags)


def find_old_position(item, old, current):
    """
    Returns the index in the list `current` where an item belongs that was removed from it

    old: the list before that, with the item. Others may have been added, moved or removed since then.
    """
    index = old.index(item)
    for other in reversed(old[:index]):
        if other in current:
            return current.index(other) + 1
    for other in old[index + 1:]:
        if other in current:
            return current.index(other)
    return 0


class CheatList():
    """
    gc: the GameConqueror
    types: names of the types that can be chosen
    files: a Library for new files

    These functions can be replaced:
    on_changed: called after everything that can change the result of has_changes()
    on_file_changed: called with the path of a file that was opened or saved, or with None for a
                     new list, and with True if it was saved
    on_process_changed: called when another process was selected, or none
    """
    def __init__(self, gc, treeview, types, files):
        self.gc = gc
        self.library = files
        self.on_changed = self.on_process_changed = lambda: None
        self.on_file_changed = lambda path, is_saved: None
        self.treeview = treeview
        self.target = None
        self.table = CheatTable() # its entries are only up to date in save()
        self.path = None          # of the file that was opened or saved last
        self._set_info({})        # its version, note, date and executable
        self._saved = ((), '')    # snapshot of what is in the file, None if that was deleted
        self._changed_id = None   # of the pending call of on_changed()
        self.is_editing = False   # a cell
        self._editable = None     # its input
        self.has_dialog = False
        self._locked = {}         # id of an entry -> entry
        self._enabled = []        # the scripts, in the order in which they were enabled
        self._removed = []        # for undo_remove(), a list of ([(entry, its parent, rows of the parent)], scripts)
        self._loading = set()     # the scripts that are being enabled or disabled, by any thread
        self._spinner_id = None   # of the timer that turns their spinners
        self._spinner_pulse = 0
        self._updates = 0
        self._pending_symbols = []
        self._drop_down_models = {}
        self._host = LuaHost(self)
        self._lua = None
        self._editors = {}        # entry -> ScriptEditor
        self.lua_editor = None    # covers the cheat library while it is open
        self._pointer_window = None
        self._thorough_name = None # of the process that needs a thorough search for pointers
        self._is_dark = misc.has_dark_theme(treeview)
        self._init_treeview(types)
        self._init_popup()

    # Widgets

    def _init_treeview(self, types):
        # contents:                active, description, address, type, value, notes, Entry
        self.model = Gtk.TreeStore(bool,   str,         str,     str,  str,   str,   object)
        for column, get_key in ((COL_ADDRESS, lambda entry: entry.current_address or 0),
                                (COL_VALUE, self._get_sort_key)):
            self.model.set_sort_func(column, self._compare, get_key)
        self.treeview.set_model(self.model)
        self.treeview.set_search_column(COL_DESCRIPTION)

        def append(title, column, data_func, edited=None, **kwargs):
            signals = (('edited', edited), ('editing-started', self._editing_started_cb),
                       ('editing-canceled', self._editing_canceled_cb)) if edited else None
            return misc.treeview_append_column(self.treeview, title, column, data_func=data_func,
                                               signals=signals, **kwargs)

        try:
            gi.require_foreign('cairo')
            renderer_class = ActiveRenderer
        except ImportError: # renderers cannot be written in Python without pycairo
            renderer_class = Gtk.CellRendererToggle
        column = append(_('Active'), COL_ACTIVE, self._toggle_data_func, renderer_class=renderer_class)
        column.get_cells()[0].connect('toggled', self._toggled_cb)
        column = append(_('Description'), COL_DESCRIPTION, self._description_data_func, self._edit_description_cb,
                        attributes=(('text', COL_DESCRIPTION),), properties=(('editable', True),))
        self.treeview.set_expander_column(column)
        # the arrows take up space in all rows, so only show them if there is something to expand
        self.treeview.set_show_expanders(False)
        self.model.connect('row-has-child-toggled', self._update_expanders_cb)
        self.model.connect('row-deleted', self._update_expanders_cb)
        for signal in ('row-inserted', 'row-deleted', 'rows-reordered'):
            self.model.connect(signal, self._changed)
        self.address_column = append(_('Address'), COL_ADDRESS, None, attributes=(('text', COL_ADDRESS),),
                                     properties=(('family', 'monospace'),))
        self.treeview.set_has_tooltip(True)
        self.treeview.connect('query-tooltip', self._query_tooltip_cb)
        append(_('Type'), COL_TYPE, self._type_data_func, self._edit_type_cb,
               renderer_class=Gtk.CellRendererCombo, attributes=(('text', COL_TYPE),),
               properties=(('has-entry', False), ('model', misc.build_simple_str_liststore(types)),
                           ('text-column', 0)))
        # it is made from the type and the value
        self.valuehex_column = append(_('Value (hex)'), COL_VALUE, self._valuehex_data_func, self._edit_valuehex_cb,
                                      properties=(('family', 'monospace'),))
        self.value_column = append(_('Value'), COL_VALUE, self._value_data_func, self._edit_value_cb,
                                   attributes=(('text', COL_VALUE),), properties=(('family', 'monospace'),))
        append(_('Notes'), COL_NOTES, None, self._edit_notes_cb, attributes=(('text', COL_NOTES),),
               properties=(('editable', True), ('ellipsize', Pango.EllipsizeMode.END)))
        self.treeview.get_columns()[-1].set_min_width(100)
        # only one of the two renderers is visible in a row
        renderer = Gtk.CellRendererCombo()
        renderer.set_property('text-column', 0)
        self.value_column.pack_start(renderer, True)
        self.value_column.add_attribute(renderer, 'text', COL_VALUE)
        self.value_column.set_cell_data_func(renderer, self._drop_down_data_func)
        renderer.connect('edited', self._edit_value_cb)
        renderer.connect('editing-started', self._editing_started_cb)
        renderer.connect('editing-canceled', self._editing_canceled_cb)

        # otherwise rows with a drop-down list, or with a line break, are higher than others
        for column in self.treeview.get_columns():
            for renderer in column.get_cells():
                if isinstance(renderer, Gtk.CellRendererText):
                    renderer.set_fixed_height_from_font(1)

        self.treeview.connect('row-activated', self._row_activated_cb)
        self.treeview.connect('style-updated', self._style_updated_cb)

    # show where a pointer or a place in a file is now
    def _query_tooltip_cb(self, treeview, x, y, is_keyboard, tooltip):
        is_row, x, y, _model, path, iter = treeview.get_tooltip_context(x, y, is_keyboard)
        if not is_row:
            return False
        if not is_keyboard:
            position = treeview.get_path_at_pos(x, y)
            if position is None or position[1] is not self.address_column:
                return False
        entry = self.model.get_value(iter, COL_ENTRY)
        if entry is None or entry.kind != VALUE or (not entry.offsets and self._get_number(entry) is not None):
            return False
        text = format_pointer(entry.address, entry.offsets)
        address = '%x' % (entry.current_address,) if entry.current_address is not None else UNREADABLE
        tooltip.set_text('%s = %s' % (text, address))
        treeview.set_tooltip_cell(tooltip, path, self.address_column, None)
        return True

    def _init_popup(self):
        self.popup = Gtk.Menu()
        self._popup_items = {}
        for name, text, function in (
                ('browse', _('Browse this address'), self._browse),
                ('copy', _('Copy address'), self._copy_address),
                ('near', _('Scan near this address'), lambda: None), # has a submenu
                ('permanent', _('Find permanent address...'), self._find_permanent_address),
                ('address', _('Change address...'), self._change_address),
                ('edit', _('Edit script...'), self._edit_selected_script),
                (None, None, None),
                ('script', _('New script...'), self._new_script),
                ('group', _('New group'), self._new_group),
                ('lua', _('Lua code of the table...'), self.edit_lua),
                (None, None, None),
                ('remove', _('Remove this entry'), self.remove_selected)):
            if name is None:
                self.popup.append(Gtk.SeparatorMenuItem())
                continue
            misc.menu_append_item(self.popup, text, lambda item, function: function(), function)
            self._popup_items[name] = self.popup.get_children()[-1]
        near_popup = Gtk.Menu()
        for distance, text in ((0x100, _('± 256 bytes')), (0x1000, _('± 4 KiB')),
                               (0x10000, _('± 64 KiB')), (0x100000, _('± 1 MiB'))):
            misc.menu_append_item(near_popup, text, lambda item, distance: self._scan_near(distance), distance)
        self._popup_items['near'].set_submenu(near_popup)
        self.popup.show_all()

    def show_popup(self, event=None):
        entries = [entry for _iter, entry in self._get_selected()]
        entry = entries[0] if entries else None
        for name, is_possible in (
                ('browse', entry and entry.current_address is not None),
                ('copy', entry and entry.current_address is not None),
                ('near', self._get_range_near(entries, 0) is not None),
                # other addresses are permanent already, unless there are candidates to choose from
                ('permanent', len(entries) == 1 and self._has_value(entry) and self.target is not None and (
                    bool(entry.candidates) or (not entry.offsets and self._get_number(entry) is not None))),
                ('address', len(entries) == 1 and entry.kind == VALUE),
                ('edit', len(entries) == 1 and entry.kind == SCRIPT),
                ('remove', entry)):
            self._popup_items[name].set_sensitive(bool(is_possible))
        # popup() would close the menu again on release under XWayland
        self.popup.popup_at_pointer(event)

    def button_press(self, event):
        """
        Returns True if the event was handled
        """
        if event.button != 3 or event.window != self.treeview.get_bin_window(): # right click
            return False
        selection = self.treeview.get_selection()
        position = self.treeview.get_path_at_pos(int(event.x), int(event.y))
        if position is None:
            selection.unselect_all()
        elif not selection.path_is_selected(position[0]):
            self.treeview.set_cursor(position[0])
        self.treeview.grab_focus()
        self.show_popup(event)
        return True

    def _style_updated_cb(self, treeview):
        self._is_dark = misc.has_dark_theme(treeview)

    def _update_expanders_cb(self, model, _path, iter=None):
        if iter is not None and model.iter_has_child(iter):
            self.treeview.set_show_expanders(True)
        elif self.treeview.get_show_expanders(): # the last row with children may be gone
            self.treeview.set_show_expanders(any(model.iter_has_child(row.iter) for row in model))

    def _editing_started_cb(self, _cell, editable, _path):
        self.is_editing = True
        # PyGObject would destroy a combobox after this, since GTK has no reference to it yet
        self._editable = editable
        if isinstance(editable, Gtk.ComboBox):
            misc.combobox_open_for_editing(editable, self.treeview)

    def _editing_canceled_cb(self, *_args):
        self.is_editing = False

    # How the cells look. While a row is dragged it has no entry for a moment.

    def _toggle_data_func(self, _column, cell, model, iter, _data=None):
        entry = model.get_value(iter, COL_ENTRY)
        cell.set_property('active', model.get_value(iter, COL_ACTIVE))
        cell.set_property('visible', entry is not None and self._has_checkbox(entry))
        is_loading = entry in self._loading
        # the value of a switch is not known before its script is enabled
        is_known = entry is None or not self._is_switch(entry) or entry.value is not None
        cell.set_property('activatable', is_known and not is_loading)
        cell.set_property('sensitive', is_known)
        if isinstance(cell, ActiveRenderer):
            cell.pulse = self._spinner_pulse if is_loading else None
        else:
            cell.set_property('inconsistent', is_loading)

    def _description_data_func(self, _column, cell, model, iter, _data=None):
        entry = model.get_value(iter, COL_ENTRY)
        # selected rows keep the text color that fits their background
        if entry is not None and entry.color and not self.treeview.get_selection().iter_is_selected(iter):
            cell.set_property('foreground', misc.get_readable_color(entry.color, self._is_dark))
        else:
            cell.set_property('foreground-set', False)

    def _type_data_func(self, _column, cell, model, iter, _data=None):
        entry = model.get_value(iter, COL_ENTRY)
        cell.set_property('editable', entry is not None and self._has_value(entry))

    # show the value in hexadecimal notation
    def _valuehex_data_func(self, _column, cell, model, iter, _data=None):
        entry = model.get_value(iter, COL_ENTRY)
        has_value = entry is not None and self._has_value(entry)
        cell.set_property('editable', has_value and entry.value is not None)
        cell.set_property('text', '' if not has_value else UNREADABLE if entry.value is None
                          else self.gc.value2hex(entry.typestr, entry.value))

    def _value_data_func(self, _column, cell, model, iter, _data=None):
        entry = model.get_value(iter, COL_ENTRY)
        is_switch = entry is not None and self._is_switch(entry)
        cell.set_property('visible', entry is None or is_switch or self._get_drop_down(entry) is None)
        cell.set_property('editable', entry is not None and not is_switch and self._has_value(entry)
                          and entry.value is not None)

    def _drop_down_data_func(self, _column, cell, model, iter, _data=None):
        entry = model.get_value(iter, COL_ENTRY)
        drop_down = self._get_drop_down(entry) if entry is not None and not self._is_switch(entry) else None
        cell.set_property('visible', drop_down is not None)
        if drop_down is not None:
            if drop_down not in self._drop_down_models:
                self._drop_down_models[drop_down] = misc.build_simple_str_liststore(
                    [description if drop_down.shows_description else value
                     for value, description in drop_down.items])
            cell.set_property('model', self._drop_down_models[drop_down])
            cell.set_property('has-entry', not drop_down.is_read_only)
            cell.set_property('editable', entry.value is not None)

    @staticmethod
    def _get_sort_key(entry):
        try:
            return (0, float(entry.value), '')
        except (TypeError, ValueError):
            return (1, 0, entry.value or '')

    @staticmethod
    def _compare(model, iter1, iter2, get_key):
        entries = [model.get_value(i, COL_ENTRY) for i in (iter1, iter2)]
        if None in entries:
            return 0
        a, b = map(get_key, entries)
        return (a > b) - (a < b)

    # Entries

    @staticmethod
    def _has_value(entry):
        return entry.kind == VALUE and entry.is_supported

    @staticmethod
    def _can_be_active(entry):
        if entry.kind == GROUP: # it only makes sense if something depends on it
            return bool(entry.options & {'moHideChildren', 'moActivateChildrenAsWell', 'moDeactivateChildrenAsWell'})
        return entry.kind == SCRIPT or entry.is_supported

    # Some entries can be active, e.g. for Lua code, but a checkbox would be of no use to the user
    def _has_checkbox(self, entry):
        if entry.kind == GROUP: # the arrow of the row already shows and hides the children
            return bool(entry.options & {'moActivateChildrenAsWell', 'moDeactivateChildrenAsWell'})
        if entry.kind == VALUE and not entry.is_active and self._is_setting(entry):
            return self._is_switch(entry)
        return self._can_be_active(entry)

    # Check if the value is a setting of a script. Only the user changes it, so there is no need to
    # lock it. It has a list of choices, and its address is just a symbol that a script registers.
    def _is_setting(self, entry):
        return (self._get_drop_down(entry) is not None and not entry.offsets
                and re.fullmatch(r'[A-Za-z_]\w*', entry.address.strip()) is not None
                and self._get_number(entry) is None
                and all(name != entry.address.strip() for name, _address in self.table.symbols))

    # Check if the setting only turns something on or off, with the values 0 and 1. Its checkbox
    # changes the value instead of locking it.
    def _is_switch(self, entry):
        if entry.kind != VALUE or not entry.typestr.startswith(('int', 'uint')) or not self._is_setting(entry):
            return False
        return sorted(value for value, _description in self._get_drop_down(entry).items) == ['0', '1']

    def _is_checked(self, entry):
        if self._is_switch(entry):
            return entry.value is not None and int(entry.value) != 0
        return entry.is_active

    # yield (iter, entry) of all rows below `parent`
    def _walk_rows(self, parent=None):
        iter = self.model.iter_children(parent)
        while iter is not None:
            entry = self.model.get_value(iter, COL_ENTRY)
            if entry is not None:
                yield iter, entry
                yield from self._walk_rows(iter)
            iter = self.model.iter_next(iter)

    def _find_row(self, entry):
        for iter, other in self._walk_rows():
            if other is entry:
                return iter
        return None

    def collect_entries(self, parent=None):
        """
        Returns the entries of the first level, and updates the children of all entries. The user
        can move the rows, so only the model knows the order.
        """
        entries = []
        iter = self.model.iter_children(parent)
        while iter is not None:
            entry = self.model.get_value(iter, COL_ENTRY)
            if entry is not None:
                entry.children = self.collect_entries(iter)
                entries.append(entry)
            iter = self.model.iter_next(iter)
        return entries

    def _get_drop_down(self, entry):
        if entry.kind != VALUE or not entry.is_supported:
            return None
        if entry.drop_down is None and entry.drop_down_link:
            for _iter, other in self._walk_rows():
                if other.drop_down is not None and other.description == entry.drop_down_link:
                    entry.drop_down = other.drop_down
                    break
            entry.drop_down_link = None # do not search again, the file still has it
        return entry.drop_down

    def get_shown_value(self, entry):
        if not self._has_value(entry):
            return ''
        if entry.value is None:
            return UNREADABLE
        is_hex = entry.is_hex and entry.typestr not in ('string', 'bytearray')
        text = self.gc.value2hex(entry.typestr, entry.value) if is_hex else entry.value
        drop_down = self._get_drop_down(entry)
        if drop_down is not None and drop_down.shows_description:
            description = drop_down.find_description(text)
            if description is None and is_hex: # without the leading zeros
                description = drop_down.find_description(text.lstrip('0') or '0')
            if description is not None:
                return description
        return text

    # the reverse, raises ValueError if the text is not valid
    def _parse_value(self, entry, text):
        drop_down = self._get_drop_down(entry)
        if drop_down is not None:
            text = drop_down.find_value(text)
        if entry.is_hex and entry.typestr not in ('string', 'bytearray'):
            return self.gc.hex2value(entry.typestr, text, entry.value)
        return text

    # Only an address that can be different after a restart is shown as a plain number
    def _get_shown_address(self, entry):
        if is_pointer(entry.address, entry.offsets):
            return 'P->' + ('%x' % (entry.current_address,) if entry.current_address is not None else UNREADABLE)
        if entry.current_address is None or self._get_number(entry) is None:
            return entry.address
        return '%x' % (entry.current_address,)

    def _get_row(self, entry):
        if entry.kind == SCRIPT:
            address, typestr = '', _('Script')
        elif entry.kind == GROUP:
            address, typestr = '', ''
        else:
            address = self._get_shown_address(entry)
            typestr = entry.typestr
        if entry.kind == SCRIPT:
            value = SCRIPT_VALUE
        elif self._is_switch(entry): # the checkbox shows it
            value = ''
        else:
            value = self.get_shown_value(entry)
        return (self._is_checked(entry), entry.description, address, typestr, value, entry.notes)

    def _show_row(self, iter, entry):
        row = self._get_row(entry)
        # changes cost much more than comparisons
        old = self.model.get(iter, *range(COL_ENTRY))
        for column, (new_value, old_value) in enumerate(zip(row, old)):
            if new_value != old_value:
                self.model.set_value(iter, column, new_value)

    def has_entry(self, entry):
        return self._find_row(entry) is not None

    def show_entry(self, entry):
        iter = self._find_row(entry)
        if iter is not None:
            self._show_row(iter, entry)

    # Unlike Cheat Engine, hidden children can still be shown with the arrow of the row
    def _show_children(self, entry):
        iter = self._find_row(entry)
        if iter is None:
            return
        self._show_row(iter, entry)
        path = self.model.get_path(iter)
        if 'moHideChildren' in entry.options:
            if entry.is_active:
                self.treeview.expand_to_path(path)
                self._expand(iter)
            else:
                self.treeview.collapse_row(path)

    # expand a row and what is below it
    def _expand(self, iter):
        entry = self.model.get_value(iter, COL_ENTRY)
        if 'moAlwaysHideChildren' in entry.options or ('moHideChildren' in entry.options and not entry.is_active):
            return
        self.treeview.expand_row(self.model.get_path(iter), False)
        child = self.model.iter_children(iter)
        while child is not None:
            self._expand(child)
            child = self.model.iter_next(child)

    def add_entry(self, entry, parent=None, position=-1):
        iter = self.model.insert(parent, position)
        self.model.set(iter, list(range(COL_ENTRY + 1)), list(self._get_row(entry)) + [entry])
        for child in entry.children:
            self.add_entry(child, iter)
        if parent is None:
            self._expand(iter)
        return iter

    # expression: the text and the offsets that lead to the address, they are found automatically if it is None
    def add_address(self, address, value, typestr, description, at_end=False, expression=None):
        if expression is None:
            module_address = self.target.get_module_address(address) if self.target is not None else None
            expression = module_address or '%X' % (address,), []
        entry = Entry(VALUE, description, typestr, expression[0])
        entry.offsets = list(expression[1])
        entry.current_address = address
        entry.value = str(value)
        if typestr in ('string', 'bytearray'):
            entry.length = max(1, int(self.gc.get_type_size(typestr, entry.value)))
        self.add_entry(entry, position=-1 if at_end else 0)
        return entry

    # return a list of (iter, entry)
    def _get_selected(self):
        pathlist = self.treeview.get_selection().get_selected_rows()[1]
        rows = [self.model.get_iter(path) for path in pathlist]
        return [(iter, self.model.get_value(iter, COL_ENTRY)) for iter in rows]

    def remove_selected(self):
        self.is_editing = False
        rows = self._get_selected()
        entries = [entry for _iter, entry in rows]
        self.collect_entries()
        def remove():
            enabled = list(self._enabled)
            siblings = {} # parent -> its rows before the first one is removed
            removed = []
            for entry in entries:
                iter = self._find_row(entry)
                if iter is None: # it can be below another one that was removed
                    continue
                parent_iter = self.model.iter_parent(iter)
                parent = self.model.get_value(parent_iter, COL_ENTRY) if parent_iter is not None else None
                if parent not in siblings:
                    siblings[parent] = self.collect_entries(parent_iter)
                removed.append((entry, parent, siblings[parent]))
                self._forget(entry)
                self.model.remove(iter)
            if removed:
                self._removed.append((removed, enabled))
        self.when_inactive([i for entry in entries for i in entry.walk()], remove)

    def undo_remove(self):
        """
        Brings back and selects the entries that were removed last. What was still active is
        active again, unless another process was selected since then.
        """
        if not self._removed:
            return
        removed, enabled = self._removed.pop()
        parents = {}
        iters = []
        for entry, parent, siblings in removed:
            if parent not in parents:
                parent_iter = self._find_row(parent) if parent is not None else None
                parents[parent] = parent_iter, self.collect_entries(parent_iter)
            parent_iter, current = parents[parent]
            for i in entry.walk():
                if i.is_active and i.kind == VALUE:
                    self._locked[id(i)] = i
                elif i.is_active and i.kind == SCRIPT and i not in self._enabled:
                    self._enabled.insert(find_old_position(i, enabled, self._enabled), i)
                self.read_entry(i)
            position = find_old_position(entry, siblings, current)
            current.insert(position, entry)
            iter = self.add_entry(entry, parent_iter, position)
            if parent_iter is not None:
                self._expand(iter)
                self.treeview.expand_to_path(self.model.get_path(parent_iter))
            iters.append(iter)
        self.treeview.set_cursor(self.model.get_path(iters[0])) # this selects only the first one
        for iter in iters[1:]:
            self.treeview.get_selection().select_iter(iter)

    def _get_removed_entries(self):
        return [i for removed, _enabled in self._removed for entry, _parent, _siblings in removed
                for i in entry.walk()]

    # stop everything that the entry does
    def _forget(self, entry):
        for i in entry.walk():
            self._locked.pop(id(i), None)
            if i in self._enabled:
                self._enabled.remove(i)
            editor = self._editors.pop(i, None)
            if editor is not None:
                editor.window.destroy()

    def clear(self):
        """
        Removes all entries, and the code of the table
        """
        for entry in self.collect_entries():
            self._forget(entry)
        self.model.clear()
        self._removed = []
        self._drop_down_models = {}
        self._remove_lua_editor()
        if self._lua is not None:
            self._lua.close()
            self._lua = None
        self.table = CheatTable()
        self.path = None
        self._set_info({})
        self._pending_symbols = []
        self._set_saved()
        self.on_file_changed(None, False)

    # Editing. An edit applies to all selected rows if the edited one is one of them. GTK can also
    # edit a row that is not selected, and then the edit applies only to that row.

    def _get_edited(self, path):
        self.is_editing = False
        try:
            iter = self.model.get_iter(path)
        except ValueError:
            return [] # it was removed
        entry = self.model.get_value(iter, COL_ENTRY)
        selected = self._get_selected()
        return selected if any(i is entry for _iter, i in selected) else [(iter, entry)]

    def _toggled_cb(self, _cell, path):
        rows = self._get_edited(path)
        clicked = self.model.get_value(self.model.get_iter(path), COL_ENTRY)
        is_checked = self._is_checked(clicked)
        entries = []
        for _iter, entry in rows:
            if self._is_switch(entry):
                if entry.value is not None:
                    self._set_value(entry, self._parse_value(entry, '0' if is_checked else '1'))
            elif self._has_checkbox(entry):
                entries.append(entry)
        # rows that differ from the clicked one are toggled too, as long as there are only values
        if all(entry.kind == VALUE and not entry.options for entry in entries):
            for entry in entries:
                self.set_active(entry, not entry.is_active, [])
        else:
            self.change_active(entries, not is_checked)

    def _edit_description_cb(self, _cell, path, new_text):
        for iter, entry in self._get_edited(path):
            entry.description = new_text
            self._show_row(iter, entry)
        self._changed()

    def _edit_notes_cb(self, _cell, path, new_text):
        for iter, entry in self._get_edited(path):
            entry.notes = new_text
            self._show_row(iter, entry)
        self._changed()

    def _edit_value_cb(self, _cell, path, new_text):
        if not new_text: # empty, or None if nothing was chosen from a drop-down list
            self.is_editing = False
            return
        self._set_values(self._get_edited(path), self._parse_value, new_text)

    def _edit_valuehex_cb(self, _cell, path, new_text):
        if new_text == '':
            self.is_editing = False
            return
        self._set_values(self._get_edited(path),
                         lambda entry, text: self.gc.hex2value(entry.typestr, text, entry.value), new_text)

    def _set_values(self, rows, parse, text):
        entries = [entry for _iter, entry in rows if self._has_value(entry) and entry.value is not None]
        # the types of the rows may differ, so change nothing unless the value fits all of them
        try:
            values = [parse(entry, text) for entry in entries]
        except ValueError as e:
            self.show_error(str(e))
            return
        for entry, value in zip(entries, values):
            self._set_value(entry, value)

    def _set_value(self, entry, value):
        entry.value = value
        if entry.typestr in ('string', 'bytearray'):
            entry.length = max(entry.length, int(self.gc.get_type_size(entry.typestr, value)))
        address = self._resolve(entry)
        if address is not None:
            self.gc.write_value(address, entry.typestr, value)
        self.show_entry(entry)

    def set_value_text(self, entry, text):
        """
        Sets the value as if the user had entered it. Raises TargetError.
        """
        if not self._has_value(entry):
            return
        self.read_entry(entry)
        if entry.value is None:
            raise TargetError(_('The value of "%s" is not accessible.') % (entry.description,))
        try:
            self._set_value(entry, self._parse_value(entry, text))
        except ValueError as e:
            raise TargetError(str(e)) from None

    def _edit_type_cb(self, _cell, path, new_text):
        if new_text is None: # nothing was chosen
            self.is_editing = False
            return
        for iter, entry in self._get_edited(path):
            if not self._has_value(entry) or new_text == entry.typestr:
                continue
            self._set_inactive(entry) # unlock
            if new_text in ('bytearray', 'string'):
                entry.length = self._get_size(entry)
            entry.typestr = new_text
            entry.value = None
            self.read_entry(entry)
            self._show_row(iter, entry)
        self._changed()

    def _row_activated_cb(self, _treeview, path, _column):
        entry = self.model.get_value(self.model.get_iter(path), COL_ENTRY)
        if entry.kind == SCRIPT:
            self.edit_script(entry)

    # Popup menu

    def _browse(self):
        entry = self._get_selected()[0][1]
        self.gc.browse_value(entry.current_address, entry.typestr if entry.is_supported else 'int8',
                             entry.value or '00',
                             # a plain number says nothing about other addresses
                             (entry.address, entry.offsets) if entry.offsets or self._get_number(entry) is None
                             else None)

    def _copy_address(self):
        self._copy_address_of(self._get_selected()[0][1])

    def _copy_address_of(self, entry):
        text = '%x' % (entry.current_address,)
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, len(text))

    def copy_focused_address(self):
        """
        Copy the address of the focused cell. Returns False if the focus is in another column
        """
        path, column = self.treeview.get_cursor()
        if path is None or column is not self.address_column:
            return False
        entry = self.model.get_value(self.model.get_iter(path), COL_ENTRY)
        if entry.current_address is not None: # otherwise keep what is in the clipboard
            self._copy_address_of(entry)
        return True

    # return the first and the last address, or None if no entry has an address now
    def _get_range_near(self, entries, distance):
        ranges = []
        for entry in entries:
            address = self._resolve(entry) if entry.kind == VALUE else None
            if address is not None:
                size = self._get_size(entry) if entry.is_supported else 1
                ranges.append((address, address + size - 1))
        if not ranges:
            return None
        return max(0, min(start for start, _stop in ranges) - distance), max(stop for _start, stop in ranges) + distance

    # return the type to scan for if it is the same for all entries with a value, or None
    @staticmethod
    def _get_common_scan_type(entries):
        # scans for int types find unsigned values too
        typestrs = {entry.typestr.replace('uint', 'int') if entry.is_supported else None
                    for entry in entries if entry.kind == VALUE}
        return typestrs.pop() if len(typestrs) == 1 else None

    def _scan_near(self, distance):
        entries = [entry for _iter, entry in self._get_selected()]
        scan_range = self._get_range_near(entries, distance)
        if scan_range is not None: # a pointer may have become invalid while the menu was open
            self.gc.prepare_scan(*scan_range, self._get_common_scan_type(entries))

    def _change_address(self):
        entry = self._get_selected()[0][1]
        dialog = Gtk.Dialog(title=_('Change address'), transient_for=self.gc.main_window, modal=True)
        dialog.add_button(_('_Cancel'), Gtk.ResponseType.CANCEL)
        dialog.add_button(_('_OK'), Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        grid = Gtk.Grid(row_spacing=5, column_spacing=10, border_width=10)
        form = AddressForm(self, Gtk.Entry(text=entry.address, width_chars=40, hexpand=True, activates_default=True),
                           # the file starts with the last offset
                           Gtk.Entry(text=', '.join(reversed(entry.offsets)), hexpand=True, activates_default=True),
                           Gtk.Label(xalign=0, wrap=True, max_width_chars=60, selectable=True),
                           Gtk.Label(wrap=True, xalign=0, max_width_chars=60))
        for row, (text, widget) in enumerate(((_('Address'), form.address_input), (_('Offsets'), form.offsets_input),
                                              (_('Result'), form.result))):
            grid.attach(Gtk.Label(label=text, xalign=0), 0, row, 1, 1)
            grid.attach(widget, 1, row, 1, 1)
        grid.attach(form.hint, 0, 3, 2, 1)
        grid.show_all()
        dialog.get_content_area().add(grid)
        if self._run_dialog(dialog) == Gtk.ResponseType.OK and form.get_input()[0]:
            address, offsets = form.get_input()
            if (address, offsets) != (entry.address, entry.offsets): # the candidates were for the old address
                self.set_expression(entry, address, offsets)
        dialog.destroy()

    def set_expression(self, entry, address, offsets, candidates=(), restarts=0, instance=None):
        """
        Changes the address of an entry

        candidates: texts of other pointers that may lead to the value too
        restarts: how many restarts of the game they have passed
        instance: the instance of the game in which they were checked last
        """
        self._set_inactive(entry) # unlock
        entry.candidates, entry.restarts, entry.checked_instance = list(candidates), restarts, instance
        entry.address, entry.offsets = address, list(offsets)
        entry.value = entry.current_address = None
        self.read_entry(entry)
        self.show_entry(entry)
        self._changed()

    def _find_permanent_address(self):
        if self._pointer_window is not None: # it can still be needed for another entry
            self._pointer_window.present()
            return
        entry = self._get_selected()[0][1]
        self._resolve(entry)
        name = self.gc.process_name
        def closed(starts_over):
            self._pointer_window = None
            if starts_over:
                self._thorough_name = name
        is_thorough = self._thorough_name is not None and self._thorough_name == name
        self._thorough_name = None
        self._pointer_window = PointerWindow(self.gc, entry, is_thorough, closed)

    # new entries are put after the selected one
    def _insert_after_selection(self, entry):
        selected = self._get_selected()
        if selected:
            sibling = selected[-1][0]
            iter = self.model.insert_after(None, sibling)
            self.model.set(iter, list(range(COL_ENTRY + 1)), list(self._get_row(entry)) + [entry])
        else:
            iter = self.add_entry(entry)
        self.treeview.set_cursor(self.model.get_path(iter))

    def _new_group(self):
        self._insert_after_selection(Entry(GROUP, _('New group')))

    def _new_script(self):
        entry = Entry(SCRIPT, _('New script'))
        entry.script = NEW_SCRIPT
        self._insert_after_selection(entry)
        self.edit_script(entry)

    # Editor

    def _edit_selected_script(self):
        self.edit_script(self._get_selected()[0][1])

    def edit_script(self, entry):
        def check(text):
            is_64bit = self.target.is_64bit if self.target else True
            autoasm.check_script(text, is_64bit, self.get_lua_function(entry))
        def save(text):
            if entry.is_active:
                self.show_error(_('Disable the script before you change it.'))
                return False
            entry.script = text
            self._changed()
            return True
        if entry in self._editors:
            self._editors[entry].window.present()
            return
        editor = ScriptEditor(self.gc.main_window, entry.description, entry.script, check, save)
        self._editors[entry] = editor
        editor.window.connect('destroy', lambda *_args: self._editors.pop(entry, None))

    def check_lua(self, text):
        """
        Raises LuaError if the code of a table that is not loaded has an error
        """
        ctlua.LuaRuntime(self._host).check(ctlua.LuaScript(text))

    def edit_lua(self):
        """
        Opens the code of this list in place of the cheat library
        """
        def check(text):
            self._get_lua().check(ctlua.LuaScript(text))
        def save(text):
            self.table.lua = text
            self._changed()
            self.run_table_lua()
            return True
        if self.lua_editor is None:
            if not self.gc.library_panel.close_editor(): # it has the same place
                return
            self.lua_editor = PanelEditor(self.table.lua, check, save, self._run_dialog, self.close_lua_editor)
            self.gc.library_panel.cover(self.lua_editor.widget)
        self.gc.show_library()
        self.lua_editor.view.grab_focus()

    def close_lua_editor(self):
        """
        Shows the cheat library again, unless the user wants to keep the changes
        """
        if self.lua_editor is not None and self.lua_editor.confirm_close():
            self._remove_lua_editor()
            self.treeview.grab_focus()

    def _remove_lua_editor(self):
        if self.lua_editor is not None:
            self.gc.library_panel.uncover(self.lua_editor.widget)
            self.lua_editor = None

    # Values

    def _get_size(self, entry):
        if entry.typestr in ('string', 'bytearray'):
            return entry.length
        return self.gc.get_type_size(entry.typestr, '')

    # return the current address, or None
    def _resolve(self, entry):
        if self.target is None:
            return None
        try:
            entry.current_address = self.target.evaluate(entry.address, entry.offsets)
        except TargetError:
            entry.current_address = None
        return entry.current_address

    def read_entry(self, entry):
        if not self._has_value(entry) or entry.is_active:
            return # a locked value is not read
        address = self._resolve(entry)
        if self.target is None:
            return
        entry.value = self.read_value(entry, address) if address is not None else None

    def read_value(self, entry, address):
        """
        Returns the value that the entry would have at this address, or None if it is not readable
        """
        data = self.target.read(address, self._get_size(entry))
        return None if data is None else str(self.gc.bytes2value(entry.typestr, data))

    # return a list of (iter, entry)
    def _get_visible(self):
        visible = self.treeview.get_visible_range()
        if visible is None:
            return []
        path, end = visible
        rows = []
        iter = self.model.get_iter(path)
        while iter is not None:
            path = self.model.get_path(iter)
            if path > end:
                break
            rows.append((iter, self.model.get_value(iter, COL_ENTRY)))
            following = self.model.iter_children(iter) if self.treeview.row_expanded(path) else None
            while following is None and iter is not None:
                following = self.model.iter_next(iter)
                iter = self.model.iter_parent(iter)
            iter = following
        return rows

    def update(self):
        """
        Writes the locked values and reads the visible ones. Has to be called periodically.
        """
        if self.target is None:
            return
        self._updates += 1
        if self._updates % REFRESH_INTERVAL == 0:
            self.target.refresh()
            self._register_symbols()
        for entry in list(self._locked.values()):
            address = self._resolve(entry)
            if address is not None and entry.value is not None:
                self.gc.write_value(address, entry.typestr, entry.value)
        for iter, entry in self._get_visible():
            if entry is None or entry.kind != VALUE:
                continue
            if not entry.is_supported:
                self._resolve(entry)
            elif not entry.is_active:
                if self.is_editing:
                    continue
                self.read_entry(entry)
            self._show_row(iter, entry)

    # the symbols of the table, their modules may be loaded later
    def _register_symbols(self):
        for symbol in list(self._pending_symbols):
            name, address = symbol
            try:
                self.target.register_symbol(name, self.target.evaluate(address))
                self._pending_symbols.remove(symbol)
            except TargetError:
                pass

    def set_process(self, pid):
        """
        Has to be called when another process was selected, or with 0 if there is none anymore
        """
        if self.target is not None and self.target.pid == pid:
            self.reset_entries([*self._locked.values(), *(i for i in self._get_removed_entries() if i.kind == VALUE)])
            return
        removed = self._get_removed_entries() # they can come back
        self.reset_entries([entry for _iter, entry in self._walk_rows()] + removed)
        if self.target is not None:
            self.target.close()
        self.target = Target(pid, self.gc.backend) if pid else None
        self._forget_other_program()
        self._pending_symbols = list(self.table.symbols)
        if self.target is not None:
            self._register_symbols()
        for entry in removed:
            entry.value = entry.current_address = None
        for iter, entry in self._walk_rows():
            if entry.kind == VALUE:
                entry.value = None
                entry.current_address = None
                self._show_row(iter, entry)
        self.on_process_changed()

    # Activation

    def on_main(self, function, *args):
        """
        Calls a function in the main thread and waits for its result
        """
        if threading.current_thread() is threading.main_thread():
            return function(*args)
        done = threading.Event()
        result = []
        def run():
            try:
                result.append((function(*args), None))
            except Exception as e: # pylint: disable=broad-except
                result.append((None, e))
            finally:
                done.set()
            return False
        GLib.idle_add(run)
        done.wait()
        value, error = result[0]
        if error is not None:
            raise error
        return value

    # only changes what is shown
    def _set_inactive(self, entry):
        self._locked.pop(id(entry), None)
        if entry in self._enabled:
            self._enabled.remove(entry)
        entry.is_active = False
        entry.state = None

    def reset_entries(self, entries):
        """
        Unlocks values, and marks scripts as disabled without running them
        """
        for entry in entries:
            if entry.is_active:
                self._set_inactive(entry)
                self._show_children(entry)

    def set_active(self, entry, value, errors):
        """
        Locks a value or enables a script, or the opposite. Appends to the list `errors`. This can
        be called by any thread, but the scans of a script can take some seconds.
        """
        if entry.is_active == value or entry in self._loading or not self._can_be_active(entry):
            return
        if not value and 'moDeactivateChildrenAsWell' in entry.options:
            # the code of the children may need this one
            for child in reversed(entry.children):
                self.set_active(child, False, errors)
        if entry.kind == SCRIPT:
            self._set_loading(entry, True)
        try:
            is_done = self._change_state(entry, value, errors)
        finally:
            if entry.kind == SCRIPT:
                self._set_loading(entry, False)
        if is_done and value and 'moActivateChildrenAsWell' in entry.options:
            for child in entry.children:
                self.set_active(child, True, errors)

    # do what set_active() does for one entry, return False if that failed
    def _change_state(self, entry, value, errors):
        if entry.kind == SCRIPT:
            try:
                self._run_script(entry, value)
            except TargetError as e:
                if e.unsupported:
                    errors.append(UnsupportedMessage(e.unsupported, entry.description, e.line))
                else:
                    errors.append('%s: %s' % (entry.description, e))
                return False
            except Exception as e: # pylint: disable=broad-except
                traceback.print_exc()
                errors.append('%s: %s' % (entry.description, _('Internal error: %r') % (e,)))
                return False
            if value:
                self._enabled.append(entry)
            elif entry in self._enabled:
                self._enabled.remove(entry)
        elif entry.kind == VALUE:
            if value:
                if entry.value is None:
                    self.read_entry(entry)
                if entry.value is None:
                    return False # there is nothing to lock
                self._locked[id(entry)] = entry
            else:
                self._locked.pop(id(entry), None)
        entry.is_active = value
        self.on_main(self._show_children, entry)
        return True

    # Show a spinner instead of the checkbox, or the opposite. This can be called by any thread.
    def _set_loading(self, entry, value):
        if value:
            self._loading.add(entry)
        else:
            self._loading.discard(entry)
        GLib.idle_add(self._update_spinners)

    def _update_spinners(self):
        self.treeview.queue_draw()
        if self._loading and self._spinner_id is None:
            self._spinner_id = GLib.timeout_add(SPINNER_INTERVAL, self._turn_spinners)
        return False

    def _turn_spinners(self):
        if not self._loading:
            self._spinner_id = None
            return False
        self._spinner_pulse = (self._spinner_pulse + 1) % 12
        self.treeview.queue_draw()
        return True

    def _run_script(self, entry, value):
        if self.target is None:
            raise TargetError(_('Please select a process'))
        assembler = autoasm.AutoAssembler(self.target, self.get_lua_function(entry))
        with self.gc.command_lock:
            if value:
                entry.state = assembler.enable(entry.script)
            else:
                assembler.disable(entry.script, entry.state)
                entry.state = None

    def change_active(self, entries, value, then=None, ignores_errors=False):
        """
        Does the same as set_active for several entries, without blocking the window

        then: function that is called afterwards unless there were errors
        ignores_errors: also call `then` if there were errors, after showing them
        """
        if self.gc.is_scanning:
            return
        self.collect_entries() # updates the children
        had_focus = self.treeview.is_focus()
        self.gc.begin_work()
        errors = []
        def work():
            for entry in entries:
                self.set_active(entry, value, errors)
            GLib.idle_add(finish)
        def finish():
            self.gc.end_work()
            if had_focus:
                self.treeview.grab_focus()
            # scripts register new symbols, so also look at the rows that are not visible
            for iter, entry in self._walk_rows():
                self.read_entry(entry)
                self._show_row(iter, entry)
            if errors:
                self.show_errors(errors)
            if then is not None and (ignores_errors or not errors):
                then()
            return False
        threading.Thread(target=work, daemon=True).start()

    def _get_enabled_scripts(self, entries):
        if self.target is None or self.gc.backend.process_is_dead(self.target.pid):
            return []
        # scripts may need the ones that were enabled before them
        return [entry for entry in reversed(self._enabled) if entry in entries]

    def has_enabled_scripts(self):
        return bool(self._get_enabled_scripts(self.get_all_entries()))

    def disable_scripts(self, then):
        """
        Disables all scripts without asking and calls `then`, even if some could not be disabled
        """
        scripts = self._get_enabled_scripts(self.get_all_entries())
        if scripts:
            self.change_active(scripts, False, then, ignores_errors=True)
        else:
            then()

    def when_inactive(self, entries, then):
        """
        Calls `then` after asking what to do with the enabled scripts among `entries`, unless the
        user cancels
        """
        scripts = self._get_enabled_scripts(entries)
        if not scripts:
            then()
            return
        dialog = Gtk.MessageDialog(transient_for=self.gc.main_window, modal=True,
                                   message_type=Gtk.MessageType.QUESTION,
                                   text=_('Some scripts are still enabled. Do you want to disable them first?'))
        dialog.format_secondary_text('\n'.join(entry.description for entry in scripts[:10]))
        dialog.add_button(_('_Cancel'), Gtk.ResponseType.CANCEL)
        dialog.add_button(_('_Leave enabled'), Gtk.ResponseType.NO)
        dialog.add_button(_('_Disable'), Gtk.ResponseType.YES)
        dialog.set_default_response(Gtk.ResponseType.YES)
        response = self._run_dialog(dialog)
        dialog.destroy()
        if response == Gtk.ResponseType.YES:
            self.change_active(scripts, False, then)
        elif response == Gtk.ResponseType.NO:
            then()

    def get_all_entries(self):
        return [i for entry in self.collect_entries() for i in entry.walk()]

    # Lua

    def _get_lua(self):
        if self._lua is None:
            self._lua = ctlua.LuaRuntime(self._host)
        return self._lua

    def get_lua_function(self, entry):
        """
        Returns the function that runs the Lua code of a script, see AutoAssembler
        """
        def run_lua(code, is_check):
            lua = self._get_lua()
            script = ctlua.LuaScript(code)
            variables = {'memrec': lua.make_record(entry), 'syntaxcheck': is_check}
            if is_check:
                lua.check(script, variables)
                return None
            result = lua.run(script, variables)
            return result[0] if result and isinstance(result[0], str) else None
        return run_lua

    # Ask the user, and run the code of the table
    def run_table_lua(self):
        if self._lua is not None: # stop the timers of the old code
            self._lua.close()
            self._lua = None
        if not self.table.lua.strip():
            return
        lua = self._get_lua()
        try:
            script = ctlua.LuaScript(self.table.lua)
            names = lua.check(script)
        except ctlua.LuaError as e:
            self.show_message(_('The Lua code of this table is not run. The entries can still be used, except for '
                                'scripts that need the code.') + '\n\n' + str(e))
            return
        dialog = Gtk.MessageDialog(transient_for=self.gc.main_window, modal=True,
                                   message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.YES_NO,
                                   text=_('This table has Lua code. Do you want to run it?'))
        dialog.format_secondary_text(_('It only uses functions that Game Conqueror allows: %s')
                                     % (', '.join(names) or '-',))
        response = self._run_dialog(dialog)
        dialog.destroy()
        if response != Gtk.ResponseType.YES:
            return
        try:
            lua.run(script)
        except ctlua.LuaError as e:
            self.show_error(str(e))

    # Dialogs

    def _run_dialog(self, dialog):
        had_dialog = self.has_dialog
        self.has_dialog = True
        try:
            return dialog.run()
        finally:
            self.has_dialog = had_dialog

    def show_message(self, text, message_type=Gtk.MessageType.INFO):
        dialog = Gtk.MessageDialog(transient_for=self.gc.main_window, modal=True, message_type=message_type,
                                   buttons=Gtk.ButtonsType.OK, text=text)
        self._run_dialog(dialog)
        dialog.destroy()

    def show_error(self, text):
        self.show_message(text, Gtk.MessageType.ERROR)

    @staticmethod
    def _make_message_label(text):
        label = Gtk.Label(label=text)
        if max(len(line) for line in text.split('\n')) > MAX_MESSAGE_WIDTH:
            # GTK reserves the height for the smallest width, so do not let it be smaller than needed
            label.set_line_wrap(True)
            label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            label.set_width_chars(MAX_MESSAGE_WIDTH)
            label.set_max_width_chars(MAX_MESSAGE_WIDTH)
        return label

    def show_errors(self, errors):
        """
        Shows a list of texts in one dialog, with a box around the commands of UnsupportedMessage
        """
        if not any(isinstance(i, UnsupportedMessage) for i in errors):
            self.show_error('\n\n'.join(errors))
            return
        dialog = Gtk.MessageDialog(transient_for=self.gc.main_window, modal=True,
                                   message_type=Gtk.MessageType.ERROR, buttons=Gtk.ButtonsType.OK)
        area = dialog.get_message_area()
        area.set_margin_top(6)
        dialog.get_content_area().set_spacing(6) # the default leaves a gap above the button
        for child in area.get_children(): # the empty labels of the dialog
            child.hide()
        css = Gtk.CssProvider()
        css.load_from_data(UNSUPPORTED_CSS)
        for error in errors:
            if not isinstance(error, UnsupportedMessage):
                label = self._make_message_label(error)
                area.pack_start(label, False, False, 0)
                label.show()
                continue
            grid = Gtk.Grid(row_spacing=6, column_spacing=12, halign=Gtk.Align.CENTER)
            for row, (caption, text) in enumerate(error.rows):
                caption_label = Gtk.Label(label=caption, xalign=1, valign=Gtk.Align.CENTER)
                caption_label.get_style_context().add_class('dim-label')
                grid.attach(caption_label, 0, row, 1, 1)
                label = self._make_message_label(text)
                label.set_halign(Gtk.Align.START)
                label.set_xalign(0)
                grid.attach(label, 1, row, 1, 1)
                if row == 1: # the command
                    label.set_selectable(True)
                    label.set_can_focus(False) # otherwise the text is selected at the start
                    context = label.get_style_context()
                    context.add_class('unsupported-command')
                    context.add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            area.pack_start(grid, False, False, 0)
            grid.show_all()
        self._run_dialog(dialog)
        dialog.destroy()

    # Changes. Only what the user edits counts, but not the values, since the game changes them too.

    def _get_snapshot(self):
        def describe(entries):
            return tuple((entry.kind, entry.description, entry.notes, entry.typestr, entry.address,
                          tuple(entry.offsets), tuple(entry.candidates), entry.restarts, entry.script, describe(entry.children)) for entry in entries)
        return describe(self.collect_entries()), self.table.lua

    # The rows change their places if the list is sorted, which is no change by the user
    def _is_same(self, snapshot, other):
        column = self.model.get_sort_column_id()[0]
        if snapshot == other or column is None or column < 0:
            return snapshot == other
        def sort(rows):
            return sorted((row[:-1] + (sort(row[-1]),) for row in rows), key=repr)
        return other is not None and snapshot[1] == other[1] and sort(snapshot[0]) == sort(other[0])

    def has_changes(self):
        """
        Is there something to save?
        """
        if self.path is None and not len(self.model) and not self.table.lua.strip():
            return False
        return self._saved is None or not self._is_same(self._get_snapshot(), self._saved)

    # call on_changed() when the current event is done, e.g. a dragged row is first inserted and then deleted
    def _changed(self, *_args):
        if self._changed_id is None:
            self._changed_id = GLib.idle_add(self._report_changes)

    def _report_changes(self):
        self._changed_id = None
        self.on_changed()
        return False

    def _set_saved(self):
        self._saved = self._get_snapshot()
        self._changed()

    def when_saved(self, then):
        """
        Calls `then` after asking what to do with unsaved changes, unless the user cancels
        """
        if self.lua_editor is not None and self.lua_editor.has_changes():
            self.gc.show_library() # to show what the question is about
            if not self.lua_editor.confirm_close():
                return
        if self.has_changes():
            dialog = Gtk.MessageDialog(transient_for=self.gc.main_window, modal=True,
                                       message_type=Gtk.MessageType.QUESTION,
                                       text=_('The cheat list has unsaved changes. Do you want to save them?'))
            dialog.add_button(_('_Cancel'), Gtk.ResponseType.CANCEL)
            dialog.add_button(_('_Discard'), Gtk.ResponseType.NO)
            dialog.add_button(_('_Save'), Gtk.ResponseType.YES)
            dialog.set_default_response(Gtk.ResponseType.YES)
            response = self._run_dialog(dialog)
            dialog.destroy()
            if response == Gtk.ResponseType.YES:
                if not self.save():
                    return
            elif response != Gtk.ResponseType.NO:
                return
        then()

    def close(self, then):
        """
        Calls `then` when nothing would be lost by removing all entries, unless the user cancels
        """
        self.when_saved(lambda: self.when_inactive(self.get_all_entries(), then))

    def when_ready_for(self, pid, then):
        """
        Calls `then` before another process is attached, unless the user cancels. If the open file
        is for another program, this asks whether to start a new list.
        """
        try:
            name = self._get_process_name(processlist.Process(pid))
        except ProcessLookupError:
            name = '' # attaching to it shows an error
        old_name = (self.executable or {}).get('name')
        is_attached = self.target is not None and self.target.pid == pid
        if self.path is None or is_attached or not name or not old_name or name.lower() == old_name.lower():
            then()
            return
        response = self._ask_for_new_list(old_name, name)
        if response == Gtk.ResponseType.YES:
            def start():
                self.clear()
                then()
            self.close(start)
        elif response == Gtk.ResponseType.NO:
            then()

    def _ask_for_new_list(self, old_name, name):
        dialog = Gtk.MessageDialog(transient_for=self.gc.main_window, modal=True,
                                   message_type=Gtk.MessageType.QUESTION,
                                   text=_('The open cheat list is for %s. Do you want to start a new one?')
                                   % (old_name,))
        dialog.format_secondary_text(_('If you keep it, what you add for %s is saved in the same file.') % (name,))
        dialog.add_button(_('_Cancel'), Gtk.ResponseType.CANCEL)
        dialog.add_button(_('_Keep list'), Gtk.ResponseType.NO)
        dialog.add_button(_('_New list'), Gtk.ResponseType.YES)
        dialog.set_default_response(Gtk.ResponseType.YES)
        response = self._run_dialog(dialog)
        dialog.destroy()
        return response

    # Files

    def run_file_chooser(self, title, action, button, folder=None, name=None):
        """
        Returns the path that the user chose, or None
        """
        dialog = Gtk.FileChooserDialog(title=title, transient_for=self.gc.main_window, action=action,
                                       buttons=(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                                                button, Gtk.ResponseType.OK))
        dialog.set_default_response(Gtk.ResponseType.OK)
        dialog.set_do_overwrite_confirmation(True)
        for filter_name, patterns in ((_('Cheat lists and tables'), ('*.ct', '*.CT', '*.json')),
                                      (_('All files'), ('*',))):
            file_filter = Gtk.FileFilter()
            file_filter.set_name(filter_name)
            for pattern in patterns:
                file_filter.add_pattern(pattern)
            dialog.add_filter(file_filter)
            if action == Gtk.FileChooserAction.OPEN and patterns == ('*',):
                dialog.set_filter(file_filter) # lists can have any name
        misc.file_chooser_open_on_click(dialog)
        misc.file_chooser_sort_folders_first(dialog)
        misc.file_chooser_use_home(dialog)
        if folder:
            dialog.set_current_folder(folder)
        if name:
            dialog.set_current_name(name)
        response = self._run_dialog(dialog)
        path = dialog.get_filename() if response == Gtk.ResponseType.OK else None
        dialog.destroy()
        return path

    def load(self, path):
        """
        Replaces the list with a file
        """
        # the file is read after this, because saving may change it
        self.when_saved(lambda: self._replace_with(os.path.realpath(path)))

    def reload(self):
        """
        Has to be called if the contents of the file of this list were replaced. This discards
        unsaved changes.
        """
        self._saved = None # the file is different if the user cancels or if it cannot be opened
        self._changed()
        self._replace_with(self.path)

    def _replace_with(self, path):
        contents = self._read_file(path)
        if contents is None:
            return
        table, info = contents
        def replace():
            self.clear()
            self._add_table(table)
            self.path = path
            self._set_info(info)
            self._set_saved()
            self.on_file_changed(path, False)
            if info.get('list_version', 0) >= 2: # older files do not have the program
                self._select_process_of_file()
            self.run_table_lua()
        self.when_inactive(self.get_all_entries(), replace)

    # Select the running program that the file was made for, unless there is already a process
    def _select_process_of_file(self):
        name = (self.executable or {}).get('name')
        if not name or self.gc.is_scanning:
            return
        if self.gc.pid != 0 and not self.gc.backend.process_is_dead(self.gc.pid):
            return
        pid = processlist.find_process(name)
        if pid is not None:
            self.gc.attach_process(pid, processlist.read_cmdline(pid))

    def add_file(self, path):
        """
        Adds the entries of a file to the list
        """
        contents = self._read_file(path)
        if contents is None:
            return
        table, info = contents
        if not self.has_changes() and self.path is None:
            self.version = info.get('version', '')
            self.store = library.clean_store(info.get('store', ''))
            self.executable = self._get_executable(info)
        self._add_table(table)
        self._changed()
        if table.lua.strip():
            self.run_table_lua()

    # Return a CheatTable and its information, or None if that is not possible
    def _read_file(self, path):
        try:
            return self._parse_file(path)
        except (OSError, TableError) as e:
            self.show_error(_('Cannot open the file: %s') % (e,))
            return None

    # Return the same, raise TableError or OSError
    def _parse_file(self, path):
        if not library.is_table_file(path):
            return self._read_json(path)
        table = CheatTable.load(path)
        return table, table.info

    def convert_file(self, path, is_json):
        """
        Returns the contents of a file as JSON or as a cheat table. Raises TableError or OSError.
        """
        table, info = self._parse_file(path)
        file = library.FileInfo(path)
        info = {**info, 'version': file.version, 'store': file.store,
                'created': library.format_time(file.created), 'updated': library.format_time(file.updated)}
        if is_json:
            return self._make_json(table, info, self._get_executable(info))
        table.info = info
        return table.to_bytes()

    def _add_table(self, table):
        for entry in table.entries:
            self.add_entry(entry)
        symbols = table.symbols
        if self.table.is_new():
            table.lua = '\n'.join(i for i in (self.table.lua, table.lua) if i.strip())
            table.symbols = self.table.symbols + symbols
            self.table = table
        else:
            self.table.lua = '\n'.join(i for i in (self.table.lua, table.lua) if i.strip())
            self.table.symbols = self.table.symbols + symbols
        self._pending_symbols += symbols
        if self.target is not None:
            self.target.refresh()
            self._register_symbols()
            self.update()

    # what is known about the file, see cheattable.INFO_NAMES
    def _set_info(self, info):
        self.version = library.clean_version(info.get('version', ''))
        self.store = library.clean_store(info.get('store', ''))
        self.note = info.get('note', '')
        self.created = info.get('created', '')
        self.executable = self._get_executable(info)

    @staticmethod
    def _get_executable(info):
        name, base_address = info.get('executable'), info.get('base_address')
        return {'name': name, 'base_address': base_address} if name or base_address else None

    def file_moved(self, path):
        """
        Has to be called if the file of this list has another path, or None if it was deleted
        """
        self.path = path
        if path is None:
            self._saved = None
            self._forget_other_program()
        self._changed()

    def file_edited(self, info):
        """
        Has to be called if the library changed the information in the file of this list

        info: the new FileInfo
        """
        self.version = info.version
        self.store = info.store
        self.note = info.note
        self.created = library.format_time(info.created)
        old = self.executable or {'name': None, 'base_address': None}
        if info.executable.lower() != (old['name'] or '').lower():
            old = {'name': None, 'base_address': None} # the address is the one of the old program
        self.executable = self._get_executable({**old, 'executable': info.executable})

    # Return the same as _parse_file() for a JSON file
    def _read_json(self, path):
        data = library.read_json(path)
        try:
            version = data['metadata'].get('version', library.LIST_VERSION) if 'metadata' in data else 1
            if version > library.LIST_VERSION:
                raise TableError(_('This cheat list was saved by a newer version of Game Conqueror.'))
            rows = data['cheat_list' if version == 1 else 'cheats']
            if version == 1:
                names = ('locked', 'description', 'address', 'type', 'value', 'is_readable')
                rows = [dict(zip(names, row)) for row in rows]
                for row in rows:
                    if row['value'] == UNREADABLE and not row['is_readable']:
                        row['value'] = None
            table = CheatTable()
            table.entries = [self._load_row(row, version) for row in rows]
            table.lua = clean_text(str(data.get('lua') or ''))
            table.symbols = [(clean_text(i['name']).strip(), clean_text(i['address']).strip())
                             for i in data.get('symbols', [])]
            table.set_extras(data.get('cheat_engine', []))
        except (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError):
            raise TableError(_('This is not a cheat list.')) from None
        metadata = library.get_object(data, 'metadata')
        info = {name: library.get_text(metadata, name) for name in ('note', 'created')}
        executable = library.get_object(data, 'executable')
        info['executable'] = library.get_text(executable, 'name')
        info['version'] = library.get_text(executable, 'version')
        info['store'] = library.get_text(executable, 'store')
        base_address = executable.get('base_address')
        if isinstance(base_address, dict): # from an early form of version 2
            base_address = base_address.get('hex')
        info['base_address'] = str(base_address or '')
        info['list_version'] = version
        return table, info

    # Return the entry for a row in a JSON file, raise an exception if it is not valid
    def _load_row(self, row, version, depth=0):
        if depth > MAX_DEPTH:
            raise ValueError
        if version >= 3 and row['type'] in (GROUP, SCRIPT):
            entry = Entry(row['type'], str(row['description']))
            entry.notes = str(row.get('notes') or '')
            if entry.kind == SCRIPT:
                entry.script = clean_text(str(row['script']))
        else:
            entry = self._load_value(row, version)
        if version >= 3:
            entry.id = None if row.get('id') is None else clean_text(str(row['id']))
            entry.children = [self._load_row(i, version, depth + 1) for i in row.get('cheats', [])]
            if row.get('cheat_engine'):
                entry = entry.add_extras(row['cheat_engine'])
        return entry

    def _load_value(self, row, version):
        address = row['address']
        if isinstance(address, dict): # from an early form of version 2
            address = address['hex']
        if version != 1 and isinstance(address, str) and (
                is_module_address(address) or (version >= 3 and not self._is_number(address))):
            expression, address = clean_text(address).strip(), None # it is not known before the program runs
        else:
            address = int(address) if version == 1 else misc.parse_hex(address)
            expression = '%X' % (address,)
        offsets = row.get('offsets') or []
        if not isinstance(offsets, list) or not all(
                isinstance(i, str) and (version >= 3 or is_plain_offset(i)) for i in offsets):
            raise ValueError
        value = None if row['value'] is None else str(row['value'])
        # a type of Cheat Engine that is not supported, add_extras() reads it again
        is_unknown = version >= 3 and row['type'] not in FILE_TYPES and bool(row.get('cheat_engine'))
        typestr = row['type'] if is_unknown else self.gc.get_memory_type(row['type'])
        size = 0 if is_unknown else self.gc.get_type_size(typestr, value or '')
        if (address or 0) < 0 or not isinstance(size, (int, float)):
            raise ValueError
        entry = Entry(VALUE, str(row['description']), typestr, expression)
        entry.is_supported = not is_unknown
        entry.offsets = [clean_text(i).strip() for i in reversed(offsets)]
        candidates = library.get_object(row, 'candidates')
        if candidates:
            entry.candidates = [clean_text(str(i)).strip() for i in candidates['pointers']]
            entry.restarts = max(0, int(candidates.get('restarts', 0)))
        entry.current_address = None if offsets else address
        entry.value = value
        entry.notes = str(row.get('notes') or '')
        if typestr in ('string', 'bytearray'):
            entry.length = min(max(1, int(row.get('length', size))), MAX_LENGTH)
        return entry

    # Return the text for an address in a JSON file
    @staticmethod
    def _save_address(address):
        return '%x' % (address,)

    # Return the object for an entry in a JSON file
    def _save_row(self, entry):
        row = self._save_value(entry) if entry.kind == VALUE else {
            'description': entry.description, 'type': entry.kind, 'notes': entry.notes}
        if entry.kind == SCRIPT:
            row['script'] = entry.script
        if entry.id is not None: # Lua code can use it
            row['id'] = entry.id
        if entry.children:
            row['cheats'] = [self._save_row(i) for i in entry.children]
        extras = entry.get_extras()
        if extras:
            row['cheat_engine'] = extras
        return row

    def _save_value(self, entry):
        number = self._get_number(entry)
        row = {'description': entry.description,
               'address': entry.address if number is None else self._save_address(number),
               **({'offsets': entry.offsets[::-1]} if entry.offsets else {}), # in the order of the dialog
               **({'candidates': {'restarts': entry.restarts, 'pointers': entry.candidates}}
                  if entry.candidates else {}),
               'type': entry.typestr,
               'value': self._get_json_value(entry),
               'notes': entry.notes}
        if entry.typestr in ('string', 'bytearray'):
            row['length'] = entry.length # in bytes, it is not known from a value that is not readable
        return row

    @staticmethod
    def _get_process_name(process):
        # Wine and Proton run the program from their own executable
        return os.path.basename(process.windows_exe or process.exe) or process.exe_name or process.comm

    # Return information about the selected process, None if there is no running one
    def describe_process(self):
        if self.target is None or self.gc.backend.process_is_dead(self.target.pid):
            return None
        try:
            process = processlist.Process(self.target.pid)
        except ProcessLookupError:
            return None
        name = self._get_process_name(process)
        self.target.refresh()
        module = self.target.modules.find_by_name(name) or self.target.modules.main
        return {'name': name,
                'base_address': self._save_address(module.start) if module else None}

    # A list without a file, e.g. because that was deleted, belongs to the selected process. What is
    # known about another program would save it in the folder of that one, with its version.
    def _forget_other_program(self):
        name = (self.executable or {}).get('name')
        if self.path is not None or not name:
            return
        process = self.describe_process()
        if process is not None and process['name'].lower() != name.lower():
            self._set_info({})

    # Return what a file should have as information about the process
    def _get_executable_to_save(self):
        process = self.describe_process()
        if process is None or self.executable is None:
            return process or self.executable
        # the addresses of a list for another program do not apply to this process
        names = [str(i['name'] or '').lower() for i in (process, self.executable)]
        return process if names[0] == names[1] or not names[1] else self.executable

    # Return the version and the store that a file should have. What is not known yet is the one
    # of the selected process, unless the list is for another program.
    def _get_version_to_save(self, executable):
        process = self.describe_process()
        if process is None or (executable or {}).get('name') != process['name']:
            return self.version, self.store
        return self.version or self.gc.game_info.version, self.store or self.gc.game_info.store

    # Return the value of an entry for a JSON file: a number if the type is one, None if it is not readable
    @staticmethod
    def _get_json_value(entry):
        try:
            if entry.value is not None and entry.typestr.startswith(('int', 'uint')):
                return int(entry.value)
            if entry.value is not None and entry.typestr.startswith('float'):
                number = float(entry.value)
                return number if math.isfinite(number) else entry.value # JSON has no NaN
        except ValueError:
            pass
        return entry.value

    # Is the old version of the JSON format enough for an entry?
    def _is_simple(self, entry):
        return (self._has_value(entry) and not entry.children and not entry.get_extras()
                and all(is_plain_offset(i) for i in entry.offsets)
                and (self._is_number(entry.address) or is_module_address(entry.address)))

    # Return the contents of a JSON file with the entries of the table
    def _make_json(self, table, info, executable):
        extras = table.get_extras()
        contents = {**({'lua': table.lua} if table.lua.strip() else {}),
                    **({'symbols': [{'name': name, 'address': address} for name, address in table.symbols]}
                       if table.symbols else {}),
                    **({'cheat_engine': extras} if extras else {})}
        is_simple = not contents and all(self._is_simple(i) for i in table.entries)
        return json.dumps({
            'metadata': {'version': library.SIMPLE_LIST_VERSION if is_simple else library.LIST_VERSION,
                         'note': info.get('note', ''), 'created': info['created'], 'updated': info['updated']},
            'executable': {**(executable or {'name': None, 'base_address': None}),
                           'version': info['version'] or library.DEFAULT_GAME_VERSION,
                           **({'store': info['store']} if info['store'] else {})},
            'cheats': [self._save_row(entry) for entry in table.entries],
            **contents}).encode()

    @staticmethod
    def _get_number(entry):
        try:
            return misc.parse_hex(entry.address)
        except ValueError:
            return None

    @staticmethod
    def _is_number(address):
        try:
            misc.parse_hex(address)
        except ValueError:
            return False
        return True

    # Return the path, and True if the file is JSON. The extension always fits the contents.
    def _get_path_to_save(self, executable, version):
        if self.path is None:
            is_json = self.table.is_new() # a list with contents of a cheat table stays one
            return self.library.get_new_path((executable or {}).get('name'), version,
                                             '.json' if is_json else '.ct'), is_json
        extension = os.path.splitext(self.path)[1].lower()
        if extension in ('.json', '.ct'):
            return self.path, extension == '.json'
        # a file from another place can have any name
        return self.path, not library.is_table_file(self.path) if os.path.exists(self.path) else self.table.is_new()

    def save(self):
        """
        Saves the list to its file, or to a new one in the library. Returns False on errors.
        """
        executable = self._get_executable_to_save()
        version, store = self._get_version_to_save(executable)
        now = library.get_time()
        created = self.created
        old_path = self.path
        try:
            if not created and old_path is not None and os.path.exists(old_path):
                created = library.format_time(library.FileInfo(old_path).created)
            created = created or now
            path, is_json = self._get_path_to_save(executable, version)
            info = {'version': version, 'store': store, 'note': self.note, 'created': created,
                    'updated': now}
            self.table.entries = self.collect_entries()
            if is_json:
                data = self._make_json(self.table, info, executable)
            else:
                self.table.info = {**info, 'executable': (executable or {}).get('name') or '',
                                   'base_address': (executable or {}).get('base_address') or ''}
                data = self.table.to_bytes()
            self.library.write(path, data)
        except OSError as e:
            self.show_error(_('Cannot save the file: %s') % (e,))
            return False
        self.path = path
        self.created = created
        self.executable = executable
        self.version, self.store = version, store
        self._set_saved()
        self.on_file_changed(path, True)
        return True
