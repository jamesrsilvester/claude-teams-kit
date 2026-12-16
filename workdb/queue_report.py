"""wq report and wq owed. Both are read only: they never run the gate pass, so a gate is checked and never opened.

    wq report [--out FILE]        the state of every team's work, for the COS
    wq owed --owner TEAM [--json] open asks over a day old, oldest first"""
import json
import os
import re
import time
from datetime import datetime, timezone

import wq

COS_CAP = 10       # lines for the COS's owed asks; past this the headline is the count
OWNER_CAP = 5      # lines per other owner
LIST_CAP = 10      # lines per other list
OWED_AGE_S = 86400
GATE_OPEN_IDLE_S = 2 * 3600
OPEN = ('ready', 'in_progress', 'blocked', 'parked')

CLOSES = re.compile(r'^[\s*_>-]*Closes:\**\s*(.+)$', re.I | re.M)
CLOSES_PAIR = re.compile(r'\b([A-Za-z]+)\s+((?:rows?\s+)?\d+(?:\s*(?:,|and|&)\s*(?:rows?\s+)?\d+)*)', re.I)
CLOSES_TEAMS = wq.kitconf.TEAMS


def when_text(t):
    if t is None:
        return 'no time'
    d = datetime.fromtimestamp(int(t), timezone.utc).astimezone(wq.ZONE)
    return '%s %d, %d:%02d %s ' % (d.strftime('%b'), d.day, d.hour % 12 or 12, d.minute,
                                     'AM' if d.hour < 12 else 'PM') + wq.kitconf.LABEL


def ask_sender(item):
    """The sending team."""
    if item['sender']:
        return item['sender']
    src = item['source_file'] or ''
    if src.startswith('cos-boss-'):
        return 'boss'
    m = re.match(r'^([a-z0-9]+)-to-[a-z0-9]+-', src)
    return m.group(1) if m else None


NAMES = {'cos': 'the COS', 'ux': 'UX', 'boss': 'the boss', None: 'an unknown sender'}


def name(team):
    return NAMES.get(team, (team or '').capitalize())


def written_of(item):
    return item['written'] if item['written'] is not None else item['created']


RECORD_PREFIX = 'cos-boss-'


def is_record(item):
    """True for a record of what the boss said. The COS acts on it itself or relays it, so it is never an ask to the COS and never
    counted as owed. Records stay in the database and are listed apart, closed by a row that names them."""
    return (item['source_file'] or '').startswith(RECORD_PREFIX)


def _open_ask_rows(conn, owner=None):
    q = "SELECT * FROM items WHERE kind='ask' AND state IN ('ready','in_progress','blocked','parked')"
    params = []
    if owner is not None:
        q += ' AND owner=?'
        params.append(owner)
    rows = conn.execute(q, params).fetchall()
    return sorted(rows, key=lambda r: (written_of(r), r['id']))


def open_asks(conn, owner=None):
    """Open asks, oldest first."""
    return [r for r in _open_ask_rows(conn, owner) if not is_record(r)]


def open_records(conn):
    """Listed, never owed."""
    return [r for r in _open_ask_rows(conn) if is_record(r)]


def ask_entry(item, now):
    w = written_of(item)
    return {'id': item['id'], 'owner': item['owner'], 'sender': ask_sender(item),
            'first_line': item['title'], 'source_file': item['source_file'],
            'written': w, 'written_at': when_text(w), 'age_hours': round((now - w) / 3600.0, 1),
            'over_a_day': now - w > OWED_AGE_S, 'due': item['due'], 'state': item['state']}


def owed(conn, owner, now):
    """Open asks owned by `owner` over a day old (written more than 24 h before
    now), oldest first."""
    return [ask_entry(a, now) for a in open_asks(conn, owner) if now - written_of(a) > OWED_AGE_S]


def cmd_owed(args, ctx):
    now = wq.now_of(args)
    conn = wq.connect_ro(args.db)
    rows = owed(conn, args.owner, now)
    payload = {'ok': True, 'owner': args.owner, 'now': now, 'now_at': when_text(now), 'count': len(rows),
               'fields': {'first_line': "the ask file's first line (items.title, cut at 200)",
                          'sender': 'items.sender, else derived from the file name',
                          'written': "the file's time (items.written; created if unset)"},
               'asks': rows}
    lines = ['%s owes %d ask%s over a day old (%s).' % (args.owner, len(rows), '' if len(rows) == 1 else 's',
                                                       when_text(now))]
    lines += ['%s  from %s  ask %d  %s' % (r['written_at'], r['sender'] or 'unknown', r['id'], r['first_line'][:100])
              for r in rows]
    wq.emit(args, payload, lines)
    return 0


# ---------------------------------------------------------------- the report

def _ask_line(e):
    return '- %s, from %s%s: %s (%s, ask %d)' % (
        e['written_at'], name(e['sender']),
        ', over a day' if e['over_a_day'] else '', _clip(e['first_line'], 110), e['source_file'], e['id'])


def _clip(s, n):
    s = ' '.join((s or '').split())
    return s if len(s) <= n else s[:n - 3] + '...'


def _capped(lines, cap):
    if len(lines) <= cap:
        return lines
    return lines[:cap] + ['- And %d more.' % (len(lines) - cap)]


def _who(item):
    return wq.row_ref(item) if item['kind'] == 'row' else 'ask %d (%s)' % (item['id'], item['owner'])


def gate_lists(conn, now, merged, merged_err, cards_dir):
    """Every blocked item checked read only, as the gate pass would, without opening any."""
    out = {'open_now': [], 'no_merged_list': [], 'no_card': [], 'unreadable': [], 'circle': []}
    for item in conn.execute("SELECT * FROM items WHERE state='blocked' ORDER BY id").fetchall():
        verdict, gates, results = wq.check_item_gates(conn, item, now, merged, merged_err, cards_dir)
        if verdict == 'met':
            out['open_now'].append(item)
        for g in gates:
            if g['kind'] == 'boss' and not g['arg']:
                out['no_card'].append((item, g))
        if verdict != 'unreadable':
            continue
        whys = [info for v, info in results if v == 'unreadable']
        if any(w.startswith('it waits in a circle') for w in whys):
            out['circle'].append((item, whys[0]))
            continue
        merge_only = merged_err is not None and all(
            g['kind'] == 'merge' for g, (v, _) in zip(gates, results) if v == 'unreadable')
        if merge_only:
            out['no_merged_list'].append((item, [g for g in gates if g['kind'] == 'merge']))
        else:
            out['unreadable'].append((item, '; '.join(whys)))
    return out


def boss_closes(notes_dir):
    """{(team, row label): (record, its time)} from the Closes lines in the boss's records. A record that can't be read is skipped."""
    out = {}
    try:
        names = [n for n in os.listdir(notes_dir) if n.startswith('cos-boss-') and n.endswith('.md')]
    except OSError:
        return out
    paths = []
    for n in names:
        p = os.path.join(notes_dir, n)
        try:
            paths.append((os.stat(p).st_mtime, n, p))
        except OSError:
            continue
    for mtime, n, p in sorted(paths):
        try:
            with open(p, encoding='utf-8', errors='replace') as f:
                txt = f.read()
        except OSError:
            continue
        for line in CLOSES.findall(txt):
            for tm, nums in CLOSES_PAIR.findall(line):
                if tm.lower() in CLOSES_TEAMS:
                    for num in re.findall(r'\d+', nums):
                        out[(tm.lower(), num)] = (n, int(mtime))
    return out


PROPOSAL_DAYS = 14
SHARED_TO = re.compile(r'^[a-z]+-to-cos-.+\.md$')


def boss_unseen(notes_dir, now):
    """(seen, unseen) proposals, from a file of read marks if you keep one; unseen is [(file, birth)], oldest first.
    No such file: ([], [])."""
    import queue_import as qi
    acks = qi.read_acks(notes_dir)
    if not acks:
        return [], []
    names = sorted(os.listdir(notes_dir))
    answered = ''
    for n in names:
        if n.startswith('cos-boss-') and n != qi.ACKS_FILE:
            try:
                with open(os.path.join(notes_dir, n), encoding='utf-8', errors='replace') as f:
                    answered += f.read(65536)
            except OSError:
                pass
    seen, unseen = [], []
    for n in names:
        if not SHARED_TO.match(n):
            continue
        p = os.path.join(notes_dir, n)
        try:
            st = os.stat(p)
            with open(p, encoding='utf-8', errors='replace') as f:
                head = f.readline().strip().lower()
        except OSError:
            continue
        born = int(min(getattr(st, 'st_birthtime', st.st_mtime), st.st_mtime))
        if not head.startswith('proposal:') or born > now or now - born > PROPOSAL_DAYS * 86400:
            continue
        if n in acks:
            seen.append((n, born))
        elif n not in answered and n[:-3] not in answered:
            unseen.append((n, born))
    unseen.sort(key=lambda x: x[1])
    return seen, unseen


def boss_answered(conn, notes_dir):
    """[(item, record name, record time)]. Read only; a hint, never a move."""
    jc = boss_closes(notes_dir) if notes_dir else {}
    if not jc:
        return []
    out = []
    for i in conn.execute("SELECT DISTINCT i.* FROM items i JOIN gates g ON g.item_id = i.id WHERE i.kind='row'"
                          " AND i.state='blocked' AND g.released IS NULL AND g.kind='boss' ORDER BY i.team, i.id"):
        hit = jc.get((i['team'], str(i['row_label'] or '')))
        if hit:
            out.append((i, hit[0], hit[1]))
    return out


def report_notes_dir(conn):
    """The notes folder the database was imported from (meta), else the default one."""
    try:
        r = conn.execute("SELECT value FROM meta WHERE key='notes_dir'").fetchone()
        if r and r[0]:
            return r[0]
    except Exception:
        pass
    return wq.NOTES_DIR


def last_event(conn, item_id):
    return conn.execute('SELECT * FROM events WHERE item_id=? ORDER BY id DESC LIMIT 1', (item_id,)).fetchone()


def build_report(conn, now, merged=None, merged_err=None, cards_dir=None, notes_dir=None):
    asks = open_asks(conn)
    by_owner = {}
    for a in asks:
        by_owner.setdefault(a['owner'], []).append(ask_entry(a, now))
    cos = by_owner.pop('cos', [])
    cos_over = [e for e in cos if e['over_a_day']]
    P = {'now': now, 'now_at': when_text(now), 'cos_open': len(cos), 'cos_over_a_day': len(cos_over)}

    became = sorted((e for e in cos_over if now - e['written'] < 2 * OWED_AGE_S),
                    key=lambda e: (-e['written'], -e['id']))
    P['cos_became_owed_today'] = len(became)
    P['cos_became_owed'] = became

    # headline: no file names
    if len(cos_over) > COS_CAP:
        head = 'The COS owes %d asks over a day old; %d became owed today.' % (len(cos_over), len(became))
    elif cos_over:
        o = cos_over[0]
        head = 'The COS owes %d ask%s over a day old; %d became owed today. The oldest came from %s, %s.' % (
            len(cos_over), '' if len(cos_over) == 1 else 's', len(became),
            name(o['sender']), o['written_at'])
    else:
        head = 'The COS owes no ask over a day old. %d %s open.' % (len(cos), 'is' if len(cos) == 1 else 'are')
    P['headline'] = head
    L = ['# Queue report, %s' % when_text(now), '', head, '']

    L += ['## 1. The COS owes', '%d open, %d over a day old.' % (len(cos), len(cos_over)), '',
          '### Became owed in the last 24 hours: %d. Newest first.' % len(became)]
    L += _capped([_ask_line(e) for e in became], COS_CAP) or ['- None.']
    L += ['', '### Every open ask. Oldest first.']
    L += _capped([_ask_line(e) for e in cos], COS_CAP) or ['- Nothing.']
    P['cos'] = cos
    recs = [ask_entry(r, now) for r in open_records(conn)]
    L += ['', "### The boss's words written down that no row names yet: %d. Not owed: the COS acts on these itself"
          " or relays them." % len(recs)]
    L += _capped([_ask_line(e) for e in recs], COS_CAP) or ['- None.']
    P['cos_records'] = recs

    L += ['', '## 2. Other owners']
    owners = sorted(by_owner, key=lambda o: (-len(by_owner[o]), o))
    P['owners'] = {}
    if not owners:
        L.append('- No other owner has an open ask.')
    for o in owners:
        es = by_owner[o]
        n_over = sum(1 for e in es if e['over_a_day'])
        L.append('%s: %d open, %d over a day old.' % (name(o)[0].upper() + name(o)[1:], len(es), n_over))
        L += _capped([_ask_line(e) for e in es], OWNER_CAP)
        P['owners'][o] = {'open': len(es), 'over_a_day': n_over, 'asks': es}

    gl = gate_lists(conn, now, merged or set(), merged_err, cards_dir)
    L += ['', '## 3. Gate open, not started']
    open_lines = ['- %s: every gate is met now; the gate pass hasn\'t opened it yet. %s' % (
        _who(i), _clip(i['title'], 80)) for i in gl['open_now']]
    stale = []
    for i in conn.execute("SELECT * FROM items WHERE state='ready' ORDER BY id").fetchall():
        e = last_event(conn, i['id'])
        if e is not None and e['action'] == 'gate_open' and e['ts'] < now - GATE_OPEN_IDLE_S:
            stale.append(i)
            open_lines.append('- %s: the gate pass opened it %s. Not started since. %s' % (
                _who(i), when_text(e['ts']), _clip(i['title'], 80)))
    L += _capped(open_lines, LIST_CAP) or ['- None.']
    P['gate_open_not_started'] = [i['id'] for i in gl['open_now']] + [i['id'] for i in stale]

    ja = boss_answered(conn, notes_dir)
    L += ['', '### Waiting on the boss, but their answer names it: %d' % len(ja)]
    L += _capped(['- %s: the boss answered in %s (%s), which names this row in its Closes line. Close the row, or re-gate'
                  ' it to what it waits on now. %s' % (wq.row_ref(i), rec, when_text(t), _clip(i['title'], 80))
                  for i, rec, t in ja], LIST_CAP) or ['- None.']
    P['boss_answered'] = [{'ref': wq.row_ref(i), 'record': rec, 'record_time': t} for i, rec, t in ja]
    seen, unseen = boss_unseen(notes_dir, now) if notes_dir else ([], [])
    P['boss_seen'] = len(seen)
    P['boss_unseen'] = [{'file': n, 'born': b} for n, b in unseen]

    rows = conn.execute(wq.OVERDUE_SQL, {'now': now, 'ready_idle': wq.READY_IDLE_S,
                                         'inbox_idle': wq.INBOX_IDLE_S}).fetchall()
    past = [r for r in rows if r['reason'] in ('past due', 'gate past due')]
    lapsed = [r for r in rows if r['reason'].startswith('lease lapsed')]
    failed = conn.execute("SELECT * FROM items WHERE state='failed' ORDER BY updated, id").fetchall()
    inbox = [r for r in rows if r['reason'].startswith('inbox not moved')]
    standing = conn.execute("SELECT * FROM items WHERE state='in_progress' AND lease_until IS NULL"
                            ' ORDER BY team, id').fetchall()

    L += ['', '## 4. Past due']
    L += _capped(['- %s: %s since %s. %s' % (
        r['ref'], 'its gate has been due' if r['reason'] == 'gate past due' else 'due',
        when_text(r['since']), _clip(r['title'], 80)) for r in past], LIST_CAP) or ['- None.']
    P['past_due'] = len(past)

    L += ['', '## 5. Leases and failures']
    L += _capped(['- %s: the lease lapsed %s (%s). %s' % (
        r['ref'], when_text(r['since']), r['reason'][len('lease lapsed ('):-1], _clip(r['title'], 80)) for r in lapsed],
        LIST_CAP) or ['- No lease has lapsed.']
    L += _capped(['- %s: failed %s, %s. %s' % (
        _who(i), when_text(i['updated']),
        'out of retries' if i['machine'] and i['attempts'] > i['max_attempts'] else 'judgement work, no retry',
        _clip(i['last_error'] or '', 80)) for i in failed], LIST_CAP) or ['- Nothing has failed.']
    if standing:
        L.append('Standing, no lease (read from a queue file; never listed as lapsed): %s.' % ', '.join(
            wq.row_ref(i) for i in standing))
    P['lapsed'] = len(lapsed)
    P['failed'] = len(failed)
    P['standing_no_lease'] = [wq.row_ref(i) for i in standing]

    L += ['', '## 6. Inbox asks not moved within a day']
    L += _capped(['- %s, from %s, since %s: %s' % (name(r['owner']), name(r['reason'][len('inbox not moved in a day (from '):-1]),
                                                    when_text(r['since']), _clip(r['title'], 90)) for r in inbox],
                 LIST_CAP) or ['- None.']
    P['inbox_not_moved'] = len(inbox)

    L += ['', '## 7. Not read']
    prose = conn.execute("SELECT i.*, g.text AS gtext FROM items i JOIN gates g ON g.item_id = i.id"
                         " WHERE i.state='blocked' AND g.released IS NULL AND g.kind='prose' ORDER BY i.id").fetchall()
    unread = conn.execute('SELECT * FROM unread ORDER BY source, ref').fetchall()
    cant = ['- %s: the importer can\'t read its wait: %s' % (wq.row_ref(i), _clip(i['gtext'], 90)) for i in prose]
    cant += ['- %s: %s' % (u['ref'], u['why']) for u in unread]
    cant += ['- %s: %s' % (_who(i), why) for i, why in gl['circle']]
    cant += ['- %s: %s' % (_who(i), _clip(why, 100)) for i, why in gl['unreadable']
             if not any(i['id'] == p['id'] for p in prose)]
    L.append('Gates and files the importer can\'t read: %d.' % len(cant))
    L += _capped(cant, LIST_CAP)
    nm = ['- %s: merge %s' % (_who(i), ', '.join('#%s' % g['arg'] for g in gs)) for i, gs in gl['no_merged_list']]
    L.append('Merge gates with no merged-PR list: %d%s' % (len(nm), '.' if not nm else ' (%s).' % merged_err))
    L += _capped(nm, LIST_CAP)
    nc = ['- %s: %s' % (_who(i), _clip(i['title'], 90)) for i, _ in gl['no_card']]
    L.append('Their word, no card (never opens on its own): %d.' % len(nc))
    L += _capped(nc, LIST_CAP)
    P['unread'] = {'cant_read': len(cant), 'circles': len(gl['circle']), 'no_merged_list': len(nm),
                   'boss_word_no_card': len(nc)}
    L.append('')
    return L, P


def cmd_report(args, ctx):
    now = wq.now_of(args)
    merged, merged_err = set(), None
    if args.merged_file:
        try:
            merged = wq.read_merged(args.merged_file)
        except OSError as e:
            merged_err = 'cannot read the merged file: %s' % e
    else:
        merged_err = 'no merged-PR list given'
    conn = wq.connect_ro(args.db)
    lines, payload = build_report(conn, now, merged, merged_err, args.cards_dir, report_notes_dir(conn))
    text = '\n'.join(lines)
    if args.out:
        import queue_import
        queue_import.write_out(args.out, text, queue_import.guarded_notes_dirs(conn))
        payload['out'] = os.path.abspath(args.out)
    wq.emit(args, dict(payload, ok=True), lines)
    return 0


def add_parsers(sub, common):
    r = sub.add_parser('report', parents=[common], help='the daily overdue and gate-open report (read only)')
    r.add_argument('--out', help='also write it here (never at the notes folder top level)')
    r.add_argument('--merged-file', help='a file of merged change numbers; without it merge gates are listed')
    r.add_argument('--cards-dir', help='where boss card ids are read (default %s)' % wq.DEFAULT_CARDS_DIR)
    r.set_defaults(fn=cmd_report)

    o = sub.add_parser('owed', parents=[common], help="an owner's open asks over a day old, oldest first (read only)")
    o.add_argument('--owner', required=True)
    o.set_defaults(fn=cmd_owed)
