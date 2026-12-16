#!/usr/bin/python3
"""Turns the scheduled jobs on and off. The templates are in jobs/; nothing here runs until you load it.

    jobs.py load             the five jobs: sweep, watch, backup, archive, wake
    jobs.py load awake       keep the Mac awake while it is plugged in
    jobs.py check            one line for each of the five
    jobs.py check awake
    jobs.py unload [NAME]    turn them off (awake too, when you name it)
    jobs.py render DIR       write the finished job files to DIR and load nothing

A job file holds no password or key. If a script of yours needs one, it reads it from the Mac's Keychain.
"""
import os
import subprocess
import sys

import common
from common import kitconf

FIVE = ('sweep', 'watch', 'backup', 'archive', 'wake')
AGENTS = os.path.expanduser('~/Library/LaunchAgents')
DOMAIN = 'gui/%d' % os.getuid()


def label(n):
    return 'local.kit.' + n


def render(n, folder):
    with open(os.path.join(kitconf.ROOT, 'jobs', n + '.plist'), encoding='utf-8') as f:
        text = f.read()
    from xml.sax.saxutils import escape
    text = text.replace('{{KIT}}', escape(kitconf.ROOT)).replace('{{LOGS}}', escape(os.path.join(kitconf.STATE, 'logs')))
    p = os.path.join(folder, label(n) + '.plist')
    with open(p, 'w', encoding='utf-8') as f:
        f.write(text)
    r = subprocess.run(['/usr/bin/plutil', '-lint', p], capture_output=True, text=True)
    if r.returncode:
        raise SystemExit('%s is not a good job file: %s' % (n, r.stdout.strip()))
    return p


def launchctl(*a):
    return subprocess.run(['/bin/launchctl'] + list(a), capture_output=True, text=True)


def check(names):
    bad = 0
    for n in names:
        r = launchctl('print', DOMAIN + '/' + label(n))
        if r.returncode:
            bad += 1
            print('%s: off' % n)
            continue
        code = next((l.split('=')[1].strip() for l in r.stdout.splitlines() if 'last exit code' in l), '')
        print('%s: on' % n + ('' if code in ('', '0', '(never exited)') else ', but its last run failed (%s); see notes/state/logs/%s.log' % (code, n)))
    return 1 if bad else 0


def main(argv):
    cmd, rest = (argv[0] if argv else ''), argv[1:]
    if cmd == 'render' and len(rest) == 1:
        os.makedirs(rest[0], exist_ok=True)
        for n in FIVE + ('awake',):
            print(os.path.basename(render(n, rest[0])) + ': ok')
        return 0
    if cmd not in ('load', 'check', 'unload') or any(n not in FIVE + ('awake',) for n in rest):
        print(__doc__)
        return 2
    names = rest or FIVE
    if cmd == 'check':
        return check(names)
    os.makedirs(os.path.join(kitconf.STATE, 'logs'), exist_ok=True)
    os.makedirs(AGENTS, exist_ok=True)
    for n in names:
        launchctl('bootout', DOMAIN + '/' + label(n))
        if cmd == 'unload':
            p = os.path.join(AGENTS, label(n) + '.plist')
            if os.path.exists(p):
                os.unlink(p)
            continue
        if n == 'watch':
            common.save_state('watch.json', {})
        p = render(n, AGENTS)
        for _ in range(5):   # right after a bootout the old job can still be leaving
            r = launchctl('bootstrap', DOMAIN, p)
            if not r.returncode:
                break
            __import__('time').sleep(1)
        else:
            raise SystemExit('%s did not load: %s' % (n, r.stderr.strip()))
    return check(names) if cmd == 'load' else print('off: ' + ', '.join(names)) or 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
