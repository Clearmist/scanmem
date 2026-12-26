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
import os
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
import misc
import processlist
from cheattable import CheatTable, Entry, TableError, GROUP, SCRIPT, VALUE, write_file
from scripteditor import ScriptEditor
from target import Target, TargetError

REFRESH_INTERVAL = 4 # look for new modules at every fourth update
UNREADABLE = '??'
MAX_SHOWN_COMMANDS = 12 # in the message about unsupported commands
MAX_MESSAGE_WIDTH = 60  # in characters

# columns of the model
COL_ACTIVE, COL_DESCRIPTION, COL_ADDRESS, COL_TYPE, COL_VALUE, COL_ENTRY = range(6)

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

    def get_address(self, entry):
        self._list.read_entry(entry)
        return entry.current_address


class CheatList():
    """
    gc: the GameConqueror
    types: names of the types that can be chosen
    """
    def __init__(self, gc, treeview, types):
        self.gc = gc
        self.treeview = treeview
        self.target = None
        self.table = CheatTable() # its entries are only up to date in save()
        self.path = None          # of the file that was opened or saved last
        self.is_editing = False   # a cell
        self._editable = None     # its input
        self.has_dialog = False
        self._locked = {}         # id of an entry -> entry
        self._enabled = []        # the scripts, in the order in which they were enabled
        self._updates = 0
        self._pending_symbols = []
        self._drop_down_models = {}
        self._host = LuaHost(self)
        self._lua = None
        self._editors = {}        # entry, or None for the Lua code -> ScriptEditor
        self._is_dark = misc.has_dark_theme(treeview)
        self._init_treeview(types)
        self._init_popup()

    # Widgets

    def _init_treeview(self, types):
        # contents:                active, description, address, type, value, Entry
        self.model = Gtk.TreeStore(bool,   str,         str,     str,  str,   object)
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

        append(_('Lock'), COL_ACTIVE, self._toggle_data_func, renderer_class=Gtk.CellRendererToggle)
        self.treeview.get_column(0).get_cells()[0].connect('toggled', self._toggled_cb)
        column = append(_('Description'), COL_DESCRIPTION, self._description_data_func, self._edit_description_cb,
                        attributes=(('text', COL_DESCRIPTION),), properties=(('editable', True),))
        self.treeview.set_expander_column(column)
        append(_('Address'), COL_ADDRESS, None, attributes=(('text', COL_ADDRESS),),
               properties=(('family', 'monospace'),))
        append(_('Type'), COL_TYPE, self._type_data_func, self._edit_type_cb,
               renderer_class=Gtk.CellRendererCombo, attributes=(('text', COL_TYPE),),
               properties=(('has-entry', False), ('model', misc.build_simple_str_liststore(types)),
                           ('text-column', 0)))
        # it is made from the type and the value
        self.valuehex_column = append(_('Value (hex)'), COL_VALUE, self._valuehex_data_func, self._edit_valuehex_cb,
                                      properties=(('family', 'monospace'),))
        self.value_column = append(_('Value'), COL_VALUE, self._value_data_func, self._edit_value_cb,
                                   attributes=(('text', COL_VALUE),), properties=(('family', 'monospace'),))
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

    def _init_popup(self):
        self.popup = Gtk.Menu()
        self._popup_items = {}
        for name, text, function in (
                ('browse', _('Browse this address'), self._browse),
                ('copy', _('Copy address'), self._copy_address),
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
        self.popup.show_all()

    def show_popup(self, event=None):
        entries = [entry for _iter, entry in self._get_selected()]
        entry = entries[0] if entries else None
        for name, is_possible in (
                ('browse', entry and entry.current_address is not None),
                ('copy', entry and entry.current_address is not None),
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

    def _editing_started_cb(self, _cell, editable, _path):
        self.is_editing = True
        # PyGObject would destroy a combobox after this, since GTK has no reference to it yet
        self._editable = editable

    def _editing_canceled_cb(self, *_args):
        self.is_editing = False

    # How the cells look. While a row is dragged it has no entry for a moment.

    def _toggle_data_func(self, _column, cell, model, iter, _data=None):
        entry = model.get_value(iter, COL_ENTRY)
        cell.set_property('active', model.get_value(iter, COL_ACTIVE))
        cell.set_property('visible', entry is not None and self._can_be_active(entry))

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
        cell.set_property('visible', entry is None or self._get_drop_down(entry) is None)
        cell.set_property('editable', entry is not None and self._has_value(entry) and entry.value is not None)

    def _drop_down_data_func(self, _column, cell, model, iter, _data=None):
        entry = model.get_value(iter, COL_ENTRY)
        drop_down = self._get_drop_down(entry) if entry is not None else None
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

    def _get_row(self, entry):
        if entry.kind == SCRIPT:
            address, typestr = '', _('Script')
        elif entry.kind == GROUP:
            address, typestr = '', ''
        else:
            address = '%x' % (entry.current_address,) if entry.current_address is not None else entry.address
            typestr = entry.typestr
        return (entry.is_active, entry.description, address, typestr, self.get_shown_value(entry))

    def _show_row(self, iter, entry):
        row = self._get_row(entry)
        # changes cost much more than comparisons
        old = self.model.get(iter, *range(COL_ENTRY))
        for column, (new_value, old_value) in enumerate(zip(row, old)):
            if new_value != old_value:
                self.model.set_value(iter, column, new_value)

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

    def add_entry(self, entry, parent=None, at_end=True):
        position = -1 if at_end else 0
        iter = self.model.insert(parent, position)
        self.model.set(iter, list(range(6)), list(self._get_row(entry)) + [entry])
        for child in entry.children:
            self.add_entry(child, iter)
        if parent is None:
            self._expand(iter)
        return iter

    def add_address(self, address, value, typestr, description, at_end=False):
        entry = Entry(VALUE, description, typestr, '%X' % (address,))
        entry.current_address = address
        entry.value = str(value)
        if typestr in ('string', 'bytearray'):
            entry.length = max(1, int(self.gc.get_type_size(typestr, entry.value)))
        self.add_entry(entry, at_end=at_end)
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
            for entry in entries:
                iter = self._find_row(entry)
                if iter is not None: # it can be below another one that was removed
                    self._forget(entry)
                    self.model.remove(iter)
        self.when_inactive([i for entry in entries for i in entry.walk()], remove)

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
        self._drop_down_models = {}
        editor = self._editors.pop(None, None)
        if editor is not None:
            editor.window.destroy()
        if self._lua is not None:
            self._lua.close()
            self._lua = None
        self.table = CheatTable()
        self.path = None
        self._pending_symbols = []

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
        entries = [entry for _iter, entry in rows if self._can_be_active(entry)]
        # rows that differ from the clicked one are toggled too, as long as there are only values
        if all(entry.kind == VALUE and not entry.options for entry in entries):
            for entry in entries:
                self.set_active(entry, not entry.is_active, [])
        else:
            self.change_active(entries, not clicked.is_active)

    def _edit_description_cb(self, _cell, path, new_text):
        for iter, entry in self._get_edited(path):
            entry.description = new_text
            self._show_row(iter, entry)

    def _edit_value_cb(self, _cell, path, new_text):
        if new_text == '': # ignore empty value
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

    def _row_activated_cb(self, _treeview, path, _column):
        entry = self.model.get_value(self.model.get_iter(path), COL_ENTRY)
        if entry.kind == SCRIPT:
            self.edit_script(entry)

    # Popup menu

    def _browse(self):
        entry = self._get_selected()[0][1]
        self.gc.browse_value(entry.current_address, entry.typestr if entry.is_supported else 'int8',
                             entry.value or '00')

    def _copy_address(self):
        text = '%x' % (self._get_selected()[0][1].current_address,)
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(text, len(text))

    def _change_address(self):
        entry = self._get_selected()[0][1]
        dialog = Gtk.Dialog(title=_('Change address'), transient_for=self.gc.main_window, modal=True)
        dialog.add_button(_('_Cancel'), Gtk.ResponseType.CANCEL)
        dialog.add_button(_('_OK'), Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        grid = Gtk.Grid(row_spacing=5, column_spacing=10, border_width=10)
        address_input = Gtk.Entry(text=entry.address, width_chars=40, hexpand=True, activates_default=True)
        # the file starts with the last offset
        offsets_input = Gtk.Entry(text=', '.join(reversed(entry.offsets)), hexpand=True, activates_default=True)
        result = Gtk.Label(xalign=0, wrap=True, max_width_chars=60, selectable=True)
        hint = Gtk.Label(label=_('The address can be a hexadecimal number, a symbol of a script or a place in a file '
                                 'such as game.exe+1A2B. Offsets make it a pointer. The first offset is added to the '
                                 'pointer at the address, the second one to the pointer that is found there. '
                                 'Separate them with commas.'),
                         wrap=True, xalign=0, max_width_chars=60)
        for row, (text, widget) in enumerate(((_('Address'), address_input), (_('Offsets'), offsets_input),
                                              (_('Result'), result))):
            grid.attach(Gtk.Label(label=text, xalign=0), 0, row, 1, 1)
            grid.attach(widget, 1, row, 1, 1)
        grid.attach(hint, 0, 3, 2, 1)

        def get_input():
            offsets = [i.strip() for i in offsets_input.get_text().split(',') if i.strip()]
            return address_input.get_text().strip(), offsets[::-1]
        def update(*_args):
            if self.target is None:
                result.set_text(_('Please select a process'))
                return
            try:
                result.set_text('%X' % (self.target.evaluate(*get_input()),))
            except TargetError as e:
                result.set_text(str(e))
        address_input.connect('changed', update)
        offsets_input.connect('changed', update)
        update()
        grid.show_all()
        dialog.get_content_area().add(grid)
        if self._run_dialog(dialog) == Gtk.ResponseType.OK and get_input()[0]:
            self._set_inactive(entry) # unlock
            entry.address, entry.offsets = get_input()
            entry.value = entry.current_address = None
            self.read_entry(entry)
            self.show_entry(entry)
        dialog.destroy()

    # new entries are put after the selected one
    def _insert_after_selection(self, entry):
        selected = self._get_selected()
        if selected:
            sibling = selected[-1][0]
            iter = self.model.insert_after(None, sibling)
            self.model.set(iter, list(range(6)), list(self._get_row(entry)) + [entry])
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
            return True
        self._show_editor(entry, entry.description, entry.script, check, save, False)

    def edit_lua(self):
        def check(text):
            self._get_lua().check(ctlua.LuaScript(text))
        def save(text):
            self.table.lua = text
            self.run_table_lua()
            return True
        self._show_editor(None, _('Lua code of the table'), self.table.lua, check, save, True)

    def _show_editor(self, key, title, text, check, save, is_lua):
        if key in self._editors:
            self._editors[key].window.present()
            return
        editor = ScriptEditor(self.gc.main_window, title, text, check, save, is_lua)
        self._editors[key] = editor
        editor.window.connect('destroy', lambda *_args: self._editors.pop(key, None))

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
        data = self.target.read(address, self._get_size(entry)) if address is not None else None
        entry.value = None if data is None else str(self.gc.bytes2value(entry.typestr, data))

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
            self.reset_entries([i for i in self._locked.values()])
            return
        self.reset_entries([entry for _iter, entry in self._walk_rows()])
        if self.target is not None:
            self.target.close()
        self.target = Target(pid, self.gc.backend) if pid else None
        self._pending_symbols = list(self.table.symbols)
        if self.target is not None:
            self._register_symbols()
        for iter, entry in self._walk_rows():
            if entry.kind == VALUE:
                entry.value = None
                entry.current_address = None
                self._show_row(iter, entry)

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
        if entry.is_active == value or not self._can_be_active(entry):
            return
        if not value and 'moDeactivateChildrenAsWell' in entry.options:
            # the code of the children may need this one
            for child in reversed(entry.children):
                self.set_active(child, False, errors)
        if entry.kind == SCRIPT:
            try:
                self._run_script(entry, value)
            except TargetError as e:
                if e.unsupported:
                    errors.append(UnsupportedMessage(e.unsupported, entry.description, e.line))
                else:
                    errors.append('%s: %s' % (entry.description, e))
                return
            except Exception as e: # pylint: disable=broad-except
                traceback.print_exc()
                errors.append('%s: %s' % (entry.description, _('Internal error: %r') % (e,)))
                return
            if value:
                self._enabled.append(entry)
            elif entry in self._enabled:
                self._enabled.remove(entry)
        elif entry.kind == VALUE:
            if value:
                if entry.value is None:
                    self.read_entry(entry)
                if entry.value is None:
                    return # there is nothing to lock
                self._locked[id(entry)] = entry
            else:
                self._locked.pop(id(entry), None)
        entry.is_active = value
        self.on_main(self._show_children, entry)
        if value and 'moActivateChildrenAsWell' in entry.options:
            for child in entry.children:
                self.set_active(child, True, errors)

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

    def change_active(self, entries, value, then=None):
        """
        Does the same as set_active for several entries, without blocking the window

        then: function that is called afterwards unless there were errors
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
            elif then is not None:
                then()
            return False
        threading.Thread(target=work, daemon=True).start()

    def when_inactive(self, entries, then):
        """
        Calls `then` after asking what to do with the enabled scripts among `entries`, unless the
        user cancels
        """
        scripts = [entry for entry in reversed(self._enabled) if entry in entries]
        if not scripts or self.target is None or self.gc.backend.process_is_dead(self.target.pid):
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

    # Files

    def _choose_file(self, title, action, button):
        dialog = Gtk.FileChooserDialog(title=title, transient_for=self.gc.main_window, action=action,
                                       buttons=(Gtk.STOCK_CANCEL, Gtk.ResponseType.CANCEL,
                                                button, Gtk.ResponseType.OK))
        dialog.set_default_response(Gtk.ResponseType.OK)
        dialog.set_do_overwrite_confirmation(True)
        for name, patterns in ((_('Cheat lists and tables'), ('*.ct', '*.CT', '*.json')), (_('All files'), ('*',))):
            file_filter = Gtk.FileFilter()
            file_filter.set_name(name)
            for pattern in patterns:
                file_filter.add_pattern(pattern)
            dialog.add_filter(file_filter)
            if action == Gtk.FileChooserAction.OPEN and name == _('All files'):
                dialog.set_filter(file_filter) # lists can have any name
        misc.file_chooser_open_on_click(dialog)
        misc.file_chooser_use_home(dialog)
        if self.path:
            dialog.set_current_folder(os.path.dirname(self.path))
        if action == Gtk.FileChooserAction.SAVE:
            name = os.path.basename(self.path) if self.path else ''
            if not self._is_simple() and not name.lower().endswith('.ct'):
                name = (os.path.splitext(name)[0] or 'cheats') + '.ct'
            dialog.set_current_name(name or 'cheats.json')
        response = self._run_dialog(dialog)
        path = dialog.get_filename() if response == Gtk.ResponseType.OK else None
        dialog.destroy()
        return path

    def open(self):
        path = self._choose_file(_('Open...'), Gtk.FileChooserAction.OPEN, Gtk.STOCK_OPEN)
        if path:
            self.load(path)

    def load(self, path):
        try:
            with open(path, 'rb') as f:
                start = f.read(200).lstrip(b'\xef\xbb\xbf\xff\xfe\0 \t\r\n')
            if start.startswith(b'<'):
                table = CheatTable.load(path)
            else:
                self._load_json(path)
                return
        except (OSError, TableError) as e:
            self.show_error(_('Cannot open the file: %s') % (e,))
            return

        if len(self.model):
            dialog = Gtk.MessageDialog(transient_for=self.gc.main_window, modal=True,
                                       message_type=Gtk.MessageType.QUESTION,
                                       text=_('The cheat list is not empty. Do you want to replace it?'))
            dialog.add_button(_('_Cancel'), Gtk.ResponseType.CANCEL)
            dialog.add_button(_('_Add to it'), Gtk.ResponseType.NO)
            dialog.add_button(_('_Replace'), Gtk.ResponseType.YES)
            dialog.set_default_response(Gtk.ResponseType.YES)
            response = self._run_dialog(dialog)
            dialog.destroy()
            if response == Gtk.ResponseType.NO:
                self._add_table(table, path)
                return
            if response != Gtk.ResponseType.YES:
                return
        def replace():
            self.clear()
            self._add_table(table, path)
        self.when_inactive(self.get_all_entries(), replace)

    def _add_table(self, table, path):
        for entry in table.entries:
            self.add_entry(entry)
        symbols = table.symbols
        has_lua = bool(table.lua.strip())
        if self.table.is_new():
            table.lua = '\n'.join(i for i in (self.table.lua, table.lua) if i.strip())
            table.symbols = self.table.symbols + symbols
            self.table = table
        else:
            self.table.lua = '\n'.join(i for i in (self.table.lua, table.lua) if i.strip())
            self.table.symbols = self.table.symbols + symbols
        self.path = self.path or path
        self._pending_symbols += symbols
        if self.target is not None:
            self.target.refresh()
            self._register_symbols()
            self.update()
        if has_lua:
            self.run_table_lua()

    def _load_json(self, path):
        try:
            with open(path, encoding='utf-8') as f:
                rows = json.load(f)['cheat_list']
            # locked, description, address, type, value, valid
            rows = [(int(row[2]), str(row[4]), self.gc.get_memory_type(row[3]), str(row[1])) for row in rows]
            for address, value, typestr, _description in rows:
                if address < 0 or not isinstance(self.gc.get_type_size(typestr, value), (int, float)):
                    raise ValueError
        except (ValueError, TypeError, KeyError, IndexError, AttributeError):
            raise TableError(_('This is not a cheat list.')) from None
        for row in rows:
            self.add_address(*row, at_end=True)
        self.path = self.path or path

    # Can the list be saved in the old format?
    def _is_simple(self):
        return not self.table.lua.strip() and all(
            self._has_value(entry) and not entry.offsets and not entry.children and self._get_number(entry) is not None
            for _iter, entry in self._walk_rows())

    @staticmethod
    def _get_number(entry):
        try:
            return misc.parse_hex(entry.address)
        except ValueError:
            return None

    def save(self):
        path = self._choose_file(_('Save...'), Gtk.FileChooserAction.SAVE, Gtk.STOCK_SAVE)
        if path:
            self.save_file(path)

    def save_file(self, path):
        try:
            if path.lower().endswith('.ct'):
                self.table.entries = self.collect_entries()
                self.table.save(path)
            elif self._is_simple():
                rows = [[entry.is_active, entry.description, self._get_number(entry), entry.typestr,
                         UNREADABLE if entry.value is None else entry.value, entry.value is not None]
                        for _iter, entry in self._walk_rows()]
                write_file(path, json.dumps({'cheat_list': rows}).encode())
            else:
                self.show_error(_('A list with groups, scripts or pointers can only be saved as a cheat table. '
                                  'Please choose a name that ends with .ct.'))
                return
        except OSError as e:
            self.show_error(_('Cannot save the file: %s') % (e,))
            return
        self.path = path
