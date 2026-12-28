#!/bin/bash
#
# Build the working tree and run GameConqueror from it without installing.
# This also updates the translations in po/ with the current strings.
# Any arguments are passed on to GameConqueror, e.g.: scripts/dev.sh <pid>
#
# To run GameConqueror as root, use scripts/dev-root.sh.
#
# Everything that happens in the window is logged to a new file in
# ~/.local/share/gameconqueror/debug/, see scripts/devlog.py. This includes the
# names of processes and what is entered. The newest 20 files are kept.

set -e

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)

# Build in a subshell so that GameConqueror starts in the caller's directory
(
    cd "$ROOT"
    if [ ! -f Makefile ] || [ ! -f gui/consts.py ]; then
        [ -x configure ] || ./autogen.sh
        ./configure --prefix=/usr --enable-gui
    fi
    scripts/regenerate-translations.sh
    make -s -j"$(nproc)"
    # only `make install` updates this one by itself
    make -s -C gui consts.py
    # gettext needs the directory layout of an installation
    make -s -C po install-data localedir="$ROOT/.libs/locale" > /dev/null
)

# Create the file here, so that it belongs to the user even if root writes to it
log_dir=${XDG_DATA_HOME:-$HOME/.local/share}/gameconqueror/debug
mkdir -p "$log_dir"
log=$log_dir/$(date +%Y-%m-%d_%H-%M-%S).log
{
    echo "commit: $(git -C "$ROOT" describe --always --dirty 2>/dev/null || echo unknown)"
    echo "as root: ${DEV_AS_ROOT:-0}, ptrace_scope: $(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null)"
    echo "arguments: $*"
} > "$log"
ln -sfn "$(basename "$log")" "$log_dir/latest.log"
find "$log_dir" -maxdepth 1 -type f -name '????-??-??_??-??-??.log' | sort -r | tail -n +21 |
    while IFS= read -r old; do rm -f -- "$old"; done
echo "Logging to $log"

if [ -n "$DEV_AS_ROOT" ]; then
    # pkexec clears the environment so pass on what is needed to open a window.
    # -B keeps root from writing __pycache__ files into the source tree.
    run=(pkexec env)
    [ -z "$DISPLAY" ] || run+=("DISPLAY=$DISPLAY")
    [ -z "$XAUTHORITY" ] || run+=("XAUTHORITY=$XAUTHORITY")
    run+=(python3 -B)
else
    run=(python3)
    scope=$(cat /proc/sys/kernel/yama/ptrace_scope 2>/dev/null || echo 0)
    if [ "$scope" != 0 ] && [ "$(id -u)" != 0 ]; then
        echo "warning: ptrace_scope is $scope, attaching to most processes will fail." >&2
        echo "Use scripts/dev-root.sh to run as root instead." >&2
    fi
fi

# consts.py holds the installed paths. Override them in memory only so that a
# later `make install` does not ship a path into this source tree.
# Messages of libscanmem and GTK go to stderr. stdout is not redirected, because
# libscanmem uses it to return data.
exec "${run[@]}" - "$ROOT" "$log" "$@" 2> >(tee -a "$log" >&2) <<'PY'
import os
import runpy
import sys

root = sys.argv.pop(1)
log = sys.argv.pop(1)
gui = os.path.join(root, 'gui')
sys.path[:0] = [gui, os.path.join(root, 'scripts')]

import consts
consts.LIBDIR = os.path.join(root, '.libs')
consts.LOCALEDIR = os.path.join(root, '.libs', 'locale')

import devlog
devlog.start(log)

runpy.run_path(os.path.join(gui, 'GameConqueror.py'), run_name='__main__')
PY
