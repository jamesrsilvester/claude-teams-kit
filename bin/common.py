"""What the kit's scripts share: the settings, small state files, and the files teams hand each other."""
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kitconf  # noqa: E402

PY = '/usr/bin/python3'
WQ = os.path.join(kitconf.ROOT, 'workdb', 'wq.py')
CLOSED = ('closed-', 'kept-')
HANDOFF = re.compile(r'^([a-z]+)-to-([a-z]+)-[\w.-]+\.md$')


def state(name, default=None):
    try:
        with open(os.path.join(kitconf.STATE, name), encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {} if default is None else default


def save_state(name, value):
    os.makedirs(kitconf.STATE, exist_ok=True)
    p = os.path.join(kitconf.STATE, name)
    with open(p + '.tmp', 'w', encoding='utf-8') as f:
        json.dump(value, f, indent=1)
    os.replace(p + '.tmp', p)


def stamp(t=None):
    """A time as people read it: month, day, clock and zone."""
    t = t or kitconf.now()
    return '%s %d, %d:%02d %s %s' % (t.strftime('%b'), t.day, t.hour % 12 or 12, t.minute, 'AM' if t.hour < 12 else 'PM', kitconf.LABEL)


def hours_since(iso):
    try:
        return (kitconf.now() - datetime.fromisoformat(iso)) / timedelta(hours=1)
    except (TypeError, ValueError):
        return None


def first_line(path):
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            for line in f:
                if line.strip():
                    return line.strip()
    except OSError:
        pass
    return ''


def handoffs():
    """[(from, to, file name, path)] of the open hand-off files at the top of the notes folder, oldest first."""
    out = []
    for e in os.scandir(kitconf.NOTES):
        m = HANDOFF.match(e.name)
        if m and e.is_file(follow_symlinks=False) and not e.name.startswith(CLOSED):
            out.append((e.stat().st_mtime, m.group(1), m.group(2), e.name, e.path))
    return [x[1:] for x in sorted(out)]


def inbox(team):
    """The open Inbox bullets of a team's to-do file."""
    try:
        with open(os.path.join(kitconf.NOTES, 'cos-queue-%s.md' % team), encoding='utf-8') as f:
            text = f.read()
    except OSError:
        return []
    part = re.split(r'(?m)^## Inbox.*$', text, maxsplit=1)
    if len(part) < 2:
        return []
    body = re.split(r'(?m)^## ', part[1], maxsplit=1)[0]
    return [l[2:].strip() for l in body.splitlines() if l.startswith('- ') and '~~' not in l and '(moved to row' not in l]


def wq(*args):
    """Run Work DB and return its JSON. Raises RuntimeError with its own words when it fails."""
    r = subprocess.run([PY, '-I', WQ] + [str(a) for a in args] + ['--json'], capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError((r.stderr.strip() or r.stdout.strip() or 'exit %d' % r.returncode)[:300])
    lines = [l for l in r.stdout.splitlines() if l.startswith('{')]
    return json.loads(lines[-1]) if lines else {}


def notify(text):
    """A banner on this Mac. The text is an argument, never part of the script. KIT_QUIET is for the tests."""
    if os.environ.get('KIT_QUIET'):
        return
    subprocess.run(['/usr/bin/osascript', '-e', 'on run a', '-e', 'display notification (item 1 of a) with title "Your teams"', '-e', 'end run', text],
                   capture_output=True, timeout=20)
