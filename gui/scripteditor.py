"""
    Editors for the scripts and the Lua code of a cheat table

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

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gtk
from gi.repository import Gdk
from gi.repository import Pango

from target import TargetError

# looks like a key on a keyboard, in the colors of the theme
KEY_CSS = b'''
.keycap {
    font-family: monospace;
    font-size: 0.85em;
    padding: 1px 5px;
    border: 1px solid alpha(currentColor, 0.35);
    border-radius: 4px;
    background-color: alpha(currentColor, 0.08);
    box-shadow: inset 0 -1px alpha(currentColor, 0.35);
}
'''

TEMPLATES = (
    (lambda: _('Sections'), '''[ENABLE]


[DISABLE]

'''),
    (lambda: _('Code injection'), '''[ENABLE]
// finds the code to change, ?? stands for any byte
aobscanmodule(INJECT,game.exe,89 86 90 00 00 00 48 8B)
alloc(newmem,$1000,INJECT)
label(return)

newmem:
  // your code
  mov [rsi+90],eax // the original code
  jmp return

INJECT:
  jmp newmem
  nop 1 // fills the rest of the original code
return:
registersymbol(INJECT)

[DISABLE]
INJECT:
  db 89 86 90 00 00 00 // the original bytes

unregistersymbol(INJECT)
dealloc(newmem)
'''))


class UndoHistory():
    """
    Records the changes of a Gtk.TextBuffer, which has no undo in GTK 3
    """
    def __init__(self, buffer):
        self._buffer = buffer
        self._undo = []   # steps, each one is a list of changes (is_insert, offset, text)
        self._redo = []
        self._step = None # of the current user action
        self._depth = 0   # user actions can be nested
        self._is_replaying = False
        buffer.connect('insert-text', self._insert_text_cb)
        buffer.connect('delete-range', self._delete_range_cb)
        buffer.connect('begin-user-action', self._begin_cb)
        buffer.connect('end-user-action', self._end_cb)

    def _insert_text_cb(self, _buffer, iter, text, length):
        # the length is in bytes, and the text may be longer
        self._record(True, iter.get_offset(), text.encode()[:length].decode())

    def _delete_range_cb(self, buffer, start, end):
        self._record(False, min(start.get_offset(), end.get_offset()), buffer.get_text(start, end, True))

    def _begin_cb(self, _buffer):
        if self._depth == 0:
            self._step = []
        self._depth += 1

    def _end_cb(self, _buffer):
        self._depth -= 1
        if self._depth == 0:
            step, self._step = self._step, None
            self._add_step(step)

    def _record(self, *change):
        if self._is_replaying or not change[2]:
            return
        if self._step is None:
            self._add_step([change])
        else:
            self._step.append(change)

    def _add_step(self, step):
        if not step:
            return
        self._redo.clear()
        merged = self._merge(self._undo[-1], step) if self._undo else None
        if merged is None:
            self._undo.append(step)
        else:
            self._undo[-1] = merged

    # Typing or deleting single characters is one step for every word. Return None for other steps.
    @staticmethod
    def _merge(old, new):
        if len(old) != 1 or len(new) != 1 or len(new[0][2]) != 1:
            return None
        (old_is_insert, old_offset, old_text), (is_insert, offset, text) = old[0], new[0]
        if old_is_insert != is_insert or '\n' in old_text + text:
            return None
        if is_insert:
            if offset != old_offset + len(old_text) or (old_text[-1].isspace() and not text.isspace()):
                return None
            return [(True, old_offset, old_text + text)]
        if offset == old_offset - 1: # Backspace
            return [(False, offset, text + old_text)]
        if offset == old_offset:     # Delete
            return [(False, offset, old_text + text)]
        return None

    def undo(self):
        """
        Returns False if there is nothing to undo
        """
        if not self._undo:
            return False
        step = self._undo.pop()
        self._redo.append(step)
        self._replay([(not is_insert, offset, text) for is_insert, offset, text in reversed(step)])
        return True

    def redo(self):
        """
        Returns False if there is nothing to redo
        """
        if not self._redo:
            return False
        step = self._redo.pop()
        self._undo.append(step)
        self._replay(step)
        return True

    def _replay(self, changes):
        self._is_replaying = True
        try:
            for is_insert, offset, text in changes:
                start = self._buffer.get_iter_at_offset(offset)
                if is_insert:
                    self._buffer.insert(start, text)
                    offset += len(text)
                else:
                    self._buffer.delete(start, self._buffer.get_iter_at_offset(offset + len(text)))
                self._buffer.place_cursor(self._buffer.get_iter_at_offset(offset))
        finally:
            self._is_replaying = False


class TextEditor():
    """
    A text with line numbers, and a label for the result of the syntax check. Subclasses add the buttons.

    check: function that raises TargetError if the text it gets has an error, None to check nothing
    save: function that returns True if it saved the text
    """
    def __init__(self, text, check, save):
        self._check = check
        self._save = save

        self.view = Gtk.TextView(left_margin=5, accepts_tab=True)
        font = Pango.FontDescription('Monospace')
        self.view.override_font(font) # not all themes have a font for the property
        tabs = Pango.TabArray.new(1, True)
        tabs.set_tab(0, Pango.TabAlign.LEFT, 4 * self._get_char_width(font))
        self.view.set_tabs(tabs)
        self.buffer = self.view.get_buffer()
        self._set_text(text.replace('\r\n', '\n'))
        self._saved_text = self.get_text()
        self.history = UndoHistory(self.buffer)
        self.buffer.connect('changed', self._changed_cb)
        window = Gtk.ScrolledWindow(shadow_type=Gtk.ShadowType.IN)
        window.add(self.view)

        # the line numbers are a text of their own that scrolls with the other one
        self.numbers = Gtk.TextView(editable=False, cursor_visible=False, can_focus=False,
                                    opacity=0.6, left_margin=5, right_margin=5,
                                    justification=Gtk.Justification.RIGHT)
        self.numbers.override_font(font)
        numbers_window = Gtk.ScrolledWindow(vadjustment=window.get_vadjustment())
        numbers_window.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.EXTERNAL)
        numbers_window.add(self.numbers)
        self._line_count = 0
        self._update_numbers()

        self.text_box = Gtk.Box()
        self.text_box.pack_start(numbers_window, False, False, 0)
        self.text_box.pack_start(window, True, True, 0)
        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True, can_focus=False)
        self.bottom_bar = Gtk.Box(spacing=15)
        self.bottom_bar.pack_start(self.status, True, True, 0)
        self.bottom_bar.pack_end(self._make_key_hints(), False, False, 0)

    @staticmethod
    def _make_key_hints():
        css = Gtk.CssProvider()
        css.load_from_data(KEY_CSS)
        box = Gtk.Box(spacing=5, valign=Gtk.Align.START)
        for text, keys in ((_('Undo:'), 'CTRL+Z'), (_('Redo:'), 'CTRL+Y')):
            label = Gtk.Label(label=keys, margin_end=5)
            context = label.get_style_context()
            context.add_class('keycap')
            context.add_provider(css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
            box.pack_start(Gtk.Label(label=text), False, False, 0)
            box.pack_start(label, False, False, 0)
        return box

    def _get_char_width(self, font):
        layout = self.view.create_pango_layout('0')
        layout.set_font_description(font)
        return layout.get_pixel_size()[0]

    def get_text(self):
        return self.buffer.get_text(self.buffer.get_start_iter(), self.buffer.get_end_iter(), True)

    def _set_text(self, text):
        self.buffer.set_text(text)
        self.buffer.place_cursor(self.buffer.get_start_iter())

    def has_changes(self):
        return self.get_text() != self._saved_text

    def _update_numbers(self):
        count = self.buffer.get_line_count()
        if count != self._line_count:
            self._line_count = count
            self.numbers.get_buffer().set_text('\n'.join(str(i) for i in range(1, count + 1)))

    def _changed_cb(self, _buffer):
        self._update_numbers()
        self.status.set_text('')
        self._update_state()

    def _update_state(self):
        """
        Shows if there are changes
        """
        raise NotImplementedError

    def check_syntax(self):
        """
        Shows the first error and returns True if there is none
        """
        try:
            self._check(self.get_text())
        except TargetError as e:
            self.status.set_text(str(e))
            line = getattr(e, 'line', None)
            if line:
                start = self.buffer.get_iter_at_line(line - 1)
                # some versions of PyGObject return (is_valid, iter)
                start = start[1] if isinstance(start, tuple) else start
                end = start.copy()
                if not end.ends_line():
                    end.forward_to_line_end()
                self.buffer.select_range(start, end)
                self.view.scroll_to_iter(start, 0.1, False, 0, 0)
            self.view.grab_focus()
            return False
        self.status.set_text(_('No errors found.'))
        return True

    def save(self):
        """
        Returns True if the text was saved
        """
        if self._check is not None and not self.check_syntax() \
                and not self.ask(_('The text has an error. Do you want to save it anyway?'), self.status.get_text()):
            return False
        text = self.get_text()
        if not self._save(text):
            return False
        self._saved_text = text
        self._update_state()
        return True

    def handle_key(self, event):
        """
        Returns True if the key was a shortcut of the editor
        """
        modifiers = event.state & Gtk.accelerator_get_default_mod_mask()
        key = Gdk.keyval_to_lower(event.keyval)
        control, shift = Gdk.ModifierType.CONTROL_MASK, Gdk.ModifierType.SHIFT_MASK
        if modifiers == control and key == Gdk.KEY_z:
            replay = self.history.undo
        elif (modifiers == control | shift and key == Gdk.KEY_z) or (modifiers == control and key == Gdk.KEY_y):
            replay = self.history.redo
        else:
            return False
        if replay():
            self.view.scroll_mark_onscreen(self.buffer.get_insert())
        self.view.grab_focus()
        return True

    def confirm_close(self):
        """
        Returns True if there are no changes or if the user does not need them
        """
        return not self.has_changes() or self.ask(_('Close without saving the changes?'))

    def ask(self, text, details=''):
        """
        Returns True if the user answers the question with yes
        """
        dialog = Gtk.MessageDialog(transient_for=self.view.get_toplevel(), modal=True,
                                   message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.YES_NO, text=text)
        dialog.format_secondary_text(details)
        response = self._run_dialog(dialog)
        dialog.destroy()
        return response == Gtk.ResponseType.YES

    def _run_dialog(self, dialog):
        return dialog.run()


class ScriptEditor(TextEditor):
    """
    A window to edit a script, see TextEditor
    """
    def __init__(self, parent, title, text, check, save):
        super().__init__(text, check, save)
        self._title = title
        self.window = Gtk.Window(title=title, transient_for=parent, destroy_with_parent=True,
                                 type_hint=Gdk.WindowTypeHint.DIALOG)
        self.window.set_default_size(750, 550)

        buttons = Gtk.Box(spacing=5)
        menu = Gtk.Menu()
        for get_name, template in TEMPLATES:
            item = Gtk.MenuItem(label=get_name())
            item.connect('activate', lambda _item, template: self._insert(template), template)
            menu.append(item)
        menu.show_all()
        buttons.pack_start(Gtk.MenuButton(label=_('Insert template'), popup=menu), False, False, 0)
        button = Gtk.Button(label=_('Check syntax'))
        button.connect('clicked', lambda _button: self.check_syntax())
        buttons.pack_start(button, False, False, 0)
        button = Gtk.Button(label=_('_Save'), use_underline=True)
        button.connect('clicked', lambda _button: self.save())
        buttons.pack_end(button, False, False, 0)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5, border_width=5)
        box.pack_start(self.text_box, True, True, 0)
        box.pack_start(self.bottom_bar, False, False, 0)
        box.pack_start(buttons, False, False, 0)
        self.window.add(box)
        self.window.connect('key-press-event', self._key_press_event_cb)
        self.window.connect('delete-event', lambda *_args: not self.confirm_close())
        self.window.show_all()
        self.view.grab_focus()

    def _update_state(self):
        self.window.set_title(('*' if self.has_changes() else '') + self._title)

    def _insert(self, text):
        self.buffer.begin_user_action()
        self.buffer.delete_selection(True, True)
        self.buffer.insert_at_cursor(text)
        self.buffer.end_user_action()
        self.view.grab_focus()

    def _key_press_event_cb(self, _window, event):
        if self.handle_key(event):
            return True
        modifiers = event.state & Gtk.accelerator_get_default_mod_mask()
        if modifiers == Gdk.ModifierType.CONTROL_MASK and Gdk.keyval_to_lower(event.keyval) == Gdk.KEY_s:
            self.save()
            return True
        if modifiers == 0 and event.keyval == Gdk.KEY_Escape:
            self.window.close()
            return True
        return False


class PanelEditor(TextEditor):
    """
    A widget to edit a text in place of the cheat library, see TextEditor. It only has a button
    for the syntax check if there is a function for it.

    run_dialog: function that runs a dialog and returns its response
    close: function that is called when the user wants to close it
    title: text to show above the editor
    """
    def __init__(self, text, check, save, run_dialog, close, title=''):
        super().__init__(text, check, save)
        self._run_dialog = run_dialog
        self._close = close

        bar = Gtk.Box(spacing=5)
        def make_button(text, icon, function):
            button = Gtk.Button(label=text, always_show_image=True,
                                image=Gtk.Image.new_from_icon_name(icon, Gtk.IconSize.BUTTON))
            button.connect('clicked', lambda _button: function())
            return button
        if check is not None:
            bar.pack_start(make_button(_('Check syntax'), 'tools-check-spelling-symbolic', self.check_syntax),
                           False, False, 0)
        bar.pack_start(Gtk.Label(label=title, xalign=0, margin_start=5, ellipsize=Pango.EllipsizeMode.MIDDLE,
                                 tooltip_text=title), True, True, 0)
        button = Gtk.Button.new_from_icon_name('window-close-symbolic', Gtk.IconSize.BUTTON)
        button.set_relief(Gtk.ReliefStyle.NONE)
        button.set_tooltip_text(_('Back to the cheat library (Escape)'))
        button.connect('clicked', lambda _button: self._close())
        bar.pack_end(button, False, False, 0)
        self.save_button = make_button(_('Save changes'), 'document-save-symbolic', self.save)
        bar.pack_end(self.save_button, False, False, 0)
        self.reset_button = make_button(_('Reset changes'), 'document-revert-symbolic', self.reset)
        bar.pack_end(self.reset_button, False, False, 0)

        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5, border_width=5)
        self.widget.pack_start(bar, False, False, 0)
        self.widget.pack_start(self.text_box, True, True, 0)
        self.widget.pack_start(self.bottom_bar, False, False, 0)
        self.widget.show_all()
        self._update_state()

    def _update_state(self):
        has_changes = self.has_changes()
        self.save_button.set_sensitive(has_changes)
        self.reset_button.set_sensitive(has_changes)

    def reset(self):
        """
        Goes back to the text that was saved last
        """
        if self.has_changes():
            self.buffer.begin_user_action() # to undo it in one step
            self._set_text(self._saved_text)
            self.buffer.end_user_action()
        self.view.grab_focus()

    def handle_key(self, event):
        if super().handle_key(event):
            return True
        modifiers = event.state & Gtk.accelerator_get_default_mod_mask()
        if modifiers == Gdk.ModifierType.CONTROL_MASK and Gdk.keyval_to_lower(event.keyval) == Gdk.KEY_s:
            if not self.has_changes():
                return False # the main window saves the cheat list
            self.save()
            return True
        if modifiers == 0 and event.keyval == Gdk.KEY_Escape:
            self._close()
            return True
        return False
