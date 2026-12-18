"""wq import, render and roundtrip: the to-do files and the database, kept the same.

    wq import     reads every cos-queue-<team>.md and report file; a changed row becomes an event
    wq render     rebuilds one to-do file from the database, into a file you name
    wq roundtrip  imports, rebuilds and compares, byte for byte

Anything it can't read is kept as written and listed, never guessed."""
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import types
from datetime import datetime
from pathlib import Path

import wq

GATE_CHECK_PATH = os.path.join(wq.HERE, 'gate_check.py')
DEFAULT_NOTES = wq.NOTES_DIR
TEAMS = wq.kitconf.TEAMS
IMPORT_WHO = 'wq-import'
ASK_WINDOW_S = 72 * 3600

# gate_check's CLOSED words, and the state each means.
CLOSED_STATE = {'done': 'done', 'closed': 'done', 'answered': 'done',
                'withdrawn': 'dropped', 'cancelled': 'dropped'}
EXTRA_CLOSED = (('noted', 'done'), ('in effect', 'done'), ('in force', 'done'),
                ('replaced', 'dropped'), ('stopped', 'dropped'), ('moved into', 'dropped'),
                ('dropped', 'dropped'))
PARKED_WORDS = ('parked', 'held')
IN_PROGRESS_WORDS = ('in progress', 'in review', 'running')
READY_WORDS = ('ready', 'queued')
FAILED_WORDS = ('failed',)  # what canonical_status writes for wq fail; read back the same
ASK_FIRST_WORDS = ('proposal:', 'needs input:', 'alert:')
CLOSE_MARKERS = ('closed-', 'kept-')
MARKER_HOWS = ('acted', 'superseded', 'dropped')  # a marker's first word, if one of these; else acted
FANOUT_TEAMS = wq.kitconf.WORK_TEAMS
STRUCK_NO_ROW = 'struck, no row named'
RECORD_NAME = re.compile(r'cos-boss-[A-Za-z0-9._-]*?\.md')
MOVED_TO = re.compile(r'moved to rows?\s+([0-9A-Za-z]+)', re.I)
FROM_TEAM = re.compile(r'\bfrom\s+(%s|boss)\b' % '|'.join(TEAMS),
                       re.I)
LEAD_TEAM = re.compile(r'^[\W\d]*(?:\[[^\]]*\]\s*)?(%s|'
                       r'boss)\b' % '|'.join(TEAMS), re.I)

_GC = {}


def load_gate_check(path=None):
    """gate_check.py, read and run in a fresh module (read only: no
    bytecode cache is written, and its __main__ block does not run)."""
    path = path or GATE_CHECK_PATH
    if path in _GC:
        return _GC[path]
    # A gate_check that can't load (missing, or a syntax error mid-edit) is a
    # WqError, never a crash: callers list the gate as unreadable and go on.
    # A failed load is not cached, so the next call tries again.
    try:
        with open(path, encoding='utf-8') as f:
            src = f.read()
        mod = types.ModuleType('wq_gate_check')
        mod.__file__ = path
        exec(compile(src, path, 'exec'), mod.__dict__)
    except Exception as e:
        raise wq.WqError('cannot load gate_check %s: %s: %s' % (path, type(e).__name__, e))
    _GC[path] = mod
    return mod


_REASONS = {}       # path -> (the file's stamp, reason_kind or None, why not)
# One plain phrase for each kind we store. A list that names any of them otherwise isn't used.
REASON_PROBES = (('a measurement window', 'measurement window'), ('first live run', 'proof run'), ('weekly', 'rhythm'),
                 ("Boss's date", 'boss'), ('an outside date', 'outside date'), ('sleep mode', 'sleep mode'))


def _reason_path():
    return os.path.join(os.path.dirname(GATE_CHECK_PATH), 'rule9_holds.py')


def load_reason_kind():
    """None when it can't load or answers a known phrase wrongly; never an error. The
    file is read once, and again only when it changes. word_list_fault() says what is wrong, and every import prints it."""
    path = _reason_path()
    try:
        s = os.stat(path)
        stamp = (s.st_mtime_ns, s.st_size, s.st_ino)
    except OSError:
        stamp = None
    if path in _REASONS and _REASONS[path][0] == stamp:
        return _REASONS[path][1]
    fn, why = None, None
    was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        with open(path, encoding='utf-8') as f:
            src = f.read()
        mod = types.ModuleType('wq_rule9_holds')
        mod.__file__ = path
        exec(compile(src, path, 'exec'), mod.__dict__)
        raw = mod.reason_kind
        wrong = [(p, raw(p)) for p, k in REASON_PROBES if raw(p) != k]
        if wrong:
            why = 'it reads %r as %r' % wrong[0]
        else:
            def fn(text):
                try:
                    k = raw(text)
                except (Exception, SystemExit):
                    return None
                return k if isinstance(k, str) else None
    except (Exception, SystemExit) as e:
        why = '%s: %s' % (type(e).__name__, str(e)[:120])
    finally:
        sys.dont_write_bytecode = was
    _REASONS[path] = (stamp, fn, why)
    return fn


def word_list_fault():
    """One line when Ops's word list can't be used, else None."""
    if not os.path.exists(_reason_path()):
        return None
    load_reason_kind()
    why = _REASONS[_reason_path()][2]
    return why and ("Ops's word list for holds (%s) can't be used, so a new time hold gets no clock kind and stored ones"
                    ' stay: %s' % (os.path.basename(_reason_path()), why))


# ---------------------------------------------------------------- parsing

LABEL_OK = re.compile(r'[A-Za-z]*[0-9]+[A-Za-z]*')
LABEL_LEAD = re.compile(r'([A-Za-z]*[0-9]+[A-Za-z]*)(?=[\s;,(:.]|$)')


def row_label_of(cell):
    """(label, cut): the row's label, and whether words after it were set aside."""
    if LABEL_OK.fullmatch(cell):
        return cell, False
    m = LABEL_LEAD.match(cell)
    if m:
        return m.group(1), True
    return cell, False


def parse_queue(text):
    """Every line of a queue file, in order. Rows are found exactly as
    gate_check's rows() finds them; Inbox bullets are '- ' lines under
    '## Inbox'. Lines are split on '\\n' only, so joining them gives the file
    back byte for byte."""
    out = []
    on = ended = in_inbox = False
    labels = {}
    for line in text.split('\n'):
        if not ended:
            if not on:
                if line.startswith('| # |') and 'Status' in line:
                    on = True
                out.append({'kind': 'text', 'line': line})
                continue
            if line.startswith('|'):
                c = [x.strip() for x in line.strip().strip('|').split('|')]
                if len(c) == 5 and not set(line.replace('|', '').strip()) <= set('-: '):
                    label, cut = row_label_of(c[0])
                    n = labels.get(label, 0) + 1
                    labels[label] = n
                    rec = {'kind': 'row', 'line': line, 'cells': c, 'label': label, 'seq': n}
                    if cut:
                        rec['label_cell'] = c[0]  # the cell as typed; the row keeps its line as written
                    out.append(rec)
                else:
                    out.append({'kind': 'text', 'line': line})
                continue
            if line.strip() == '':
                out.append({'kind': 'text', 'line': line})
                continue
            ended = True  # gate_check stops at the first other line; so do we
        if line.startswith('## '):
            in_inbox = line.startswith('## Inbox')
            out.append({'kind': 'text', 'line': line})
        elif in_inbox and line.startswith('- '):
            out.append(dict(parse_bullet(line), kind='bullet', line=line))
        else:
            out.append({'kind': 'text', 'line': line})
    keys = {}
    for rec in out:
        if rec['kind'] == 'bullet':
            n = keys.get(rec['bkey'], 0) + 1
            keys[rec['bkey']] = n
            rec['bseq'] = n
    return out


def bullet_key(line):
    s = line[2:] if line.startswith('- ') else line
    s = re.sub(r'\(\s*moved to rows?\s+[0-9A-Za-z]+\s*\)', '', s, flags=re.I)
    s = re.sub(r'moved to rows?\s+[0-9A-Za-z]+', '', s, flags=re.I)
    s = re.sub(r'^\s*\(\s*read\b[^()]*,\s*no row\s*\)\s*', '', s, flags=re.I)
    s = s.replace('~~', '')
    return re.sub(r'\s+', ' ', s).strip()


READ_RECEIPT = re.compile(r'^\s*(\(\s*read\b(?P<body>[^()]*?),\s*no row\b[^()]*\))', re.I)
READ_BY = re.compile(r'^\s*by\s+[A-Za-z]+\b\s*,?', re.I)
CLOCK = re.compile(r'\b(\d{1,2}):(\d\d)\s*([AaPp])\.?[Mm]\.?(?![A-Za-z])')
MONTHS = {'jan': 1, 'feb': 2, 'mar': 3, 'apr': 4, 'may': 5, 'jun': 6, 'jul': 7, 'aug': 8, 'sep': 9,
          'oct': 10, 'nov': 11, 'dec': 12}
MONTH_DAY = re.compile(r'\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sept?|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})\b', re.I)
ISO_DAY = re.compile(r'\b(\d{4})-(\d\d)-(\d\d)\b')
MONTH_NAMES = ('Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec')
ZONE_WORD = re.compile(r'\b(?:%s)\b' % wq.kitconf.ZONE_WORDS)
WEEKDAY = re.compile(r'\b(?:Mon|Tue|Tues|Wed|Thu|Thur|Thurs|Fri|Sat|Sun)[a-z]*\b\.?', re.I)


def _year_for(month, now):
    """A month-day with no year: the year of the clock, or the one before when
    that month is still ahead (a December note read in January)."""
    t = datetime.fromtimestamp(now, wq.ZONE)
    return t.year - 1 if month > t.month else t.year


def bullet_day(text, now):
    hits = []
    m = ISO_DAY.search(text)
    if m:
        hits.append((m.start(), (int(m.group(1)), int(m.group(2)), int(m.group(3)))))
    m = MONTH_DAY.search(text)
    if m:
        mo = MONTHS[m.group(1).lower()[:3]]
        hits.append((m.start(), (_year_for(mo, now), mo, int(m.group(2)))))
    return min(hits)[1] if hits else None


def bullet_days(text, now):
    """Every date written in the bullet, in the order written, as (year, month, day)."""
    hits = [(m.start(), (int(m.group(1)), int(m.group(2)), int(m.group(3)))) for m in ISO_DAY.finditer(text)]
    for m in MONTH_DAY.finditer(text):
        mo = MONTHS[m.group(1).lower()[:3]]
        hits.append((m.start(), (_year_for(mo, now), mo, int(m.group(2)))))
    return [d for _, d in sorted(hits)]


def read_time(body, rest, now):
    """The receipt's time as ISO with its offset (your zone), or None when
    it can't be read: one clock time, at most one day, a zone word, commas and
    weekdays, nothing else. A missing day is the bullet's own day (rest)."""
    s = READ_BY.sub('', body, count=1)
    clocks = list(CLOCK.finditer(s))
    days = list(MONTH_DAY.finditer(s))
    if len(clocks) != 1 or len(days) > 1:
        return None
    left = s
    for m in sorted(clocks + days, key=lambda x: -x.start()):
        left = left[:m.start()] + ' ' + left[m.end():]
    left = WEEKDAY.sub(' ', ZONE_WORD.sub(' ', left))
    if left.replace(',', ' ').strip():
        return None
    h, mi, ap = int(clocks[0].group(1)), int(clocks[0].group(2)), clocks[0].group(3).upper()
    if not (1 <= h <= 12 and mi < 60):
        return None
    h = h % 12 + (12 if ap == 'P' else 0)
    if days:
        mo = MONTHS[days[0].group(1).lower()[:3]]
        ymd = (_year_for(mo, now), mo, int(days[0].group(2)))
    else:
        for ymd in bullet_days(rest, now):
            try:
                t = datetime(ymd[0], ymd[1], ymd[2], h, mi, tzinfo=wq.ZONE)
            except ValueError:
                continue
            if t.timestamp() <= now + 300:
                return t.isoformat(timespec='seconds')
        return None
    try:
        t = datetime(ymd[0], ymd[1], ymd[2], h, mi, tzinfo=wq.ZONE)
    except ValueError:
        return None
    return t.isoformat(timespec='seconds') if t.timestamp() <= now + 300 else None   # a read can't be in the future


def read_receipt(line, now):
    """A struck bullet read under step 2: {'close_ref': the receipt as written,
    'read_at': ISO or None}; None when the line has no '(read ..., no row)'
    receipt in front, or is not struck as closed."""
    s = line[2:] if line.startswith('- ') else line
    m = READ_RECEIPT.match(s)
    if not m or '~~' not in s or MOVED_TO.search(s):
        return None
    return {'close_ref': m.group(1).strip(), 'read_at': read_time(m.group('body'), s[m.end():], now)}


def receipt_text(read_at, note=None):
    """The one receipt wq writes: (read 9:05 AM Mar 2, no row)."""
    t = datetime.fromisoformat(read_at).astimezone(wq.ZONE)
    return '(read %d:%02d %s %s %d, no row%s)' % (t.hour % 12 or 12, t.minute, 'AM' if t.hour < 12 else 'PM',
                                                 MONTH_NAMES[t.month - 1], t.day, ': ' + note if note else '')


def parse_bullet(line):
    """An Inbox bullet: struck ('~~' or 'moved to row N') is moved or closed;
    unstruck is new."""
    m = MOVED_TO.search(re.sub(r'~~.*?~~', ' ', line)) or MOVED_TO.search(line)
    struck = '~~' in line or re.match(r'^-\s*\(\s*moved to rows?\s', line, re.I) is not None
    if not struck:
        m = None
    key = bullet_key(line)
    f = FROM_TEAM.search(key[:160]) or LEAD_TEAM.search(key)
    return {'state': ('moved' if m else 'closed') if struck else 'new',
            'moved_label': m.group(1) if m else None, 'bkey': key,
            'from_team': f.group(1).lower() if f else 'unknown'}


def gc_rows_of(gc, team, data):
    """gate_check's own rows() on a private copy of the bytes we read."""
    d = tempfile.mkdtemp(prefix='wq-gc-')
    try:
        with open(os.path.join(d, 'cos-queue-%s.md' % team), 'wb') as f:
            f.write(data)
        return gc.rows(team, Path(d))
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ---------------------------------------------------------------- status -> state

def map_status(gc, status, notes_dir, now):
    """The state a Status cell means, with gate_check's rules for waits and
    gates. Returns {'state', 'gates', 'unread', 'word'}; unread is set (and
    state None) when no rule maps it. Nothing is guessed."""
    lo = gc.low(status)
    for w in gc.CLOSED:
        if lo.startswith(w):
            if w not in CLOSED_STATE:
                return {'state': None, 'gates': [], 'word': w,
                        'unread': 'gate_check counts %r as closed, but the importer has no state for it' % w}
            return {'state': CLOSED_STATE[w], 'gates': [], 'word': w, 'unread': None}
    for w, st in EXTRA_CLOSED:
        if lo.startswith(w):
            return {'state': st, 'gates': [], 'word': w, 'unread': None}
    if gc.waits(status):
        g, bad, tagged = gates_of(gc, status)
        if bad:
            return {'state': 'blocked', 'word': 'waits', 'unread': None, 'gate_faults': bad,
                    'gates': [{'kind': 'prose', 'arg': None, 'text': status, 'due': now + wq.ASK_DUE_S,
                               'after': None, 'faults': bad}]}
        return {'state': 'blocked', 'word': 'waits', 'unread': None,
                'gates': [gate_from_gc(gc, x, notes_dir, now) for x in g]}
    for words, st in ((PARKED_WORDS, 'parked'), (IN_PROGRESS_WORDS, 'in_progress'),
                      (READY_WORDS, 'ready'), (FAILED_WORDS, 'failed')):
        for w in words:
            if lo.startswith(w):
                return {'state': st, 'gates': [], 'word': w, 'unread': None}
    first = ' '.join(lo.split()[:3])
    return {'state': None, 'gates': [], 'word': None,
            'unread': 'its Status starts %r. Start it with ready, in progress, blocked, parked, done or withdrawn' % first}


LAUNCH_PART = re.compile(r'launch\s+(l-[1-9]\d*)', re.I)


def gates_of(gc, status):
    """gate_check's gates_of(), with one kind it doesn't know: A Status with no launch part is
    read by gate_check alone, as before. With one, each tag part is read on its
    own: launch parts here, every other part by gate_check's parse(); any fault
    voids the tag, as in gate_check."""
    tags = gc.tags_of(status) if hasattr(gc, 'tags_of') else gc.TAG.findall(newest_part(status))
    parts = [p.strip() for t in tags for p in t.split(';') if p.strip()]
    if not any(LAUNCH_PART.fullmatch(p) for p in parts):
        return gc.gates_of(status)
    gates, bad = [], []
    for p in parts:
        m = LAUNCH_PART.fullmatch(p)
        if m:
            gates.append(('launch', m.group(1).lower()))
            continue
        g, b = gc.parse(p)
        gates += g
        bad += b
    return ([] if bad else gates), bad, True


def gate_from_gc(gc, g, notes_dir, now):
    """One gate tuple from gate_check's parse() as a gates-table row."""
    kind = g[0]
    due = now + wq.ASK_DUE_S
    if kind == 'merge':
        return {'kind': 'merge', 'arg': g[1], 'text': 'merge %s' % g[1], 'due': due, 'after': None}
    if kind == 'file':
        after = int(gc.when(g[2]).timestamp()) if g[2] else None
        return {'kind': 'file', 'arg': os.path.join(notes_dir, g[1]), 'due': due, 'after': after,
                'text': 'file %s%s' % (g[1], ' after %s' % g[2] if g[2] else '')}
    if kind == 'row':
        return {'kind': 'row', 'arg': '%s:%s' % (g[1], g[2]), 'text': 'row %s %s' % (g[1], g[2]),
                'due': due, 'after': None}
    if kind == 'boss':
        if g[1] and wq.ASK_ARG.fullmatch(g[1].lower()):
            g = (g[0], g[1].lower())
        return {'kind': 'boss', 'arg': g[1], 'text': 'boss %s' % g[1] if g[1] else 'boss',
                'due': due, 'after': None}
    if kind == 'launch':
        return {'kind': 'launch', 'arg': g[1], 'text': 'launch %s' % g[1], 'due': due, 'after': None}
    if kind == 'time':
        t = int(gc.when(g[1]).timestamp())
        return {'kind': 'time', 'arg': str(t), 'text': 'time %s %s' % (g[1], g[2]), 'due': t,
                'after': None}
    raise wq.WqError('gate_check gave a gate kind the importer does not know: %r' % (g,))


def gate_sig(gates):
    """What each gate waits on, as its tag can say it."""
    out = []
    for g in gates:
        kind, arg, after = g['kind'], g['arg'], g['after']
        if kind == 'boss':
            kind, arg = ('file' if arg and os.sep in arg else 'boss'), arg or None
        elif kind == 'time':
            arg = str(int(arg) // 60)
        out.append((kind, arg, None if after is None else int(after) // 60))
    return out


def gate_words(gates):
    """Each gate's tag as a Status writes it, in order: what the Status must still say after a note is added."""
    return [' '.join((g['text'] or '').split()).lower() for g in gates]


def _retext_gates(c, active, parsed):
    """Nothing is released or
    inserted, so no wake or end time moves. Returns the gates with their new words."""
    out = []
    for a, p in zip(active, parsed):
        if (p.get('text') or None) != (a.get('text') or None):
            c.execute('UPDATE gates SET text=? WHERE id=?', (p.get('text'), a['id']))
            a = dict(a, text=p.get('text'))
        out.append(a)
    return out


# ---------------------------------------------------------------- import: one team

def _row_no(label):
    return int(label) if re.fullmatch(r'[1-9]\d*|0', label) else None


def _set_unread(c, source, team, ref, text, why, now):
    c.execute('INSERT INTO unread (source, team, ref, text, why, first_seen, last_seen)'
              ' VALUES (?,?,?,?,?,?,?) ON CONFLICT (source, ref) DO UPDATE SET'
              ' text=excluded.text, why=excluded.why, last_seen=excluded.last_seen',
              (source, team, ref, text, why, now, now))


HOLD_OF_GATE = {'row': 'work', 'file': 'work', 'merge': 'work', 'boss': 'boss', 'time': 'clock'}
# Ops's kind for a time reason -> (hold_kind, hold_clock). Any other answer (other work,
# team order, shared machine, none) leaves the clock kind empty: nothing is guessed.
CLOCK_OF_REASON = {'measurement window': ('clock', 'window'), 'proof run': ('clock', 'proof'),
                   'rhythm': ('clock', 'rhythm'), 'boss': ('clock', 'boss_date'),
                   'outside date': ('clock', 'outside'), 'sleep mode': ('sleep', None)}
TIME_HEAD = re.compile(r'^time\s+\d{4}-\d\d-\d\d(?:\s+\d{1,2}:\d\d)?\s*', re.I)
# How an import's own reason starts: the words of a gate tag, and the kinds it gives them.
IMPORTED_REASON = re.compile(r'^(?:(?P<clock>time \d{4}-\d\d-\d\d)|(?P<boss>boss\b)|(?:row|file|merge) \S)')
GATE_TAG = re.compile(r'\[gate:\s*([^\]]*)\]', re.I)   # gate_check's TAG


HISTORY = ' Earlier: ('   # teams keep the old Status after this, old gate tags included


def newest_part(status):
    """A Status cell up to its kept history: the part that says what holds the row now."""
    return (status or '').split(HISTORY)[0]


def _norm(text):
    return ' '.join((text or '').split()).lower()


def hold_of_gates(gates, status):
    """The hold columns an import gives a blocked row with these gates (all
    three NULL when the gates don't read plainly)."""
    newest = newest_part(status)
    if newest != (status or ''):
        tags = set(_norm(p) for t in GATE_TAG.findall(newest) for p in t.split(';') if p.strip())
        gates = [g for g in gates if _norm(g.get('text')) in tags]
        status = newest
    kinds = set(HOLD_OF_GATE.get(g['kind']) for g in gates)
    if not gates or len(kinds) != 1 or None in kinds or not GATE_TAG.search(status or ''):
        return dict(wq.NO_HOLD)
    kind = kinds.pop()
    clock = None
    if kind == 'clock':
        read = load_reason_kind()
        said = set(CLOCK_OF_REASON.get(read(TIME_HEAD.sub('', g.get('text') or ''))) if read else None for g in gates)
        if len(said) == 1 and None not in said:
            kind, clock = said.pop()
    reason = '; '.join(' '.join((g.get('text') or '').split()) for g in gates).strip() or None
    return {'hold_kind': kind, 'hold_clock': clock, 'hold_reason': reason}


def hold_is_imported(c, iid, it):
    """True when an import wrote this hold: it says what a gate tag says, with the
    kind an import gives those words, and no wq command wrote these same values."""
    m = IMPORTED_REASON.match(it['hold_reason'] or '')
    if not m:
        return False
    if it['hold_kind'] not in (('clock', 'sleep') if m.group('clock') else ('boss',) if m.group('boss') else ('work',)):
        return False
    have = dict((k, it[k]) for k in wq.HOLD_COLS)
    for e in c.execute("SELECT proof FROM events WHERE item_id=? AND proof IS NOT NULL AND action NOT IN"
                       " ('import', 'import_change', 'import_repair', 'file_import')", (iid,)):
        try:
            p = json.loads(e['proof'])
        except ValueError:
            return False
        if isinstance(p, dict) and have in (p.get('hold'), p.get('new')):
            return False
    return True


def _fill_hold(c, iid, ref, now, who, st, parsed=None):
    """A blocked row with no stated hold whose gates read plainly gets that hold
    (rows blocked before version 6, or before their gates read plainly). One
    import_change event, whose proof names 'hold' as the change: the
    clock check reads only a 'status_text' change there as the team moving the
    row. A stated hold is never touched here."""
    it = c.execute('SELECT state, hold_kind, hold_clock, hold_reason, status_text FROM items WHERE id=?',
                   (iid,)).fetchone()
    if it['state'] != 'blocked':
        return
    active = wq.active_gates(c, iid)
    if parsed is not None and gate_sig(active) == gate_sig(parsed):
        active = _retext_gates(c, active, parsed)  # the file's words, as _apply_state does
    h = hold_of_gates(active, it['status_text'])
    if not h['hold_kind']:
        return
    old = dict((k, it[k]) for k in wq.HOLD_COLS)
    if it['hold_kind']:
        if h == old or (h['hold_reason'] == old['hold_reason'] and h['hold_kind'] == 'clock' and not h['hold_clock']):
            return                                  # the same words never lose the kind they have
        if not hold_is_imported(c, iid, it):
            return
    c.execute('UPDATE items SET hold_kind=?, hold_clock=?, hold_reason=? WHERE id=?',
              (h['hold_kind'], h['hold_clock'], h['hold_reason'], iid))
    wq.add_event(c, now, who, 'import_change', item_id=iid, frm='blocked', to='blocked',
                 why='hold read from its gates (rule 9)',
                 proof=dict({'row': ref, 'changed': ['hold'], 'hold': h}, **({'old': old} if old['hold_kind'] else {})))
    k = 'holds_reread' if old['hold_kind'] else 'holds_filled'
    st[k] = st.get(k, 0) + 1


def _apply_state(c, item, m, team, now, status=None):
    """Set an imported row's state from its file, bypassing the move table:
    the file is what the team wrote. Gates go in before the state. The hold
    follows the gates: new gates get the hold they read as (or none); the same
    gates keep a stated hold, and fill an empty one; leaving blocked clears it."""
    new = m['state']
    old = item['state']
    upd = {'state': new, 'status_state': new, 'updated': now}
    active = wq.active_gates(c, item['id'])
    if new == 'blocked':
        if old != 'blocked' or gate_sig(active) != gate_sig(m['gates']):
            c.execute('UPDATE gates SET released=? WHERE item_id=? AND released IS NULL', (now, item['id']))
            wq.insert_gates(c, item['id'], m['gates'], now)
            upd.update(hold_of_gates(m['gates'], status))
        else:
            active = _retext_gates(c, active, m['gates'])
            if not item['hold_kind']:
                upd.update(hold_of_gates(active, status))
    elif old == 'blocked':
        upd.update(wq.NO_HOLD)
        c.execute('UPDATE gates SET released=? WHERE item_id=? AND released IS NULL', (now, item['id']))
    upd['status_moved'] = 0  # the file's Status is the truth again
    if new == 'in_progress' and old != 'in_progress':
        # a standing row: held by its team, no lease (listed as standing, never lapsed)
        upd.update(held_by=team, lease_until=None)
    if old == 'in_progress' and new != 'in_progress':
        upd.update(held_by=None, lease_until=None)
    if new in ('done', 'failed', 'dropped'):
        if old not in ('done', 'failed', 'dropped'):
            upd['closed'] = now
    else:
        upd['closed'] = None
    return upd


def import_team(c, gc, team, data, path, notes_dir, now, who):
    """One queue file into the database, inside the caller's transaction. Returns the counts. Raises WqError if the bytes aren't UTF-8 or our rows
    differ from gate_check's."""
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as e:
        raise wq.WqError('%s is not UTF-8: %s' % (path, e))
    recs = parse_queue(text)
    mine = [(r['cells'][0], r['cells'][1], r['cells'][4]) for r in recs if r['kind'] == 'row']
    theirs = gc_rows_of(gc, team, data)
    if mine != theirs:
        first = next((i for i, (a, b) in enumerate(zip(mine, theirs)) if a != b), min(len(mine), len(theirs)))
        raise wq.WqError('%s: our rows differ from gate_check rows() (%d vs %d rows; first at %d)'
                         % (path, len(mine), len(theirs), first))
    st = {'rows_new': 0, 'rows_changed': 0, 'rows_unchanged': 0, 'rows_gone': 0, 'rows_unread': 0,
          'inbox_new': 0, 'inbox_changed': 0, 'inbox_unchanged': 0, 'inbox_gone': 0,
          'inbox_read': 0, 'inbox_read_no_time': 0}
    items = {}
    for r in c.execute("SELECT * FROM items WHERE kind='row' AND team=?", (team,)):
        items[(r['row_label'], r['row_seq'])] = r
    seen, unread_refs = set(), set()
    row_ids = {}
    for rec in recs:
        if rec['kind'] != 'row':
            continue
        cells, label, seq, line = rec['cells'], rec['label'], rec['seq'], rec['line']
        canonical = '| ' + ' | '.join([label] + cells[1:]) + ' |'
        row_raw = None if line == canonical else line
        if rec.get('label_cell'):
            st.setdefault('labels_cut', []).append({'row': '%s:%s' % (team, label), 'cell': rec['label_cell'][:200]})
        status = cells[4]
        m = map_status(gc, status, notes_dir, now)
        ref = '%s:%s%s' % (team, label, '~%d' % seq if seq > 1 else '')
        if m['unread']:
            _set_unread(c, 'row', team, ref, status, m['unread'], now)
            unread_refs.add(ref)
            st['rows_unread'] += 1
        fields = {'item_text': cells[1], 'approved_by': cells[2], 'brief': cells[3],
                  'status_text': status, 'row_raw': row_raw}
        it = items.get((label, seq))
        if it is None:
            if m['unread']:
                continue  # no state to give it: its line stays as written, and it is listed
            first_state = 'ready' if m['state'] == 'blocked' else m['state']
            held = (team, None) if first_state == 'in_progress' else (None, None)  # standing: no lease
            cur = c.execute(
                'INSERT INTO items (kind, team, row_no, row_label, row_seq, owner, title, item_text,'
                ' approved_by, brief, status_text, status_state, row_raw, in_file, state, held_by,'
                ' lease_until, created, updated, closed) VALUES'
                " ('row',?,?,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?)",
                (team, _row_no(label), label, seq,
                 team, cells[1][:120], cells[1], cells[2], cells[3], status, m['state'], row_raw,
                 first_state, held[0], held[1], now, now,
                 now if m['state'] in ('done', 'failed', 'dropped') else None))
            iid = cur.lastrowid
            if m['state'] == 'blocked':
                wq.insert_gates(c, iid, m['gates'], now)
                h = hold_of_gates(m['gates'], status)
                c.execute("UPDATE items SET state='blocked', hold_kind=?, hold_clock=?, hold_reason=? WHERE id=?",
                          (h['hold_kind'], h['hold_clock'], h['hold_reason'], iid))
            wq.add_event(c, now, who, 'import', item_id=iid, to=m['state'],
                         why='read from %s' % os.path.basename(path),
                         proof={'row': ref, 'status': status,
                                'gates': [g['text'] for g in m['gates']]})
            st['rows_new'] += 1
        else:
            iid = it['id']
            changed = [k for k, v in fields.items() if it[k] != v]
            if not it['in_file']:
                changed.append('in_file')
            if not changed:
                st['rows_unchanged'] += 1
            else:
                upd = dict(fields, in_file=1, updated=now, title=cells[1][:120])
                frm = it['state']
                if 'status_text' in changed:
                    if m['unread']:
                        upd['status_state'] = None  # the state stays; the row is on the unread list
                        upd['status_moved'] = 0  # the team's new words are written back as they are
                    else:
                        upd.update(_apply_state(c, it, m, team, now, status))
                cols = sorted(upd)
                c.execute('UPDATE items SET %s WHERE id=?' % ', '.join('%s=?' % k for k in cols),
                          [upd[k] for k in cols] + [iid])
                if frm == 'blocked' and upd.get('state', frm) != 'blocked':
                    wq.record_gates_met(c, iid, now, 'import_change', upd['state'])
                wq.add_event(c, now, who, 'import_change', item_id=iid, frm=frm,
                             to=upd.get('state', frm), why='%s changed' % os.path.basename(path),
                             proof={'row': ref, 'changed': changed, 'status': status,
                                    'unread': m['unread']})
                st['rows_changed'] += 1
            _fill_hold(c, iid, ref, now, who, st, m['gates'] if m['state'] == 'blocked' else None)
        seen.add(iid)
        row_ids[(label, seq)] = iid
    for stray in list(items.values()):
        lead, cut = row_label_of(stray['row_label'])
        if not cut or stray['id'] in seen or stray['state'] in ('done', 'failed', 'dropped'):
            continue
        rec = next((r for r in recs if r['kind'] == 'row' and r['label'] == lead and r['seq'] == 1), None)
        if rec is None:
            continue
        c.execute('UPDATE gates SET released=? WHERE item_id=? AND released IS NULL', (now, stray['id']))
        upd = {'state': 'dropped', 'in_file': 0, 'closed': now, 'updated': now, 'held_by': None,
               'lease_until': None}
        upd.update({k: None for k in ('hold_kind', 'hold_clock', 'hold_reason') if k in stray.keys()})
        cols = sorted(upd)
        c.execute('UPDATE items SET %s WHERE id=?' % ', '.join('%s=?' % k for k in cols),
                  [upd[k] for k in cols] + [stray['id']])
        wq.add_event(c, now, who, 'import_repair', item_id=stray['id'], frm=stray['state'], to='dropped',
                     why='a stray copy of %s:%s, split off by an older import of its number cell' % (team, rec['label']),
                     proof={'row': '%s:%s' % (team, rec['label']), 'kept': row_ids.get((rec['label'], rec['seq']))})
        st.setdefault('labels_repaired', []).append({'row': '%s:%s' % (team, rec['label']), 'dropped': stray['id']})
        seen.add(stray['id'])
    # rows the file no longer has
    for r in c.execute("SELECT * FROM items WHERE kind='row' AND team=? AND in_file=1", (team,)).fetchall():
        if r['id'] not in seen:
            c.execute('UPDATE items SET in_file=0, updated=? WHERE id=?', (now, r['id']))
            wq.add_event(c, now, who, 'import_gone', item_id=r['id'], frm=r['state'], to=r['state'],
                         why='no longer in %s' % os.path.basename(path), proof={'row': wq.row_ref(r)})
            st['rows_gone'] += 1
    for r in c.execute("SELECT ref FROM unread WHERE source='row' AND team=?", (team,)).fetchall():
        if r['ref'] not in unread_refs:
            c.execute("DELETE FROM unread WHERE source='row' AND ref=?", (r['ref'],))

    # Inbox bullets
    label_count = {}
    for (label, seq) in row_ids:
        label_count[label] = label_count.get(label, 0) + 1
    entries = {}
    for r in c.execute('SELECT * FROM inbox WHERE to_team=? AND bkey IS NOT NULL', (team,)):
        entries[(r['bkey'], r['bseq'])] = r
    bseen = set()
    inbox_ids = {}
    for rec in recs:
        if rec['kind'] != 'bullet':
            continue
        state, moved_item, close_how, close_ref = rec['state'], None, None, None
        if state == 'moved':
            lab = rec['moved_label']
            if label_count.get(lab) == 1:
                moved_item = row_ids[(lab, 1)]
            else:
                state, close_how = 'closed', 'acted'
                if label_count.get(lab):
                    why_not = 'row number repeats'
                elif '%s:%s' % (team, lab) in unread_refs:
                    why_not = 'that row is on the unread list'
                else:
                    why_not = 'no such row'
                close_ref = 'struck in cos-queue-%s.md: moved to row %s (%s)' % (team, lab, why_not)
        line = rec['line']
        read_at = None
        receipt = read_receipt(line, now) if rec['state'] == 'closed' else None
        if receipt is not None:
            # read under step 2: closed as read, with the read time as its own field
            close_how, close_ref, read_at = 'read', receipt['close_ref'], receipt['read_at']
            st['inbox_read'] += 1
            if read_at is None:
                st['inbox_read_no_time'] += 1
        elif rec['state'] == 'closed':
            close_how, close_ref = 'dropped', STRUCK_NO_ROW
        e = entries.get((rec['bkey'], rec['bseq']))
        if e is None:
            cur = c.execute(
                'INSERT INTO inbox (to_team, from_team, created, text, state, moved_item, close_how,'
                ' close_ref, updated, closed, line_raw, line_state, bkey, bseq, in_file, read_at)'
                ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)',
                (team, rec['from_team'], now, line[2:], state, moved_item, close_how, close_ref, now,
                 now if state == 'closed' else None, line, state, rec['bkey'], rec['bseq'], read_at))
            bid = cur.lastrowid
            # inbox events carry no item_id: their states are the bullet's, not a row's
            proof = {'moved_item': moved_item, 'close_ref': close_ref}
            if receipt is not None:
                proof['read_at'] = read_at
            wq.add_event(c, now, who, 'inbox_import', inbox_id=bid, to=state,
                         why='read from %s' % os.path.basename(path), proof=proof)
            st['inbox_new'] += 1
        else:
            bid = e['id']
            # the read fields follow the receipt in the file: a receipt gives 'read' and its
            # time; a closed bullet whose receipt is gone goes back to dropped
            read_upd = {}
            if state == 'closed' and e['state'] == 'closed' and state == e['line_state']:
                if receipt is not None:
                    want = {'close_how': 'read', 'close_ref': close_ref, 'read_at': read_at}
                elif e['close_how'] == 'read':
                    want = {'close_how': 'dropped', 'close_ref': STRUCK_NO_ROW, 'read_at': None}
                else:
                    want = {}
                read_upd = dict((k, v) for k, v in want.items() if e[k] != v)
            if e['line_raw'] == line and e['in_file'] and not read_upd:
                st['inbox_unchanged'] += 1
            else:
                upd = {'line_raw': line, 'text': line[2:], 'in_file': 1, 'updated': now}
                upd.update(read_upd)
                if state != e['line_state']:
                    upd.update(state=state, line_state=state, moved_item=moved_item, close_how=close_how,
                               close_ref=close_ref, closed=now if state == 'closed' else None,
                               read_at=read_at)
                cols = sorted(upd)
                c.execute('UPDATE inbox SET %s WHERE id=?' % ', '.join('%s=?' % k for k in cols),
                          [upd[k] for k in cols] + [bid])
                proof = {'moved_item': upd.get('moved_item', e['moved_item']),
                         'close_ref': upd.get('close_ref', e['close_ref'])}
                if 'read_at' in upd:
                    proof.update(close_how=upd.get('close_how', e['close_how']), read_at=upd['read_at'])
                wq.add_event(c, now, who, 'inbox_import_change', inbox_id=bid,
                             frm=e['state'], to=upd.get('state', e['state']),
                             why='%s changed' % os.path.basename(path), proof=proof)
                st['inbox_changed'] += 1
        bseen.add(bid)
        inbox_ids[(rec['bkey'], rec['bseq'])] = bid
    gone_ids = []
    for r in c.execute('SELECT * FROM inbox WHERE to_team=? AND in_file=1', (team,)).fetchall():
        if r['id'] not in bseen:
            c.execute('UPDATE inbox SET in_file=0, updated=? WHERE id=?', (now, r['id']))
            wq.add_event(c, now, who, 'inbox_import_gone', inbox_id=r['id'], frm=r['state'], to=r['state'],
                         why='no longer in %s' % os.path.basename(path))
            st['inbox_gone'] += 1
            gone_ids.append(r['id'])
    import workdb_repairs
    n = workdb_repairs.reconcile_gone(c, team, gone_ids, now, who)
    if n:
        st.setdefault('inbox_reconciled', 0)
        st['inbox_reconciled'] += n

    # the layout: every line, in order
    c.execute('DELETE FROM doc_lines WHERE team=?', (team,))
    for pos, rec in enumerate(recs):
        if rec['kind'] == 'row' and (rec['label'], rec['seq']) in row_ids:
            c.execute("INSERT INTO doc_lines (team, pos, kind, item_id) VALUES (?,?,'row',?)",
                      (team, pos, row_ids[(rec['label'], rec['seq'])]))
        elif rec['kind'] == 'bullet':
            c.execute("INSERT INTO doc_lines (team, pos, kind, inbox_id) VALUES (?,?,'inbox',?)",
                      (team, pos, inbox_ids[(rec['bkey'], rec['bseq'])]))
        else:
            c.execute("INSERT INTO doc_lines (team, pos, kind, text) VALUES (?,?,'text',?)",
                      (team, pos, rec['line']))
    c.execute('INSERT INTO docs (team, path, sha256, bytes, imported) VALUES (?,?,?,?,?)'
              ' ON CONFLICT (team) DO UPDATE SET path=excluded.path, sha256=excluded.sha256,'
              ' bytes=excluded.bytes, imported=excluded.imported',
              (team, path, hashlib.sha256(data).hexdigest(), len(data), now))
    return st


# ---------------------------------------------------------------- import: asks

def _first_line(path):
    """'' for an empty file."""
    with open(path, encoding='utf-8', errors='ignore') as f:
        for line in f:
            if line.strip():
                return line.strip()
    return ''


def _reopen_if_asks_again(c, name, owner, mtime, first, who, now):
    """Reopen an ask that closed as dropped when its file changed later and asks again. Any other close stands. -> True if reopened."""
    a = c.execute("SELECT * FROM items WHERE kind='ask' AND source_file=? AND owner=? AND state='dropped'"
                  " ORDER BY id DESC LIMIT 1", (name, owner)).fetchone()
    if a is None or a['closed'] is None or mtime <= a['closed']:
        return False
    ev = c.execute("SELECT proof FROM events WHERE item_id=? AND to_state='dropped' ORDER BY id DESC LIMIT 1",
                   (a['id'],)).fetchone()
    if not ev or not ev['proof'] or json.loads(ev['proof']).get('rule') != 'first line no longer asks':
        return False
    wq.move_item(c, a, 'ready', 'reopen', who, 'reopened: %s asks again' % name, now,
                 sets={'title': first[:200], 'written': mtime, 'due': mtime + wq.ASK_DUE_S},
                 proof={'how': 'reopened', 'ref': name, 'rule': 'asks again', 'first_line': first[:120]})
    return True

def ask_rule(gc, name, first):
    """(rule, owner, sender) for a report file that asks for action, or
    (None, why, None) for one that asks but has no owner, or None for a file
    that isn't an ask."""
    if name.startswith(CLOSE_MARKERS):
        return None
    m = gc.ROUND_ASK.match(name)
    if m:
        return ('review', m.group(1), 'eng')
    if name.startswith('cos-boss-'):
        return ('record', 'cos', 'boss')
    if first.lower().startswith(ASK_FIRST_WORDS):
        m = re.match(r'^([a-z0-9]+)-to-([a-z0-9]+)-', name)
        if m:
            return ('first-line', m.group(2), m.group(1))
        return (None, 'its first line asks for action, but the name has no -to-<team> addressee', None)
    return None


_TEAM_WORD = r'(?:Eng|Design|UX|Content|Data|Marketing|Ops|Product|System|COS)'
_TEAM_LIST = r'%s(?:\s*\([a-z ]+\))?(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+)%s(?:\s*\([a-z ]+\))?)*' % (_TEAM_WORD, _TEAM_WORD)
TEAMS_HEADING = re.compile(r'^#\s+[A-Za-z]+\s+to\s+(.+?)(?:\s*\((?:copy|cc)\b[^)]*\))?\s*(?::|\((?!lead\b)|$)', re.M)
EXPECTS_FILES = re.compile(r'\b(eng|design|ux|content|data|marketing|ops|product|system|cos)-to-([a-z0-9]+)-[a-z0-9-]+\.md\b')
TEAMS_FIRST_LINE = re.compile(r'^(?:needs input|proposal|alert):\s*(?:[A-Za-z]+\s+asks\s+)?(%s)\b' % _TEAM_LIST, re.I)
EVERY_TEAM = re.compile(r'\bevery\b|\ball\s+(?:the\s+)?teams?\b|^teams\b', re.I)


def _team_names(text):
    return sorted(set(t.lower() for t in re.findall(r'\b(eng|design|ux|content|data|marketing|ops|product|system|cos)\b',
                                                    text, re.I)))


def addressed_teams(text):
    """(teams, where) for an ask to 'teams': the teams it names as addressees, copies left out, or (None, why) when it names none
    (then every team). Read from the heading "# <Sender> to <A>, <B> and <C> (copy ...): ...", else from a first line that opens
    with the list."""
    head = '\n'.join(text.splitlines()[:25])
    m = TEAMS_HEADING.search(head)
    if m:
        if EVERY_TEAM.search(m.group(0).split(':', 1)[0]):
            return None, 'its heading names every team'
        names = _team_names(m.group(1))
        if names:
            return names, 'heading'
    first = text.split('\n', 1)[0].strip()
    m = TEAMS_FIRST_LINE.match(first)
    if m:
        names = _team_names(m.group(1))
        if names:
            return names, 'first line'
    names = sorted(set(t for ln in head.splitlines() if ln.lower().startswith('expects:')
                       for t, _ in EXPECTS_FILES.findall(ln.lower())))
    if names:
        return names, 'expects lines'
    return None, 'no heading, first line or expects line names its teams'


def ask_owners(owner, sender, addressed=None):
    if owner == 'teams':
        return [t for t in FANOUT_TEAMS if t != sender and (addressed is None or t in addressed)]
    return [owner]


def _read_head(path, n=8192):
    try:
        with open(path, encoding='utf-8', errors='ignore') as f:
            return f.read(n)
    except OSError:
        return ''


def marker_how(path):
    m = re.match(r'[\s*_#>-]*([A-Za-z]+)', _first_line(path))
    w = m.group(1).lower() if m else ''
    return w if w in MARKER_HOWS else 'acted'


def review_reply(gc, ask_name, names):
    """The <team>-to-eng-review-<topic> reply that closes an Eng review ask:
    same team and topic, a round at least the ask's (no -rN is round 1)."""
    m = gc.ROUND_ASK.match(ask_name)
    if not m:
        return None
    team, topic, rnd = m.group(1), m.group(2), int(m.group(3) or 1)
    hits = []
    for n in names:
        v = gc.ROUND_VERDICT.match(n)
        if v and v.group(1) == team and v.group(2) == topic and int(v.group(3) or 1) >= rnd:
            hits.append((int(v.group(3) or 1), n))
    return sorted(hits)[0][1] if hits else None


def records_named_by_rows(c):
    """{record file: 'team:row'} for every record a to-do row's text names."""
    out = {}
    for r in c.execute("SELECT * FROM items WHERE kind='row' AND in_file=1 ORDER BY team, id"):
        text = ' '.join(x or '' for x in (r['item_text'], r['approved_by'], r['brief'], r['status_text']))
        for name in RECORD_NAME.findall(text):
            out.setdefault(name, wq.row_ref(r))
    return out


def import_asks(c, gc, notes_dir, since, now, who, asks_until=None):
    """Report files into asks, and asks closed by markers, review replies and rows. Nothing newer than now counts: a file changed after now makes no ask and closes
    none, so a rerun with --now sees the folder as it stood then (as far as file
    times tell). asks_until (default now) bounds which files make asks."""
    st = {'asks_new': 0, 'asks_closed': 0, 'asks_unread': 0, 'markers_without_ask': 0,
          'files_after_now': 0}
    until = now if asks_until is None else min(asks_until, now)
    mtimes = {}
    for n in os.listdir(notes_dir):
        p = os.path.join(notes_dir, n)
        if not n.endswith('.md') or not os.path.isfile(p):
            continue
        try:
            mtimes[n] = int(os.stat(p).st_mtime)
        except OSError:
            continue
    names = sorted(n for n, t in mtimes.items() if t <= now)
    st['files_after_now'] = len(mtimes) - len(names)
    nameset = set(names)
    known = set((r[0], r[1]) for r in c.execute(
        "SELECT source_file, owner FROM items WHERE kind='ask' AND source_file IS NOT NULL"))
    for n in names:
        p = os.path.join(notes_dir, n)
        mtime = mtimes[n]
        if mtime < since or mtime > until:
            continue
        first_seen = _first_line(p)
        if not first_seen:
            continue
        rule = ask_rule(gc, n, first_seen)
        if rule is None:
            if any(k[0] == n for k in known):
                first = _first_line(p)[:120]
                for a in c.execute("SELECT * FROM items WHERE kind='ask' AND source_file=? AND state IN"
                                   " ('ready','in_progress','blocked','parked')", (n,)).fetchall():
                    wq.move_item(c, a, 'dropped', 'close', who, 'dropped: %s (first line no longer asks)' % n, now,
                                 sets={'close_how': 'dropped', 'close_ref': n},
                                 proof={'how': 'dropped', 'ref': n, 'rule': 'first line no longer asks',
                                        'first_line': first})
                    st['asks_closed'] += 1
                    st.setdefault('closed_by', {})
                    st['closed_by']['first line no longer asks'] = st['closed_by'].get('first line no longer asks', 0) + 1
            continue
        if rule[0] is None:
            if not any(k[0] == n for k in known):
                _set_unread(c, 'ask', None, n, _first_line(p)[:200], rule[1], now)
                st['asks_unread'] += 1
            continue
        kind, owner, sender = rule
        addressed, where = addressed_teams(_read_head(p)) if owner == 'teams' else (None, None)
        for o in ask_owners(owner, sender, addressed):
            if (n, o) in known:
                if _reopen_if_asks_again(c, n, o, mtime, first_seen, who, now):
                    st['asks_reopened'] = st.get('asks_reopened', 0) + 1
                continue
            cur = c.execute(
                "INSERT INTO items (kind, team, owner, title, item_text, source_file, sender, written,"
                " state, due, created, updated) VALUES ('ask',?,?,?,?,?,?,?,'ready',?,?,?)",
                (o, o, _first_line(p)[:200], '', n, sender, mtime, mtime + wq.ASK_DUE_S, now, now))
            wq.add_event(c, now, who, 'ask_import', item_id=cur.lastrowid, to='ready',
                         why='%s ask from %s' % (kind, n),
                         proof={'rule': kind, 'file': n, 'mtime': mtime, 'sender': sender,
                                'to': owner, 'addressed': addressed, 'addressed_from': where})
            known.add((n, o))
            st['asks_new'] += 1
    # closing: one function decides, on named proof (close_ask, below)
    ev = Evidence(c, gc, notes_dir, names, mtimes)
    for a in c.execute("SELECT * FROM items WHERE kind='ask' AND source_file IS NOT NULL AND state IN"
                       " ('ready','in_progress','blocked','parked') ORDER BY id").fetchall():
        res = close_ask(ev, a)
        if res[0] != 'close':
            continue
        _, how, ref, rule, extra = res
        proof = {'how': how, 'ref': ref, 'rule': rule}
        proof.update(extra)
        wq.move_item(c, a, 'done' if how == 'acted' else 'dropped', 'close', who,
                     '%s: %s (%s)' % (how, ref, rule), now,
                     sets={'close_how': how, 'close_ref': ref}, proof=proof)
        st['asks_closed'] += 1
        st.setdefault('closed_by', {})
        st['closed_by'][rule] = st['closed_by'].get(rule, 0) + 1
    asks = set(r[0] for r in c.execute("SELECT source_file FROM items WHERE kind='ask'"))
    for n in names:
        for pre in CLOSE_MARKERS:
            if n.startswith(pre) and n[len(pre):] not in asks:
                st['markers_without_ask'] += 1
    return st


ADDRESSED = re.compile(r'^([a-z0-9]+)-to-([a-z0-9]+)-(.+)\.md$')
DATE_STAMP = re.compile(r'-20\d\d-?[01]\d-?[0-3]\d(?:-\d{4})?(?=-|$)')
ROUND_SUFFIX = re.compile(r'-r(\d+)$')
VERDICT_SUFFIX = re.compile(r'-(?:pass|change)$')
CITING_PREFIXES = ('cos-order-', 'cos-to-', 'closed-', 'kept-')
COS_OWN_SKIP = ('cos-boss-', 'cos-queue-', 'cos-handoff', 'cos-typed-word')  # not the COS acting on a record
WITHDRAWN_LINE = re.compile(r'^(?:#{1,6}\s*|>\s*)?(?!\*\s)[*_]*\s*(?:withdrawn|cancell?ed)\b[^\n]{0,40}?'
                            r'(?:\d{1,2}:\d{2}|\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b|\d{4}-\d{2}-\d{2})',
                            re.I | re.M)
EXPECTS_THIS_FILE = re.compile(r'^.*\bexpects:.*\bthis file\b', re.I | re.M)
TEAM_DISPLAY = {'cos': 'COS', 'ux': 'UX'}
STATED_TIME = re.compile(r'^[A-Z][A-Za-z]*,\s+(?:(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[a-z]*,?\s+)?'
                         r'(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2}),\s+(?:(\d{4}),\s+)?'
                         r'(\d{1,2}):(\d{2})\s*([AP]M)\s+(?:%s)\b' % wq.kitconf.ZONE_WORDS, re.M)
STATED_BACK_S = 24 * 3600  # a stated time counts only if it is at most a day before the file's birth
COS_SOURCE = re.compile(r'\s*\**\s*(COS|Boss)\b')
COS_BULLET = re.compile(r'\b[Ff]rom COS\b|\bCOS\s*[:(]|(?:^|~~)\W*COS\s*,')
NAME_TOKEN = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)+')
_TOKENS = {}  # (path, mtime, size) -> frozenset of name-like tokens


def topic_of(rest):
    """(stem, round, review) for the part of a file name after <s>-to-<o>-, without .md. The stem drops date stamps, a verdict's -pass/-change, an -rN round (no -rN is
    round 1) and a leading review-. A bare -2 or -3 stays in the stem: those name
    a different piece of work (signup-2), and replies carry them too."""
    s = DATE_STAMP.sub('', rest)
    s = VERDICT_SUFFIX.sub('', s)
    m = ROUND_SUFFIX.search(s)
    rnd = int(m.group(1)) if m else 1
    if m:
        s = s[:m.start()]
    s = DATE_STAMP.sub('', s)
    review = s.startswith('review-')
    if review:
        s = s[len('review-'):]
    return s, rnd, review


def stated_time(body, birth):
    """None if there is none, or if it is
    after the birth or more than a day before it."""
    from datetime import datetime
    m = STATED_TIME.search('\n'.join(body.splitlines()[:15]))
    if not m or birth is None:
        return None
    mon, day, year, hh, mm, ap = m.groups()
    year = int(year) if year else datetime.fromtimestamp(birth, wq.ZONE).year
    hh = int(hh) % 12 + (12 if ap == 'PM' else 0)
    try:
        t = int(datetime.strptime('%d %s %s %d %s' % (year, mon, day, hh, mm), '%Y %b %d %H %M')
                .replace(tzinfo=wq.ZONE).timestamp())
    except ValueError:
        return None
    return t if birth - STATED_BACK_S <= t <= birth else None


def file_birth(path, fallback=None):
    try:
        st = os.stat(path)
    except OSError:
        return fallback
    return int(min(getattr(st, 'st_birthtime', st.st_mtime), st.st_mtime))


def _tokens_of(path):
    try:
        st = os.stat(path)
    except OSError:
        return frozenset()
    key = (path, st.st_mtime, st.st_size)
    hit = _TOKENS.get(key)
    if hit is None:
        try:
            with open(path, encoding='utf-8', errors='ignore') as f:
                hit = frozenset(NAME_TOKEN.findall(f.read().lower()))
        except OSError:
            hit = frozenset()
        _TOKENS[key] = hit
    return hit


def _row_text(r):
    return ' '.join(x or '' for x in (r['item_text'], r['approved_by'], r['brief'], r['status_text']))


ACKS_FILE = 'cos-boss-acks.md'
ACK_LINE = re.compile(r'^- (\d{4}-\d\d-\d\d [^·]+?) · (.+?) · (.*)$')


def read_acks(notes_dir):
    """{report file: (when, words)} from a file of read marks, if you keep one. A line names one report, plus any "(with x.md)"
    beside it; a closed- prefix is dropped."""
    out = {}
    try:
        with open(os.path.join(notes_dir, ACKS_FILE), encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError:
        return out
    for line in text.splitlines():
        m = ACK_LINE.match(line.strip())
        if not m:
            continue
        when, files, words = m.group(1).strip(), m.group(2), m.group(3).strip()
        first = re.match(r'(\S+\.md)', files)
        if not first:
            continue
        main = first.group(1)
        names = [main] + re.findall(r'\(with (\S+\.md)\)', files)
        for suf in re.findall(r'\(with (-[\w-]+)\)', files):
            names.append(main[:-3] + suf + '.md')
        for n in names:
            for pre in CLOSE_MARKERS:
                if n.startswith(pre):
                    n = n[len(pre):]
            out.setdefault(n, (when, words))
    return out


class Evidence:
    """Everything the closing rules read, gathered once per import. Only files
    whose mtime is at or before `now` are here."""

    def __init__(self, c, gc, notes_dir, names, mtimes):
        self.gc, self.notes, self.names, self.mtimes = gc, notes_dir, names, mtimes
        self.nameset = set(names)
        self.named = records_named_by_rows(c)
        self.acks = read_acks(notes_dir) if ACKS_FILE in self.nameset else {}
        self.by_pair = {}  # (from, to) -> [(name, stem, round, review, mtime)]
        for n in names:
            m = ADDRESSED.match(n)
            if m and not n.startswith(CLOSE_MARKERS):
                stem, rnd, rev = topic_of(m.group(3))
                self.by_pair.setdefault((m.group(1), m.group(2)), []).append((n, stem, rnd, rev, mtimes[n]))
        self.cites = {}  # token -> [(citing file, mtime)]
        for n in names:
            if n.startswith(CITING_PREFIXES):
                for t in _tokens_of(os.path.join(notes_dir, n)):
                    self.cites.setdefault(t, []).append((n, mtimes[n]))
        # the owners' own files: <team>-to-*, changed since a day before the oldest open ask
        oldest = c.execute("SELECT MIN(written) FROM items WHERE kind='ask' AND state IN"
                           " ('ready','in_progress','blocked','parked')").fetchone()[0]
        self.own_cites = {}  # (team, token) -> [(file, mtime)]
        if oldest is not None:
            for n in names:
                m = ADDRESSED.match(n)
                if m and mtimes[n] >= oldest - 86400 and not n.startswith(CLOSE_MARKERS):
                    for t in _tokens_of(os.path.join(notes_dir, n)):
                        self.own_cites.setdefault((m.group(1), t), []).append((n, mtimes[n]))
        self.row_cites = {}  # team -> {token: row ref}
        self.cos_row_cites = {}  # team -> {token: row ref}
        self.done_orders = {}  # team -> {cos-order token: row ref}, from done rows only
        for r in c.execute("SELECT * FROM items WHERE kind='row' AND in_file=1 ORDER BY team, id"):
            d = self.row_cites.setdefault(r['team'], {})
            from_cos = COS_SOURCE.match(r['approved_by'] or '') is not None
            for t in NAME_TOKEN.findall(_row_text(r).lower()):
                d.setdefault(t, wq.row_ref(r))
                if from_cos:
                    self.cos_row_cites.setdefault(r['team'], {}).setdefault(t, wq.row_ref(r))
                if r['state'] == 'done' and t.startswith('cos-order-'):
                    self.done_orders.setdefault(r['team'], {}).setdefault(t, wq.row_ref(r))
        self.inbox_cites = {}  # team -> {token: ref} from struck Inbox bullets (moved to a row, or closed)
        self.cos_inbox_cites = {}  # the same, from bullets the COS wrote
        for r in c.execute("SELECT b.*, i.team AS r_team, i.row_label, i.row_seq FROM inbox b"
                           " LEFT JOIN items i ON i.id = b.moved_item"
                           " WHERE b.in_file=1 AND b.state IN ('moved','closed') ORDER BY b.id"):
            if r['state'] == 'moved' and r['row_label'] is not None:
                ref = 'moved to row %s' % wq.row_ref({'team': r['r_team'], 'row_label': r['row_label'],
                                                    'row_seq': r['row_seq']})
            elif r['close_how'] == 'acted' and STRUCK_NO_ROW not in (r['close_ref'] or ''):
                ref = 'Inbox bullet closed %s: %s' % (r['close_how'], r['close_ref'])
            else:
                continue  # struck with no row named: the file doesn't say it was acted on
            d = self.inbox_cites.setdefault(r['to_team'], {})
            # a bullet the COS wrote: only that shows the COS relayed one of its asks
            from_cos = COS_BULLET.search((r['text'] or '')[:80]) is not None
            for t in NAME_TOKEN.findall((r['text'] or '').lower()):
                d.setdefault(t, ref)
                if from_cos:
                    self.cos_inbox_cites.setdefault(r['to_team'], {}).setdefault(t, ref)
        self.asks = {}  # (source file, owner) -> ask id
        for r in c.execute("SELECT id, source_file, owner FROM items WHERE kind='ask' AND source_file IS NOT NULL"):
            self.asks[(r[1], r[2])] = r[0]

    def birth(self, a, body=None):
        """When the ask was written: the file's birth (the earlier of its birth and change times), or the time its own stamp line states
        if that is earlier, within a day. Saving a file again gives it a new birth, so the stated time is the steadier one."""
        b = file_birth(os.path.join(self.notes, a['source_file']), a['written'] or a['created'])
        st = stated_time(body or '', b)
        return st if st is not None and st < b else b


def close_ask(ev, a):
    """('close', how, ref, rule, proof) for an open ask that closes now, else
    ('open', [why each rule found nothing])."""
    src, owner = a['source_file'], a['owner']
    stem_all = src[:-3] if src.endswith('.md') else src
    why = []
    for pre in CLOSE_MARKERS:
        if pre + src in ev.nameset:
            ref = pre + src
            return ('close', marker_how(os.path.join(ev.notes, ref)), ref, 'marker', {})
    why.append('no closed-/kept- marker')
    if owner == 'cos' and src in ev.acks:
        when, words = ev.acks[src]
        return ('close', 'acted', '%s: %s, %s' % (ACKS_FILE, when, words[:60]), 'the boss marked it read', {})
    why.append('the boss has not marked it read')
    body = _read_head(os.path.join(ev.notes, src), 65536)
    if WITHDRAWN_LINE.search(body):
        return ('close', 'dropped', '%s: withdrawn in the file' % src, 'withdrawn in the ask', {})
    if ev.gc.ROUND_ASK.match(src):
        ref = review_reply(ev.gc, src, ev.names)
        if ref:
            return ('close', 'acted', ref, 'review reply', {})
        why.append('no review verdict from %s in this round or later' % owner)
    if src.startswith('cos-boss-'):
        if src in ev.named:
            return ('close', 'acted', ev.named[src], 'row names the record', {})
        for team in sorted(ev.row_cites):
            if stem_all in ev.row_cites[team]:
                return ('close', 'acted', ev.row_cites[team][stem_all], 'row names the record', {})
        why.append('no queue row names the record')
    born = ev.birth(a, body)
    if src.startswith('cos-boss-'):
        stem, _, _ = topic_of(src[len('cos-boss-'):-3])
        for n in ev.names:
            if n.startswith('cos-order-'):
                rest = n[len('cos-order-'):-3]
            elif n.startswith('cos-to-') and ADDRESSED.match(n):
                rest = ADDRESSED.match(n).group(3)
            elif n.startswith('cos-') and not n.startswith(COS_OWN_SKIP) and not ADDRESSED.match(n):
                rest = n[len('cos-'):-3]
            else:
                continue
            if topic_of(rest)[0] == stem and ev.mtimes[n] >= born:
                return ('close', 'acted', n, 'order on the same topic', {'ask_born': born})
        why.append('no cos-order-%s, cos-to-<team>-%s or cos-%s written after it' % (stem, stem, stem))
    m = ADDRESSED.match(src)
    if m and m.group(2) == 'teams':
        addressed, where = addressed_teams(_read_head(os.path.join(ev.notes, src)))
        if addressed is not None and owner not in addressed:
            return ('close', 'dropped', 'not addressed: its %s names %s' % (where, ', '.join(addressed)),
                    'not addressed', {})
    # step 1: a reply
    if m:
        sender, to = m.group(1), m.group(2)
        stem, rnd, review = topic_of(m.group(3))
        bound = born  # strictly after the ask (its birth, or its stated time)
        before = []
        for n, s2, r2, rev2, t2 in sorted(ev.by_pair.get((owner, sender), ()), key=lambda x: (x[4], x[0])):
            if s2 != stem:
                continue
            if review and r2 < rnd and t2 <= max(born, a['written'] or born):
                continue  # an earlier round's verdict counts only if updated after this ask's last change
            if t2 < bound:
                before.append(n)
                continue
            return ('close', 'acted', n, 'reply', {'ask_born': born, 'reply_mtime': t2})
        w = 'no %s-to-%s-%s%s written after it' % (owner, sender, 'review-' if review else '', stem)
        if review and rnd > 1:
            w += ' (round %d or later, or an earlier round\'s file updated after it)' % rnd
        if before:
            w += '; only before it: %s' % ', '.join(before[:3])
        why.append(w)
    # an answer written in the ask itself, where it asks for one there
    if EXPECTS_THIS_FILE.search(body):
        who = re.escape(TEAM_DISPLAY.get(owner, owner.capitalize()))
        hit = re.search(r'^\s*(?:[-*]\s+)?\*\*\s*%s\b[^\n*]{0,40}?\d{1,2}:\d{2}\s*[AP]M' % who, body, re.M)
        if hit:
            return ('close', 'acted', "%s: %s's line in the file" % (src, TEAM_DISPLAY.get(owner, owner.capitalize())),
                    'answered in the ask', {'line': hit.group(0).strip()[:80]})
        why.append("it asks for answers in the file; no %s line there" % TEAM_DISPLAY.get(owner, owner.capitalize()))
    # step 2: a citation
    row = ev.row_cites.get(owner, {}).get(stem_all)
    if row:
        return ('close', 'acted', row, 'cited by a row', {})
    sender_team = a['sender'] or (m.group(1) if m else None)
    if owner == 'cos':
        for team in sorted(ev.cos_row_cites):
            if team != sender_team and stem_all in ev.cos_row_cites[team]:
                return ('close', 'acted', ev.cos_row_cites[team][stem_all], 'cited by a row from the COS', {})
        if any(stem_all in ev.row_cites[t] for t in ev.row_cites if t != sender_team):
            why.append('a team row names it, but no row from the COS or the boss does')
    early = []
    record = src.startswith('cos-boss-')
    for n, t2 in sorted(ev.cites.get(stem_all, ()), key=lambda x: (x[1], x[0])):
        if n == src:
            continue
        if not record and n.startswith(('cos-order-', 'cos-to-')):
            continue
        if t2 < born:
            early.append(n)
            continue
        return ('close', 'acted', n, 'cited by a file', {'ask_born': born, 'citing_mtime': t2})
    for n, t2 in sorted(ev.own_cites.get((owner, stem_all), ()), key=lambda x: (x[1], x[0])):
        if owner == 'cos' and not record:
            break  # the COS's own files are its orders: the same rule as above
        if n != src and t2 >= born:
            return ('close', 'acted', n, "cited by the owner's own file", {'ask_born': born, 'citing_mtime': t2})
    w = 'not named in %s rows, nor in a %s file or the owner\'s own file after it' % (
        'any team\'s' if owner == 'cos' else owner,
        'cos-order-/cos-to-/closed-/kept-' if record else 'closed-/kept-')
    if early:
        w += '; named only before it, in %s' % ', '.join(early[:3])
    why.append(w)
    inb = ev.inbox_cites.get(owner, {}).get(stem_all)
    if inb:
        return ('close', 'acted', inb, 'Inbox bullet moved to a row', {})
    if owner == 'cos':
        # the COS relayed it to a team, and the team took it into a row or closed it
        # (only a bullet the COS wrote: the sender's own bullet to a team isn't the COS acting)
        cic = ev.cos_inbox_cites
        hits = sorted((not cic[t][stem_all].startswith('moved'), t) for t in cic
                      if t != sender_team and stem_all in cic[t])
        if hits:
            team = hits[0][1]
            return ('close', 'acted', '%s: %s' % (team, cic[team][stem_all]),
                    'COS Inbox bullet moved to a row', {})
    why.append('no struck %s Inbox bullet names it' % ('team' if owner == 'cos' else owner))
    # the ask's first line rests on a COS order, and the owner's row for that order is done
    orders = [t for t in NAME_TOKEN.findall(body.split('\n', 1)[0].lower()) if t.startswith('cos-order-')]
    for o in orders:
        row = ev.done_orders.get(owner, {}).get(o)
        if row:
            return ('close', 'acted', row, 'done row for the same order', {'order': o + '.md'})
    if orders:
        why.append('no done %s row names %s' % (owner, ', '.join(o + '.md' for o in orders)))
    # step 3: a newer round
    if m:
        newer = sorted((r2, n) for n, s2, r2, rev2, t2 in ev.by_pair.get((sender, to), ())
                       if s2 == stem and rev2 == review and r2 > rnd and (n, owner) in ev.asks)
        if newer:
            n = newer[0][1]
            return ('close', 'superseded', n, 'newer round',
                    {'newer_ask': ev.asks[(n, owner)], 'round': rnd, 'newer_round': newer[0][0]})
        why.append('no later round from %s to %s' % (sender, to))
    return ('open', why)


# ---------------------------------------------------------------- summary

def summary(c):
    out = {'rows_by_state': {}, 'gates_by_kind': {}, 'asks': {}, 'unread': []}
    for r in c.execute("SELECT team, state, COUNT(*) n FROM items WHERE kind='row' AND in_file=1"
                       ' GROUP BY team, state ORDER BY team, state'):
        out['rows_by_state'].setdefault(r['team'], {})[r['state']] = r['n']
    for r in c.execute("SELECT g.kind, COUNT(*) n FROM gates g JOIN items i ON i.id = g.item_id"
                       " WHERE i.state='blocked' AND g.released IS NULL GROUP BY g.kind ORDER BY g.kind"):
        out['gates_by_kind'][r['kind']] = r['n']
    out['multi_gate_items'] = [wq.row_ref(r) + ' (' + r['k'] + ')' for r in c.execute(
        "SELECT i.*, group_concat(g.kind, '+') k FROM items i JOIN gates g ON g.item_id = i.id"
        " WHERE i.state='blocked' AND g.released IS NULL GROUP BY i.id HAVING COUNT(*) > 1 ORDER BY i.team")]
    for r in c.execute("SELECT owner, CASE WHEN state IN ('done','dropped') THEN 'closed' ELSE 'open' END s,"
                       " COUNT(*) n FROM items WHERE kind='ask' GROUP BY owner, s ORDER BY owner"):
        out['asks'].setdefault(r['owner'], {'open': 0, 'closed': 0})[r['s']] = r['n']
    out['unread'] = [dict(r) for r in c.execute(
        'SELECT source, team, ref, substr(text, 1, 120) AS text, why FROM unread ORDER BY source, ref')]
    out['prose_gates'] = [wq.row_ref(r) for r in c.execute(
        "SELECT i.* FROM items i JOIN gates g ON g.item_id = i.id WHERE g.kind='prose'"
        " AND g.released IS NULL AND i.state='blocked'")]
    return out


# ---------------------------------------------------------------- writer

def refused_out(out, notes_dirs):
    """Why the writer must not write `out`, or None. Pure path logic on real
    paths: no file at a notes folder's top level, and no cos-queue-* file
    anywhere inside one."""
    rp = os.path.realpath(os.path.abspath(out))
    d, base = os.path.dirname(rp), os.path.basename(rp)
    for nd in notes_dirs:
        if not nd:
            continue
        rn = os.path.realpath(os.path.abspath(nd))
        if d == rn:
            return '%s is at the top level of the notes folder %s' % (rp, rn)
        if base.startswith('cos-queue-') and (d + os.sep).startswith(rn + os.sep):
            return '%s is a cos-queue- file inside the notes folder %s' % (rp, rn)
    return None


def other_folder(conn, db, notes):
    """Refuse to read another folder's queue files into the live database: they would count as the teams' own changes. A copy of the database takes any folder, and so does the live one once its old folder is gone (it was moved)."""
    r = conn.execute("SELECT value FROM meta WHERE key='notes_dir'").fetchone()
    if r and os.path.isdir(r['value']) and not wq.same_file(r['value'], notes) and wq.is_live(db):
        raise wq.Refused('the live database reads its queue files from %s, not %s. To try another folder, import into a'
                         ' copy with --db. If you moved to the new folder for good, rename or remove the old one first. Nothing written' % (r['value'], notes))


def guarded_notes_dirs(conn=None, extra=()):
    dirs = [DEFAULT_NOTES] + [x for x in extra if x]
    if conn is not None:
        try:
            r = conn.execute("SELECT value FROM meta WHERE key='notes_dir'").fetchone()
            if r and r[0]:
                dirs.append(r[0])
        except sqlite3.Error:
            pass
    return dirs


def write_out(out, text, notes_dirs):
    why = refused_out(out, notes_dirs)
    if why:
        raise wq.Refused('the writer will not write here: %s' % why)
    tmp = out + '.wq-tmp'
    why = refused_out(tmp, notes_dirs)
    if why:
        raise wq.Refused('the writer will not write here: %s' % why)
    with open(tmp, 'wb') as f:
        f.write(text.encode('utf-8'))
    os.replace(tmp, out)


TIME_TEXT = re.compile(r'time\s+\d{4}-\d{2}-\d{2} \d{1,2}:\d{2}\s+(.+)', re.I | re.S)


def writer_gate_text(c, g):
    """One gate as gate_check's parse() reads it, rebuilt from the gate's data. - time: the time in your zone, and the reason kept in its text; a gate
      with no reason of three words (one migrated from version 1) says
      'reason not recorded', so the row still reads. - row: an item id is written as the row it names (row <team> <label>). - file: the bare name (gate_check reads names in the notes folder)."""
    kind, arg = g['kind'], g['arg']
    if kind == 'time':
        m = TIME_TEXT.fullmatch((g['text'] or '').strip())
        reason = m.group(1) if m and not wq.reason_problem(m.group(1)) else None
        return wq.gate_text('time', arg, reason=reason)
    if kind == 'row':
        ref = str(arg)
        if re.fullmatch(r'\d+', ref):
            it = c.execute('SELECT * FROM items WHERE id=?', (int(ref),)).fetchone()
            if it is not None and it['kind'] == 'row':
                ref = wq.row_ref(it)
        return 'row %s' % ref.replace(':', ' ', 1)
    return wq.gate_text(kind, arg, g['after'])


def canonical_status(c, item, gates):
    s = item['state']
    note = wq.note_of(c, item)   # wq's --note, kept until the row's next move
    if s == 'blocked':
        if note:
            return 'blocked (needs: %s) [gate: %s]' % (note, '; '.join(writer_gate_text(c, g) for g in gates))
        if any(g['kind'] == 'prose' for g in gates):
            return 'blocked (%s)' % '; '.join(g['text'] or '' for g in gates)
        return 'blocked [gate: %s]' % '; '.join(writer_gate_text(c, g) for g in gates)
    # Words every file reader already knows: gate_check counts 'withdrawn' as closed, and
    # 'dropped' is closed for nobody but the importer. 'failed' stays: a failed row is not closed.
    return {'in_progress': 'in progress', 'dropped': 'withdrawn'}.get(s, s) + (' ' + note if note else '')


def render_row(c, item):
    # The Status as written, while wq hasn't moved the row since it was read and
    # the state is still the one read from it (or it was never read).
    status_same = item['status_text'] is not None and not item['status_moved'] and (
        item['status_state'] is None or item['state'] == item['status_state'])
    if status_same and item['row_raw'] is not None:
        return item['row_raw']
    status = item['status_text'] if status_same else canonical_status(c, item, wq.active_gates(c, item['id']))
    cells = [item['row_label'], item['item_text'], item['approved_by'] or '', item['brief'] or '', status]
    return '| ' + ' | '.join(cells) + ' |'


def render_bullet(c, e):
    if e['line_raw'] is not None and e['state'] == e['line_state']:
        return e['line_raw']
    core = e['bkey'] or e['text']
    note = wq.note_of(c, inbox_id=e['id'])
    if e['state'] == 'moved':
        it = c.execute('SELECT * FROM items WHERE id=?', (e['moved_item'],)).fetchone()
        return '- (moved to row %s%s) ~~%s~~' % (it['row_label'], ': ' + note if note else '', core)
    if e['state'] == 'closed' and e['close_how'] == 'read' and e['read_at']:
        return '- %s ~~%s~~' % (receipt_text(e['read_at'], note), core)
    if e['state'] == 'closed':
        return '- %s~~%s~~' % ('(%s) ' % note if note else '', core)
    return '- %s' % core


def render_team_lines(c, team):
    """The rendered file as (key, line) pairs, one per line, in order. A key is
    ('text', pos), ('item', id) or ('inbox', id): the write-through uses the keys
    to check that a change moved only its own lines."""
    if c.execute('SELECT 1 FROM docs WHERE team=?', (team,)).fetchone() is None:
        raise wq.WqError('no queue file for %s was ever imported' % team)
    out, last_row, last_bullet, inbox_at, first_bullet, keys, table_at = [], None, None, None, None, set(), None
    live_last, below, lows = None, set(), []   # the live Inbox's last bullet; the words of every bullet under a heading below it
    in_first = False
    doc = c.execute('SELECT * FROM doc_lines WHERE team=? ORDER BY pos', (team,)).fetchall()
    heads = [d for d in doc if d['kind'] == 'text' and d['text'].startswith('## Inbox')]   # parse_queue's own test
    live = next((d['pos'] for d in heads if d['text'].strip() == '## Inbox'), heads[0]['pos'] if heads else None)
    for d in doc:
        if d['kind'] == 'text':
            cont = last_bullet is not None and last_bullet == len(out) and d['text'][:1] in (' ', '\t') \
                and d['text'].strip() != ''
            out.append((('text', d['pos']), d['text']))
            if cont:
                last_bullet = len(out)
                if in_first:
                    live_last = len(out)
            if table_at is None and set(d['text'].strip()) == set('|-'):
                table_at = len(out)
            if d['text'].startswith('## '):
                in_first = d['pos'] == live
                if in_first:
                    inbox_at = len(out)  # an empty Inbox takes its first bullet right after the heading
        elif d['kind'] == 'row':
            out.append((('item', d['item_id']),
                        render_row(c, c.execute('SELECT * FROM items WHERE id=?', (d['item_id'],)).fetchone())))
            last_row = len(out)
        else:
            if first_bullet is None and in_first:   # an older Inbox section never takes a new ask
                first_bullet = len(out)
            e = c.execute('SELECT * FROM inbox WHERE id=?', (d['inbox_id'],)).fetchone()
            out.append((('inbox', d['inbox_id']), render_bullet(c, e)))
            keys.add(e['bkey'])
            last_bullet = len(out)
            if in_first:
                live_last = len(out)
            elif inbox_at is not None:
                below.add(e['bkey'])
    new_rows = [(('item', r['id']), render_row(c, r)) for r in c.execute(
        "SELECT * FROM items i WHERE kind='row' AND team=? AND NOT EXISTS (SELECT 1 FROM doc_lines d"
        " WHERE d.item_id = i.id) AND NOT EXISTS (SELECT 1 FROM events e WHERE e.item_id = i.id"
        " AND e.action IN ('import', 'import_gone', 'archive')) ORDER BY row_no, id", (team,)).fetchall()]
    tops, twins = [], []
    for r in c.execute('SELECT * FROM inbox b WHERE to_team=? AND bkey IS NULL AND NOT EXISTS (SELECT 1 FROM'
                       ' doc_lines d WHERE d.inbox_id = b.id) ORDER BY id', (team,)).fetchall():
        line = render_bullet(c, r)
        k = bullet_key(line)
        (lows if k in below else twins if k in keys else tops).append((('inbox', r['id']), line))
        keys.add(k)
    # insert at the later place first, so the earlier place's index still holds
    adds = []
    under = inbox_at if inbox_at is not None else len(out)
    if lows:
        adds.append((last_bullet, lows))
    if twins:
        adds.append((live_last if live_last is not None else under, twins))
    if tops:
        adds.append((first_bullet if first_bullet is not None else under, tops[::-1]))
    if new_rows:
        adds.append((last_row if last_row is not None else (table_at if table_at is not None else len(out)), new_rows))
    for at, lines in sorted(adds, key=lambda x: -x[0]):
        out[at:at] = lines
    return out


def old_place(lines, key):
    """True when this bullet sits under an Inbox heading that isn't the live one, where nobody looks for a new ask."""
    heads = [t for k, t in lines if k[0] == 'text' and t.startswith('## Inbox')]
    live = next((t for t in heads if t.strip() == '## Inbox'), heads[0] if heads else None)
    under, seen = None, False                                             # the first heading with the live one's words
    for k, t in lines:
        if k[0] == 'text' and t.startswith('## '):
            under = t == live and not seen
            seen = seen or under
        elif k == key:
            return live is not None and not under
    return False


def render_team(c, team):
    return '\n'.join(line for _, line in render_team_lines(c, team))


# ---------------------------------------------------------------- commands

def _since(args, now):
    if args.since:
        return wq.parse_time(args.since, now)
    return now - ASK_WINDOW_S


def cmd_import(args, ctx):
    who = args.who or os.environ.get('WQ_WHO') or IMPORT_WHO
    now = wq.now_of(args)
    notes = os.path.realpath(args.notes_dir)     # the folder itself: a link to it may go one day
    if not os.path.isdir(notes):
        raise wq.WqError('no notes folder at %s' % notes)
    gc = load_gate_check(args.gate_check)
    fault = word_list_fault()   # read before any transaction: a slow file holds up no other writer
    conn = wq.connect(args.db, ctx)
    other_folder(conn, args.db, notes)
    files, problems, counts = {}, {}, {}
    for team in TEAMS:
        path = os.path.join(notes, 'cos-queue-%s.md' % team)
        if not os.path.exists(path):
            files[team] = 'no file'
            continue
        with open(path, 'rb') as f:
            data = f.read()  # read once; everything below uses these bytes
        try:
            counts[team] = wq.run_tx(conn, ctx, lambda c, team=team, data=data, path=path:
                                     import_team(c, gc, team, data, path, notes, now, who))
            files[team] = 'imported'
        except wq.WqError as e:
            files[team] = 'not imported'
            problems[team] = str(e)
    ask_counts = None
    if not args.no_asks:
        since = _since(args, now)
        until = wq.parse_time(args.asks_until, now) if args.asks_until else None
        ask_counts = wq.run_tx(conn, ctx, lambda c: import_asks(c, gc, notes, since, now, who, until))
    wq.run_tx(conn, ctx, lambda c: c.execute(
        "INSERT INTO meta (key, value) VALUES ('notes_dir', ?) ON CONFLICT (key) DO UPDATE SET"
        ' value=excluded.value', (notes,)))
    summ = summary(conn)
    payload = {'ok': not problems, 'files': files, 'problems': problems, 'counts': counts,
               'asks': ask_counts, 'summary': summ, 'busy_retries': ctx.busy_retries, 'word_list': fault}
    lines = ['%s: %s %s' % (t, files[t], json.dumps(counts.get(t, problems.get(t, '')), sort_keys=True))
             for t in TEAMS]
    if ask_counts is not None:
        lines.append('asks: %s' % json.dumps(ask_counts, sort_keys=True))
    lines.append('unread: %d' % len(summ['unread']))
    if fault:
        lines.append(fault)
    wq.emit(args, payload, lines)
    return 0 if not problems else 1


def cmd_render(args, ctx):
    conn = wq.connect_ro(args.db)
    dirs = guarded_notes_dirs(conn)
    why = refused_out(args.out, dirs)
    if why:
        raise wq.Refused('the writer will not write here: %s' % why)
    text = render_team(conn, args.team)
    write_out(args.out, text, dirs)
    data = text.encode('utf-8')
    wq.emit(args, {'ok': True, 'team': args.team, 'out': os.path.abspath(args.out), 'bytes': len(data),
                   'sha256': hashlib.sha256(data).hexdigest()},
            ['wrote %s (%d bytes)' % (args.out, len(data))])
    return 0


def first_difference(a, b):
    la, lb = a.split(b'\n'), b.split(b'\n')
    for i in range(max(len(la), len(lb))):
        x = la[i] if i < len(la) else None
        y = lb[i] if i < len(lb) else None
        if x != y:
            return {'line': i + 1,
                    'source': None if x is None else x[:200].decode('utf-8', 'replace'),
                    'rendered': None if y is None else y[:200].decode('utf-8', 'replace')}
    return None


def roundtrip_team(gc, team, data, path, notes, scratch, now, who, dirs):
    """Import these bytes into a fresh temp database, render, write to scratch, compare."""
    tmp = tempfile.mkdtemp(prefix='wq-rt-')
    ctx = wq.Ctx()
    try:
        conn = wq.connect(os.path.join(tmp, 'rt.db'), ctx)
        counts = wq.run_tx(conn, ctx, lambda c: import_team(c, gc, team, data, path, notes, now, who))
        text = render_team(conn, team)
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    out = os.path.join(scratch, 'cos-queue-%s.md' % team)
    write_out(out, text, dirs)
    with open(out, 'rb') as f:
        got = f.read()
    diff = first_difference(data, got)
    return {'team': team, 'identical': diff is None, 'source_bytes': len(data), 'rendered_bytes': len(got),
            'source_sha256': hashlib.sha256(data).hexdigest(), 'first_difference': diff,
            'rows': counts['rows_new'], 'rows_unread': counts['rows_unread'],
            'inbox': counts['inbox_new'], 'out': out}


def cmd_roundtrip(args, ctx):
    now = wq.now_of(args)
    notes = os.path.abspath(args.notes_dir)
    scratch = os.path.abspath(args.scratch)
    dirs = guarded_notes_dirs(None, [notes])
    why = refused_out(os.path.join(scratch, 'cos-queue-x.md'), dirs)
    if why:
        raise wq.Refused('the read-back check will not write here: %s' % why)
    os.makedirs(scratch, exist_ok=True)
    gc = load_gate_check(args.gate_check)
    results = []
    for team in TEAMS:
        path = os.path.join(notes, 'cos-queue-%s.md' % team)
        if not os.path.exists(path):
            results.append({'team': team, 'identical': None, 'note': 'no file'})
            continue
        with open(path, 'rb') as f:
            data = f.read()
        try:
            results.append(roundtrip_team(gc, team, data, path, notes, scratch, now, IMPORT_WHO, dirs))
        except wq.WqError as e:
            results.append({'team': team, 'identical': False, 'error': str(e)})
    n_files = sum(1 for r in results if r.get('note') != 'no file')
    n_same = sum(1 for r in results if r['identical'])
    lines = []
    for r in results:
        if r.get('note'):
            lines.append('%s: %s' % (r['team'], r['note']))
        elif r.get('error'):
            lines.append('%s: NOT IDENTICAL (%s)' % (r['team'], r['error']))
        elif r['identical']:
            lines.append('%s: identical (%d bytes, %d rows, %d unread, %d bullets)' % (
                r['team'], r['source_bytes'], r['rows'], r['rows_unread'], r['inbox']))
        else:
            lines.append('%s: NOT IDENTICAL at line %d' % (r['team'], r['first_difference']['line']))
    lines.append('%d of %d files identical' % (n_same, n_files))
    wq.emit(args, {'ok': n_same == n_files, 'results': results, 'files': n_files, 'identical': n_same,
                   'now': now}, lines)
    return 0 if n_same == n_files else 1


def add_parsers(sub, common):
    i = sub.add_parser('import', parents=[common], help='read the queue and report files into the database')
    i.add_argument('--notes-dir', required=True)
    i.add_argument('--since', help='asks from report files changed since this (default 72 hours ago)')
    i.add_argument('--no-asks', action='store_true', help='queue files only')
    i.add_argument('--asks-until', help='asks only from report files changed by this time (default --now);'
                   ' closes still count up to --now (for reruns)')
    i.add_argument('--gate-check', default=GATE_CHECK_PATH, help='gate_check.py (read only)')
    i.set_defaults(fn=cmd_import)

    r = sub.add_parser('render', parents=[common], help="rebuild a team's queue file into --out")
    r.add_argument('--team', required=True)
    r.add_argument('--out', required=True, help='outside the notes folder top level; never a cos-queue- file in it')
    r.set_defaults(fn=cmd_render)

    t = sub.add_parser('roundtrip', parents=[common], help='import, render and compare each queue file')
    t.add_argument('--notes-dir', required=True)
    t.add_argument('--scratch', required=True)
    t.add_argument('--gate-check', default=GATE_CHECK_PATH, help='gate_check.py (read only)')
    t.set_defaults(fn=cmd_roundtrip)
