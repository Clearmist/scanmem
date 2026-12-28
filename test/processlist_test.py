#!/usr/bin/env python3
"""
    Test how gui/processlist.py finds a program that was started again
"""

import builtins
import os
import shutil
import subprocess
import sys
import tempfile
import time

builtins._ = lambda text: text
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..')
sys.path.insert(0, os.path.join(SRC, 'gui'))

try:
    import processlist
except (ImportError, ValueError) as e:
    print('SKIPPED: %s' % (e,))
    sys.exit(77)

errors = 0

def check(name, condition, info=''):
    global errors
    if not condition:
        errors += 1
        print('FAILED: %s %s' % (name, info))

processes = []

def start(*argv):
    process = subprocess.Popen(argv)
    processes.append(process)
    time.sleep(0.1) # start times only have a resolution of 10 ms
    return process.pid

def stop(pid):
    for process in processes:
        if process.pid == pid:
            process.kill()
            process.wait()

with tempfile.TemporaryDirectory() as directory:
    game = os.path.join(directory, 'game (1) x')
    shutil.copy(shutil.which('sleep'), game)
    scripts = [os.path.join(directory, name) for name in ('a.py', 'b.py')]
    for script in scripts:
        with open(script, 'w') as f:
            f.write('import time\ntime.sleep(60)\n')
    try:
        # the name has spaces and parentheses, which are also in /proc/PID/stat
        first = start(game, '60')
        now = processlist.get_current_time()
        start_time = processlist.read_start_time(first)
        check('start time', start_time is not None and 0 <= now - start_time < 1000, (start_time, now))
        old = processlist.Process(first)
        check('file name', old.get_file_name() == 'game (1) x', old.get_file_name())
        check('only the old one', processlist.find_restarted_process(old, now) is None)
        stop(first)
        check('exited', processlist.read_start_time(first) is None)
        second = start(game, '61')
        check('restarted', processlist.find_restarted_process(old, now) == second)
        check('find by name', processlist.find_process('game (1) x') == second)

        # another script of the same interpreter is another program
        first = start(sys.executable, scripts[0])
        now = processlist.get_current_time()
        old = processlist.Process(first)
        stop(first)
        start(sys.executable, scripts[1])
        check('other script', processlist.find_restarted_process(old, now) is None)
        second = start(sys.executable, scripts[0])
        check('same script', processlist.find_restarted_process(old, now) == second)
    finally:
        for process in processes:
            stop(process.pid)

print('%d errors' % (errors,))
sys.exit(errors != 0)
