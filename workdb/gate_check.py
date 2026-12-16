"""Reads a queue file's rows and the [gate: ...] tags in them. Read only."""
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kitconf

NOTES = Path(kitconf.NOTES)

ZONE = kitconf.ZONE

TEAMS = list(kitconf.WORK_TEAMS)

TAG = re.compile(r'\[gate:\s*([^\]]*)\]', re.I)

HISTORY = ' Earlier: ('   # teams keep the old Status after this, old gate tags included (the importer uses the same words)

def newest_part(status):
    """A Status cell up to its kept history: the part that says what holds the row now. Old gate tags kept after ' Earlier: (' are
    not read."""
    return (status or '').split(HISTORY)[0]

def tags_of(status):
    """The gate tags in a Status's newest part only."""
    return TAG.findall(newest_part(status))

CLOSED = ('done', 'closed', 'withdrawn', 'answered', 'cancelled')

def cells(team, notes=None):
    out, on = [], False
    p = (notes or NOTES) / f'cos-queue-{team}.md'
    if not p.exists():
        return out
    text = p.read_text(errors='ignore')
    for line in text.splitlines():
        if line.startswith('| # |') and 'Status' in line:
            on = True; continue
        if not on:
            continue
        if not line.startswith('|'):
            if line.strip() == '':
                continue
            break
        c = [x.strip() for x in line.strip().strip('|').split('|')]
        if len(c) == 5 and not set(line.replace('|', '').strip()) <= set('-: '):
            out.append(c)
    return out

def rows(team, notes=None):
    """(id, task, status) of the first table with a Status column; 5-cell rows only."""
    return [(c[0], c[1], c[4]) for c in cells(team, notes)]

def low(s):
    return re.sub(r'^[\s*_]+', '', s).lower()

def waits(status):
    return low(status).startswith(('blocked', 'waiting', 'needs boss'))

def parse(text):
    """(gates, faults). A gate is a tuple; a fault is a plain line."""
    gates, bad = [], []
    for part in [p.strip() for p in text.split(';') if p.strip()]:
        m = re.fullmatch(r'merge\s+#?(\d+)', part, re.I)
        if m: gates.append(('merge', m[1])); continue
        m = re.fullmatch(r'file\s+`?([\w.-]+\.(?:md|tsv|json))`?(?:\s+after\s+(\d{4}-\d{2}-\d{2} \d{1,2}:\d{2}))?', part, re.I)
        if m: gates.append(('file', m[1], m[2])); continue
        m = re.fullmatch(r'row\s+(\w+)\s+(\w+)', part, re.I)
        if m and m[1].lower() in TEAMS: gates.append(('row', m[1].lower(), m[2])); continue
        m = re.fullmatch(r'boss(?:\s+([\w-]+))?', part, re.I)
        if m: gates.append(('boss', m[1])); continue
        m = re.fullmatch(r'launch\s+(l-[1-9]\d*)', part, re.I)
        if m: gates.append(('launch', m[1].lower())); continue
        m = re.fullmatch(r'time\s+(\d{4}-\d{2}-\d{2} \d{1,2}:\d{2})\s+(.+)', part, re.I)
        if m and len(m[2].split()) >= 3: gates.append(('time', m[1], m[2])); continue
        bad.append(f'"{part[:60]}" isn\'t one of the six forms' if not part.lower().startswith('time') else f'"{part[:60]}" needs a date, a time and a reason of three words')
    if not gates and not bad:
        bad.append('the tag is empty')
    for g in gates:  # dates that can't be real
        for d in g[1:]:
            if d and re.fullmatch(r'\d{4}-\d{2}-\d{2} \d{1,2}:\d{2}', d):
                try: when(d)
                except ValueError: bad.append(f'{d} is not a real time')
    return ([] if bad else gates), bad

def gates_of(status):
    """(gates, faults, tagged)."""
    m = tags_of(status)
    if not m:
        if low(status).startswith('needs boss') or re.match(r'blocked\s*\(needs:\s*boss\b', low(status)):
            return [('boss', None)], [], False
        return [], ['no [gate: ...] tag'], False
    g, b = parse('; '.join(m))
    return g, b, True

def when(s):
    return datetime.strptime(s, '%Y-%m-%d %H:%M').replace(tzinfo=ZONE)

WAITS = re.compile(r"\b(waits? on|waiting (?:on|for)|hasn't started|has not started|not started yet|not yet started)\b", re.I)

def says_waits(p):
    """True when the first sentence of a file says the thing it names has not happened yet ("blocked:", "waits on", "hasn't
    started"): the gate stays shut until the file changes. "Nothing waits on us" reads as a wait too, so write that another way."""
    try:
        with open(p) as f: first = f.readline().strip()
    except Exception:
        return False
    if low(first).startswith('blocked'): return True
    body = re.sub(r'^\w[\w ]*:\s*', '', first)
    return bool(WAITS.search(re.split(r'(?<=[.!?])\s', body, 1)[0]))

_T = 'eng|design|ux|content|data|marketing|ops|product|system'

ROUND_ASK = re.compile(r'^eng-to-(%s)-review-(.+?)(?:-r(\d+))?\.md$' % _T)

ROUND_VERDICT = re.compile(r'^(%s)-to-eng-review-(.+?)(?:-r(\d+))?(?:-(?:pass|change))?\.md$' % _T)
