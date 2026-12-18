"""Two repairs of the database's own records.

    wq inbox reconcile   a bullet struck with a receipt in front comes back as a new record: the old one takes its state.
                         The importer does the same on each read, so this is for records from before
    wq gates-backfill    fills in when a wait ended, for waits that ended before that was kept"""
import json
import os
import re

import wq

RECONCILE_ACTION = 'inbox_reconcile'
UNDO_ACTION = 'inbox_reconcile_undo'
RECONCILED_REF = 'reconciled to %d'
BACKFILL_SOURCE = 'backfilled'
LEFT_BLOCKED = 'left_blocked'


# ---------------------------------------------------------------- part 1: Inbox reconcile

def twin_keys(line):
    """The keys a struck line can stand for: the bullet key of the text from each
    strike's start (to the last strike's end, and to the end of the line), so a
    receipt in front, struck or not, is left out. Empty for a line with no strike."""
    import queue_import as qi  # queue_import imports wq; load it when used
    s = line[2:] if line.startswith('- ') else line
    pos = [m.start() for m in re.finditer('~~', s)]
    if len(pos) < 2:
        return set()
    last = pos[-1] if len(pos) % 2 == 0 else pos[-2]  # an odd '~~' at the end is not a strike's end
    out = set()
    for p in pos[0::2]:
        if p < last:
            out.add(qi.bullet_key('- ' + s[p:last + 2]))
            out.add(qi.bullet_key('- ' + s[p:]))
    out.discard('')
    return out


def find_pairs(c, team=None, only_ids=None):
    """[(original, twin)] and [originals with no twin]. An original is a "new"
    record whose line is gone (in_file = 0) and that has a key; only_ids narrows
    them. A twin is a record of the same team, not "new", written after the
    original (a higher id), whose struck line has the original's key. Pairs are
    one to one: originals in id order each take the lowest free twin; a twin
    another record was already reconciled to is not free."""
    q = "SELECT * FROM inbox WHERE state='new' AND in_file=0 AND bkey IS NOT NULL"
    params = []
    if team:
        q += ' AND to_team=?'
        params.append(team)
    originals = c.execute(q + ' ORDER BY id', params).fetchall()
    if only_ids is not None:
        keep = set(only_ids)
        originals = [o for o in originals if o['id'] in keep]
    if not originals:
        return [], []
    teams = sorted(set(o['to_team'] for o in originals))
    claimed = set()
    for r in c.execute("SELECT close_ref FROM inbox WHERE close_ref LIKE 'reconciled to %'"):
        m = re.fullmatch(r'reconciled to (\d+)', r['close_ref'] or '')
        if m:
            claimed.add(int(m.group(1)))
    twins = {}
    for t in teams:
        for r in c.execute("SELECT * FROM inbox WHERE to_team=? AND state<>'new' AND line_raw LIKE '%~~%'"
                           ' ORDER BY id', (t,)):
            for k in twin_keys(r['line_raw']):
                twins.setdefault((t, k), []).append(r)
    pairs, none = [], []
    for o in originals:
        twin = next((r for r in twins.get((o['to_team'], o['bkey']), ())
                     if r['id'] > o['id'] and r['id'] not in claimed), None)
        if twin is None:
            none.append(o)
            continue
        claimed.add(twin['id'])
        pairs.append((o, twin))
    return pairs, none


def apply_pairs(c, pairs, now, who, run):
    """Inside a tx. Each original takes its twin's state: moved keeps the twin's
    row; closed keeps how it closed and when. line_state takes the twin's state
    too, so if the unstruck line ever comes back, the importer reads it as a
    change and opens the record again."""
    for o, t in pairs:
        ref = RECONCILED_REF % t['id']
        if t['state'] == 'moved':
            sets = {'state': 'moved', 'moved_item': t['moved_item'], 'close_how': None, 'close_ref': ref,
                    'closed': None}
        else:
            sets = {'state': 'closed', 'moved_item': None, 'close_how': t['close_how'] or 'dropped',
                    'close_ref': ref, 'closed': t['closed'] or now}
        sets.update(line_state=sets['state'], updated=now)
        if 'read_at' in t.keys():
            sets['read_at'] = t['read_at']
        cols = sorted(sets)
        cur = c.execute("UPDATE inbox SET %s WHERE id=? AND state='new' AND in_file=0"
                        % ', '.join('%s=?' % k for k in cols), [sets[k] for k in cols] + [o['id']])
        if cur.rowcount != 1:
            raise wq.Refused('inbox %d changed under us; nothing reconciled' % o['id'])
        wq.add_event(c, now, who, RECONCILE_ACTION, inbox_id=o['id'], frm='new', to=sets['state'],
                     why='its line is gone; its struck twin is inbox %d' % t['id'],
                     proof={'twin': t['id'], 'run': run, 'moved_item': sets['moved_item'],
                            'close_how': sets['close_how'], 'twin_line': (t['line_raw'] or '')[:300]})
    return len(pairs)


def reconcile_gone(c, team, gone_ids, now, who):
    """The importer's hook, inside its tx: the bullets this import marked gone."""
    if not gone_ids:
        return 0
    pairs, _ = find_pairs(c, team=team, only_ids=gone_ids)
    return apply_pairs(c, pairs, now, who, 'import %d' % now)


def _by_team(rows):
    out = {}
    for r in rows:
        out[r['to_team']] = out.get(r['to_team'], 0) + 1
    return dict(sorted(out.items()))


def undo_targets(c, run=None):
    """[(record, event)]: each record a reconcile event names (the latest such
    event), still closed or moved by it (close_ref unchanged)."""
    q = 'SELECT * FROM events WHERE action=? AND inbox_id IS NOT NULL'
    out, seen = [], set()
    for e in c.execute(q + ' ORDER BY id DESC', (RECONCILE_ACTION,)).fetchall():
        if e['inbox_id'] in seen:
            continue
        seen.add(e['inbox_id'])
        p = json.loads(e['proof'] or '{}')
        if run is not None and p.get('run') != run:
            continue
        r = c.execute('SELECT * FROM inbox WHERE id=?', (e['inbox_id'],)).fetchone()
        if r is None or r['state'] == 'new' or r['close_ref'] != RECONCILED_REF % p.get('twin', -1):
            continue
        out.append((r, e))
    out.sort(key=lambda x: x[0]['id'])
    return out


def apply_undo(c, targets, now, who):
    for r, e in targets:
        sets = {'state': 'new', 'moved_item': None, 'close_how': None, 'close_ref': None, 'closed': None,
                'line_state': 'new', 'updated': now}
        if 'read_at' in r.keys():
            sets['read_at'] = None
        cols = sorted(sets)
        cur = c.execute('UPDATE inbox SET %s WHERE id=? AND close_ref=?' % ', '.join('%s=?' % k for k in cols),
                        [sets[k] for k in cols] + [r['id'], r['close_ref']])
        if cur.rowcount != 1:
            raise wq.Refused('inbox %d changed under us; nothing undone' % r['id'])
        wq.add_event(c, now, who, UNDO_ACTION, inbox_id=r['id'], frm=r['state'], to='new',
                     why='undo of event %d (%s)' % (e['id'], r['close_ref']),
                     proof={'undoes': e['id'], 'run': json.loads(e['proof'] or '{}').get('run')})
    return len(targets)


def cmd_inbox_reconcile(args, ctx):
    now = wq.now_of(args)
    who = args.who or os.environ.get('WQ_WHO') or 'wq-reconcile'
    if args.dry_run:
        conn = wq.connect_ro(args.db)
        c = conn
    else:
        conn = wq.connect(args.db, ctx)
    run = 'reconcile %d' % now
    if args.undo and not args.run:
        raise wq.Refused('--undo needs --run "reconcile <time>": without it the importer\'s own closes are undone too')
    if args.undo:
        if args.dry_run:
            targets = undo_targets(c, args.run)
            done = len(targets)
        else:
            def tx(c):
                t = undo_targets(c, args.run)
                return t, apply_undo(c, t, now, who)
            targets, done = wq.run_tx(conn, ctx, tx)
        recs = [r for r, _ in targets]
        payload = {'ok': True, 'action': 'undo', 'dry_run': bool(args.dry_run), 'run': args.run,
                   'undone': done, 'by_team': _by_team(recs), 'ids': [r['id'] for r in recs]}
        lines = ['%s %d reconciled record(s) to new%s' % ('would put back' if args.dry_run else 'put back', done,
                                                        ' (run %s)' % args.run if args.run else '')]
        lines += ['  %s: %d' % kv for kv in payload['by_team'].items()]
        wq.emit(args, payload, lines)
        return 0
    if args.dry_run:
        pairs, none = find_pairs(c, team=args.team)
    else:
        def tx(c):
            p, n = find_pairs(c, team=args.team)
            apply_pairs(c, p, now, who, run)
            return p, n
        pairs, none = wq.run_tx(conn, ctx, tx)
    origs = [o for o, _ in pairs]
    to_state = {}
    for o, t in pairs:
        to_state[t['state']] = to_state.get(t['state'], 0) + 1
    payload = {'ok': True, 'action': 'reconcile', 'dry_run': bool(args.dry_run), 'run': None if args.dry_run else run,
               'reconciled': len(pairs), 'by_team': _by_team(origs), 'to_state': dict(sorted(to_state.items())),
               'no_twin': len(none), 'no_twin_by_team': _by_team(none), 'no_twin_ids': [o['id'] for o in none],
               'pairs': [[o['id'], t['id']] for o, t in pairs] if args.dry_run else None}
    lines = ['%s %d gone "new" record(s) to their struck twin%s' % (
        'would reconcile' if args.dry_run else 'reconciled', len(pairs),
        '' if args.dry_run else ' (run %s; undo: wq inbox reconcile --undo --run "%s")' % (run, run))]
    lines += ['  %s: %d' % kv for kv in payload['by_team'].items()]
    lines.append('to state: %s' % ', '.join('%s %d' % kv for kv in payload['to_state'].items()))
    lines.append('no twin: %d%s' % (len(none), (' (%s)' % ', '.join('%s %d' % kv for kv in
                                                                    payload['no_twin_by_team'].items()))
                                    if none else ''))
    wq.emit(args, payload, lines)
    return 0


# ---------------------------------------------------------------- part 2: wait end times

def recorded_proof(by, to, event=None):
    p = {'source': 'recorded', 'how': LEFT_BLOCKED, 'by': by, 'to': to}
    if event is not None:
        p['event'] = event
    return p


def backfill_targets(c):
    """[(gate, event)]: released gates with no met_at whose row left blocked in
    that same moment, by an event from blocked to another state (not a re-gate,
    which stays blocked, and not the importer's repair of a stray copy). Gates
    still held, and gates whose release has no such event, stay empty."""
    out = []
    for g in c.execute('SELECT * FROM gates WHERE released IS NOT NULL AND met_at IS NULL ORDER BY id').fetchall():
        e = c.execute("SELECT * FROM events WHERE item_id=? AND ts=? AND from_state='blocked'"
                      " AND to_state IS NOT NULL AND to_state<>'blocked' AND action<>'import_repair'"
                      ' ORDER BY id LIMIT 1', (g['item_id'], g['released'])).fetchone()
        if e is not None:
            out.append((g, e))
    return out


def gate_counts(c):
    """Every gate by met_at source: recorded, backfilled, empty (held now or
    released without opening)."""
    out = {'recorded': 0, BACKFILL_SOURCE: 0, 'other': 0, 'empty_held': 0, 'empty_released': 0}
    for g in c.execute('SELECT met_at, proof, released FROM gates'):
        if g['met_at'] is None:
            out['empty_held' if g['released'] is None else 'empty_released'] += 1
            continue
        try:
            src = (json.loads(g['proof'] or '{}') or {}).get('source')
        except ValueError:
            src = None
        out[src if src in ('recorded', BACKFILL_SOURCE) else 'other'] += 1
    return out


def cmd_gates_backfill(args, ctx):
    now = wq.now_of(args)
    if args.dry_run:
        conn = wq.connect_ro(args.db)
    else:
        conn = wq.connect(args.db, ctx)
    if args.undo:
        def find(c):
            out = []
            for g in c.execute('SELECT * FROM gates WHERE met_at IS NOT NULL AND proof IS NOT NULL ORDER BY id'):
                try:
                    if json.loads(g['proof']).get('source') == BACKFILL_SOURCE:
                        out.append(g)
                except ValueError:
                    continue
            return out
        if args.dry_run:
            n = len(find(conn))
        else:
            def tx(c):
                gs = find(c)
                for g in gs:
                    c.execute('UPDATE gates SET met_at=NULL, proof=NULL WHERE id=?', (g['id'],))
                return len(gs)
            n = wq.run_tx(conn, ctx, tx)
        wq.emit(args, {'ok': True, 'action': 'undo', 'dry_run': bool(args.dry_run), 'cleared': n,
                       'gates': gate_counts(conn)},
                ['%s met_at on %d backfilled gate(s)' % ('would clear' if args.dry_run else 'cleared', n)])
        return 0
    before = gate_counts(conn)
    if args.dry_run:
        targets = backfill_targets(conn)
    else:
        def tx(c):
            t = backfill_targets(c)
            for g, e in t:
                proof = {'source': BACKFILL_SOURCE, 'how': LEFT_BLOCKED, 'by': e['action'], 'to': e['to_state'],
                         'event': e['id']}
                cur = c.execute('UPDATE gates SET met_at=?, proof=? WHERE id=? AND met_at IS NULL',
                                (g['released'], json.dumps(proof, sort_keys=True), g['id']))
                if cur.rowcount != 1:
                    raise wq.Refused('gate %d changed under us; nothing backfilled' % g['id'])
            return t
        targets = wq.run_tx(conn, ctx, tx)
    by = {}
    for g, e in targets:
        by[e['action']] = by.get(e['action'], 0) + 1
    after = gate_counts(conn)
    payload = {'ok': True, 'action': 'backfill', 'dry_run': bool(args.dry_run), 'backfilled': len(targets),
               'by_event': dict(sorted(by.items())), 'items': len(set(g['item_id'] for g, _ in targets)),
               'before': before, 'after': after}
    lines = ['%s met_at on %d gate(s) of %d row(s), from their events (%s)' % (
        'would backfill' if args.dry_run else 'backfilled', len(targets), payload['items'],
        ', '.join('%s %d' % kv for kv in payload['by_event'].items()) or 'none')]
    if not args.dry_run:
        lines.append('gates now: %s' % ', '.join('%s %d' % kv for kv in after.items()))
    else:
        left = before['empty_released'] - len(targets)
        lines.append('gates: recorded %d, backfilled %d (+%d), left empty %d held and %d released'
                     ' (re-gated, or released with no opening event)' % (
                         before['recorded'], before[BACKFILL_SOURCE], len(targets), before['empty_held'], left))
    wq.emit(args, payload, lines)
    return 0


# ---------------------------------------------------------------- parsers

def add_parsers(sub, isub, common):
    r = isub.add_parser('reconcile', parents=[common],
                        help='give each gone "new" Inbox record its struck twin\'s state (one transaction)')
    r.add_argument('--dry-run', action='store_true', help='count, change nothing')
    r.add_argument('--team', help='one team only')
    r.add_argument('--undo', action='store_true',
                   help='put the records of one --run back to new (unless changed since)')
    r.add_argument('--run', help='needed with --undo: the run to put back (the "run" in the reconcile output)')
    r.set_defaults(fn=cmd_inbox_reconcile)

    b = sub.add_parser('gates-backfill', parents=[common],
                       help="set met_at on released gates from the events, marked backfilled")
    b.add_argument('--dry-run', action='store_true', help='count, change nothing')
    b.add_argument('--undo', action='store_true', help='clear met_at on every backfilled gate')
    b.set_defaults(fn=cmd_gates_backfill)
