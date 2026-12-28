"""
    The window that helps to find an address that is still valid after a restart of the game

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

import logging
import threading

import gi
gi.require_version('Gtk', '3.0')
from gi.repository import Gdk
from gi.repository import GLib
from gi.repository import Gtk

import pointerfinder

log = logging.getLogger(__name__) # only shown by scripts/dev.sh

UPDATE_INTERVAL = 200 # in milliseconds
MAX_SHOWN = 10        # candidates in the details
TEXT_WIDTH = 55       # in characters

SEARCH, RESTART, VALUE, DONE, FAILED = range(5)


class PointerWindow():
    """
    gc: the GameConqueror
    entry: an entry of the cheat list with a plain address
    is_thorough: do not try a quick search first
    on_closed: function that is called when the window was closed. The argument is True if the user
               starts over, and the next search should be thorough.
    """
    def __init__(self, gc, entry, is_thorough, on_closed):
        self._gc = gc
        self._list = gc.cheatlist
        self._entry = entry
        self._on_closed = on_closed
        self._expression = entry.address, list(entry.offsets) # what this window expects it to have
        self._address = entry.current_address
        self._process = gc.process       # None if its description could not be read
        self._process_name = gc.process_name
        self._instance = self._get_instance()
        self._candidates = []
        self._search = None
        self._thread = None
        self._was_thorough = False # the search that found the candidates
        self._starts_over = False
        self._is_closed = False
        log.debug('opened for %r at %X, type %s, value %s', entry.description, self._address or 0,
                  entry.typestr, entry.value)
        self._init_window()
        self._timer = GLib.timeout_add(UPDATE_INTERVAL, self._update)
        self._start_search(is_thorough)

    # Widgets

    def _init_window(self):
        self.window = Gtk.Window(title=_('Find permanent address: %s') % (self._entry.description,),
                                 transient_for=self._gc.main_window, destroy_with_parent=True,
                                 window_position=Gtk.WindowPosition.CENTER_ON_PARENT,
                                 type_hint=Gdk.WindowTypeHint.DIALOG, resizable=False)
        self._steps = []
        steps = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        for text in (_('1. Search'), _('2. Restart the game'), _('3. Confirm the value')):
            row = Gtk.Box(spacing=8)
            icon = Gtk.Image()
            icon.set_pixel_size(16)
            icon.set_size_request(16, 16)
            label = Gtk.Label(label=text, xalign=0)
            row.pack_start(icon, False, False, 0)
            row.pack_start(label, False, False, 0)
            steps.pack_start(row, False, False, 0)
            self._steps.append((icon, label, text))

        self._text = Gtk.Label(xalign=0, wrap=True, width_chars=TEXT_WIDTH, max_width_chars=TEXT_WIDTH)
        self._progress = Gtk.ProgressBar()
        self._input = Gtk.Entry(hexpand=True)
        self._input.connect('activate', lambda _input: self._check())
        self._input.connect('changed', lambda _input: self._update_check_button())
        self._check_button = Gtk.Button(label=_('Check'))
        self._check_button.connect('clicked', lambda _button: self._check())
        self._input_row = Gtk.Box(spacing=5)
        self._input_row.pack_start(self._input, True, True, 0)
        self._input_row.pack_start(self._check_button, False, False, 0)
        self._hint = Gtk.Label(xalign=0, wrap=True, width_chars=TEXT_WIDTH, max_width_chars=TEXT_WIDTH)

        self._details = Gtk.Expander(label=_('Details'))
        self._details_text = Gtk.Label(xalign=0, selectable=True, can_focus=False)
        window = Gtk.ScrolledWindow()
        window.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.NEVER)
        window.add(self._details_text)
        self._details.add(window)

        buttons = Gtk.Box(spacing=5, halign=Gtk.Align.END)
        self._buttons = {}
        for name, text, function in (
                ('thorough', _('Search more thoroughly'), self._search_thoroughly),
                ('restart', _('Start over'), self._start_over),
                ('skip', _('Skip the check'), self._skip),
                ('cancel', _('Cancel'), self.close),
                ('close', _('Close'), self.close)):
            button = Gtk.Button(label=text)
            button.connect('clicked', lambda _button, function: function(), function)
            buttons.pack_start(button, False, False, 0)
            self._buttons[name] = button

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, border_width=12)
        for widget in (steps, Gtk.Separator(), self._text, self._progress, self._input_row, self._hint,
                       self._details, buttons):
            box.pack_start(widget, False, False, 0)
        box.show_all()
        self.window.add(box)
        self.window.connect('key-press-event', self._key_press_event_cb)
        self.window.connect('destroy', self._destroy_cb)

    # show a step of the assistant
    def _show(self, state, text, hint='', buttons=('close',)):
        self._state = state
        log.debug('step %s: %s', ('SEARCH', 'RESTART', 'VALUE', 'DONE', 'FAILED')[state], text)
        # the search is the step that failed
        current = {DONE: 3, FAILED: 0}.get(state, state)
        for i, (icon, label, title) in enumerate(self._steps):
            name = 'object-select-symbolic' if i < current else 'go-next-symbolic' if i == current else None
            if i == current and state == FAILED:
                name = 'dialog-warning-symbolic'
            if name is None:
                icon.clear()
            else:
                icon.set_from_icon_name(name, Gtk.IconSize.MENU)
            label.set_markup('<b>%s</b>' % (GLib.markup_escape_text(title),) if i == current
                             else GLib.markup_escape_text(title))
            label.set_sensitive(i <= current)
        self._text.set_text(text)
        self._set_hint(hint)
        self._progress.set_visible(state == SEARCH)
        self._input_row.set_visible(state == VALUE)
        self._show_buttons(buttons)
        self._update_details()
        self.window.show()

    def _set_hint(self, text):
        self._hint.set_text(text)
        self._hint.set_visible(bool(text))

    def _show_buttons(self, names):
        for name, button in self._buttons.items():
            button.set_visible(name in names)

    def _update_details(self):
        self._details.set_visible(bool(self._candidates))
        lines = [_('Pointers that lead to the value: %d') % (len(self._candidates),)]
        lines += [candidate.format() for candidate in self._candidates[:MAX_SHOWN]]
        if len(self._candidates) > MAX_SHOWN:
            lines.append('...')
        self._details_text.set_text('\n'.join(lines))

    def _update_check_button(self):
        self._check_button.set_sensitive(
            pointerfinder.is_valid_input(self._entry.typestr, self._input.get_text()))

    def _key_press_event_cb(self, _window, event):
        if event.keyval == Gdk.KEY_Escape:
            self.close()
            return True
        return False

    def present(self):
        self.window.present()

    def close(self):
        """
        Closes the window. The entry keeps its old address unless a permanent one was confirmed.
        """
        if not self._is_closed:
            self.window.destroy()

    # the main window can destroy this one too
    def _destroy_cb(self, _window):
        self._is_closed = True
        GLib.source_remove(self._timer)
        self._stop_search()
        self._on_closed(self._starts_over)

    # The user does not want to find out if the best candidate is right
    def _skip(self):
        self._use_best()
        self.close()

    # The address that the user found is not valid anymore, so a new scan is needed
    def _start_over(self):
        text = self._input.get_text()
        self._starts_over = True
        self.close()
        self._gc.value_input.set_text(text)
        self._gc.main_window.present()
        self._gc.focus_value_input()

    def _search_thoroughly(self):
        if self._state == VALUE: # the game was restarted
            self._start_over()
        else:
            self._start_search(True)

    # The process

    # Return something that is different after each start of a program, or None if there is no process
    def _get_instance(self):
        return (self._gc.pid, self._gc.process_start_time) if self._gc.pid else None

    def _is_same_program(self):
        process = self._gc.process
        if self._process is None or process is None:
            return self._gc.process_name == self._process_name
        return self._gc.process_name == self._process_name and process.is_same_program(self._process)

    # Called periodically
    def _update(self):
        # the entry was removed, or the user changed its address
        if not self._list.has_entry(self._entry) or (
                self._state != FAILED and (self._entry.address, self._entry.offsets) != self._expression):
            self.close()
            return False
        instance = self._get_instance()
        if self._state == SEARCH:
            self._progress.set_fraction(self._search.get_progress())
            if instance != self._instance:
                self._stop_search()
                self._show_exited()
        elif self._state == RESTART:
            if instance is None:
                self._attach()
            elif instance != self._instance and self._is_same_program():
                self._instance = instance
                self._ask_for_value()
        elif self._state == VALUE and instance != self._instance:
            self._ask_for_restart()
        return True

    # select the game after it was started again
    def _attach(self):
        pid = self._gc.restarted_pid
        if pid is None or self._gc.is_scanning or self._list.has_dialog or not self._gc.has_exited \
                or self._gc.process_name != self._process_name:
            return
        self._gc.attach_to_restarted_process()

    # Step 1

    def _start_search(self, is_thorough):
        if self._get_instance() != self._instance:
            self._show_exited()
            return
        self._search = pointerfinder.Search(self._gc.backend, self._gc.pid, self._address, is_thorough)
        self._progress.set_fraction(0)
        self._show(SEARCH, _('Searching for an address of "%s" that stays valid after a restart. '
                             'The game can keep running.') % (self._entry.description,), buttons=('cancel',))
        self._thread = threading.Thread(target=self._run_search, args=(self._search,))
        self._thread.start()

    # runs in the worker thread
    def _run_search(self, search):
        result, candidates = search.run()
        GLib.idle_add(self._search_finished, search, result, candidates)

    def _stop_search(self):
        if self._thread is not None:
            self._search.stop()
            self._thread.join()
            self._search = self._thread = None

    def _search_finished(self, search, result, candidates):
        if self._is_closed or search is not self._search:
            return False
        self._stop_search()
        if self._get_instance() != self._instance or result == pointerfinder.STOPPED:
            self._show_exited()
        elif result != pointerfinder.OK:
            self._show(FAILED, pointerfinder.MESSAGES[result]())
        elif not self._list.has_entry(self._entry):
            self.close()
        elif candidates:
            self._candidates = candidates
            self._was_thorough = search.is_thorough
            self._ask_for_restart()
        elif search.is_thorough:
            self._show(FAILED, _('No permanent address was found.'),
                       _('The game may have moved the value during the search. Check that the value in the cheat list '
                         'is still right, then try again. If your scan found several addresses, also try the others.'))
        else:
            self._show(FAILED, _('No permanent address was found.'),
                       _('A thorough search can find more, but it takes longer.'), ('thorough', 'close'))
        return False

    def _show_exited(self):
        self._show(FAILED, _('The game has exited, so the search was stopped.'),
                   _('Start the game again, find the value with a new scan and repeat the search.'))

    # The address of the entry

    # The list shows this as a permanent address, so do not use one that may be wrong without asking
    def _use_best(self):
        self._expression = self._candidates[0].base, self._candidates[0].get_offsets()
        self._list.set_expression(self._entry, *self._expression)
        log.debug('uses %s', self._candidates[0].format())

    # Step 2

    def _ask_for_restart(self):
        self._show(RESTART, _('Close the game, start it again and load your save. This window continues by itself.'),
                   _('This is needed to find out which of the addresses are really permanent. '
                     'The scan results will be cleared.'), ('skip', 'cancel'))

    # Step 3

    def _ask_for_value(self):
        self._input.set_text('')
        self._show(VALUE, _('What is the value of "%s" in the game now?') % (self._entry.description,),
                   _('Load your save first if you have not done that yet.'), ('skip', 'cancel'))
        self._update_check_button()
        self._input.grab_focus()
        self.window.present()

    def _check(self):
        text = self._input.get_text()
        target = self._list.target
        if self._state != VALUE or target is None or not self._check_button.get_sensitive():
            return
        target.refresh() # the libraries may have been loaded meanwhile
        def is_match(address):
            value = self._list.read_value(self._entry, address)
            log.debug('at %X: %s', address, value)
            return pointerfinder.is_same_value(self._entry.typestr, text, value)
        log.debug('checks for the value %r', text)
        matches, address_count = pointerfinder.check_candidates(target, self._candidates, is_match)
        if not matches:
            # the best candidate is wrong too, so there is no button to skip the check
            if self._was_thorough:
                self._set_hint(_('None of the addresses has this value. Is your save loaded, and is the value right? '
                                 'Then try again. If this does not help, start over with a new scan for the value.'))
                self._show_buttons(('restart', 'cancel'))
            else:
                self._set_hint(_('None of the addresses has this value. Is your save loaded, and is the value right? '
                                 'Then try again. If this does not help, search more thoroughly. This needs a new '
                                 'scan for the value.'))
                self._show_buttons(('thorough', 'cancel'))
            self._input.grab_focus()
            return
        self._candidates = matches
        if address_count > 1:
            self._input.set_text('')
            self._show(VALUE, _('Several addresses have this value. Change the value in the game, '
                                'then enter the new one.'), buttons=('skip', 'cancel'))
            self._input.grab_focus()
            return
        self._use_best()
        self._show(DONE, _('Done. "%s" will be found again after a restart.') % (self._entry.description,),
                   _('Do not forget to save the cheat list.'))
