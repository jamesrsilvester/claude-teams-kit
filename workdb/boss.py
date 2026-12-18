"""wq boss: what waits on the person in charge, their standing grants, and launches waiting to be read.

Only the COS files, asks and records an answer (--who cos). `answer` needs the person's words as typed and the record file
that holds them. It marks the rows the ask held, adds a bullet to the owning team's Inbox and a line to the ledger
(boss-verdicts.tsv), all or nothing. The rows open on the next gate check, never here. Output with --json is one line; an
error is {"api": 1, "error": "..."} and a nonzero exit. Standard library only, Python 3.9."""
import csv
import io
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import wq

API = 1
NEEDS_VERSION = 4
ASK_KINDS = ('decision', 'merge', 'gated', 'ack', 'launch_read')
ASK_STATES = ('filed', 'open', 'asked', 'answered', 'skipped', 'held', 'withdrawn')
ASK_HOWS = ('typed', 'relayed')
GRANT_STATES = ('active', 'narrowed', 'superseded', 'withdrawn', 'ended')
LAUNCH_STATES = ('waiting', 'read', 'too_few', 'flagged', 'none')
PREFIX = {'asks': 'a', 'grants': 'g', 'launches': 'l'}
REVIEW_DAYS = 30


class ApiError(Exception):
    def __init__(self, msg, code=1):
        Exception.__init__(self, msg)
        self.code = code


# ---------------------------------------------------------------- reads

def _open(path):
    try:
        conn = wq.connect_ro(path)
    except wq.WqError as e:
        raise ApiError(str(e))
    ver = conn.execute('PRAGMA user_version').fetchone()[0]
    if ver < NEEDS_VERSION:
        conn.close()
        raise ApiError('the database is at version %d; asks need version %d'
                       ' (any wq change command migrates it)' % (ver, NEEDS_VERSION))
    return conn


def holds_of(conn, ask_id):
    return ['%s:%s' % (r['team'], r['row_label']) for r in conn.execute(
        'SELECT team, row_label FROM ask_holds WHERE ask_id=? ORDER BY team, row_label', (ask_id,))]


def ask_dict(conn, row):
    d = dict(row)
    d['holds'] = holds_of(conn, d['id'])
    d['outcome'] = wq.ask_outcome(conn, d['id'])   # yes, no, or None: not answered, or imported in words only
    return d


def _num(ask_id):
    return int(ask_id.split('-', 1)[1])


def _print(args, payload, lines):
    if args.json:
        print(json.dumps(payload, sort_keys=True))
    else:
        for line in lines:
            print(line)


def _line(a):
    return '%s [%s] %s %s: %s' % (a['id'], a['state'], a['kind'], a['owner_team'], a['title'])


def _run(args, fn):
    try:
        return fn()
    except ApiError as e:
        if args.json:
            print(json.dumps({'api': API, 'error': str(e)}, sort_keys=True))
        else:
            sys.stderr.write('wq boss: %s\n' % e)
        return e.code


def cmd_show(args, ctx):
    def go():
        conn = _open(args.db)
        try:
            row = conn.execute('SELECT * FROM asks WHERE id=?', (args.ask,)).fetchone()
            if row is None:
                raise ApiError('no such ask')
            a = ask_dict(conn, row)
        finally:
            conn.close()
        payload = dict(a)
        payload['api'] = API
        lines = [_line(a)]
        for k in ('source', 'filed_at', 'asked_at', 'until_at', 'until_words', 'proposed_words',
                  'boss_words', 'how', 'record_file', 'card_id', 'team_ask_file', 'answered_at'):
            if a[k] is not None:
                lines.append('  %s: %s' % (k, a[k]))
        if a['holds']:
            lines.append('  holds: %s' % ', '.join(a['holds']))
        _print(args, payload, lines)
        return 0
    return _run(args, go)


def cmd_list(args, ctx):
    def go():
        conn = _open(args.db)
        try:
            q, params = 'SELECT * FROM asks', []
            if args.state:
                q += ' WHERE state=?'
                params.append(args.state)
            rows = [ask_dict(conn, r) for r in conn.execute(q, params)]
        finally:
            conn.close()
        rows.sort(key=lambda a: _num(a['id']))
        _print(args, {'api': API, 'asks': rows}, [_line(a) for a in rows] or ['no asks'])
        return 0
    return _run(args, go)


def next_id(c, table):
    """The next id for asks, grants or launches: one past the highest number
    (a numeric max: a text max puts a-9 above a-10)."""
    p = PREFIX[table]
    n = c.execute("SELECT MAX(CAST(substr(id, 3) AS INTEGER)) FROM %s" % table).fetchone()[0]
    return '%s-%d' % (p, (n or 0) + 1)


def iso_plus_days(iso, days):
    """An ISO time with offset, plus whole days, in the same offset."""
    t = datetime.fromisoformat(iso)
    if t.tzinfo is None:
        raise ValueError('a time needs its offset: %r' % iso)
    return (t + timedelta(days=days)).isoformat(timespec='seconds')


def _row_json(c, table, key):
    r = c.execute('SELECT * FROM %s WHERE id=?' % table, (key,)).fetchone()
    return json.dumps(dict(r), sort_keys=True) if r is not None else None


def _event(c, table, ref_id, at, who, what, before, after):
    c.execute('INSERT INTO boss_events (tbl, ref_id, at, who, what, before_json, after_json)'
              ' VALUES (?, ?, ?, ?, ?, ?, ?)', (table, ref_id, at, who, what, before, after))


def _insert_row(c, table, who, at, fields):
    """Insert one row and its insert event, inside the caller's transaction. Returns its id."""
    key = next_id(c, table)
    cols = dict(fields)
    cols.update(id=key, created_at=at, updated_at=at)
    names = sorted(cols)
    c.execute('INSERT INTO %s (%s) VALUES (%s)' % (table, ', '.join(names), ', '.join('?' * len(names))),
              [cols[n] for n in names])
    _event(c, table, key, at, who, 'insert', None, _row_json(c, table, key))
    return key


def _insert(conn, ctx, table, who, at, fields, after_fn=None):
    out = {}

    def tx(c):
        key = next_id(c, table)
        cols = dict(fields)
        cols.update(id=key, created_at=at, updated_at=at)
        names = sorted(cols)
        c.execute('INSERT INTO %s (%s) VALUES (%s)' % (table, ', '.join(names), ', '.join('?' * len(names))),
                  [cols[n] for n in names])
        if after_fn is not None:
            after_fn(c, key)
        _event(c, table, key, at, who, 'insert', None, _row_json(c, table, key))
        out['id'] = key
    wq.run_tx(conn, ctx, tx)
    return out['id']


def insert_ask(conn, ctx, who, at, holds=(), **fields):
    """Insert an ask and the rows it holds ('team:label' strings). Returns its id."""
    pairs = []
    for h in holds:
        team, _, label = h.partition(':')
        if not team or not label:
            raise ValueError('a held row is team:label, not %r' % h)
        pairs.append((team, label))

    def add_holds(c, key):
        for team, label in pairs:
            c.execute('INSERT INTO ask_holds (ask_id, team, row_label) VALUES (?, ?, ?)', (key, team, label))
            _event(c, 'ask_holds', key, at, who, 'hold',
                   None, json.dumps({'ask_id': key, 'team': team, 'row_label': label}, sort_keys=True))
    return _insert(conn, ctx, 'asks', who, at, fields, add_holds)


def insert_grant(conn, ctx, who, at, **fields):
    """Insert a grant. review_at defaults to typed_at + 30 days. Returns its id."""
    fields = dict(fields)
    if fields.get('review_at') is None:
        fields['review_at'] = iso_plus_days(fields['typed_at'], REVIEW_DAYS)
    return _insert(conn, ctx, 'grants', who, at, fields)


def insert_launch(conn, ctx, who, at, **fields):
    """Insert a launch. Returns its id."""
    return _insert(conn, ctx, 'launches', who, at, fields)


COS = 'cos'
DATA = 'data'
ID_RE = {'asks': re.compile(r'a-[1-9]\d*'), 'grants': re.compile(r'g-[1-9]\d*'),
         'launches': re.compile(r'l-[1-9]\d*')}
NOUN = {'asks': 'ask', 'grants': 'grant', 'launches': 'launch'}
HOLD_REF = re.compile(r'([A-Za-z]+):([^\s:~|]+)')
TAG = re.compile(r'\[gate:\s*([^\]]*)\]', re.I)   # as gate_check reads a tag
BOSS_PART = re.compile(r'boss(?:\s+([\w-]+))?', re.I)

ASK_MOVES = {
    'open':     (('filed',), 'open'),
    'ask':      (('open',), 'asked'),
    'skip':     (('open', 'asked', 'skipped'), 'skipped'),
    'unskip':   (('skipped',), 'open'),
    'hold':     (('open', 'asked'), 'held'),
    'unhold':   (('held',), 'open'),
    'withdraw': (('filed', 'open', 'asked', 'skipped', 'held'), 'withdrawn'),
}
COS_ONLY = ('ask', 'skip', 'unskip', 'hold', 'unhold')
OWNER_OR_COS = ('open', 'withdraw')
GRANT_MOVES = {
    'narrow':    (('active',), 'narrowed'),
    'supersede': (('active', 'narrowed'), 'superseded'),
    'withdraw':  (('active', 'narrowed'), 'withdrawn'),
    'end':       (('active', 'narrowed'), 'ended'),
}
GRANT_DUE_STATES = ('active', 'narrowed')
LAUNCH_MOVES = {
    'read':    (('waiting', 'too_few'), 'read'),
    'too-few': (('waiting', 'too_few'), 'too_few'),
    'flag':    (('waiting', 'too_few'), 'flagged'),
}


def _is(who, name):
    return who.strip().lower() == name


def _clock(args):
    now = wq.now_of(args)
    return now, datetime.fromtimestamp(now, wq.ZONE).isoformat(timespec='seconds')


def parse_iso(text, what):
    """An ISO time with its offset, checked. Returns the text as given."""
    try:
        t = datetime.fromisoformat(text)
    except (TypeError, ValueError):
        raise wq.WqError('%s is not an ISO time: %r' % (what, text))
    if t.tzinfo is None:
        raise wq.WqError('%s needs its offset (2027-03-02T09:00:00-05:00): %r' % (what, text))
    return text


def _check_id(table, key):
    if not ID_RE[table].fullmatch(key or ''):
        raise wq.WqError('%r is not a %s id (%s-<n>)' % (key, NOUN[table], PREFIX[table]))
    return key


def _get(c, table, key):
    r = c.execute('SELECT * FROM %s WHERE id=?' % table, (key,)).fetchone()
    if r is None:
        raise wq.WqError('no %s %s' % (NOUN[table], key))
    return r


def _set(c, table, row, who, at, what, sets, answering=False):
    """Change one row, guarded on the state it was read in, with its event."""
    if table == 'asks' and sets.get('state') == 'answered' and not answering:
        raise wq.Refused('%s: answering is `wq boss answer`, not a move' % row['id'])
    before = json.dumps(dict(row), sort_keys=True)
    sets = dict(sets, updated_at=at)
    cols = sorted(sets)
    cur = c.execute('UPDATE %s SET %s WHERE id=? AND state=?' % (table, ', '.join('%s=?' % k for k in cols)),
                    [sets[k] for k in cols] + [row['id'], row['state']])
    if cur.rowcount != 1:
        raise wq.Refused('%s changed under us; try again' % row['id'])
    _event(c, table, row['id'], at, who, what, before, _row_json(c, table, row['id']))


def _move_check(key, state, moves, cmd):
    frm, to = moves[cmd]
    if state not in frm:
        raise wq.Refused('%s: %s moves %s -> %s; it is %s' % (key, cmd, '|'.join(frm), to, state))
    return to


def _mark(c):
    return c.execute('SELECT COALESCE(MAX(id), 0) FROM boss_events').fetchone()[0]


def _since(c, mark):
    return [r[0] for r in c.execute('SELECT id FROM boss_events WHERE id > ? ORDER BY id', (mark,))]


def _fail(args, msg, code, refused):
    if args.json:
        print(json.dumps({'api': API, 'ok': False, 'error': msg, 'code': code, 'refused': refused},
                         sort_keys=True))
    else:
        sys.stderr.write('wq boss: %s%s\n' % ('refused: ' if refused else '', msg))
    return code


def _write(args, ctx, tx, show, side=None):
    """Run tx(c) in one transaction (the write-through's hooks included when it is
    on). tx returns (table, id); show(c, table, id) gives (payload, text lines). Errors come back as JSON with "api": 1, after the rollback. side, when
    given, is a SideFiles: files written outside the database (the ledger, a
    card) that are put back when the transaction does not commit."""
    try:
        if side is not None:
            side.lock()
        try:
            conn = wq.connect(args.db, ctx)
            try:
                out = {}

                def run(c):
                    if side is not None:
                        side.undo()  # a busy retry runs tx again: take back the last attempt's writes first
                    mark = _mark(c)
                    out['ref'] = tx(c)
                    out['events'] = _since(c, mark)
                try:
                    wq.run_tx(conn, ctx, run)
                except BaseException:
                    if side is not None:
                        side.undo()
                    raise
                if side is not None:
                    side.committed()
                payload, lines = show(conn, *out['ref'])
            finally:
                conn.close()
        finally:
            if side is not None:
                side.unlock()
    except wq.DryRun:
        raise
    except wq.WqError as e:
        return _fail(args, str(e), e.code, isinstance(e, wq.Refused))
    except sqlite3.IntegrityError as e:
        return _fail(args, 'refused by the database: %s' % e, 2, True)
    payload.update(api=API, ok=True, action='boss %s' % _action(args), events=out['events'],
                   busy_retries=ctx.busy_retries)
    wq.emit(args, payload, lines)
    return 0


def _action(args):
    sub = getattr(args, 'grant_cmd', None) or getattr(args, 'launch_cmd', None)
    return '%s %s' % (args.boss_cmd, sub) if sub else args.boss_cmd


def _show_row(c, table, key):
    r = c.execute('SELECT * FROM %s WHERE id=?' % table, (key,)).fetchone()
    if table == 'asks':
        a = ask_dict(c, r)
        return {'ask': a}, [_line(a)]
    d = dict(r)
    if table == 'grants':
        return {'grant': d}, [_grant_line(d)]
    d['waiting'] = launch_waiting(c, key)
    lines = [_launch_line(d)]
    if d['waiting']:
        lines.append('  waiting: %s' % ', '.join(d['waiting']))
    return {'launch': d}, lines


def _grant_line(g):
    return '%s [%s] %s: %s (review %s)' % (g['id'], g['state'], g['class'], g['boss_words'], g['review_at'])


def _launch_line(l):
    return '%s [%s] %s %s%s' % (l['id'], l['state'], l['team'], l['change_ref'],
                                ' read %s' % l['read_at'] if l['read_at'] else '')


# ---- asks: file, and the --holds tag

def _hold_pairs(holds):
    pairs = []
    for h in holds or ():
        m = HOLD_REF.fullmatch(h.strip())
        if not m:
            raise wq.WqError('a held row is TEAM:ROW (no ~ forms), not %r' % h)
        pair = (m.group(1).lower(), m.group(2))
        if pair in pairs:
            raise wq.WqError('%s:%s is named twice in --holds' % pair)
        pairs.append(pair)
    return pairs


def tag_status(status, ask_id):
    """The Status with its bare boss tag tied to this ask. A tag that already names a card, a record or another ask is refused
    (re-gate that row by hand)."""
    named, bare = [], [0]

    def fix(m):
        inner = m.group(1)
        parts = inner.split(';')
        out = []
        for p in parts:
            jm = BOSS_PART.fullmatch(p.strip())
            if jm and jm.group(1) is None:
                bare[0] += 1
                p = p.replace(p.strip(), 'boss %s' % ask_id, 1)
            elif jm:
                named.append(jm.group(1))
            out.append(p)
        new_inner = ';'.join(out)
        if new_inner == inner:
            return m.group(0)
        whole, at = m.group(0), m.start(0)
        return whole[:m.start(1) - at] + new_inner + whole[m.end(1) - at:]
    new = TAG.sub(fix, status)
    if ask_id in named:
        raise wq.Refused('its Status already names %s' % ask_id)
    if bare[0]:
        return new
    if named:
        raise wq.Refused('its Status already waits on boss %s; re-gate it by hand' % ', '.join(named))
    return status.rstrip() + ' [gate: boss %s]' % ask_id


def _notes_of(c, ctx, team):
    wt = getattr(ctx, 'wt', None)
    if wt is not None:
        return wt.notes
    import queue_import as qi
    d = c.execute('SELECT path FROM docs WHERE team=?', (team,)).fetchone()
    return os.path.dirname(d['path']) if d is not None else qi.DEFAULT_NOTES


def _tag_row(c, ctx, item, ask_id, who, now):
    """Tie the row's boss gate to the ask, with one events row on the item, so the write-through rewrites that row."""
    import queue_import as qi
    ref = '%s:%s' % (item['team'], item['row_label'])
    gates = wq.active_gates(c, item['id'])
    status_same = item['status_text'] is not None and not item['status_moved'] and (
        item['status_state'] is None or item['state'] == item['status_state'])
    cur = item['status_text'] if status_same else qi.canonical_status(c, item, gates)
    try:
        new = tag_status(cur, ask_id)
    except wq.Refused as e:
        raise wq.Refused('%s: %s' % (ref, e))
    gc = ctx.wt.gc() if getattr(ctx, 'wt', None) is not None else qi.load_gate_check()
    m = qi.map_status(gc, new, _notes_of(c, ctx, item['team']), now)
    if m['unread'] or m['state'] != 'blocked' or \
            ('boss', ask_id) not in [(g['kind'], g['arg']) for g in m['gates']]:
        raise wq.Refused('%s would not read as waiting on %s (Status %r): a held row must be blocked or'
                         ' waiting; block it first' % (ref, ask_id, new))
    if item['state'] == 'blocked' and _regate_in_place(c, item['id'], m['gates'], now):
        upd = {'state': 'blocked', 'status_state': 'blocked', 'updated': now}
    else:
        upd = qi._apply_state(c, item, m, item['team'], now, new)
    upd.update(status_text=new, status_moved=0, row_raw=None)
    if not upd.get('hold_kind', item['hold_kind']) or upd.get('hold_kind', item['hold_kind']) == 'boss':
        upd.update(hold_kind='boss', hold_clock=None, hold_reason=boss_hold_reason(ask_id))
    cols = sorted(upd)
    c.execute('UPDATE items SET %s WHERE id=?' % ', '.join('%s=?' % k for k in cols),
              [upd[k] for k in cols] + [item['id']])
    wq.add_event(c, now, who, 'boss_hold', item_id=item['id'], frm=item['state'], to=upd['state'],
                 why='held by ask %s' % ask_id, proof={'ask': ask_id, 'status_was': cur, 'status': new,
                                                       'hold': dict((k, upd.get(k, item[k])) for k in wq.HOLD_COLS)})
    return new


def boss_hold_reason(ask_id):
    return "the boss's word on ask %s" % ask_id


def _regate_in_place(c, item_id, gates, now, boss_was=None):
    """Replace the item's gates without moving its state. boss_was is None when an ask takes the hold (bare -> a-<n>), and the
    ask id when a withdrawal puts it back (a-<n> -> bare)."""
    import queue_import as qi
    active = wq.active_gates(c, item_id)
    keep, used = [], set()
    for g in gates:
        sig = qi.gate_sig([dict(g, after=g.get('after'))])
        hit = next((a for a in active if a['id'] not in used and qi.gate_sig([a]) == sig), None)
        if hit is None and g['kind'] == 'boss':
            hit = next((a for a in active if a['id'] not in used and a['kind'] == 'boss'
                        and (a['arg'] or None) == boss_was), None)       # a bare gate is stored as '' by wq block
        if hit is not None:
            used.add(hit['id'])
        keep.append((g, hit))
    if len(used) != len(active):
        return False
    pos = [hit['pos'] for g, hit in keep if hit is not None]
    if pos != sorted(pos) or any(hit is None for g, hit in keep[:len(pos)]):
        return False  # only new gates at the end keep the order
    top = max([a['pos'] for a in active] or [0])
    for g, hit in keep:
        if hit is None:
            top += 1
            c.execute('INSERT INTO gates (item_id, pos, kind, arg, text, due, after, created)'
                      ' VALUES (?,?,?,?,?,?,?,?)',
                      (item_id, top, g['kind'], g['arg'], g.get('text'), g['due'], g.get('after'), now))
        elif qi.gate_sig([hit]) != qi.gate_sig([dict(g, after=g.get('after'))]):     # a time's seconds aren't in its tag: keep them
            c.execute('UPDATE gates SET arg=?, text=? WHERE id=?', (g['arg'], g.get('text'), hit['id']))
    if qi.gate_sig(wq.active_gates(c, item_id)) != qi.gate_sig(gates):
        raise wq.WqError('the gates of item %d did not come out as its Status reads; nothing written' % item_id)
    return True


def cmd_boss_file(args, ctx):
    def go():
        who = wq.need_who(args)
        now, at = _clock(args)
        if not (args.team or '').strip():
            raise wq.WqError('an ask needs --team, the team that owns it')
        pairs = _hold_pairs(args.holds)
        fields = {'kind': args.kind, 'owner_team': args.team.strip().lower(), 'title': args.title,
                  'source': args.source, 'proposed_words': args.proposed, 'team_ask_file': args.team_ask,
                  'card_id': args.card, 'filed_at': at, 'state': 'filed'}

        def tx(c):
            key = _insert_row(c, 'asks', who, at, fields)
            for team, label in pairs:
                item = c.execute("SELECT * FROM items WHERE kind='row' AND team=? AND row_label=? AND row_seq=1",
                                 (team, label)).fetchone()
                if item is None:
                    raise wq.Refused('no row %s:%s in the database' % (team, label))
                if not item['in_file']:
                    raise wq.Refused('%s:%s is not in its queue file' % (team, label))
                c.execute('INSERT INTO ask_holds (ask_id, team, row_label) VALUES (?, ?, ?)', (key, team, label))
                _event(c, 'ask_holds', key, at, who, 'hold', None,
                       json.dumps({'ask_id': key, 'team': team, 'row_label': label}, sort_keys=True))
                _tag_row(c, ctx, item, key, who, now)
            return 'asks', key
        return tx
    return _go(args, ctx, go)


def _go(args, ctx, prep):
    """Checks that need no database run first (prep), then the transaction.
    prep returns tx, or (tx, show, side) for a command with its own payload
    and files outside the database."""
    try:
        got = prep()
    except wq.WqError as e:
        return _fail(args, str(e), e.code, isinstance(e, wq.Refused))
    if isinstance(got, tuple):
        tx, show, side = got
        return _write(args, ctx, tx, show, side)
    return _write(args, ctx, got, _show_row)


# ---- asks: the moves

def cmd_boss_move(args, ctx):
    cmd = args.boss_cmd

    def go():
        who = wq.need_who(args)
        now, at = _clock(args)
        key = _check_id('asks', args.ask)
        if cmd in COS_ONLY and not _is(who, COS):
            raise wq.Refused('only the COS runs wq boss %s (--who cos), not %s' % (cmd, who))
        sets = {}
        if cmd == 'skip':
            if not args.until:
                raise wq.Refused('a skipped ask needs --until, when it comes back')
            sets['until_at'] = parse_iso(args.until, '--until')
            sets['until_words'] = None
        elif cmd == 'hold':
            if not (args.words or '').strip():
                raise wq.Refused('a held ask needs --words, the condition in words')
            sets['until_words'] = args.words.strip()
            sets['until_at'] = parse_iso(args.until, '--until') if args.until else None
        elif cmd == 'unskip':
            sets['until_at'] = None
        elif cmd == 'unhold':
            sets.update(until_at=None, until_words=None)
        elif cmd == 'ask':
            sets['asked_at'] = at

        def tx(c):
            row = _get(c, 'asks', key)
            if cmd in OWNER_OR_COS and not (_is(who, COS) or _is(who, row['owner_team'])):
                raise wq.Refused('only %s (its owner) or the COS may %s %s, not %s'
                                 % (row['owner_team'], cmd, key, who))
            to = _move_check(key, row['state'], ASK_MOVES, cmd)
            if cmd == 'ask':
                other = c.execute("SELECT id FROM asks WHERE state='asked' AND id<>?", (key,)).fetchone()
                if other is not None:
                    raise wq.Refused('%s is already asked: one ask is on the table at a time' % other['id'])
            _set(c, 'asks', row, who, at, cmd, dict(sets, state=to))
            if cmd == 'withdraw':
                out.clear()
                out.update(_release_holds(c, ctx, row, who, now))
            return 'asks', key
        if cmd != 'withdraw':
            return tx
        out = {}

        def show(c, table, k):
            payload, lines = _show_row(c, table, k)
            payload['released'] = dict(out)
            for team in sorted(out):
                t = out[team]
                lines.append('%s: back to [gate: boss]: %s; left: %s; Inbox bullet %d'
                             % (team, ', '.join(t['released']) or 'none', ', '.join(t['left']) or 'none',
                                t['inbox']))
            return payload, lines
        return tx, show, None
    return _go(args, ctx, go)


ANSWERABLE = ('open', 'asked', 'skipped', 'held')
LEDGER_NAME = 'boss-verdicts.tsv'
LEDGER_LOCK = 'boss-verdicts.lock'   # beside the ledger
LEDGER_COLS = ['when_at', 'source', 'record', 'answer', 'team', 'team_pick', 'boss_choice',
               'verdict', 'kind', 'boss_words', 'basis', 'mistake', 'rule',
               'live_at', 'shipped_by', 'live_after']
LEDGER_KW = dict(delimiter='\t', quoting=csv.QUOTE_NONE, escapechar='\\')
LEDGER_SOURCE = {'typed': 'typed', 'relayed': 'typed'}
LEDGER_SAME = ('record', 'answer', 'team', 'boss_words')   # a line with these four the same is the same answer
LEDGER_WORDS_CAP = 160                 # characters of their words kept
ZONE = wq.ZONE


def squash(text):
    """Whitespace collapsed; every letter, case and typo kept."""
    return ' '.join((text or '').split())


def ledger_clean(v):
    """Tabs and newlines become spaces."""
    return ' '.join(str(v or '').replace('\t', ' ').splitlines()).strip()


def when_at(at):
    """An ISO time with its offset, as the ledger's when_at, in your zone: 'YYYY-MM-DD HH:MM'."""
    return datetime.fromisoformat(at).astimezone(ZONE).strftime('%Y-%m-%d %H:%M')


def zone_stamp(now):
    t = datetime.fromtimestamp(now, wq.ZONE)
    return '%s %s ' % (t.strftime('%Y-%m-%d'), t.strftime('%I:%M %p').lstrip('0')) + wq.kitconf.LABEL


def _notes_dir(args):
    d = getattr(args, 'wt_notes_dir', None)
    if not d:
        return None
    d = os.path.realpath(os.path.abspath(d))
    if not os.path.isdir(d):
        raise wq.WqError('no notes folder at %s' % d)
    return d


def _inside(path, folder):
    return os.path.realpath(path).startswith(os.path.realpath(folder) + os.sep)


def check_record(notes, record, words):
    """Returns (path, the line that holds them), so the COS can read it back."""
    if not squash(words):
        raise wq.Refused('an answer needs --words, their words as typed')
    if not (record or '').strip():
        raise wq.Refused('an answer needs --record, the record file that holds their words')
    if notes is None:
        raise wq.Refused('the record is read from the notes folder: give --notes-dir (there is no default)')
    path = record if os.path.isabs(record) else os.path.join(notes, record.strip())
    if not _inside(path, notes):
        raise wq.Refused('the record %s is not in the notes folder %s' % (record, notes))
    if not os.path.isfile(path):
        raise wq.Refused('no record file %s in the notes folder' % record)
    if os.path.dirname(os.path.realpath(path)) != os.path.realpath(notes) or \
            not re.fullmatch(r'cos-boss-[\w.-]*\w\.md', os.path.basename(path)):
        raise wq.Refused('%s is not a record of their words: name a cos-boss-....md file at the top of the notes'
                         ' folder' % record)
    with open(path, 'rb') as f:
        text = f.read().decode('utf-8', 'replace')
    line = quoted_line(text, words)
    if line is None:
        raise wq.Refused('%s does not hold their words as given: %r. They must be a whole quotation or a whole line of it,'
                         ' not part of a longer one, and nothing around them may read as an offer. If the boss wrote them, put them'
                         ' on a line of their own in the record, after ">"' % (record, words))
    return os.path.realpath(path), line


HIS = re.compile(r'\b(?:Boss|they|their|them|typed|verbatim|answered)\b', re.I)
ACK_LINE = re.compile(r'\W*\d{4}-\d\d-\d\d [\d:]+ [AP]M \w+ \u00b7 [\w.-]+ \u00b7 ')
NOT_HIS = re.compile(r'\b(?:proposed|suggest\w*|reply|asked|or|example|would|could|can|may|should|options?|choices?|pick)\b[\w ]*\W*$'
                     r'|\b(?:if|unless|until|once|whether|when|waiting|ha(?:s|d|ve)(?: not|n.t)|did(?: not|n.t)|never|needs?|please|missing|requires?'
                     r'|not their|types|to (?:say|type|answer|reply))\b[^.;:]*:?[\s*_(]*$'
                     r'|\banswering\b(?:(?!typed|verbatim|\bhis words?\b)[^:;])*$'    # 'answering Ask 2 ("Merge the fix"): ': the ask's own title
                     r'|\banswering\b[^:;]*\([\s*_]*$'
                     r'|\banswer(?:s|ed|ing)?\b(?:(?!typed|verbatim|\bhis words?\b)[^;)\]])*[(\[](?:(?!typed|verbatim|\bhis words?\b)[^;)\]])*$'
                     r'|\b(?:was|were|is) (?:sent|asked|shown|told|(?:still )?needed)\b(?:(?!typed|said|answered|replied|wrote)[^.;:])*:?\W*$'
                     r'|\b(?:cos|system|eng|design|ux|content|data|marketing|ops|product|claude)[\s*_]+(?:typed|answered|said|wrote|replied)\b[^.;:]*:?\W*$', re.I)
OFFER = re.compile(r'\b(?:proposed|suggest\w*|example|would|could|can|may|should|must|options?|choices?|(?<!s )(?:pick|reply)|asked|if|when|waiting'
                   r'|please|types|to (?:say|type|answer|reply)|ha(?:s|d|ve)(?: not|n.t)|did(?: not|n.t)|never|needs?)\b[^.;:]*:\W*$', re.I)
QUOTED = re.compile(r'"([^"]+)"|“([^”]+)”')


def _his(before):
    """A quotation is their when nothing comes before it, or what does names them and doesn't end in an offer
    ('Proposed words: ', 'reply "Yes" or '): the COS writes quotations of its own in a record too."""
    if ACK_LINE.fullmatch(before):
        return True
    if not before.strip(' -*_>'):                    # as written: '"No" "Yes"' names nobody, so neither is their
        return True
    before = QUOTED.sub('', before)
    return bool(HIS.search(before) and not NOT_HIS.search(before))


def _choice(before, after):
    """Is it the first of a row of choices: '"Yes" or "No"', or '"Yes" / "No"' with nobody named before it?"""
    return bool(re.match(r'[\W_]*or\b[\W_]*["\u201c]', after)
                or not before.strip(' -*_>') and re.match(r'[\s*_,/|-]*["\u201c]', after))


def _offered(plain, n):
    """Is line n in a list whose heading offers it ('Proposed words:', then one quotation a line)?"""
    while n > 0:
        n -= 1
        line = plain[n].strip()
        if line.rstrip(' *_').endswith(':'):
            return bool(NOT_HIS.search(line) or OFFER.search(line))
        if line and re.sub(r'^(?:[-*]|\d+[.)])\s*', '', QUOTED.sub('', line)).strip(' -*_>.,'):
            return False                             # a line with words of its own ends the list
    return False


def quoted_line(text, words):
    """The paragraph, '> ' block or quotation of a record that is their words and nothing
    else, as one line; None without one. "No" isn't in "Not yet", "ship it" isn't in "Do
    not ship it until I look", and the last line of a wrapped quote isn't a quote."""
    def bare(s):
        return squash(s).strip('"\u201c\u201d*_ ').rstrip('.!')
    want = bare(words)
    if not want:
        return None
    above = ''
    for para in re.split(r'\n[ \t]*\n', text.replace('\r\n', '\n')):
        lines = para.splitlines()
        offer = bool(OFFER.search(above))            # 'Options:', then a blank line and the list
        if not offer or para.strip()[:1] not in tuple('->*"\u201c0123456789'):
            if not offer or para.strip()[:1] == '#' or HIS.search(para):
                above = para.strip()                 # a line between an offer and its list changes nothing
            offer = False
        if offer:
            continue
        plain = [re.sub(r'^[ \t]*(?:>[ \t]?)+', '', l) for l in lines]
        at = [i for i, l in enumerate(lines) if re.match(r'[ \t]*>', l)]
        whole = [plain]                                  # a wrapped quote may drop its later marks
        if at and not OFFER.search(' '.join(plain[:at[0]])):
            whole += [plain[at[0]:], plain[at[0]:at[-1] + 1]]
        for w in whole:
            if bare(' '.join(w)) == want:
                return squash(' '.join(w))
        for i, flat in enumerate([squash(' '.join(plain))] + [squash(l) for l in plain]):   # a stray mark spoils one line only
            if i > 1 and _offered(plain, i - 1):
                continue                                 # a line under 'Proposed words:'
            for m in QUOTED.finditer(flat):
                if bare(m.group(1) or m.group(2)) == want and _his(flat[:m.start()]) and not _choice(flat[:m.start()], flat[m.end():]):
                    return flat[max(0, m.start() - 80):m.end()].strip()
    return None


def ledger_path(args, notes):
    p = getattr(args, 'ledger', None)
    if p:
        p = os.path.abspath(p)
    elif notes is not None:
        p = os.path.join(notes, LEDGER_NAME)
    else:
        raise wq.Refused('the ledger needs --ledger or --notes-dir (there is no default)')
    if not os.path.isfile(p):
        raise wq.Refused('no ledger at %s: wq appends to it, never creates it' % p)
    return p


def card_path(items_dir, card_id):
    if not card_id or '/' in card_id or os.sep in card_id or card_id.startswith('.'):
        raise wq.Refused('card id %r is not a card file name' % card_id)
    p = os.path.join(os.path.abspath(items_dir), '%s.json' % card_id)
    if not os.path.isfile(p):
        raise wq.Refused('no card %s in %s: wq writes the answer back, never creates a card' % (card_id, items_dir))
    return p


class SideFiles(object):
    """Files an answer writes outside the database: the ledger line (appended
    under the ledger's lock) and the card. Written inside the transaction; put
    back (the ledger cut to its old size, the card's old bytes) when the
    transaction does not commit, as the write-through puts a queue file back."""

    def __init__(self, ledger=None, dry=False):
        self.ledger = ledger
        self.dry = dry
        self._lock = None
        self.undos = []
        self.report = {}

    def lock(self):
        if self.ledger is None or self.dry:
            return
        import write_through
        self._lock = write_through.FileLock(os.path.join(os.path.dirname(self.ledger), LEDGER_LOCK))
        self._lock.acquire()

    def unlock(self):
        if self._lock is not None:
            self._lock.release()
            self._lock = None

    def undo(self):
        for fn in reversed(self.undos):
            fn()
        self.undos = []

    def committed(self):
        self.undos = []

    def append_ledger(self, fields, twins=0):
        """twins: how many other answered asks have the same four fields, and so a line each of their own."""
        row = [ledger_clean(fields.get(k)) for k in LEDGER_COLS]
        row[LEDGER_COLS.index('boss_words')] = row[LEDGER_COLS.index('boss_words')][:LEDGER_WORDS_CAP]
        buf = io.StringIO()
        csv.writer(buf, lineterminator='\n', **LEDGER_KW).writerow(row)
        line = buf.getvalue()
        self.report['ledger'] = {'path': self.ledger, 'line': line.rstrip('\n'), 'written': not self.dry}
        if self.dry:
            return
        with open(self.ledger, newline='') as f:
            head = next(csv.reader(f, **LEDGER_KW), [])
        if head != LEDGER_COLS:
            raise wq.Refused('the ledger header is not the %d-column one; nothing written' % len(LEDGER_COLS))
        same = [LEDGER_COLS.index(k) for k in LEDGER_SAME]
        with open(self.ledger, newline='', encoding='utf-8') as f:
            if sum(len(r) == len(LEDGER_COLS) and [r[i] for i in same] == [row[i] for i in same]
                   for r in csv.reader(f, **LEDGER_KW)) > twins:
                self.report['ledger'].update(written=False, why='already there: a run before this one was cut off')
                return
        size = os.path.getsize(self.ledger)
        with open(self.ledger, 'rb') as f:
            f.seek(max(0, size - 1))
            if f.read(1) != b'\n':
                raise wq.Refused('the ledger does not end in a newline (a line half written?); nothing written')
        path = self.ledger

        def cut():
            try:
                with open(path, 'r+b') as f:
                    f.truncate(size)
                    f.flush()
                    os.fsync(f.fileno())
            except OSError as e:
                sys.stderr.write('wq boss: could not cut the ledger %s back to %d bytes: %s\n' % (path, size, e))
        self.undos.append(cut)
        try:
            with open(path, 'ab') as f:
                f.write(line.encode('utf-8'))
                f.flush()
                os.fsync(f.fileno())
        except OSError as e:
            raise wq.WqError('could not append to the ledger %s: %s' % (path, e))

    def write_card(self, path, card_id, outcome=None, checked=None):
        import write_through
        with open(path, 'rb') as f:
            old = f.read()
        mode = os.stat(path).st_mode
        try:
            card = json.loads(old.decode('utf-8'))
        except ValueError as e:
            raise wq.Refused('card %s is not JSON: %s' % (card_id, e))
        if not isinstance(card, dict):
            raise wq.Refused('card %s is not a JSON object' % card_id)
        was = card.get('state')
        card['state'] = 'answered'
        if outcome == 'yes' and card.get('outcome') == 'no' and not checked:
            raise wq.Refused('card %s already has their no, on another ask: a yes here would reopen what that no closed.'
                             ' If they changed their mind, give --words-checked "<why>"' % card_id)
        if outcome:
            card['outcome'] = outcome           # a row gated on the card opens on a yes only
        new = (json.dumps(card, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
        self.report['card'] = {'path': path, 'card': card_id, 'state_was': was, 'written': not self.dry}
        if self.dry:
            return

        def put_back():
            try:
                write_through.atomic_write(path, old, mode)
            except OSError as e:
                sys.stderr.write('wq boss: could not put card %s back: %s\n' % (path, e))
        self.undos.append(put_back)
        try:
            write_through.atomic_write(path, new, mode)
        except OSError as e:
            raise wq.WqError('could not write card %s: %s' % (path, e))


# A bullet that asks nothing ends this way, so it reads as a note (rule 2) and wakes no one by itself.
NOTE_END = ' expects: none'
STOP_END = ' Stop that work now, and tell the COS what was left half done. expects: one line to the COS; size: 5 min'


def _waiter_end(waiters, unread=()):
    """What the team does next about rows their no left waiting: without it nobody would."""
    end = ''
    if waiters:
        end = ' Next, for each row now waiting on Boss: drop it, take the wait off if it can go ahead without the' \
              ' dropped row, or ask them again through the COS.'
    return end + (' expects: those rows settled, none left waiting; size: 10 min' if waiters else
                  ' expects: one line to the COS; size: 10 min')


def _unread_files(wt):
    """The queue files whose rows their no can't check: one out of step, and one wq has never read."""
    import queue_import as qi
    bad = set(wt.bad)
    for name in os.listdir(wt.notes):
        m = re.fullmatch(r'cos-queue-([a-z]+)\.md', name)
        if m and m.group(1) in qi.TEAMS and m.group(1) not in wt.state:
            bad.add(m.group(1))
    return sorted('cos-queue-%s.md' % t for t in bad)


def _inbox(c, now, who, team, text, frm=COS):
    """One Inbox bullet from frm, as `wq inbox add` writes it (its event names
    the bullet, so the write-through rewrites the team's file)."""
    import queue_import as qi
    text = squash(text)
    if qi.parse_bullet('- ' + text)['state'] != 'new':
        raise wq.Refused('the Inbox bullet would read as struck (their words hold ~~ or "moved to row"?): %r'
                         % text[:160])
    cur = c.execute('INSERT INTO inbox (to_team, from_team, created, text, state, updated)'
                    " VALUES (?,?,?,?,'new',?)", (team, frm, now, text, now))
    wq.add_event(c, now, who, 'inbox', inbox_id=cur.lastrowid, to='new', why=text)
    return cur.lastrowid


def _held_items(c, ask_id):
    out = []
    for h in c.execute('SELECT team, row_label FROM ask_holds WHERE ask_id=? ORDER BY team, row_label', (ask_id,)):
        item = c.execute("SELECT * FROM items WHERE kind='row' AND team=? AND row_label=? AND row_seq=1",
                         (h['team'], h['row_label'])).fetchone()
        out.append(('%s:%s' % (h['team'], h['row_label']), h['team'], h['row_label'], item))
    return out


def _mark_gates_met(c, ask_id, who, now, at, proof):
    """Mark the ask's gates met on each row it holds. The row's state is not touched: the gate check stays the only opener.
    Returns (marked, not marked): a row whose gate is gone (re-gated by hand, closed) is named, never skipped silently."""
    marked, stale = [], []
    for ref, team, label, item in _held_items(c, ask_id):
        g = None if item is None else c.execute(
            "SELECT * FROM gates WHERE item_id=? AND released IS NULL AND kind='boss' AND arg=? ORDER BY pos, id",
            (item['id'], ask_id)).fetchone()
        if g is None:
            stale.append(ref)
            if item is not None:
                c.execute("UPDATE gates SET met_at=?, proof=? WHERE id=(SELECT MAX(id) FROM gates WHERE item_id=? AND kind='boss' AND arg=?)",
                          (now, json.dumps(proof, sort_keys=True), item['id'], ask_id))
            continue
        c.execute('UPDATE gates SET met_at=?, proof=? WHERE id=?', (now, json.dumps(proof, sort_keys=True), g['id']))
        _event(c, 'ask_holds', ask_id, at, who, 'gate_met', None,
               json.dumps({'ask_id': ask_id, 'team': team, 'row_label': label, 'gate_id': g['id'],
                           'met_at': now, 'proof': proof}, sort_keys=True))
        marked.append(ref)
    return marked, stale


def _drop_refused(c, ask, who, now, words):
    """Their no: drop every row the ask held, and every row whose Status waits on it
    or on its card, that isn't closed already. Returns [(team, ref, the state it was in)]."""
    ask_id, card = ask['id'], ask['card_id'] or ask['id']
    items = [i for _, _, _, i in _held_items(c, ask_id) if i is not None]
    items += c.execute("SELECT i.* FROM items i JOIN gates g ON g.item_id=i.id WHERE i.kind='row' AND i.in_file=1"
                       " AND g.kind='boss' AND g.arg IN (?,?) AND g.released IS NULL ORDER BY i.team, i.id",
                       (ask_id, card)).fetchall()
    gone, seen = [], set()
    for item in items:
        if item['id'] in seen or item['state'] in ('done', 'dropped'):
            continue
        seen.add(item['id'])
        wq.move_item(c, item, 'dropped', 'drop', who, 'their answer was no: ' + squash(words)[:200], now)
        gone.append((item['team'], '%s:%s' % (item['team'], item['row_label']), item['state']))
    return gone


def _names_row(c, part, item_id):
    m = ROW_PART.fullmatch(part)
    try:
        return bool(m) and wq.get_item(c, '%s:%s' % (m.group(1).lower(), m.group(2)))['id'] == item_id
    except wq.WqError:
        return False


def _hold_waiters(c, ctx, ask_id, gone, who, now):
    """Returns [(team, ref, the dropped row it waited on)], and
    the plain asks that wait on one: they have no Status to hold, so they're only named."""
    held, asks, seen = [], [], set()
    refs = [ref for _, ref, _ in gone]
    # a run cut off part way has dropped some already: their rows are held by now, but an ask still has to be named
    earlier = [ref for ref, _, _, i in _held_items(c, ask_id) if i is not None and i['state'] == 'dropped' and ref not in refs]
    for ref in refs + earlier:
        dropped = wq.get_item(c, ref)
        for a in c.execute("SELECT g.arg, i.id FROM gates g JOIN items i ON i.id=g.item_id"
                           " WHERE g.kind='row' AND g.released IS NULL AND i.kind='ask' AND i.state='blocked'").fetchall():
            if _names_row(c, 'row ' + a['arg'].replace(':', ' ', 1), dropped['id']):
                asks.append('#%d waits on %s' % (a['id'], ref))
        for g in [] if ref in earlier else c.execute("SELECT g.arg, i.* FROM gates g JOIN items i ON i.id=g.item_id WHERE g.kind='row'"
                           " AND g.released IS NULL AND i.kind='row' AND i.in_file=1 ORDER BY i.team, i.id").fetchall():
            try:
                on = wq.get_item(c, g['arg'])['id']
            except wq.WqError:
                continue
            item = wq.get_item(c, '#%d' % g['id'])
            if on != dropped['id'] or item['state'] in ('done', 'dropped') or (g['id'], ref) in seen:
                continue
            seen.add((g['id'], ref))            # a Status can name the same row twice
            if _bare_boss(c, ctx, item, lambda p: _names_row(c, p, dropped['id']),
                           None, who, now, "their answer was no to %s, which this row waited on" % ref,
                           'ask %s: they said no to %s' % (ask_id, ref), ask_id) is None:
                raise wq.Refused("%s:%s waits on %s, which their no drops, and its Status doesn't name that row;"
                                 ' nothing written' % (item['team'], item['row_label'], ref))
            held.append((item['team'], '%s:%s' % (item['team'], item['row_label']), ref))
    return held, asks


def _answer(c, ctx, args, who, now, at, key, words, how, record, side, notes, out, ack=False):
    """The one write, inside the caller's transaction."""
    row = _get(c, 'asks', key)
    if row['state'] not in ANSWERABLE:
        raise wq.Refused('%s is %s: only an open, asked, skipped or held ask can be answered%s'
                         % (key, row['state'], '. If they changed their mind, the COS moves the rows by hand with their new'
                            ' record in --why' if row['state'] == 'answered' else ''))
    _set(c, 'asks', row, who, at, 'answer',
         {'state': 'answered', 'boss_words': words, 'how': how, 'record_file': record, 'answered_at': at},
         answering=True)
    proof = {'kind': 'boss', 'ask': key, 'record': record, 'how': how, 'answered_at': at}
    no, gone, waiters, asks, unread = not ack and args.no, [], [], [], []
    if no:
        if row['card_id'] and not args.items_dir:
            raise wq.Refused('%s has a card (%s), and a no must close it too: give --items-dir' % (key, row['card_id']))
        unread = _unread_files(ctx.wt)
        if unread and not args.skip_unread:
            raise wq.Refused("these queue files can't be read in step, so a row in them that waits on this ask could open"
                             ' later: %s. Fix them, or give --skip-unread to go ahead; nothing written' % ', '.join(unread))
    if not ack:
        said = 'answer_no' if no else 'answer_yes'
        what = {'id': key, 'outcome': said[7:]}
        if getattr(args, 'words_checked', None):
            what['words_checked'] = args.words_checked
        _event(c, 'asks', key, at, who, said, None, json.dumps(what, sort_keys=True))
    if no:
        gone = _drop_refused(c, row, who, now, words)
        waiters, asks = _hold_waiters(c, ctx, key, gone, who, now)
        if waiters or len(gone) > 1:                # every waiter's line is in its file before any dropped row reads closed
            ctx.wt.late = set(wq.get_item(c, ref)['id'] for _, ref, _ in gone)
        out['files_not_checked'] = unread
        out['asks_waiting'] = asks
    marked, stale = ([], []) if no else _mark_gates_met(c, key, who, now, at, proof)
    team, said_words = row['owner_team'], squash(words)
    if ack:
        text = ('From COS (%s): the boss saw it: %s, marked read ("%s"), record %s, ask %s. Close the item on'
                ' your side if it is still open. No reply needed.' % (zone_stamp(now), row['source'], said_words,
                                                                       record, key))
    else:
        text = 'From COS (%s): the boss answered %s (%s): "%s" (%s; record %s).' % (
            zone_stamp(now), key, row['title'], said_words, how, record)
    if gone:
        text += ' That is a no, so the rows it held are dropped: %s.' % _dropped_words(gone)
    if waiters:
        text += ' Waiting on a dropped row, so they now wait on Boss: %s.' % ', '.join(ref for _, ref, _ in waiters)
    if unread:
        text += " These queue files couldn't be read, so look in them by hand for rows that wait on a dropped one: %s." \
                % ', '.join(unread)
    if marked:
        text += " Their word is marked on the held rows %s; the gate check opens them." % ', '.join(marked)
    if stale:
        text += ' Their yes covers %s too, but the Status there no longer waits on %s, so it does not open by itself. If the work should start, run bin/wq ready on it, with --why.' % (', '.join(stale), key)
    stop = set(t for t, _, was in gone if was == 'in_progress')   # work was running: that team wakes
    mine = [w for w in waiters if w[0] == team]
    if team in stop:
        text += STOP_END
    elif mine or unread:
        text += _waiter_end(mine, unread)
    elif ack or gone or (marked and not stale):
        text += NOTE_END
    inbox_id = _inbox(c, now, who, team, text)
    for other in sorted((set(t for t, _, _ in gone) | set(t for t, _, _ in waiters)) - {team}):
        mine = [g for g in gone if g[0] == other]
        wait = [(ref, on) for t, ref, on in waiters if t == other]
        _inbox(c, now, who, other, 'From COS (%s): their answer was no to %s (%s): "%s" (record %s).%s%s%s' % (
            zone_stamp(now), key, row['title'], said_words, record,
            ' It held %s, now dropped.' % _dropped_words(mine) if mine else '',
            ' %s.' % ', '.join('%s waited on %s, now dropped, so it waits on Boss' % w for w in wait) if wait else '',
            STOP_END if other in stop else _waiter_end(wait) if wait else NOTE_END))
    def four(*v):
        return [ledger_clean(x)[:LEDGER_WORDS_CAP if i == 3 else None] for i, x in enumerate(v)]
    twins = sum(four(*r) == four(record, row['title'], team, words) for r in c.execute(
        "SELECT record_file, title, owner_team, boss_words FROM asks WHERE state='answered' AND id<>?", (key,)).fetchall())
    side.append_ledger({'when_at': when_at(at), 'source': LEDGER_SOURCE.get(how, how), 'record': record, 'answer': row['title'],
                        'team': team, 'kind': args.kind_col or row['kind'], 'boss_words': words}, twins)
    card = None
    if row['card_id'] and args.items_dir:
        side.write_card(card_path(args.items_dir, row['card_id']), row['card_id'],
                        None if ack else 'no' if no else 'yes', not ack and args.words_checked)
    elif row['card_id']:
        card = {'card': row['card_id'], 'written': False, 'why': 'no --items-dir'}
    out.update(gates_met=marked, not_marked=stale, dropped=[ref for _, ref, _ in gone],
               waits_on_boss=[ref for _, ref, _ in waiters], inbox=inbox_id)
    if card is not None:
        out['card'] = card
    return 'asks', key


def _dropped_words(gone):
    return ', '.join(ref + (' (was in progress: stop it)' if was == 'in_progress' else '') for _, ref, was in gone)


def _answer_show(out, side):
    def show(c, table, key):
        payload, lines = _show_row(c, table, key)
        ans = dict(out)
        ans.update(side.report)
        payload['answer'] = ans
        lines.append('answered: %s, Inbox bullet %d to %s' % (
            'a no, %d held row(s) dropped' % len(out['dropped']) if payload['ask']['outcome'] == 'no'
            else '%d held row(s) marked met' % len(out['gates_met']), out['inbox'], payload['ask']['owner_team']))
        lines.append('their words, as the record has them: %s' % out['record_line'])
        if out['waits_on_boss']:
            lines.append('waited on a dropped row, now waiting on Boss: %s' % ', '.join(out['waits_on_boss']))
        if out.get('asks_waiting'):
            lines.append('asks that wait on a dropped row and will open: %s' % ', '.join(out['asks_waiting']))
        if out.get('files_not_checked'):
            lines.append("not checked for rows that wait on these, since the file can't be read in step: %s"
                         % ', '.join(out['files_not_checked']))
        if out['not_marked']:
            lines.append('yes noted, but not waiting on %s any more, so their team runs bin/wq ready: %s' % (key, ', '.join(out['not_marked'])))
        if 'ledger' in side.report:
            lines.append('ledger: %s' % side.report['ledger']['line'])
        if 'card' in ans:
            lines.append('card %s: %s' % (ans['card']['card'], 'answered' if ans['card']['written'] else
                                          ans['card'].get('why', 'not written')))
        return payload, lines
    return show


def _answer_prep(args, ctx):
    """The checks that need no database: who, how, the record and the ledger."""
    who = wq.need_who(args)
    now, at = _clock(args)
    if not _is(who, COS):
        raise wq.Refused('only the COS records an answer (rule 24.2; --who cos), not %s' % who)
    if args.how not in ASK_HOWS:
        raise wq.Refused('--how is one of %s, not %r' % ('|'.join(ASK_HOWS), args.how))
    notes = _notes_dir(args)
    _, line = check_record(notes, args.record, args.words)
    dry = getattr(ctx, 'wt', None) is not None and ctx.wt.dry_run
    side = SideFiles(ledger_path(args, notes), dry=dry)
    return who, now, at, args.record.strip(), side, notes, line


NOT_YET = re.compile(r'(?:no\b\W*(?=not\b)|no\b\s*[,.;:\u2014-]+\s*)?(?:not (?:yet|now|until|before)|wait|later|hold off'
                     r'|skip(?=(?: (?:it|this|that)(?: one)?)?(?:\W*$| (?:for (?:now|today|tonight)|today|tonight|tomorrow|until|till)\b)))\b', re.I)
HAS_NO = re.compile(r"\b(?:maybe|perhaps|pause|delay|postpone|defer|if|unless|(?<!at )once|no|nope|not|never|hold|kill|stop|nah|naw|negative|reject\w*|declin\w*|den(?:y|ied)|refus\w*|veto\w*|cancel\w*|drop|skip|scrap|forget|pass|against|wait|later|until|after|disagree\w*|bad|risky|wrong|unsafe|leave (?:it|this|that)|\w+n['\u2019]t|don['\u2019]?t|can['\u2019]?t|cannot|won['\u2019]?t)\b", re.I)
STARTS_NO = re.compile(r"(?:no|nope|nah|don['\u2019]?t|do not|not(?! (?:sure|certain|clear|really))|never|stop|cancel|denied|declined|skip)\b", re.I)


# A go-ahead that opens like a no ("No problem, go ahead"): a dropped row can't be put back by a new answer.
GO_AHEAD = re.compile(r"no\b\W*(?:\w+\W+){0,2}?(?:problems?|worries|objections?|concerns?|issues?|changes?|notes?|need|questions?|doubt)\b|not bad\b"
                      r"|not (?:a|an|any) (?:\w+ )?(?:problem|issue|concern|worry|blocker)\b"
                      r"|(?:don['\u2019]?t|do not) (?:wait|stop|hold|worry)\b", re.I)
# ... or that turns into one part way ("Never mind, go ahead"). "Don't do it" is a no, so a go-ahead right after a not is left out.
SAYS_GO = re.compile(r"\b(?:go ahead|go for it|ship (?:it|this|that|them)|do (?:it|this|that|them)|proceed|fine|yes|yep|sounds good)\b", re.I)
NOT_GO = re.compile(r"\b(?:not|never|don['\u2019]?t) (?:%s)" % SAYS_GO.pattern, re.I)


def check_outcome(args):
    """An answer says what it means for the rows it holds: exactly one of --yes and --no."""
    words = squash(args.words or '').lstrip('"\u201c*_ (-')
    if args.yes == args.no:
        raise wq.Refused('say what the answer means for the rows it holds: --yes lets them open, --no drops them.'
                         ' "Not yet" is neither: use wq boss skip')
    if NOT_YET.match(words):
        raise wq.Refused('%r is neither a yes nor a no: use wq boss skip, with --until' % words)
    if args.words_checked is not None and len(args.words_checked.split()) < 3:
        raise wq.Refused('--words-checked says why these words mean what the flag says: three words or more')
    reads_go = GO_AHEAD.match(words) or SAYS_GO.search(NOT_GO.sub('', words))
    if ((HAS_NO.search(words) or STARTS_NO.match(words)) if args.yes
            else not STARTS_NO.match(words) or reads_go) and not args.words_checked:
        raise wq.Refused('--%s does not fit their words: %r %s. Read them again; if it is right, give --words-checked'
                         ' "<why>", which is kept with the answer' % (
                             ('yes', words, 'have a no, maybe, if, hold or the like in them') if args.yes else
                             ('no', words, 'can be read as a go-ahead' if STARTS_NO.match(words) else "don't start with a no")))


def cmd_boss_answer(args, ctx):
    def go():
        key = _check_id('asks', args.ask)
        check_outcome(args)
        if args.no and getattr(ctx, 'wt', None) is None:
            raise wq.Refused('a no changes rows in the queue files: add --write-through')
        who, now, at, record, side, notes, line = _answer_prep(args, ctx)
        out = {}

        def tx(c):
            out.clear()
            out['record_line'] = line
            return _answer(c, ctx, args, who, now, at, key, args.words, args.how, record, side, notes, out)
        return tx, _answer_show(out, side), side
    return _go(args, ctx, go)


def ack_team(name):
    """The owning team from a report file's name: <team>-to-cos-..., closed-<team>-..., <team>-alert-... ."""
    import queue_import as qi
    base = os.path.basename((name or '').strip())
    if base.startswith('closed-'):
        base = base[len('closed-'):]
    team = base.split('-', 1)[0].lower()
    if team not in qi.TEAMS or team == COS:
        return None
    return team


def cmd_boss_ack(args, ctx):
    def go():
        f = (args.file or '').strip()
        team = ack_team(f)
        if team is None:
            raise wq.Refused('no owning team in the file name %r (<team>-to-cos-..., closed-<team>-...)' % f)
        who, now, at, record, side, notes, line = _answer_prep(args, ctx)
        fields = {'kind': 'ack', 'owner_team': team, 'title': 'ack %s' % f, 'source': f, 'team_ask_file': f,
                  'filed_at': at, 'state': 'filed'}
        out = {}

        def tx(c):
            out.clear()
            out['record_line'] = line
            key = _insert_row(c, 'asks', who, at, fields)
            _set(c, 'asks', _get(c, 'asks', key), who, at, 'open', {'state': 'open'})
            return _answer(c, ctx, args, who, now, at, key, args.words, args.how, record, side, notes, out, ack=True)
        return tx, _answer_show(out, side), side
    return _go(args, ctx, go)


ROW_PART = re.compile(r'row\s+([\w-]+)\s+(\S+)', re.I)


def untag_status(status, names):
    """The Status with its tag put back to a bare boss tag, or None when no tag names the ask."""
    hit = [0]

    def fix(m):
        inner = m.group(1)
        out = []
        for p in inner.split(';'):
            if names(p.strip()):
                hit[0] += 1
                p = p.replace(p.strip(), 'boss', 1)
            out.append(p)
        new_inner = ';'.join(out)
        if new_inner == inner:
            return m.group(0)
        whole, at = m.group(0), m.start(0)
        return whole[:m.start(1) - at] + new_inner + whole[m.end(1) - at:]
    new = TAG.sub(fix, status)
    return new if hit[0] else None


def _untag_row(c, ctx, item, ask_id, who, now):
    """Put the row's tag back when an ask is withdrawn. None when its Status no longer names the ask."""
    def names(p):
        m = BOSS_PART.fullmatch(p)
        return m and (m.group(1) or '').lower() == ask_id
    return _bare_boss(c, ctx, item, names, ask_id, who, now,
                       "the boss's word (ask %s withdrawn, bare boss gate)" % ask_id, 'ask %s withdrawn' % ask_id, ask_id)


def _bare_boss(c, ctx, item, names, boss_was, who, now, hold, why, ask_id):
    """None when it picks none."""
    import queue_import as qi
    ref = '%s:%s' % (item['team'], item['row_label'])
    gates = wq.active_gates(c, item['id'])
    status_same = item['status_text'] is not None and not item['status_moved'] and (
        item['status_state'] is None or item['state'] == item['status_state'])
    cur = item['status_text'] if status_same else qi.canonical_status(c, item, gates)
    new = untag_status(cur or '', names)
    if new is None:
        return None
    gc = ctx.wt.gc() if getattr(ctx, 'wt', None) is not None else qi.load_gate_check()
    m = qi.map_status(gc, new, _notes_of(c, ctx, item['team']), now)
    if m['unread'] or m['state'] != 'blocked' or \
            ('boss', None) not in [(g['kind'], g['arg']) for g in m['gates']]:
        raise wq.Refused('%s would not read as waiting on a bare boss gate (Status %r); nothing written'
                         % (ref, new))
    if item['state'] == 'blocked' and _regate_in_place(c, item['id'], m['gates'], now, boss_was=boss_was):
        upd = {'state': 'blocked', 'status_state': 'blocked', 'updated': now}
    else:
        upd = qi._apply_state(c, item, m, item['team'], now, new)
    upd.update(status_text=new, status_moved=0, row_raw=None)
    kind = upd.get('hold_kind', item['hold_kind'])
    reason = upd.get('hold_reason', item['hold_reason'])
    if not kind or boss_was is None or (kind == 'boss' and reason in (None, '', boss_hold_reason(ask_id), 'boss %s' % ask_id)):
        upd.update(hold_kind='boss', hold_clock=None, hold_reason=hold)
    cols = sorted(upd)
    c.execute('UPDATE items SET %s WHERE id=?' % ', '.join('%s=?' % k for k in cols),
              [upd[k] for k in cols] + [item['id']])
    wq.add_event(c, now, who, 'boss_unhold', item_id=item['id'], frm=item['state'], to=upd['state'],
                 why=why, proof={'ask': ask_id, 'status_was': cur, 'status': new,
                                                         'hold': dict((k, upd.get(k, item[k])) for k in wq.HOLD_COLS)})
    return new


def _release_holds(c, ctx, row, who, now):
    """Returns {team: {'released': [...], 'left': [...]}}."""
    key = row['id']
    frm = who.strip().lower()   # the owner may withdraw: the bullet names who did
    sender = 'COS' if frm == COS else frm.capitalize()
    teams = {}
    for ref, team, label, item in _held_items(c, key):
        t = teams.setdefault(team, {'released': [], 'left': []})
        if item is not None and item['in_file'] and _untag_row(c, ctx, item, key, who, now) is not None:
            t['released'].append(ref)
        else:
            t['left'].append(ref)
    for team in sorted(teams):
        t = teams[team]
        text = 'From %s (%s): ask %s (%s) was withdrawn.' % (sender, zone_stamp(now), key, row['title'])
        if t['released']:
            text += ' %s wait on a bare boss gate again.' % ', '.join(t['released'])
        if t['left']:
            text += ' Left as they were, their Status no longer names %s: %s.' % (key, ', '.join(t['left']))
        text += NOTE_END
        t['inbox'] = _inbox(c, now, who, team, text, frm=frm)
    return teams


# ---- grants

def cmd_grant_add(args, ctx):
    def go():
        who = wq.need_who(args)
        now, at = _clock(args)
        if not _is(who, COS):
            raise wq.Refused('only the COS runs the grant commands (--who cos), not %s' % who)
        for name, v in (('--class', args.klass), ('--words', args.words), ('--zone', args.zone),
                        ('--record', args.record)):
            if not (v or '').strip():
                raise wq.WqError('a grant needs %s' % name)
        typed = parse_iso(args.typed_at, '--typed-at')
        if args.by_ask:
            _check_id('asks', args.by_ask)
        fields = {'class': args.klass.strip(), 'boss_words': args.words, 'typed_at': typed,
                  'typed_zone': args.zone.strip(), 'record_file': args.record.strip(), 'state': 'active',
                  'review_at': iso_plus_days(typed, REVIEW_DAYS), 'granted_by_ask': args.by_ask}

        def tx(c):
            if args.by_ask:
                _get(c, 'asks', args.by_ask)
            return 'grants', _insert_row(c, 'grants', who, at, fields)
        return tx
    return _go(args, ctx, go)


def cmd_grant_move(args, ctx):
    cmd = args.grant_cmd

    def go():
        who = wq.need_who(args)
        now, at = _clock(args)
        if not _is(who, COS):
            raise wq.Refused('only the COS runs the grant commands (--who cos), not %s' % who)
        key = _check_id('grants', args.grant)
        if cmd in ('narrow', 'supersede'):
            if not args.by:
                raise wq.Refused('%s needs --by g-<n>, the newer grant' % cmd)
            _check_id('grants', args.by)
            if args.by == key:
                raise wq.Refused('%s cannot %s itself' % (key, cmd))
        elif args.by:
            raise wq.Refused('--by is for narrow and supersede, not %s' % cmd)

        def tx(c):
            row = _get(c, 'grants', key)
            to = _move_check(key, row['state'], GRANT_MOVES, cmd)
            if args.by:
                by = _get(c, 'grants', args.by)
                if by['state'] != 'active':
                    raise wq.Refused('%s is %s: only an active grant can %s another' % (by['id'], by['state'], cmd))
                if by['supersedes'] not in (None, key):
                    raise wq.Refused('%s already narrows or supersedes %s' % (by['id'], by['supersedes']))
                if by['supersedes'] is None:
                    _set(c, 'grants', by, who, at, 'link', {'supersedes': key})
            _set(c, 'grants', row, who, at, cmd, {'state': to})
            return 'grants', key
        return tx
    return _go(args, ctx, go)


def _grants_read(args, due):
    def go():
        conn = _open(args.db)
        try:
            rows = [dict(r) for r in conn.execute('SELECT * FROM grants')]
        finally:
            conn.close()
        rows.sort(key=lambda g: _num(g['id']))
        payload = {'api': API}
        if due:
            try:
                now, at = _clock(args)
            except wq.WqError as e:
                raise ApiError(str(e))
            t = datetime.fromtimestamp(now, wq.ZONE)
            rows = [g for g in rows if g['state'] in GRANT_DUE_STATES
                    and datetime.fromisoformat(g['review_at']) <= t]
            rows.sort(key=lambda g: (datetime.fromisoformat(g['review_at']), _num(g['id'])))
            payload['now'] = at
        payload['grants'] = rows
        _print(args, payload, [_grant_line(g) for g in rows] or ['no grants%s' % (' due' if due else '')])
        return 0
    return _run(args, go)


def cmd_grant_list(args, ctx):
    return _grants_read(args, False)


def cmd_grant_due(args, ctx):
    return _grants_read(args, True)


# ---- launches

def launch_waiting_items(c, launch_id):
    """The rows waiting on a launch: rows in their queue file whose active gates
    include [gate: launch l-<n>]. Read from the gates, so the list never drifts
    from what the files say."""
    return c.execute("SELECT DISTINCT i.* FROM items i JOIN gates g ON g.item_id = i.id"
                     " WHERE g.kind='launch' AND g.arg=? AND g.released IS NULL AND i.kind='row'"
                     " AND i.in_file=1 ORDER BY i.team, i.id", (launch_id,)).fetchall()


def launch_waiting(c, launch_id):
    return ['%s:%s' % (r['team'], r['row_label']) for r in launch_waiting_items(c, launch_id)]


def _launch_read_bullets(c, row, who, now, read_file):
    """Data read the launch: one Inbox bullet to each waiting row's team, through
    the write-through when it is on. The rows' launch gates read met from now on
    (wq's own gate logic reads the launch's state); the rows open on the next
    gate pass, as every gate does. Returns {team: {'rows': [...], 'inbox': id}}."""
    teams = {}
    for it in launch_waiting_items(c, row['id']):
        teams.setdefault(it['team'], []).append('%s:%s' % (it['team'], it['row_label']))
    out = {}
    for team in sorted(teams):
        text = ('From Data (%s): launch %s (%s) was read (%s). %s %s on it: its launch gate reads met in'
                ' `wq gates` and in the gate check, which open %s.' % (
                    zone_stamp(now), row['id'], row['change_ref'], read_file, ', '.join(teams[team]),
                    'waits' if len(teams[team]) == 1 else 'wait', 'it' if len(teams[team]) == 1 else 'them'))
        text += NOTE_END
        out[team] = {'rows': teams[team], 'inbox': _inbox(c, now, who, team, text, frm=DATA)}
    return out


def cmd_launch_show(args, ctx):
    def go():
        _check = ID_RE['launches'].fullmatch(args.launch or '')
        if not _check:
            raise ApiError('%r is not a launch id (l-<n>)' % args.launch)
        conn = _open(args.db)
        try:
            r = conn.execute('SELECT * FROM launches WHERE id=?', (args.launch,)).fetchone()
            if r is None:
                raise ApiError('no such launch')
            d = dict(r)
            d['waiting'] = launch_waiting(conn, d['id'])
        finally:
            conn.close()
        payload = dict(d, api=API)
        lines = [_launch_line(d)] + (['  waiting: %s' % ', '.join(d['waiting'])] if d['waiting'] else [])
        _print(args, payload, lines)
        return 0
    return _run(args, go)


def cmd_launch_list(args, ctx):
    def go():
        conn = _open(args.db)
        try:
            q, params = 'SELECT * FROM launches', []
            if args.state:
                q += ' WHERE state=?'
                params.append(args.state)
            rows = []
            for r in conn.execute(q, params).fetchall():
                d = dict(r)
                d['waiting'] = launch_waiting(conn, d['id'])
                rows.append(d)
        finally:
            conn.close()
        rows.sort(key=lambda l: _num(l['id']))
        _print(args, {'api': API, 'launches': rows},
               ['%s%s' % (_launch_line(l), ' · waiting: %s' % ', '.join(l['waiting']) if l['waiting'] else '')
                for l in rows] or ['no launches'])
        return 0
    return _run(args, go)


def cmd_launch_add(args, ctx):
    def go():
        who = wq.need_who(args)
        now, at = _clock(args)
        if not (args.change or '').strip() or not (args.team or '').strip():
            raise wq.WqError('a launch needs --change and --team')
        merged = parse_iso(args.merged_at, '--merged-at')
        read_at = parse_iso(args.read_at, '--read-at') if args.read_at else None
        parts = {'measure_counts': args.counts, 'works_if': args.works_if, 'read_rule': args.read_rule,
                 'read_at': read_at, 'test_side': args.side}
        if args.none and any(v is not None for v in parts.values()):
            raise wq.Refused('--none is "Measure: none": it takes no measure parts (%s)'
                             % ', '.join(k for k, v in sorted(parts.items()) if v is not None))
        fields = dict(parts, change_ref=args.change.strip(), link=args.link, team=args.team.strip().lower(),
                      merged_at=merged, state='none' if args.none else 'waiting')

        def tx(c):
            return 'launches', _insert_row(c, 'launches', who, at, fields)
        return tx
    return _go(args, ctx, go)


def cmd_launch_move(args, ctx):
    cmd = args.launch_cmd

    def go():
        who = wq.need_who(args)
        now, at = _clock(args)
        if not _is(who, DATA):
            raise wq.Refused('only Data runs wq boss launch %s (--who data), not %s' % (cmd, who))
        key = _check_id('launches', args.launch)
        sets = {}
        if cmd == 'read':
            if not (args.file or '').strip():
                raise wq.Refused('a read launch needs --file, Data\'s read file')
            sets['read_file'] = args.file.strip()
        elif cmd == 'too-few':
            if not args.next:
                raise wq.Refused('too few needs --next, the next read date')
            sets['next_read_at'] = parse_iso(args.next, '--next')

        def tx(c):
            row = _get(c, 'launches', key)
            to = _move_check(key, row['state'], LAUNCH_MOVES, cmd)
            _set(c, 'launches', row, who, at, cmd.replace('-', '_'), dict(sets, state=to))
            if cmd == 'read':
                out.clear()
                out.update(_launch_read_bullets(c, row, who, now, sets['read_file']))
            return 'launches', key
        if cmd != 'read':
            return tx
        out = {}

        def show(c, table, k):
            payload, lines = _show_row(c, table, k)
            payload['told'] = dict(out)
            for team in sorted(out):
                lines.append('%s: Inbox bullet %d for %s' % (team, out[team]['inbox'], ', '.join(out[team]['rows'])))
            return payload, lines
        return tx, show, None
    return _go(args, ctx, go)


# ---------------------------------------------------------------- the CLI

def add_parsers(sub, common, wtp=None):
    j = sub.add_parser('boss', help='what waits on the boss, their standing grants, and launches')
    jsub = j.add_subparsers(dest='boss_cmd')
    jsub.required = True
    s = jsub.add_parser('show', parents=[common], help='one ask and the rows it holds')
    s.add_argument('ask', help='the ask id, a-<n>')
    s.set_defaults(fn=cmd_show)
    ls = jsub.add_parser('list', parents=[common], help='asks, oldest first')
    ls.add_argument('--state', choices=ASK_STATES)
    ls.set_defaults(fn=cmd_list)

    f = jsub.add_parser('file', parents=[common] + ([wtp] if wtp is not None else []),
                        help='file an ask (state filed); --holds tags each held row [gate: boss a-<n>]')
    f.add_argument('--kind', required=True, choices=ASK_KINDS)
    f.add_argument('--team', required=True, help='the team that owns the ask')
    f.add_argument('--title', required=True)
    f.add_argument('--source')
    f.add_argument('--proposed', help='the words to put to them')
    f.add_argument('--team-ask', help="the team's ask file it answers")
    f.add_argument('--card', help='the decision card id')
    f.add_argument('--holds', action='append', metavar='TEAM:ROW', help='a row the ask holds; once per row')
    f.set_defaults(fn=cmd_boss_file)

    for name, helptext in (('open', 'filed -> open (owner or COS)'),
                           ('ask', 'open -> asked (COS; one at a time)'),
                           ('skip', 'open|asked|skipped -> skipped (COS; --until needed)'),
                           ('unskip', 'skipped -> open (COS)'),
                           ('hold', 'open|asked -> held (COS; --words needed)'),
                           ('unhold', 'held -> open (COS)'),
                           ('withdraw', 'any but answered -> withdrawn (owner or COS)')):
        m = jsub.add_parser(name, parents=[common] + ([wtp] if name == 'withdraw' and wtp is not None else []),
                            help=helptext)
        m.add_argument('ask', help='the ask id, a-<n>')
        if name in ('skip', 'hold'):
            m.add_argument('--until', help='ISO time with its offset')
        if name == 'hold':
            m.add_argument('--words', help='the condition, in words')
        m.set_defaults(fn=cmd_boss_move)
    wt_parents = [common] + ([wtp] if wtp is not None else [])
    an = jsub.add_parser('answer', parents=wt_parents,
                         help='record their answer (COS): the ask, the held gates, the Inbox, the ledger, the card')
    an.add_argument('ask', help='the ask id, a-<n>')
    an.add_argument('--words', required=True, help='their words, as typed (typos kept)')
    an.add_argument('--how', required=True, choices=ASK_HOWS)
    an.add_argument('--yes', action='store_true', help='a yes (also a pick, or a yes with changes): the rows it held open')
    an.add_argument('--no', action='store_true', help='a no: the rows it held are dropped, in the same step')
    an.add_argument('--record', required=True, help='the record file in the notes folder that holds their words')
    an.add_argument('--kind-col', help="the ledger's kind column (default: the ask's kind)")
    an.add_argument('--ledger', help='the ledger (default <notes-dir>/%s)' % LEDGER_NAME)
    an.add_argument('--items-dir', help='the decision cards folder: the card gets state answered (no default)')
    an.add_argument('--words-checked', metavar='WHY', help='their words read oddly for the flag (a yes with a "not" in it):'
                    ' why the flag is right; kept with the answer')
    an.add_argument('--skip-unread', action='store_true', help="with --no: go ahead although a queue file can't be read;"
                    ' the owner is told to look in it by hand')
    an.set_defaults(fn=cmd_boss_answer)
    ak = jsub.add_parser('ack', parents=wt_parents,
                         help='file an ask of kind ack for a report and answer it at once (COS)')
    ak.add_argument('--file', required=True, help='the report file they acknowledged; its name gives the team')
    ak.add_argument('--words', required=True, help='their words, as typed')
    ak.add_argument('--record', required=True, help='the record file in the notes folder that holds their words')
    ak.add_argument('--how', default='typed', choices=ASK_HOWS)
    ak.add_argument('--kind-col', help="the ledger's kind column (default ack)")
    ak.add_argument('--ledger', help='the ledger (default <notes-dir>/%s)' % LEDGER_NAME)
    ak.add_argument('--items-dir', help='unused by ack (it has no card); kept for one shape with answer')
    ak.set_defaults(fn=cmd_boss_ack)

    g = jsub.add_parser('grant', help='their standing grants')
    gsub = g.add_subparsers(dest='grant_cmd')
    gsub.required = True
    ga = gsub.add_parser('add', parents=[common], help='add a grant (COS); review in 30 days')
    ga.add_argument('--class', dest='klass', required=True)
    ga.add_argument('--words', required=True, help='their words, as typed')
    ga.add_argument('--typed-at', required=True, help='ISO time with the offset they typed it in')
    ga.add_argument('--zone', required=True, help="the zone they were in, such as ET")
    ga.add_argument('--record', required=True)
    ga.add_argument('--by-ask', help='the ask that granted it, a-<n>')
    ga.set_defaults(fn=cmd_grant_add)
    for name in ('narrow', 'supersede', 'withdraw', 'end'):
        gm = gsub.add_parser(name, parents=[common], help='%s a grant (COS)' % name)
        gm.add_argument('grant', help='the grant id, g-<n>')
        gm.add_argument('--by', help='narrow, supersede: the newer grant, g-<n>')
        gm.set_defaults(fn=cmd_grant_move)
    gl = gsub.add_parser('list', parents=[common], help='every grant (read only)')
    gl.set_defaults(fn=cmd_grant_list)
    gd = gsub.add_parser('due', parents=[common], help='grants past their 30-day review (read only)')
    gd.set_defaults(fn=cmd_grant_due)

    la = jsub.add_parser('launch', help='changes a person can see, waiting on Data\'s read')
    lsub = la.add_subparsers(dest='launch_cmd')
    lsub.required = True
    lad = lsub.add_parser('add', parents=[common], help='add a launch (state waiting, or none with --none)')
    lad.add_argument('--change', required=True, help="the change ('my-app#12')")
    lad.add_argument('--link')
    lad.add_argument('--team', required=True)
    lad.add_argument('--merged-at', required=True, help='ISO time with its offset')
    lad.add_argument('--counts', help='the measure: what counts')
    lad.add_argument('--works-if', help='the measure: works if')
    lad.add_argument('--read-rule', help="a rule such as 'merge+14d'")
    lad.add_argument('--read-at', help='the read date, ISO with its offset')
    lad.add_argument('--side', help='the test side')
    lad.add_argument('--none', action='store_true', help='"Measure: none": state none')
    lad.set_defaults(fn=cmd_launch_add)
    for name, helptext in (('read', 'waiting|too_few -> read (Data; --file)'),
                           ('too-few', 'waiting|too_few -> too_few (Data; --next)'),
                           ('flag', 'waiting|too_few -> flagged (Data)')):
        lm = lsub.add_parser(name, parents=[common] + ([wtp] if name == 'read' and wtp is not None else []),
                             help=helptext)
        lm.add_argument('launch', help='the launch id, l-<n>')
        if name == 'read':
            lm.add_argument('--file', help="Data's read file")
        if name == 'too-few':
            lm.add_argument('--next', help='the next read date, ISO with its offset')
        lm.set_defaults(fn=cmd_launch_move)

    lsh = lsub.add_parser('show', parents=[common], help='one launch and the rows waiting on it (read only)')
    lsh.add_argument('launch', help='the launch id, l-<n>')
    lsh.set_defaults(fn=cmd_launch_show)
    lls = lsub.add_parser('list', parents=[common], help='launches and the rows waiting on each (read only)')
    lls.add_argument('--state', choices=LAUNCH_STATES)
    lls.set_defaults(fn=cmd_launch_list)

