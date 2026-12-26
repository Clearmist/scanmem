"""
    Window to edit the scripts and the Lua code of a cheat table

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


class ScriptEditor():
    """
    check: function that raises TargetError if the text it gets has an error
    save: function that returns True if it saved the text
    """
    def __init__(self, parent, title, text, check, save, is_lua):
        self._check = check
        self._save = save
        self._title = title
        self.window = Gtk.Window(title=title, transient_for=parent, destroy_with_parent=True,
                                 type_hint=Gdk.WindowTypeHint.DIALOG)
        self.window.set_default_size(750, 550)

        self.view = Gtk.TextView(left_margin=5, accepts_tab=True)
        font = Pango.FontDescription('Monospace')
        self.view.override_font(font) # not all themes have a font for the property
        tabs = Pango.TabArray.new(1, True)
        tabs.set_tab(0, Pango.TabAlign.LEFT, 4 * self._get_char_width(font))
        self.view.set_tabs(tabs)
        self.buffer = self.view.get_buffer()
        self.buffer.set_text(text.replace('\r\n', '\n'))
        self.buffer.place_cursor(self.buffer.get_start_iter())
        self.buffer.set_modified(False)
        self.buffer.connect('changed', self._changed_cb)
        self.buffer.connect('modified-changed', self._modified_changed_cb)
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

        text_box = Gtk.Box()
        text_box.pack_start(numbers_window, False, False, 0)
        text_box.pack_start(window, True, True, 0)

        self.status = Gtk.Label(xalign=0, wrap=True, selectable=True, can_focus=False)
        buttons = Gtk.Box(spacing=5)
        if not is_lua:
            menu = Gtk.Menu()
            for get_name, template in TEMPLATES:
                item = Gtk.MenuItem(label=get_name())
                item.connect('activate', lambda _item, template: self._insert(template), template)
                menu.append(item)
            menu.show_all()
            menu_button = Gtk.MenuButton(label=_('Insert template'), popup=menu)
            buttons.pack_start(menu_button, False, False, 0)
        for text, function in ((_('Check syntax'), self.check_syntax), (_('_Save'), self.save)):
            button = Gtk.Button(label=text, use_underline=True)
            button.connect('clicked', lambda _button, function: function(), function)
            if function == self.save:
                buttons.pack_end(button, False, False, 0)
            else:
                buttons.pack_start(button, False, False, 0)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5, border_width=5)
        box.pack_start(text_box, True, True, 0)
        box.pack_start(self.status, False, False, 0)
        box.pack_start(buttons, False, False, 0)
        self.window.add(box)
        self.window.connect('key-press-event', self._key_press_event_cb)
        self.window.connect('delete-event', self._delete_event_cb)
        self.window.show_all()
        self.view.grab_focus()

    def _get_char_width(self, font):
        layout = self.view.create_pango_layout('0')
        layout.set_font_description(font)
        return layout.get_pixel_size()[0]

    def get_text(self):
        return self.buffer.get_text(self.buffer.get_start_iter(), self.buffer.get_end_iter(), True)

    def _update_numbers(self):
        count = self.buffer.get_line_count()
        if count != self._line_count:
            self._line_count = count
            self.numbers.get_buffer().set_text('\n'.join(str(i) for i in range(1, count + 1)))

    def _changed_cb(self, _buffer):
        self._update_numbers()
        self.status.set_text('')

    def _modified_changed_cb(self, buffer):
        self.window.set_title(('*' if buffer.get_modified() else '') + self._title)

    def _insert(self, text):
        self.buffer.begin_user_action()
        self.buffer.delete_selection(True, True)
        self.buffer.insert_at_cursor(text)
        self.buffer.end_user_action()
        self.view.grab_focus()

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
        if not self.check_syntax() and not self._ask(_('The text has an error. Do you want to save it anyway?'),
                                                     self.status.get_text()):
            return False
        if not self._save(self.get_text()):
            return False
        self.buffer.set_modified(False)
        return True

    def _ask(self, text, details=''):
        dialog = Gtk.MessageDialog(transient_for=self.window, modal=True, message_type=Gtk.MessageType.QUESTION,
                                   buttons=Gtk.ButtonsType.YES_NO, text=text)
        dialog.format_secondary_text(details)
        response = dialog.run()
        dialog.destroy()
        return response == Gtk.ResponseType.YES

    def _key_press_event_cb(self, _window, event):
        modifiers = event.state & Gtk.accelerator_get_default_mod_mask()
        if modifiers == Gdk.ModifierType.CONTROL_MASK and Gdk.keyval_to_lower(event.keyval) == Gdk.KEY_s:
            self.save()
            return True
        if modifiers == 0 and event.keyval == Gdk.KEY_Escape:
            self.window.close()
            return True
        return False

    def _delete_event_cb(self, _window, _event):
        return self.buffer.get_modified() and not self._ask(_('Close without saving the changes?'))
