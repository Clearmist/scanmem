"""
    The panel of the main window that shows the cheat library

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

import math
import os

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gdk
from gi.repository import GLib
from gi.repository import Gtk
from gi.repository import Pango

import misc
from cheattable import TableError
from library import FileInfo, OTHER_STORE, STORES, TextFile, get_store_name, is_table_file, read_lua
from scripteditor import PanelEditor

MIN_WIDTH = 300      # in pixels
STORE_WIDTH = 125    # in pixels, enough for the drop-down list
BLINK_INTERVAL = 200 # in milliseconds
BLINK_STEPS = 4      # on, off, on, off
SCROLL_INTERVAL = 40 # in milliseconds, while a file is dragged to the edge of the list
SCROLL_MARGIN = 30   # in pixels
SCROLL_STEP = 12     # in pixels
MAX_DRAG_NAME = 40   # in characters
DROP_MARGIN = 3      # in pixels, around the box over the group that a file is dragged to
DROP_RADIUS = 8      # in pixels, of its corners
DROP_LINE_WIDTH = 2  # in pixels
DROP_DASHES = (7, 5) # in pixels, of a dash and a gap
DROP_OPACITY = 0.28

DRAG_TARGET = Gtk.TargetEntry.new('GAMECONQUEROR_LIBRARY_FILE', Gtk.TargetFlags.SAME_WIDGET, 0)

# columns of the model, only the first two are set in the rows of groups
COL_KEY, COL_NAME, COL_VERSION, COL_STORE, COL_CHEATS, COL_NOTE, COL_UPDATED, COL_INFO = range(8)

OUTSIDE = None # the group of files that are not in the library, others have the name of their directory

# transparent, so they fit light and dark themes
def _make_color(text):
    color = Gdk.RGBA()
    color.parse(text)
    return color

GROUP_COLOR = _make_color('rgba(128, 128, 128, 0.18)')
PROCESS_COLOR = _make_color('rgba(53, 132, 228, 0.45)')
BLINK_COLOR = _make_color('rgba(46, 194, 126, 0.55)')
DROP_COLOR = _make_color('rgb(53, 132, 228)') # if the theme has none


class ButtonRenderer(Gtk.CellRendererText):
    """
    A text with an icon that looks like a button
    """
    __gtype_name__ = 'GameConquerorButtonRenderer'

    ICON_SIZE = 12   # in pixels
    ICON_SPACING = 4 # in pixels, between the icon and the text
    icon_name = None

    def do_get_preferred_width(self, widget):
        widths = Gtk.CellRendererText.do_get_preferred_width(self, widget)
        return tuple(width + self.ICON_SIZE + self.ICON_SPACING for width in widths)

    def do_render(self, cr, widget, background_area, cell_area, flags):
        # the context of the list itself cannot look like another widget
        path = Gtk.WidgetPath()
        path.append_type(Gtk.Button)
        path.iter_set_object_name(-1, 'button')
        context = Gtk.StyleContext()
        context.set_screen(widget.get_screen())
        context.set_path(path)
        area = (cell_area.x, cell_area.y + 1, cell_area.width, cell_area.height - 2)
        Gtk.render_background(context, cr, *area)
        Gtk.render_frame(context, cr, *area)
        # the text has to fit the button and not the selected row
        color = context.get_color(Gtk.StateFlags.NORMAL)
        self.set_property('foreground-rgba', color)
        xpad = self.get_padding()[0]
        scale = widget.get_scale_factor()
        icon = Gtk.IconTheme.get_default().lookup_icon_for_scale(self.icon_name, self.ICON_SIZE, scale,
                                                                 Gtk.IconLookupFlags.FORCE_SIZE)
        if icon is not None:
            pixbuf = icon.load_symbolic(color, None, None, None)[0]
            surface = Gdk.cairo_surface_create_from_pixbuf(pixbuf, scale, None)
            Gtk.render_icon_surface(context, cr, surface, cell_area.x + xpad,
                                    cell_area.y + (cell_area.height - self.ICON_SIZE) // 2)
        text_area = cell_area.copy()
        text_area.x += self.ICON_SIZE + self.ICON_SPACING
        text_area.width -= self.ICON_SIZE + self.ICON_SPACING
        Gtk.CellRendererText.do_render(self, cr, widget, background_area, text_area, Gtk.CellRendererState(0))


class LibraryPanel():
    """
    gc: the GameConqueror
    files: the Library
    """
    def __init__(self, gc, cheatlist, files):
        self.gc = gc
        self.cheatlist = cheatlist
        self.library = files
        self._outside = []       # paths of the files from other directories
        self._cache = {}         # path -> (state of the file, FileInfo)
        self._process_group = None # lower case name of the group of the selected process
        self._blinking = None    # path of a file
        self._blink_step = 0
        self._blink_id = None
        self._edit_id = None     # of the pending start of an edit after a click
        self._is_editing = False
        self._needs_reload = False
        self._edited_path = None
        self._store_combobox = None # while a store is chosen
        self._is_pressed = False # the first mouse button
        self._pressed_path = None # of the file that a drag would move
        self._drag_position = None # (x, y) of the pointer in the visible part of the list
        self._drop_name = None   # of the group that the file would be moved to
        self._drag_scroll_id = None
        self.editor = None       # for the contents of a file, covers the library while it is open
        self._renderers = {}     # editable column of the model -> (column, renderer)
        self._init_widgets()
        self._init_popup()
        cheatlist.on_file_changed = self._file_changed_cb
        cheatlist.on_process_changed = self._process_changed_cb

    # Widgets

    def _init_widgets(self):
        self.widget = Gtk.Stack() # another widget can cover the library
        self._box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.widget.add(self._box)
        self.widget.set_size_request(MIN_WIDTH, -1)
        bar = Gtk.Box(spacing=5, border_width=5)
        def add_button(text, icon, tooltip, function, pack=bar.pack_start):
            button = Gtk.Button(label=text, always_show_image=True, tooltip_text=tooltip,
                                image=Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
            button.connect('clicked', lambda _button: function())
            pack(button, False, False, 0)
            return button
        add_button(_('Add file'), 'list-add', _('Add a file to this list without loading it (CTRL+O)'), self.choose_file)
        self.metadata_button = add_button(_('Fill metadata'), 'document-properties',
                                          _('Detect the version and the store of the selected process and save them '
                                            'in the selected file'), self._fill_metadata)
        self.export_button = add_button(_('Export'), 'document-save-as',
                                        _('Save a copy of the selected file somewhere else. The extension '
                                          '*.json or *.ct of its name decides the format.'), self._export,
                                        bar.pack_end)
        # from right to left
        self.text_button = add_button(_('Edit raw text'), 'document-edit-symbolic',
                                      _('Edit the contents of the selected file as text'), self._edit_text,
                                      bar.pack_end)
        self.lua_button = add_button(_('Edit Lua'), 'text-x-script',
                                     _('Edit the Lua code of the selected file'), self._edit_lua, bar.pack_end)
        self._box.pack_start(bar, False, False, 0)

        # contents:                key,    name, version, store, cheats, note, updated, FileInfo
        self.model = Gtk.TreeStore(object, str,  str,     str,   str,    str,  str,     object)
        self.treeview = Gtk.TreeView(model=self.model, show_expanders=False, level_indentation=0, enable_search=False,
                                     has_tooltip=True)
        self._loaded_renderer = Gtk.CellRendererPixbuf()
        self._loaded_column = column = Gtk.TreeViewColumn('', self._loaded_renderer)
        column.set_cell_data_func(self._loaded_renderer, self._loaded_data_func)
        self.treeview.append_column(column)

        for title, number, get_key, is_editable in (
                (_('Filename'), COL_NAME, lambda info: info.name.lower(), True),
                (_('Version'), COL_VERSION, lambda info: info.version.lower(), True),
                (_('Store'), COL_STORE, lambda info: get_store_name(info.store).lower(), True),
                (_('Cheats'), COL_CHEATS, lambda info: -1 if info.cheats is None else info.cheats, False),
                (_('Note'), COL_NOTE, lambda info: info.note.lower(), True),
                (_('Updated'), COL_UPDATED, lambda info: info.updated, False)):
            column = Gtk.TreeViewColumn(title)
            if number == COL_NAME:
                self._import_renderer = (ButtonRenderer if self._can_draw() else Gtk.CellRendererText)(
                    text=_('Import'), scale=0.85, xpad=6)
                self._import_renderer.icon_name = 'gameconqueror-import-symbolic'
                column.pack_start(self._import_renderer, False)
                column.set_cell_data_func(self._import_renderer, self._import_data_func)
                self._name_column = column
                column.set_min_width(190)
                column.set_expand(True)
            elif number == COL_STORE:
                column.set_min_width(STORE_WIDTH)
            elif number == COL_NOTE:
                column.set_min_width(80)
                column.set_expand(True)
            if number == COL_STORE:
                self._stores = {name: store for store, name in self._list_stores()}
                renderer = Gtk.CellRendererCombo(model=misc.build_simple_str_liststore(self._stores), text_column=0,
                                                 has_entry=False)
                renderer.connect('editing-started', self._store_editing_started_cb)
            else:
                renderer = Gtk.CellRendererText()
            if number in (COL_NAME, COL_NOTE):
                renderer.set_property('ellipsize', Pango.EllipsizeMode.END)
            column.pack_start(renderer, True)
            column.set_cell_data_func(renderer, self._text_data_func, number)
            column.set_resizable(True)
            column.set_sort_column_id(number)
            self.model.set_sort_func(number, self._compare, get_key)
            if is_editable:
                self._renderers[number] = (column, renderer)
                renderer.connect('edited', self._edited_cb, number)
                renderer.connect('editing-canceled', self._editing_canceled_cb)
            self.treeview.append_column(column)
        self.model.set_sort_column_id(COL_NAME, Gtk.SortType.ASCENDING)

        self.treeview.get_selection().connect('changed', self._selection_changed_cb)
        self.treeview.connect('row-activated', self._row_activated_cb)
        self.treeview.connect('button-press-event', self._button_press_cb)
        self.treeview.connect('button-release-event', self._button_release_cb)
        self.treeview.connect('key-press-event', self._key_press_cb)
        self.treeview.connect('popup-menu', self._popup_menu_cb)
        self.treeview.connect('query-tooltip', self._query_tooltip_cb)
        # files of other programs are accepted by the whole panel, see GameConqueror
        self.treeview.drag_dest_set(0, [DRAG_TARGET], Gdk.DragAction.MOVE)
        self.treeview.connect_after('drag-begin', self._drag_begin_cb) # the list sets its own icon
        if self._can_draw():
            self.treeview.connect_after('draw', self._draw_drop_box_cb)
        self.treeview.connect('drag-motion', self._drag_motion_cb)
        self.treeview.connect('drag-leave', self._drag_leave_cb)
        self.treeview.connect('drag-drop', self._drag_drop_cb)
        self.treeview.connect('drag-end', self._drag_end_cb)
        scrolled = Gtk.ScrolledWindow()
        scrolled.add(self.treeview)
        self._box.pack_start(scrolled, True, True, 0)
        self._box.connect('key-press-event', self._box_key_press_cb) # also for the buttons
        self.widget.show_all()
        self.widget.hide()
        self._selection_changed_cb()

    # Return the (store, name) of the options in the drop-down list
    @staticmethod
    def _list_stores():
        return [('', _('Not specified'))] + [(i, get_store_name(i)) for i in (*STORES, OTHER_STORE)]

    @staticmethod
    def _can_draw():
        try:
            gi.require_foreign('cairo')
        except ImportError:
            return False # renderers cannot be written in Python without pycairo
        return True

    def _init_popup(self):
        self.popup = Gtk.Menu()
        self._popup_items = {}
        for name, text, function in (
                ('load', _('Load'), self._load_selected),
                ('add', _('Add to current list'), self._add_selected),
                (None, None, None),
                ('rename', _('Rename'), lambda: self._edit_selected(COL_NAME)),
                ('version', _('Edit version'), lambda: self._edit_selected(COL_VERSION)),
                ('store', _('Set store'), lambda: self._edit_selected(COL_STORE)),
                ('note', _('Edit note'), lambda: self._edit_selected(COL_NOTE)),
                ('executable', _('Set executable'), self._choose_executable),
                (None, None, None),
                ('import', _('Import'), lambda: self._import(self._get_selected().path)),
                ('duplicate', _('Duplicate'), self._duplicate),
                ('copy', _('Copy file path'), self._copy_path),
                (None, None, None),
                ('forget', _('Remove from this list'), self._forget),
                ('delete', _('Delete...'), self._delete)):
            if name is None:
                self.popup.append(Gtk.SeparatorMenuItem())
                continue
            misc.menu_append_item(self.popup, text, lambda item, function: function(), function)
            self._popup_items[name] = self.popup.get_children()[-1]
        self.popup.show_all()

    # How the cells look

    def _set_background(self, cell, model, iter):
        info = model.get_value(iter, COL_INFO)
        color = None
        if info is None:
            is_process = self._process_group and self._is_process_group(model.get_value(iter, COL_KEY))
            color = PROCESS_COLOR if is_process else GROUP_COLOR
        elif info.path == self._blinking and self._blink_step % 2 == 0:
            color = BLINK_COLOR
        if color is None:
            cell.set_property('cell-background-set', False)
        else:
            cell.set_property('cell-background-rgba', color)
        return info

    def _loaded_data_func(self, _column, cell, model, iter, _data=None):
        info = self._set_background(cell, model, iter)
        # an invisible cell would have no background
        is_loaded = info is not None and info.path == self.cheatlist.path
        cell.set_property('icon-name', 'gameconqueror-loaded-symbolic' if is_loaded else None)

    def _import_data_func(self, _column, cell, model, iter, _data=None):
        info = self._set_background(cell, model, iter)
        cell.set_property('visible', info is not None and self._is_outside(info))

    def _text_data_func(self, _column, cell, model, iter, number):
        info = self._set_background(cell, model, iter)
        cell.set_property('text', model.get_value(iter, number) or '')
        if number == COL_STORE and self._store_combobox is not None and info is not None \
                and info.path == self._edited_path:
            cell.set_property('text', '') # some themes have transparent drop-down lists
        if number == COL_NAME:
            cell.set_property('weight', Pango.Weight.BOLD if info is None else Pango.Weight.NORMAL)
            cell.set_property('style', Pango.Style.ITALIC if info is not None and self._is_outside(info)
                              else Pango.Style.NORMAL)

    # Only the files are sorted by the column. The groups always have the same order.
    def _compare(self, model, iter1, iter2, get_key):
        infos = [model.get_value(i, COL_INFO) for i in (iter1, iter2)]
        if None not in infos:
            keys = [(get_key(info), info.name.lower(), info.path) for info in infos]
            return (keys[0] > keys[1]) - (keys[0] < keys[1])
        keys = [self._get_group_sort_key(model.get_value(i, COL_KEY)) for i in (iter1, iter2)]
        result = (keys[0] > keys[1]) - (keys[0] < keys[1])
        return -result if model.get_sort_column_id()[1] == Gtk.SortType.DESCENDING else result

    # the key of a group is a tuple with its name, since an empty model row has None
    @staticmethod
    def _get_group_sort_key(key):
        if not key or key[0] is OUTSIDE:
            return (0, '')
        return (1, key[0].lower(), key[0])

    # What the panel shows

    def show(self):
        """
        Shows the panel with the current files
        """
        self.reload()
        self.widget.show()
        self._scroll_to_process()

    def cover(self, widget):
        """
        Shows a widget in place of the library until uncover() is called
        """
        self.widget.add(widget)
        self.widget.set_visible_child(widget)

    def uncover(self, widget):
        """
        Removes the widget and shows the library again
        """
        self.widget.set_visible_child(self._box)
        widget.destroy()

    # Editing the contents of a file

    def _edit_lua(self):
        path = self._get_selected().path
        if path == self.cheatlist.path:
            self.cheatlist.edit_lua()
            return
        try:
            lua = read_lua(path)
        except (OSError, TableError) as e:
            self.cheatlist.show_error(_('Cannot open the file: %s') % (e,))
            return
        def save(text):
            try:
                self.library.set_lua(path, text)
            except (OSError, TableError) as e:
                self._show_error(e)
                return False
            self.reload()
            return True
        self._open_editor(path, lua, self.cheatlist.check_lua, save)

    def _edit_text(self):
        path = self._get_selected().path
        try:
            file = TextFile(self.library, path)
        except (OSError, TableError) as e:
            self.cheatlist.show_error(_('Cannot open the file: %s') % (e,))
            return
        self._open_editor(path, file.text, None, lambda text: self._save_text(file, text))

    def _save_text(self, file, text):
        is_loaded = file.path == self.cheatlist.path
        try:
            if file.was_changed() and not self.editor.ask(
                    _('The file was changed by something else. Do you want to replace it?')):
                return False
            if is_loaded and self.cheatlist.has_changes() and not self.editor.ask(
                    _('The cheat list has unsaved changes. Do you want to discard them?'),
                    _('This file is open in the cheat list, which is loaded again after saving the text.')):
                return False
            file.write(text)
        except OSError as e:
            self._show_error(e)
            return False
        if is_loaded:
            self.cheatlist.reload() # shows an error if that is not possible
        else:
            info = self._get_info(file.path)
            if info is not None and info.error:
                self.cheatlist.show_error(_('The text was saved, but the file cannot be loaded: %s') % (info.error,))
        self.reload()
        return True

    def _open_editor(self, path, text, check, save):
        self.editor = PanelEditor(text, check, save, Gtk.Dialog.run, self.close_editor, os.path.basename(path))
        self.cover(self.editor.widget)
        self.editor.view.grab_focus()

    def confirm_close_editor(self):
        """
        Returns True if closing the editor would lose nothing that the user needs
        """
        if self.editor is None or not self.editor.has_changes():
            return True
        self.gc.show_library() # to show what the question is about
        return self.editor.confirm_close()

    def close_editor(self):
        """
        Shows the library again. Returns False if the user wants to keep the changes.
        """
        if not self.confirm_close_editor():
            return False
        if self.editor is not None:
            self.uncover(self.editor.widget)
            self.editor = None
            self.treeview.grab_focus()
        return True

    # Contents

    def _is_outside(self, info):
        return not self.library.contains(info.path)

    def _get_info(self, path):
        try:
            stat = os.stat(path)
            state = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
            if path not in self._cache or self._cache[path][0] != state:
                self._cache[path] = (state, FileInfo(path))
            return self._cache[path][1]
        except OSError: # it was deleted
            self._cache.pop(path, None)
            return None

    @staticmethod
    def _show_time(time):
        return time.astimezone().strftime('%Y-%m-%d %H:%M:%S')

    def _get_group_title(self, name):
        if name is OUTSIDE:
            return _('Not saved in your library')
        return name or _('No executable')

    def reload(self):
        """
        Reads the library again. This keeps the selection and the position.
        """
        if self._is_editing: # this would end it
            self._needs_reload = True
            return
        self._needs_reload = False
        self._stop_waiting_for_edit()
        selected = self._get_selected()
        adjustment = self.treeview.get_vadjustment()
        position = adjustment.get_value()
        groups = {}
        for path in self._outside + self.library.list_files():
            info = self._get_info(path)
            if info is not None:
                groups.setdefault(self.library.get_group(path), []).append(info)
        self.model.clear()
        for name, infos in groups.items():
            parent = self.model.append(None, [(name,), self._get_group_title(name)] + [''] * 5 + [None])
            for info in infos:
                self.model.append(parent, [None, info.name, info.version, get_store_name(info.store),
                                           '' if info.cheats is None else str(info.cheats), info.note,
                                           self._show_time(info.updated), info])
        self.treeview.expand_all()
        if selected is not None:
            self._select(selected.path)
        GLib.idle_add(lambda: adjustment.set_value(position) and False)

    def _find(self, path):
        for group in self.model:
            for row in group.iterchildren():
                if row[COL_INFO].path == path:
                    return row
        return None

    def _select(self, path, scroll=False):
        row = self._find(path)
        if row is None:
            return
        self.treeview.get_selection().select_path(row.path)
        if scroll:
            # after reload() has restored the position
            GLib.idle_add(lambda: self._scroll_to(path) and False)

    def _scroll_to(self, path):
        row = self._find(path)
        if row is not None:
            self.treeview.scroll_to_cell(row.path, None, False, 0, 0)

    def _get_selected(self):
        model, iter = self.treeview.get_selection().get_selected()
        return model.get_value(iter, COL_INFO) if iter is not None else None

    # The process

    def _is_process_group(self, key):
        return key and key[0] is not OUTSIDE and key[0].lower() == self._process_group

    def _process_changed_cb(self):
        self._update_metadata_button()
        process = self.cheatlist.describe_process()
        group = self.library.get_group_name(process['name']).lower() if process else None
        if group != self._process_group:
            self._process_group = group
            self.treeview.queue_draw()
            self._scroll_to_process()

    def _scroll_to_process(self):
        if not self._process_group:
            return
        def scroll():
            for row in self.model:
                if self._is_process_group(row[COL_KEY]):
                    self.treeview.scroll_to_cell(row.path, None, True, 0, 0)
                    path = self.cheatlist.path
                    if path is not None and any(i[COL_INFO].path == path for i in row.iterchildren()):
                        self._scroll_to(path) # it may be far below the title of a large group
                    break
            return False
        # the rows have no positions before the panel is drawn
        GLib.timeout_add(150, scroll)

    # Changes of the cheat list

    def _file_changed_cb(self, path, is_saved):
        is_new = False
        if path is not None:
            is_new = self._find(path) is None
            if not self.library.contains(path) and path not in self._outside:
                self._outside.append(path)
        self.reload()
        if path is not None:
            if is_new or not is_saved:
                self._select(path, True)
            if is_saved:
                self._blink(path)

    def _blink(self, path):
        if self._blink_id is not None:
            GLib.source_remove(self._blink_id)
        self._blinking, self._blink_step = path, 0
        def step():
            self._blink_step += 1
            self.treeview.queue_draw()
            if self._blink_step < BLINK_STEPS:
                return True
            self._blinking = self._blink_id = None
            return False
        self._blink_id = GLib.timeout_add(BLINK_INTERVAL, step)
        self.treeview.queue_draw()

    # Editing. It does not start with the first click, since a double-click loads the file.

    def _stop_waiting_for_edit(self):
        if self._edit_id is not None:
            GLib.source_remove(self._edit_id)
            self._edit_id = None

    def _edit_selected(self, number):
        info = self._get_selected()
        row = self._find(info.path) if info is not None else None
        if row is None or (info.error and number != COL_NAME):
            return
        column, renderer = self._renderers[number]
        self._is_editing = True
        self._edited_path = info.path
        self.treeview.grab_focus()
        renderer.set_property('editable', True)
        self.treeview.set_cursor_on_cell(row.path, column, renderer, True)
        renderer.set_property('editable', False)

    def _stop_editing(self):
        self._is_editing = False
        self._store_combobox = None
        if self._needs_reload:
            GLib.idle_add(lambda: self.reload() and False)

    def _editing_canceled_cb(self, _renderer):
        self._stop_editing()

    def _store_editing_started_cb(self, _renderer, combobox, _path):
        # PyGObject would destroy it after this, since GTK has no reference to it yet
        self._store_combobox = combobox
        misc.combobox_open_for_editing(combobox, self.treeview)

    # text: None if nothing was chosen from a drop-down list
    def _edited_cb(self, _renderer, _tree_path, text, number):
        self._stop_editing()
        if text is None:
            return
        path = self._edited_path
        info = self._get_info(path)
        if info is None:
            self.reload()
            return
        is_loaded = path == self.cheatlist.path
        try:
            if number == COL_NAME:
                if text.strip() == info.name:
                    return
                new_path = self.library.rename(path, text)
                self._moved(path, new_path)
                if is_loaded:
                    self.cheatlist.file_moved(new_path)
                path = new_path
            else:
                name = {COL_VERSION: 'version', COL_STORE: 'store', COL_NOTE: 'note'}[number]
                if number == COL_STORE:
                    text = self._stores[text]
                if text.strip() == getattr(info, name):
                    return
                self._set_info(path, {name: text})
        except (OSError, TableError) as e:
            self._show_error(e)
        self.reload()
        self._select(path)

    # Raise OSError or TableError
    def _set_info(self, path, changes):
        self.library.set_info(path, **changes)
        if path == self.cheatlist.path:
            self.cheatlist.file_edited(FileInfo(path))

    def _moved(self, path, new_path):
        self._outside = [new_path if i == path else i for i in self._outside]

    def _show_error(self, error):
        self.cheatlist.show_error(_('Cannot change the file: %s') % (error,))

    # Actions

    def choose_file(self):
        """
        Lets the user choose a file to add
        """
        folder = os.path.dirname(self._outside[-1]) if self._outside else None
        path = self.cheatlist.run_file_chooser(_('Add file'), Gtk.FileChooserAction.OPEN, Gtk.STOCK_ADD, folder)
        if path:
            self.add_files([path])

    def add_files(self, paths):
        """
        Shows files in the panel without loading them
        """
        added = []
        errors = []
        for path in map(os.path.realpath, paths):
            try:
                error = FileInfo(path).error
            except OSError as e:
                error = str(e)
            if error:
                errors.append(_('Cannot open the file: %s') % (error,))
                continue
            added.append(path)
            if not self.library.contains(path) and path not in self._outside:
                self._outside.append(path)
        if added:
            was_visible = self.widget.get_visible()
            self.gc.show_library()
            self.cheatlist.close_lua_editor() # it would hide the files
            self.close_editor()
            self.reload()
            self._select(added[-1], True)
            if not was_visible: # after show() has scrolled to the process
                GLib.timeout_add(200, self._scroll_to, added[-1])
        if errors:
            self.cheatlist.show_error('\n'.join(errors))

    def _load_selected(self):
        self.cheatlist.load(self._get_selected().path)

    def _add_selected(self):
        self.cheatlist.add_file(self._get_selected().path)

    # executable: name of the program for the copy, None for the one in the file
    def _import(self, path, executable=None):
        try:
            new_path = self.library.import_file(path, executable)
        except (OSError, TableError) as e:
            self._show_error(e)
            return
        self._outside.remove(path)
        if path == self.cheatlist.path: # what is not saved yet goes to the copy
            self.cheatlist.file_moved(new_path)
            if executable is not None:
                self.cheatlist.file_edited(FileInfo(new_path))
        self.reload()
        self._select(new_path, True)
        self._blink(new_path)

    def _choose_executable(self):
        info = self._get_selected()
        process = self.cheatlist.describe_process()
        dialog = Gtk.Dialog(title=_('Set executable'), transient_for=self.gc.main_window, modal=True)
        dialog.add_button(_('_Cancel'), Gtk.ResponseType.CANCEL)
        dialog.add_button(_('_OK'), Gtk.ResponseType.OK)
        dialog.set_default_response(Gtk.ResponseType.OK)
        entry = Gtk.Entry(text=info.executable or (process['name'] if process else ''), activates_default=True,
                          hexpand=True, width_chars=30, placeholder_text=_('No executable'))
        button = Gtk.Button(label=_('Use currently attached process'), sensitive=process is not None,
                            halign=Gtk.Align.START)
        def use_process(_button):
            process = self.cheatlist.describe_process()
            if process is None: # it has exited while the dialog was open
                button.set_sensitive(False)
            else:
                entry.set_text(process['name'])
            entry.grab_focus() # so that Enter confirms the dialog
        button.connect('clicked', use_process)
        grid = Gtk.Grid(column_spacing=5, row_spacing=5, border_width=10)
        grid.attach(Gtk.Label(label=_('Executable:')), 0, 0, 1, 1)
        grid.attach(entry, 1, 0, 1, 1)
        grid.attach(button, 1, 1, 1, 1)
        grid.show_all()
        dialog.get_content_area().add(grid)
        entry.grab_focus() # this selects the text
        response = dialog.run()
        name = entry.get_text().strip()
        dialog.destroy()
        if response == Gtk.ResponseType.OK:
            self._set_executable(info.path, name)

    def _set_executable(self, path, name):
        try:
            new_path = self.library.set_executable(path, name)
        except (OSError, TableError) as e:
            self._show_error(e)
            self.reload()
            return
        if path == self.cheatlist.path:
            if new_path != path:
                self.cheatlist.file_moved(new_path)
            self.cheatlist.file_edited(FileInfo(new_path))
        self.reload()
        self._select(new_path, True)
        if new_path != path:
            self._blink(new_path)

    def _fill_metadata(self):
        path = self._get_selected().path
        process = self.cheatlist.describe_process()
        info = self._get_info(path) # it may have changed after the list was read
        if process is None or info is None or info.error:
            self.reload()
            return
        if info.executable and info.executable.lower() != process['name'].lower() and not self._ask(
                _('This file is for %s, but the selected process is %s. Do you want to use the version and the store '
                  'of the process?') % (info.executable, process['name'])):
            return
        detected = self.gc.detect_game_info()
        found = {name: text for name, text in detected._asdict().items() if text}
        if not found:
            self.cheatlist.show_message(_('The version and the store of this game could not be detected. You can '
                                          'enter them in the list.'))
            return
        changes = {name: text for name, text in found.items() if text != getattr(info, name)}
        if not changes:
            self.cheatlist.show_message(_('The file already has the detected version and store.'))
            return
        replaced = []
        for name, title, get_text in (('version', _('Version'), str), ('store', _('Store'), get_store_name)):
            if name in changes and getattr(info, name):
                replaced.append('%s: %s → %s' % (title, get_text(getattr(info, name)), get_text(changes[name])))
        if replaced and not self._ask(_('Do you want to replace what is already in the file?'), '\n'.join(replaced)):
            changes = {name: text for name, text in changes.items() if not getattr(info, name)}
            if not changes:
                return
        try:
            self._set_info(path, changes)
        except (OSError, TableError) as e:
            self._show_error(e)
            self.reload()
            return
        self.reload()
        self._blink(path)

    def _ask(self, text, details=''):
        dialog = Gtk.MessageDialog(transient_for=self.gc.main_window, modal=True, text=text,
                                   message_type=Gtk.MessageType.QUESTION, buttons=Gtk.ButtonsType.YES_NO)
        if details:
            dialog.format_secondary_text(details)
        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.YES

    def _duplicate(self):
        try:
            path = self.library.duplicate(self._get_selected().path)
        except OSError as e:
            self._show_error(e)
            return
        self.reload()
        self._select(path, True)

    def _copy_path(self):
        Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text(self._get_selected().path, -1)

    def _forget(self):
        self._outside.remove(self._get_selected().path)
        self.reload()

    def _delete(self):
        info = self._get_selected()
        dialog = Gtk.MessageDialog(transient_for=self.gc.main_window, modal=True,
                                   message_type=Gtk.MessageType.WARNING,
                                   text=_('Do you want to delete "%s"?') % (info.name,))
        dialog.format_secondary_text(_('This cannot be undone.'))
        dialog.add_button(_('_Cancel'), Gtk.ResponseType.CANCEL)
        dialog.add_button(_('_Delete'), Gtk.ResponseType.YES).get_style_context().add_class('destructive-action')
        dialog.set_default_response(Gtk.ResponseType.CANCEL)
        response = dialog.run()
        dialog.destroy()
        if response != Gtk.ResponseType.YES:
            return
        try:
            self.library.delete(info.path)
        except OSError as e:
            self._show_error(e)
        else:
            if info.path == self.cheatlist.path:
                self.cheatlist.file_moved(None)
        self.reload()

    def _export(self):
        info = self._get_selected()
        extension = os.path.splitext(info.path)[1]
        name = self.library.suggest_name(info.executable, info.version) if info.executable \
            else os.path.splitext(info.name)[0]
        home = misc.get_user_home()
        path = self.cheatlist.run_file_chooser(_('Export...'), Gtk.FileChooserAction.SAVE, Gtk.STOCK_SAVE,
                                               misc.get_download_folder(home) or home, name + extension)
        if path is None:
            return
        try:
            is_json = not is_table_file(info.path)
            new_extension = os.path.splitext(path)[1].lower()
            data = None
            if new_extension == ('.ct' if is_json else '.json'):
                data = self.cheatlist.convert_file(info.path, not is_json)
            self.library.export(info.path, path, data)
        except (OSError, TableError) as e:
            self.cheatlist.show_error(_('Cannot save the file: %s') % (e,))

    # Signals

    def _selection_changed_cb(self, *_args):
        info = self._get_selected()
        for button in (self.export_button, self.text_button):
            button.set_sensitive(info is not None)
        # the code of the loaded file is in the cheat list, see CheatList.edit_lua()
        self.lua_button.set_sensitive(info is not None and (not info.error or info.path == self.cheatlist.path))
        self._update_metadata_button()

    def _update_metadata_button(self):
        info = self._get_selected()
        self.metadata_button.set_sensitive(info is not None and not info.error and self.cheatlist.target is not None)

    def _row_activated_cb(self, _treeview, path, _column):
        self._stop_waiting_for_edit()
        info = self.model[path][COL_INFO]
        if info is not None:
            self.cheatlist.load(info.path)

    # Return the FileInfo and the column at a position, and the position in that column
    def _get_at(self, x, y):
        position = self.treeview.get_path_at_pos(int(x), int(y))
        if position is None:
            return None, None, 0
        return self.model[position[0]][COL_INFO], position[1], position[2]

    def _button_release_cb(self, _treeview, event):
        if event.button == 1:
            self._is_pressed = False
        return False

    def _button_press_cb(self, _treeview, event):
        self._stop_waiting_for_edit()
        if event.window != self.treeview.get_bin_window():
            return False
        if self.treeview.get_path_at_pos(int(event.x), int(event.y)) is None:
            self.treeview.grab_focus() # first, since this can select a row
        self.gc.deselect_on_empty_click(self.treeview, event)
        info, column, x = self._get_at(event.x, event.y)
        if event.button == 1:
            self._is_pressed = True
            self._pressed_path = info.path if info is not None else None
            if info is None: # groups cannot be dragged
                self.treeview.unset_rows_drag_source()
            else:
                self.treeview.enable_model_drag_source(Gdk.ModifierType.BUTTON1_MASK, [DRAG_TARGET],
                                                       Gdk.DragAction.MOVE)
        if info is None:
            return event.button == 3
        if event.button == 3:
            self._select(info.path)
            self.treeview.grab_focus()
            self._show_popup(event)
            return True
        if event.button != 1 or event.type != Gdk.EventType.BUTTON_PRESS:
            return False
        if column == self._name_column and self._is_outside(info):
            iter = self._find(info.path).iter
            column.cell_set_cell_data(self.model, iter, False, False)
            start, width = column.cell_get_position(self._import_renderer)
            if start <= x < start + width:
                self._import(info.path)
                return True
        selected = self._get_selected()
        if selected is not None and selected.path == info.path and self.treeview.is_focus():
            for number, (other, _renderer) in self._renderers.items():
                if other == column:
                    def edit():
                        self._edit_id = None
                        if not self._is_pressed: # it may become a drag
                            self._edit_selected(number)
                        return False
                    delay = Gtk.Settings.get_default().props.gtk_double_click_time + 50
                    self._edit_id = GLib.timeout_add(delay, edit)
                    break
        return False

    # Dragging a file to another group

    # Return the row of the group at a position if the dragged file can be moved there, or None
    def _get_drop_group(self, x, y):
        position = self.treeview.get_path_at_pos(*self.treeview.convert_widget_to_bin_window_coords(x, y))
        if position is None or self._pressed_path is None:
            return None
        group = self.model[position[0][0]]
        name = group[COL_KEY][0]
        return None if name is OUTSIDE or name == self.library.get_group(self._pressed_path) else group

    def _drag_begin_cb(self, _treeview, context):
        self._is_pressed = False # there is no signal for the release
        self._stop_waiting_for_edit()
        if self._pressed_path is not None:
            # the whole row would hide the group below it
            name = os.path.basename(self._pressed_path)
            # GTK would shorten it to the smallest width
            label = Gtk.Label(label=name if len(name) <= MAX_DRAG_NAME else name[:MAX_DRAG_NAME - 1] + '…', margin=6)
            label.show()
            Gtk.drag_set_icon_widget(context, label, -12, -12)

    def _drag_motion_cb(self, treeview, context, x, y, time):
        if Gtk.drag_get_source_widget(context) != treeview:
            return False
        self._drag_position = (x, y)
        if self._drag_scroll_id is None:
            self._drag_scroll_id = GLib.timeout_add(SCROLL_INTERVAL, self._scroll_while_dragging, context)
        self._update_drop_group()
        Gdk.drag_status(context, self._get_drop_action(), time)
        return True

    def _get_drop_action(self):
        return Gdk.DragAction(0) if self._drop_name is None else Gdk.DragAction.MOVE

    def _update_drop_group(self):
        group = self._get_drop_group(*self._drag_position)
        self._set_drop_name(group[COL_KEY][0] if group is not None else None)
        if not self._can_draw():
            self.treeview.set_drag_dest_row(group.path if group is not None else None,
                                            Gtk.TreeViewDropPosition.INTO_OR_AFTER)

    def _set_drop_name(self, name):
        if name != self._drop_name:
            self._drop_name = name
            self.treeview.queue_draw()

    def _get_titles_height(self):
        return self.treeview.convert_bin_window_to_widget_coords(0, 0)[1]

    def _draw_drop_box_cb(self, treeview, cr):
        if self._drop_name is None:
            return False
        group = next((row for row in self.model if row[COL_KEY][0] == self._drop_name), None)
        if group is None:
            return False
        first, last = [treeview.get_background_area(path, None)
                       for path in (group.path, [group, *group.iterchildren()][-1].path)]
        # all sides are shown, also if a part of the group is not visible
        titles_height = self._get_titles_height()
        top = max(first.y + titles_height, titles_height) + DROP_MARGIN
        bottom = min(last.y + last.height + titles_height, treeview.get_allocated_height()) - DROP_MARGIN
        left, right = DROP_MARGIN, treeview.get_allocated_width() - DROP_MARGIN
        radius = min(DROP_RADIUS, (bottom - top) / 2, (right - left) / 2)
        if radius <= 0:
            return False
        is_found, color = treeview.get_style_context().lookup_color('theme_selected_bg_color')
        if not is_found:
            color = DROP_COLOR
        cr.save()
        cr.new_path()
        for number, (x, y) in enumerate(((right - radius, top + radius), (right - radius, bottom - radius),
                                         (left + radius, bottom - radius), (left + radius, top + radius))):
            cr.arc(x, y, radius, (number - 1) * math.pi / 2, number * math.pi / 2)
        cr.close_path()
        cr.set_source_rgba(color.red, color.green, color.blue, DROP_OPACITY)
        cr.fill_preserve()
        cr.set_source_rgba(color.red, color.green, color.blue, 1)
        cr.set_line_width(DROP_LINE_WIDTH)
        cr.set_dash(DROP_DASHES)
        cr.stroke()
        cr.restore()
        return False

    def _scroll_while_dragging(self, context):
        adjustment = self.treeview.get_vadjustment()
        old_value = adjustment.get_value()
        y = self._drag_position[1]
        if y < self._get_titles_height() + SCROLL_MARGIN:
            adjustment.set_value(old_value - SCROLL_STEP)
        elif y > self.treeview.get_allocated_height() - SCROLL_MARGIN:
            adjustment.set_value(old_value + SCROLL_STEP)
        if adjustment.get_value() != old_value:
            # another group may be below the pointer now, and there is no signal without a movement
            old_action = self._get_drop_action()
            self._update_drop_group()
            if self._get_drop_action() != old_action:
                Gdk.drag_status(context, self._get_drop_action(), Gdk.CURRENT_TIME)
            self.treeview.queue_draw()
        return True

    def _stop_drag_scroll(self):
        if self._drag_scroll_id is not None:
            GLib.source_remove(self._drag_scroll_id)
            self._drag_scroll_id = None

    def _drag_leave_cb(self, treeview, _context, _time):
        self._stop_drag_scroll()
        self._set_drop_name(None)
        treeview.set_drag_dest_row(None, Gtk.TreeViewDropPosition.INTO_OR_AFTER)

    def _drag_end_cb(self, _treeview, _context):
        self._stop_drag_scroll()
        self._set_drop_name(None)
        self._pressed_path = None

    def _drag_drop_cb(self, treeview, context, x, y, time):
        if Gtk.drag_get_source_widget(context) != treeview:
            return False
        group = self._get_drop_group(x, y)
        path = self._pressed_path
        Gtk.drag_finish(context, group is not None, False, time)
        if group is not None:
            name = self._get_group_executable(group)
            # an error is shown in a dialog, which has to wait for the end of the drag
            move = self._set_executable if self.library.contains(path) else self._import
            GLib.idle_add(lambda: move(path, name) and False)
        return True

    # The name of a directory can differ from the one of its program
    def _get_group_executable(self, group):
        name = group[COL_KEY][0]
        for row in group.iterchildren():
            executable = row[COL_INFO].executable
            if name and self.library.get_group_name(executable) == name:
                return executable
        return name

    def has_focused_file(self):
        """
        Returns True if a file is selected and the list or the input of a cell has the focus
        """
        focus = self.gc.main_window.get_focus()
        return (self._get_selected() is not None and focus is not None
                and (focus == self.treeview or focus.is_ancestor(self.treeview)))

    def _key_press_cb(self, _treeview, event):
        self._stop_waiting_for_edit()
        # keys that the input of a cell does not use are passed on to the list
        if self._is_editing or self._get_selected() is None:
            return False
        key = Gdk.keyval_name(event.keyval)
        if key == 'F2':
            number = COL_NAME
            cursor_column = self.treeview.get_cursor()[1]
            for i, (column, _renderer) in self._renderers.items():
                if column == cursor_column:
                    number = i
            self._edit_selected(number)
            return True
        if key == 'Delete' and self.library.contains(self._get_selected().path):
            self._delete()
            return True
        return False

    def _box_key_press_cb(self, _box, event):
        modifiers = event.state & Gtk.accelerator_get_default_mod_mask()
        if event.keyval != Gdk.KEY_Escape or modifiers or self._is_editing:
            return False
        self._stop_waiting_for_edit()
        self.treeview.get_selection().unselect_all()
        return True

    def _popup_menu_cb(self, _treeview):
        if self._get_selected() is None:
            return False
        self._show_popup(None)
        return True

    def _show_popup(self, event):
        info = self._get_selected()
        is_outside = self._is_outside(info)
        for name in ('import', 'forget'):
            self._popup_items[name].set_visible(is_outside)
        for name in ('duplicate', 'delete'):
            self._popup_items[name].set_visible(not is_outside)
        for name in ('load', 'add', 'version', 'store', 'note', 'executable', 'import'):
            self._popup_items[name].set_sensitive(not info.error)
        self.popup.popup_at_pointer(event)

    def _query_tooltip_cb(self, _treeview, x, y, is_keyboard, tooltip):
        if is_keyboard:
            return False
        x, y = self.treeview.convert_widget_to_bin_window_coords(x, y)
        info, column, _x = self._get_at(x, y)
        if info is None:
            return False
        if info.error:
            text = info.error
        elif column == self._renderers[COL_NOTE][0]:
            text = info.note
        elif column == self._loaded_column:
            text = _('Open in the cheat list') if info.path == self.cheatlist.path else ''
        else:
            text = info.path if column == self._name_column else ''
        tooltip.set_text(text)
        return bool(text)
