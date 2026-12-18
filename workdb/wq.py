#!/usr/bin/python3
"""wq: the commands of Work DB, the one database behind every team's to-do file.

A row is a piece of work; an ask is something one team wants from another. Each change is one transaction plus one event,
so the history is never lost. It never goes online: a gate that waits on a merge reads a file of merged change numbers
(--merged-file). Run it through bin/wq, which fills in the notes folder. Standard library only, Python 3.9."""
import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

HERE = os.path.dirname(os.path.abspath(__file__))
HOME_DIR = os.path.dirname(HERE)
if HOME_DIR not in sys.path:
    sys.path.insert(0, HOME_DIR)
import kitconf  # noqa: E402

NOTES_DIR = kitconf.NOTES
ZONE = kitconf.ZONE  # a time with no zone is in kit.json's zone
DEFAULT_DB = os.path.join(kitconf.STATE, 'queue.db')
SCHEMA_PATH = os.path.join(HERE, 'schema.sql')
SCHEMA_VERSION = 6
BUSY_TIMEOUT_MS = 5000
MAX_BUSY_TRIES = 50
WRITE_CAP_S = 60.0
WT_DEADLINE_S = 45.0
_DEADLINE = None


def set_deadline(at):
    global _DEADLINE
    _DEADLINE = at


def remaining_s():
    """Seconds left before the command's deadline, or None when there is none."""
    return None if _DEADLINE is None else _DEADLINE - time.monotonic()
EXIT_USAGE = 64  # exit codes: 0 ok, 1 error, 2 refused, 3 busy, 64 usage, 65 format check
EXIT_FORMAT = 65  # rule 9's send check (sysexits EX_DATAERR): not 2, which means refused

STATES = ('ready', 'in_progress', 'blocked', 'parked', 'done', 'failed', 'dropped')
OPEN_STATES = ('ready', 'in_progress', 'blocked', 'parked')

# The allowed state moves. A move off this table is refused.
MOVES = {
    'ready':       ('in_progress', 'blocked', 'parked', 'done', 'dropped'),
    'in_progress': ('ready', 'blocked', 'parked', 'done', 'failed', 'dropped'),
    'blocked':     ('ready', 'parked', 'done', 'dropped'),
    'parked':      ('ready', 'blocked', 'done', 'dropped'),
    'done':        ('ready',),
    'failed':      ('ready', 'dropped'),
    'dropped':     ('ready',),
}
# Moving back from a closed state needs a reason; the reason is logged.
REASON_NEEDED = {('done', 'ready'), ('failed', 'ready'), ('dropped', 'ready')}

ASK_ARG = re.compile(r'a-[1-9]\d*')
GATE_KINDS = ('time', 'file', 'merge', 'row', 'boss', 'launch')   # what wq block takes
STORED_GATE_KINDS = GATE_KINDS + ('prose',)              # 'prose': the importer could not read it
DEFAULT_CARDS_DIR = os.path.join(kitconf.STATE, 'cards')
CLOSE_HOWS = ('acted', 'superseded', 'dropped')
RETRY_BASE_S = 600          # 10 minutes, then 20, then 40
DEFAULT_LEASE_S = 2 * 3600
ASK_DUE_S = 86400
READY_IDLE_S = 2 * 3600
INBOX_IDLE_S = 86400

ITEM_COLS = ('id', 'kind', 'team', 'row_no', 'row_label', 'row_seq', 'owner', 'title',
             'item_text', 'approved_by', 'brief', 'status_text', 'status_state', 'row_raw',
             'in_file', 'source_file', 'sender', 'written', 'status_moved', 'machine', 'state', 'due', 'wait_until', 'held_by',
             'lease_until', 'attempts', 'max_attempts', 'next_try', 'last_error',
             'close_how', 'close_ref', 'created', 'updated', 'closed',
             'hold_kind', 'hold_clock', 'hold_reason')

HOLD_KINDS = ('work', 'boss', 'clock', 'order', 'machine', 'sleep')
HOLD_CLOCKS = ('window', 'proof', 'rhythm', 'boss_date', 'outside')
HOLD_COLS = ('hold_kind', 'hold_clock', 'hold_reason')
HOLD_REFUSED = ('Not saved: name what holds it (work, boss, clock with its kind, order, machine or sleep)'
                ' and why. This is a format check, not a permission refusal.')
NO_HOLD = {'hold_kind': None, 'hold_clock': None, 'hold_reason': None}


class WqError(Exception):
    code = 1


class Refused(WqError):
    code = 2


class Busy(WqError):
    code = 3


class FormatCheck(WqError):
    """Rule 9's send check: the ask needs size: or waits on:. Fix the text and send again."""
    code = EXIT_FORMAT


class DryRun(WqError):
    """--dry-run on the write-through: the change was rolled back; carries the diffs."""
    code = 0

    def __init__(self, diffs):
        WqError.__init__(self, 'dry run: nothing written')
        self.diffs = diffs


# ---------------------------------------------------------------- time

def parse_time(text, now):
    """Unix seconds from ISO 8601, a bare number of seconds, or +N[smhd]."""
    if text is None:
        return None
    s = str(text).strip()
    m = re.fullmatch(r'\+(\d+)([smhd])', s)
    if m:
        mult = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}[m.group(2)]
        return int(now) + int(m.group(1)) * mult
    if re.fullmatch(r'\d+(\.\d+)?', s):
        return int(float(s))
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    m = re.fullmatch(r'(\d{4}-\d{2}-\d{2})[ T](\d):(\d{2})', s)
    if m:  # a one-digit hour, as the teams write it (9:00)
        s = '%s 0%s:%s' % m.groups()
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise WqError('cannot read time %r (use ISO 8601, Unix seconds or +N[smhd])' % text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZONE)
    return int(dt.timestamp())


def fmt_time(t):
    if t is None:
        return None
    return datetime.fromtimestamp(int(t), timezone.utc).astimezone(ZONE).isoformat(timespec='minutes')


# ---------------------------------------------------------------- database

class Ctx(object):
    def __init__(self):
        self.busy_retries = 0
        self.wt = None  # the write-through (write_through.WriteThrough), when --write-through is on


def _split_sql(script):
    stmts, buf = [], ''
    for line in script.splitlines(True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                stmts.append(buf)
            buf = ''
    if buf.strip() and not buf.strip().startswith('--'):
        stmts.append(buf)
    return stmts


def is_busy(exc):
    msg = str(exc).lower()
    return 'locked' in msg or 'busy' in msg


def connect(path, ctx):
    """Read-write connection. Creates the database and schema if needed. The
    write-through's hooks never run on the schema and migration transactions."""
    wt, ctx.wt = getattr(ctx, 'wt', None), None
    try:
        return _connect(path, ctx)
    finally:
        ctx.wt = wt


def _connect(path, ctx):
    d = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=%d' % BUSY_TIMEOUT_MS)
    conn.execute('PRAGMA foreign_keys=ON')
    mode = _with_busy(ctx, lambda: conn.execute('PRAGMA journal_mode').fetchone()[0])
    if str(mode).lower() != 'wal':
        _with_busy(ctx, lambda: conn.execute('PRAGMA journal_mode=WAL').fetchone())
    def version():
        return conn.execute('PRAGMA user_version').fetchone()[0]
    # Each step reads the version again, so an old database climbs to the
    # current one in a single connect.
    if version() == 1:
        migrate_v1_to_v2(conn, ctx)  # builds the current items table: lands at 4 (inbox still old)
    if version() == 2:
        migrate_v2_to_v3(conn, ctx)  # lands at 3
    if version() == 3:
        migrate_v3_to_v4(conn, ctx)
    if version() == 4:
        migrate_v4_to_v5(conn, ctx)
    if version() == 5:
        migrate_v5_to_v6(conn, ctx)
    if version() < SCHEMA_VERSION:  # a new database (0)
        with open(SCHEMA_PATH) as f:
            stmts = _split_sql(f.read())

        def apply(c):
            if c.execute('PRAGMA user_version').fetchone()[0] >= SCHEMA_VERSION:
                return
            for st in stmts:
                c.execute(st)
            c.execute('PRAGMA user_version=%d' % SCHEMA_VERSION)
        run_tx(conn, ctx, apply)
    return conn


def migrate_v1_to_v2(conn, ctx):
    """Version 1 kept one gate in four item columns; version 2 keeps gates in
    their own table. SQLite can't drop columns a CHECK names, so items is
    rebuilt. Foreign keys are off for the rebuild (the pragma does nothing
    inside a transaction), checked before commit, and on again after."""
    with open(SCHEMA_PATH) as f:
        v2_stmts = _split_sql(f.read())
    keep_cols = ('id', 'kind', 'team', 'row_no', 'owner', 'title', 'item_text', 'approved_by',
                 'brief', 'status_text', 'source_file', 'machine', 'state', 'due', 'wait_until',
                 'held_by', 'lease_until', 'attempts', 'max_attempts', 'next_try', 'last_error',
                 'close_how', 'close_ref', 'created', 'updated', 'closed')
    items_ddl = [st for st in v2_stmts if 'CREATE TABLE IF NOT EXISTS items (' in st]
    assert len(items_ddl) == 1
    items_v2_ddl = items_ddl[0].replace('CREATE TABLE IF NOT EXISTS items (', 'CREATE TABLE items_v2 (')
    conn.execute('PRAGMA foreign_keys=OFF')
    try:
        def tx(c):
            if c.execute('PRAGMA user_version').fetchone()[0] != 1:
                return
            have = [r[1] for r in c.execute('PRAGMA table_info(inbox)')]
            for col, decl in (('line_raw', 'TEXT'), ('line_state', 'TEXT'), ('bkey', 'TEXT'),
                              ('bseq', 'INTEGER NOT NULL DEFAULT 1'),
                              ('in_file', 'INTEGER NOT NULL DEFAULT 0 CHECK (in_file IN (0, 1))')):
                if col not in have:
                    c.execute('ALTER TABLE inbox ADD COLUMN %s %s' % (col, decl))
            c.execute(items_v2_ddl)
            cols = ', '.join(keep_cols)
            c.execute('INSERT INTO items_v2 (%s, row_label, row_seq, in_file, written) SELECT %s,'
                      ' CASE WHEN row_no IS NULL THEN NULL ELSE CAST(row_no AS TEXT) END, 1, 0,'
                      " CASE WHEN kind = 'ask' THEN created END FROM items" % (cols, cols))
            c.execute('CREATE TEMP TABLE gates_v1 AS SELECT id AS item_id, gate_kind, gate_arg,'
                      ' gate_due, gate_after, updated FROM items'
                      " WHERE state = 'blocked' AND gate_kind IS NOT NULL")
            c.execute('DROP TABLE items')  # its indexes go with it
            c.execute('ALTER TABLE items_v2 RENAME TO items')
            for st in v2_stmts:  # indexes, gates, triggers and the new tables; the rest exist
                c.execute(st)
            c.execute("INSERT INTO gates (item_id, pos, kind, arg, text, due, after, created)"
                      " SELECT item_id, 1, gate_kind, gate_arg, gate_kind || ' ' || gate_arg,"
                      " gate_due, gate_after, updated FROM temp.gates_v1")
            c.execute('DROP TABLE temp.gates_v1')
            bad = c.execute('PRAGMA foreign_key_check').fetchall()
            if bad:
                raise WqError('migration to version 2 broke %d references; nothing changed' % len(bad))
            # the items table was built from the current schema, so the database
            # is now version 4, not 2: its inbox keeps the version 1 CHECKs, so
            # the version 5 rebuild still runs (in the same connect)
            c.execute('PRAGMA user_version=4')
        run_tx(conn, ctx, tx)
    finally:
        conn.execute('PRAGMA foreign_keys=ON')


V2_ITEM_COLS = ('id', 'kind', 'team', 'row_no', 'row_label', 'row_seq', 'owner', 'title', 'item_text',
                'approved_by', 'brief', 'status_text', 'status_state', 'row_raw', 'in_file',
                'source_file', 'machine', 'state', 'due', 'wait_until', 'held_by', 'lease_until',
                'attempts', 'max_attempts', 'next_try', 'last_error', 'close_how', 'close_ref',
                'created', 'updated', 'closed')


def migrate_v2_to_v3(conn, ctx):
    """Version 3 relaxes one CHECK (an in-progress row needs a holder, not a
    lease) and adds sender, written and status_moved; asks are unique per
    (file, owner). SQLite can't change a CHECK, so items is rebuilt, as in the
    version 1 migration. An ask's written time is its created time, which the
    version 2 importer set to the file's time."""
    with open(SCHEMA_PATH) as f:
        v3_stmts = _split_sql(f.read())
    items_ddl = [st for st in v3_stmts if 'CREATE TABLE IF NOT EXISTS items (' in st]
    assert len(items_ddl) == 1
    new_ddl = items_ddl[0].replace('CREATE TABLE IF NOT EXISTS items (', 'CREATE TABLE items_v3 (')
    conn.execute('PRAGMA foreign_keys=OFF')
    try:
        def tx(c):
            if c.execute('PRAGMA user_version').fetchone()[0] != 2:
                return
            c.execute(new_ddl)
            cols = ', '.join(V2_ITEM_COLS)
            c.execute("INSERT INTO items_v3 (%s, written, sender, status_moved) SELECT %s,"
                      " CASE WHEN kind = 'ask' THEN created END, NULL, 0 FROM items" % (cols, cols))
            c.execute('DROP TABLE items')  # its indexes and triggers go with it
            c.execute('ALTER TABLE items_v3 RENAME TO items')
            for st in v3_stmts:  # the indexes and triggers on items come back; the rest exist
                c.execute(st)
            bad = c.execute('PRAGMA foreign_key_check').fetchall()
            if bad:
                raise WqError('migration to version 3 broke %d references; nothing changed' % len(bad))
            c.execute('PRAGMA user_version=3')
        run_tx(conn, ctx, tx)
    finally:
        conn.execute('PRAGMA foreign_keys=ON')


def migrate_v3_to_v4(conn, ctx):
    """Adds the asks, grants and launches tables. Nothing existing changes, so nothing is rebuilt: the schema's statements all say
    IF NOT EXISTS. One transaction; a database that isn't at version 3 when it starts is left alone."""
    with open(SCHEMA_PATH) as f:
        v4_stmts = _split_sql(f.read())

    def tx(c):
        if c.execute('PRAGMA user_version').fetchone()[0] != 3:
            return
        for st in v4_stmts:
            c.execute(st)
        c.execute('PRAGMA user_version=4')
    run_tx(conn, ctx, tx)


V4_INBOX_COLS = ('id', 'to_team', 'from_team', 'created', 'text', 'state', 'moved_item', 'close_how',
                 'close_ref', 'updated', 'closed', 'line_raw', 'line_state', 'bkey', 'bseq', 'in_file')
V4_GATE_COLS = ('id', 'item_id', 'pos', 'kind', 'arg', 'text', 'due', 'after', 'met_at', 'proof',
                'created', 'released')


def migrate_v4_to_v5(conn, ctx):
    """Version 5 lets an Inbox bullet close as read (close_how 'read', with
    read_at) and adds the launch gate kind. Both are CHECKs, which SQLite can't
    change, so inbox and gates are rebuilt with every row and id kept, as in the
    version 2 and 3 migrations. The two triggers on items name gates, so they
    are dropped for the rebuild and made again from the schema file. Foreign
    keys are off for the rebuild and checked before commit. Bullets already
    read under rule 2 stay as they were stored (dropped); the next import of
    their file gives them close_how 'read' and their read time."""
    with open(SCHEMA_PATH) as f:
        v5_stmts = _split_sql(f.read())

    def ddl(table, new):
        got = [st for st in v5_stmts if 'CREATE TABLE IF NOT EXISTS %s (' % table in st]
        assert len(got) == 1
        return got[0].replace('CREATE TABLE IF NOT EXISTS %s (' % table, 'CREATE TABLE %s (' % new)
    conn.execute('PRAGMA foreign_keys=OFF')
    try:
        def tx(c):
            if c.execute('PRAGMA user_version').fetchone()[0] != 4:
                return
            c.execute('DROP TRIGGER IF EXISTS items_blocked_needs_gate')
            c.execute('DROP TRIGGER IF EXISTS items_blocked_needs_gate_ins')
            for table, cols in (('inbox', V4_INBOX_COLS), ('gates', V4_GATE_COLS)):
                c.execute(ddl(table, '%s_v5' % table))
                names = ', '.join(cols)
                c.execute('INSERT INTO %s_v5 (%s) SELECT %s FROM %s' % (table, names, names, table))
                c.execute('DROP TABLE %s' % table)  # its indexes go with it
                c.execute('ALTER TABLE %s_v5 RENAME TO %s' % (table, table))
            for st in v5_stmts:  # the indexes and the two triggers come back; the rest exist
                c.execute(st)
            bad = c.execute('PRAGMA foreign_key_check').fetchall()
            if bad:
                raise WqError('migration to version 5 broke %d references; nothing changed' % len(bad))
            c.execute('PRAGMA user_version=5')
        run_tx(conn, ctx, tx)
    finally:
        conn.execute('PRAGMA foreign_keys=ON')


V5_ITEM_COLS = V2_ITEM_COLS + ('sender', 'written', 'status_moved')


def migrate_v5_to_v6(conn, ctx):
    """Version 6 adds rule 9's hold to items: hold_kind, hold_clock and
    hold_reason, all NULL on existing rows (the next import of a queue file
    fills the plain ones). items is rebuilt, as in the version 3 migration, so
    its stored text matches a fresh database (ALTER TABLE ADD COLUMN would put
    the columns after the table's CHECKs). Every row and id is kept; foreign
    keys are off for the rebuild and checked before commit. A database whose
    items already has the columns (versions 1 and 2 build items from this
    schema file on their way up) only gets its version stamped."""
    with open(SCHEMA_PATH) as f:
        v6_stmts = _split_sql(f.read())
    items_ddl = [st for st in v6_stmts if 'CREATE TABLE IF NOT EXISTS items (' in st]
    assert len(items_ddl) == 1
    new_ddl = items_ddl[0].replace('CREATE TABLE IF NOT EXISTS items (', 'CREATE TABLE items_v6 (')
    conn.execute('PRAGMA foreign_keys=OFF')
    try:
        def tx(c):
            if c.execute('PRAGMA user_version').fetchone()[0] != 5:
                return
            have = [r[1] for r in c.execute('PRAGMA table_info(items)')]
            if 'hold_kind' not in have:
                c.execute(new_ddl)
                cols = ', '.join(V5_ITEM_COLS)
                c.execute('INSERT INTO items_v6 (%s) SELECT %s FROM items' % (cols, cols))
                c.execute('DROP TABLE items')  # its indexes and the two triggers go with it
                c.execute('ALTER TABLE items_v6 RENAME TO items')
                for st in v6_stmts:  # the indexes and triggers on items come back; the rest exist
                    c.execute(st)
                bad = c.execute('PRAGMA foreign_key_check').fetchall()
                if bad:
                    raise WqError('migration to version 6 broke %d references; nothing changed' % len(bad))
            c.execute('PRAGMA user_version=6')
        run_tx(conn, ctx, tx)
    finally:
        conn.execute('PRAGMA foreign_keys=ON')


def connect_ro(path):
    """Read-only connection. Never creates the database."""
    if not os.path.exists(path):
        raise WqError('no database at %s' % path)
    uri = 'file:%s?mode=ro' % quote(os.path.abspath(path))
    conn = sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout=%d' % BUSY_TIMEOUT_MS)
    conn.execute('PRAGMA query_only=ON')
    return conn


def _out_of_time(start):
    """True when a new try could run past WRITE_CAP_S, or past the command's deadline (one SQLite wait
    included)."""
    wait = BUSY_TIMEOUT_MS / 1000.0
    if _DEADLINE is not None and time.monotonic() + wait > _DEADLINE:
        return True
    return time.monotonic() - start + wait > WRITE_CAP_S


def _busy_error(tries, start):
    return Busy('database stayed busy: gave up after %d tries and %.1f s (cap %g s)'
                % (tries, time.monotonic() - start, WRITE_CAP_S))


def _with_busy(ctx, fn):
    delay = 0.005
    start = time.monotonic()
    for n in range(MAX_BUSY_TRIES):
        if n and _out_of_time(start):
            raise _busy_error(n, start)
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if not is_busy(e):
                raise
            ctx.busy_retries += 1
            time.sleep(delay)
            delay = min(delay * 2, 0.5)
    raise _busy_error(MAX_BUSY_TRIES, start)


def run_tx(conn, ctx, fn):
    """Run fn(conn) inside one BEGIN IMMEDIATE transaction, retrying on busy,
    and giving up within WRITE_CAP_S. With the write-through on, its hooks run
    inside the same transaction: begin() before fn (import a hand-edited file,
    check the render), finish() after (render, check, replace the file), and
    rolled_back() puts the file back if the commit then fails."""
    wt = getattr(ctx, 'wt', None)
    delay = 0.005
    start = time.monotonic()
    for n in range(MAX_BUSY_TRIES):
        if n and _out_of_time(start):
            raise _busy_error(n, start)
        try:
            conn.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as e:
            if not is_busy(e):
                raise
            ctx.busy_retries += 1
            time.sleep(delay)
            delay = min(delay * 2, 0.5)
            continue
        try:
            if wt is not None:
                wt.begin(conn)
            result = fn(conn)
            if wt is not None:
                wt.finish(conn)
            conn.execute('COMMIT')
            if wt is not None:
                wt.committed()
            return result
        except sqlite3.OperationalError as e:
            _rollback(conn)
            if wt is not None:
                wt.rolled_back()
            if not is_busy(e):
                raise
            ctx.busy_retries += 1
            time.sleep(delay)
            delay = min(delay * 2, 0.5)
        except BaseException:
            _rollback(conn)
            if wt is not None:
                wt.rolled_back()
            raise
    raise _busy_error(MAX_BUSY_TRIES, start)


def _rollback(conn):
    try:
        conn.execute('ROLLBACK')
    except sqlite3.Error:
        pass


def item_dict(row):
    return dict((k, row[k]) for k in row.keys()) if row is not None else None


ROW_REF = r'([^:\s]+):([^\s:~]+)(?:~(\d+))?'  # team:label, or team:label~2 for a repeated label


def row_ref(item):
    return '%s:%s%s' % (item['team'], item['row_label'],
                        '~%d' % item['row_seq'] if item['row_seq'] and item['row_seq'] > 1 else '')


def get_item(conn, ref):
    s = str(ref).strip()
    m = re.fullmatch(r'#?(\d+)', s)
    if m:
        row = conn.execute('SELECT * FROM items WHERE id=?', (int(m.group(1)),)).fetchone()
    else:
        m = re.fullmatch(ROW_REF, s)
        if not m:
            raise WqError('cannot read item reference %r (use an id or team:row)' % ref)
        seq = int(m.group(3) or 1)
        row = conn.execute("SELECT * FROM items WHERE kind='row' AND team=? AND row_label=?"
                           ' AND row_seq=?', (m.group(1), m.group(2), seq)).fetchone()
        if row is None and re.fullmatch(r'\d+', m.group(2)):
            row = conn.execute("SELECT * FROM items WHERE kind='row' AND team=? AND row_no=?"
                               ' AND row_seq=?', (m.group(1), int(m.group(2)), seq)).fetchone()
    if row is None:
        raise WqError('no item %s' % ref)
    return row


def add_event(conn, now, who, action, item_id=None, inbox_id=None, frm=None, to=None,
              why=None, proof=None):
    cur = conn.execute(
        'INSERT INTO events (ts, who, action, item_id, inbox_id, from_state, to_state, why, proof)'
        ' VALUES (?,?,?,?,?,?,?,?,?)',
        (now, who, action, item_id, inbox_id, frm, to, why,
         json.dumps(proof, sort_keys=True) if proof is not None else None))
    return cur.lastrowid


def label(item):
    if item['kind'] == 'row':
        return 'item %d (%s)' % (item['id'], row_ref(item))
    return 'ask %d (owner %s)' % (item['id'], item['owner'])


def read_hold(kind, clock, reason):
    """Rule 9's hold as a wq writer must state it: a kind from HOLD_KINDS, the
    clock kind when (and only when) the kind is clock, and a reason. Returns the
    three columns, or refuses with HOLD_REFUSED (a format check: nothing is
    written, no database is opened)."""
    kind = (kind or '').strip().lower()
    clock = (clock or '').strip().lower() or None
    reason = ' '.join((reason or '').split())
    if kind not in HOLD_KINDS or not reason:
        raise Refused(HOLD_REFUSED)
    if kind == 'clock' and clock not in HOLD_CLOCKS:
        raise Refused(HOLD_REFUSED)
    if kind != 'clock' and clock is not None:
        raise Refused(HOLD_REFUSED)
    return {'hold_kind': kind, 'hold_clock': clock, 'hold_reason': reason}


def hold_stated(sets):
    """True when sets carries a hold a wq writer may store (read_hold's rules)."""
    try:
        read_hold((sets or {}).get('hold_kind'), (sets or {}).get('hold_clock'),
                  (sets or {}).get('hold_reason'))
        return True
    except Refused:
        return False


def ask_outcome(conn, ask_id):
    """None while it has no
    answer, and for an imported one, whose record says it in words only."""
    r = conn.execute("SELECT p.what FROM boss_events p JOIN asks a ON a.id=p.ref_id WHERE p.tbl='asks'"
                     " AND p.ref_id=? AND a.state='answered' AND p.what IN ('answer_yes', 'answer_no')"
                     " ORDER BY p.id DESC LIMIT 1", (ask_id,)).fetchone()
    return None if r is None else r[0][len('answer_'):]


def standing_no(conn, item):
    """An ask they answered no to that held this row, when nothing has opened the row since (the COS,
    or the row's own file). None without one. A yes on another ask doesn't undo it: the COS opens the row."""
    nos = conn.execute(
        "SELECT p.ref_id, p.at FROM boss_events p WHERE p.tbl='asks' AND p.what='answer_no'"
        " AND (p.ref_id IN (SELECT ask_id FROM ask_holds WHERE team=? AND row_label=?)"
        "  OR p.ref_id IN (SELECT a.id FROM asks a JOIN gates g ON g.arg IN (a.id, a.card_id)"
        "                  WHERE g.item_id=? AND g.kind='boss')) ORDER BY p.id DESC",
        (item['team'], item['row_label'], item['id'])).fetchone()
    if nos is None:
        return None
    at = datetime.fromisoformat(nos['at']).timestamp()
    opened = conn.execute("SELECT 1 FROM events WHERE item_id=? AND to_state IN ('ready', 'in_progress') AND ts>?",
                          (item['id'], at)).fetchone()
    return None if opened else nos['ref_id']


def still_shut(conn, item):
    """The gate of a row that waited on the boss's word and never got a yes, whatever its state is now. None when there is none."""
    g = conn.execute("SELECT id, met_at, proof FROM gates WHERE item_id=? AND kind='boss' ORDER BY id DESC LIMIT 1", (item['id'],)).fetchone()
    # a time set only because the row left blocked is not an answer (record_gates_met)
    if g is not None and (g['met_at'] is None or json.loads(g['proof'] or '{}').get('how') == 'left_blocked'):
        return g['id']
    return None


def move_item(conn, item, to, action, who, why, now, sets=None, proof=None):
    """Move one item along the fixed table and write its event. Inside a tx. A move into blocked must carry rule 9's hold in sets (read_hold); a move out
    of blocked clears it."""
    frm = item['state']
    if to not in MOVES[frm]:
        raise Refused('%s: move %s -> %s is not allowed' % (label(item), frm, to))
    if (frm, to) in REASON_NEEDED and not (why and why.strip()):
        raise Refused('%s: moving back from %s needs a reason (--why)' % (label(item), frm))
    if to == 'blocked' and not hold_stated(sets):
        raise Refused(HOLD_REFUSED)
    no = standing_no(conn, item) if to in ('ready', 'in_progress') and (who or '').strip().lower() != 'cos' else None
    if no:
        raise Refused('%s: their answer was no to %s, which held this row. Only the COS can open it again' % (label(item), no))
    if to in ('ready', 'in_progress') and still_shut(conn, item):
        if (who or '').strip().lower() != 'cos':
            raise Refused('%s: this row waited on their word and never got a yes. Ask the cos to put it to them' % label(item))
        conn.execute('UPDATE gates SET met_at=?, proof=? WHERE id=?', (now, json.dumps({'kind': 'boss', 'opened_by': 'cos', 'why': why}), still_shut(conn, item)))
    upd = {'state': to, 'updated': now}
    if frm == 'in_progress':
        upd['held_by'] = None
        upd['lease_until'] = None
    if frm == 'blocked':
        # the gates stay as history; they no longer count. The hold goes with them
        # (the block event keeps it).
        conn.execute('UPDATE gates SET released=? WHERE item_id=? AND released IS NULL',
                     (now, item['id']))
        upd.update(NO_HOLD)
    if item['kind'] == 'row':
        # wq moved it: the Status read from the file no longer says where it stands,
        # even if the state comes back to the one read (the writer writes it fresh)
        upd['status_moved'] = 1
    if to in ('done', 'failed', 'dropped'):
        upd['closed'] = now
    if frm in ('done', 'failed', 'dropped'):
        upd['closed'] = None
        if item['kind'] == 'ask':
            upd['close_how'] = None
            upd['close_ref'] = None
    if sets:
        upd.update(sets)
    cols = sorted(upd)
    cur = conn.execute(
        'UPDATE items SET %s WHERE id=? AND state=?' % ', '.join('%s=?' % c for c in cols),
        [upd[c] for c in cols] + [item['id'], frm])
    if cur.rowcount != 1:
        raise Refused('%s changed under us; try again' % label(item))
    ev = add_event(conn, now, who, action, item_id=item['id'], frm=frm, to=to, why=why,
                   proof=proof)
    if frm == 'blocked' and to != 'blocked':
        record_gates_met(conn, item['id'], now, action, to, ev)
    return ev


def record_gates_met(conn, item_id, now, by, to, event=None):
    """A gate wq gates
    already met keeps its own proof."""
    proof = {'source': 'recorded', 'how': 'left_blocked', 'by': by, 'to': to}
    if event is not None:
        proof['event'] = event
    conn.execute('UPDATE gates SET met_at=?, proof=? WHERE item_id=? AND released=? AND met_at IS NULL',
                 (now, json.dumps(proof, sort_keys=True), item_id, now))


# ---------------------------------------------------------------- output

def emit(args, payload, text_lines):
    wt = getattr(args, 'wt_obj', None)
    if wt is not None and isinstance(payload, dict):
        payload['write_through'] = wt.report()
        text_lines = list(text_lines) + wt.report_lines()
    if args.json:
        print(json.dumps(payload, sort_keys=True, default=str))
    else:
        for line in text_lines:
            print(line)


def active_gates(conn, item_id):
    return [item_dict(g) for g in conn.execute(
        'SELECT * FROM gates WHERE item_id=? AND released IS NULL ORDER BY pos, id', (item_id,))]


def item_change_payload(conn, ctx, item_id, ev, action):
    row = conn.execute('SELECT * FROM items WHERE id=?', (item_id,)).fetchone()
    return {'ok': True, 'action': action, 'event_id': ev, 'item': item_dict(row),
            'gates': active_gates(conn, item_id), 'busy_retries': ctx.busy_retries}


FORMAT_CHECK_MSG = ('Not sent: add size: or waits on:, then send again.'
                    ' This is a format check, not a permission refusal.')
SIZE_FACTOR = 1.5
MIN_ASK_DUE_S = 3600
REFUSALS_LOG = 'refusals.jsonl'  # next to the database

EXPECTS_RE = re.compile(r'\bexpects:[ \t]*', re.I)
# expects: none (also 'none.' or 'none,'), but not a target named none-such.md or none.md
NONE_RE = re.compile(r'none(?![\w-]|\.\w)', re.I)
BY_DATE_RE = re.compile(r'\bby[ \t]+\d{4}-\d{2}-\d{2}(?:[ T]\d{1,2}:\d{2}|[ \t]+(?:noon|midnight|end[ \t]+of[ \t]+day|EOD)\b)?'
                        r'(?:[ \t]+(?:' + kitconf.ZONE_WORDS + r'|UTC|GMT|Z)\b)?', re.I)
SIZE_RE = re.compile(r'\bsize:[ \t]*', re.I)
# 2h, 2 h, 1.5 h, .5 h, 30 min, about 2 h, 90m, 1.5 days, 8 to 14 h (a range takes its top);
# the unit must end the word
_NUM = r'(?:\d+(?:\.\d+)?|\.\d+)'
SIZE_VALUE_RE = re.compile(r'(?:about[ \t]+|~[ \t]*)?(?:' + _NUM + r'[ \t]*(?:to|-|–)[ \t]*)?(' + _NUM + r')[ \t]*'
                           r'(hours?|hrs?|h|minutes?|mins?|m|days?|d)(?![A-Za-z])', re.I)
SIZE_SHOW_RE = re.compile(r'[^;)\n,~]*')
WAITS_RE = re.compile(r'\bwaits on:[ \t]*(?=[^\s;)~])', re.I)
# where an expects target ends, when a by-date has to be added after it
TARGET_END_RE = re.compile(r'[ \t]*(?:\(|;|~~|\bsize:|\bwaits on:|\n|\.(?=\s|$)|$)', re.I)


def fmt_due(t):
    """A time in your zone, with the zone's name, to the minute."""
    dt = datetime.fromtimestamp(int(t), timezone.utc).astimezone(ZONE)
    return dt.strftime('%Y-%m-%d %H:%M ') + dt.strftime('%Z')


def read_size(value):
    """Seconds from a size: value ('2h', '30 min', 'about 2 h', '90m'), or None."""
    m = SIZE_VALUE_RE.match(value)
    if not m:
        return None
    n, unit = float(m.group(1)), m.group(2).lower()
    secs = n * (60 if unit.startswith('m') else 86400 if unit.startswith('d') else 3600)
    return secs if secs > 0 else None


def send_check(text, now):
    """Rule 9's check of one ask's text. Pure: reads text and a clock, writes nothing. Returns a dict: kind 'note' or 'ask'; ok; and for an ask the date, size, waits,
    due and the text to store ('text'), which differs from the input only when a
    size set the due. A refused ask carries 'reason' and, for a size it could not
    read, 'unreadable'."""
    out = {'kind': 'note', 'ok': True, 'text': text, 'date': None, 'size_s': None,
           'waits': False, 'due': None, 'old': None, 'new': None, 'reason': None,
           'unreadable': None}
    clause = None
    for m in EXPECTS_RE.finditer(text):
        if not NONE_RE.match(text, m.end()):
            clause = m
            break
    if clause is None:
        return out  # no expects, or expects: none: a note
    out['kind'] = 'ask'
    nxt = EXPECTS_RE.search(text, clause.end())
    span_end = nxt.start() if nxt else len(text)
    date = BY_DATE_RE.search(text, clause.end(), span_end)
    if date is None:
        date = BY_DATE_RE.search(text)  # a date before expects: still this ask's date
    out['date'] = date.group(0) if date else None
    dated = [m for m in EXPECTS_RE.finditer(text) if not NONE_RE.match(text, m.end())]
    if len(dated) > 1 and len(BY_DATE_RE.findall(text)) > 1:
        out['ok'] = False
        out['reason'] = 'two dated asks in one bullet'
        return out
    out['waits'] = WAITS_RE.search(text) is not None
    sizes = list(SIZE_RE.finditer(text))
    for s in sizes:
        secs = read_size(text[s.end():])
        if secs is not None:
            out['size_s'] = secs
            break
    if out['waits']:
        return out  # held: the sender's date stays (and a size, if any, is not read)
    if out['size_s'] is None and sizes:
        out['ok'] = False
        out['reason'] = 'unreadable size'
        out['unreadable'] = SIZE_SHOW_RE.match(text, sizes[0].end()).group(0).strip()[:40]
        return out
    if out['size_s'] is None:
        if date is not None:
            out['ok'] = False
            out['reason'] = 'date with no size or waits on'
        if date is None:
            out['reason'] = 'no date, no size'
        return out
    due = int(now) + max(MIN_ASK_DUE_S, int(-(-SIZE_FACTOR * out['size_s'] // 1)))
    due = -(-due // 60) * 60  # up to the minute
    out['due'] = due
    new = 'by ' + fmt_due(due)
    if date is not None:
        out['old'], out['new'] = date.group(0), new
        out['text'] = text[:date.start()] + new + text[date.end():]
    else:
        end = TARGET_END_RE.search(text, clause.end()).start()
        out['new'] = new
        out['text'] = text[:end] + ' ' + new + text[end:]
    return out


def size_words(secs):
    return ('%g h' % (secs / 3600.0)) if secs >= 3600 else ('%g min' % (secs / 60.0))


def check_send(args, now):
    """wq inbox add: run rule 9's check before anything is written. A refusal is logged
    to refusals.jsonl and raises FormatCheck; a size rewrites args.text."""
    r = send_check(args.text, now)
    if not r['ok']:
        lines = [FORMAT_CHECK_MSG]
        if r['unreadable'] is not None:
            lines.append('Could not read size: %r (write it like size: 2h, size: 30 min or size: 1.5 days).'
                         % r['unreadable'])
        if r['reason'] == 'two dated asks in one bullet':
            lines.append('This bullet has two dated asks; send one ask per bullet.')
        log_refusal(args, now, r)
        raise FormatCheck('\n'.join(lines))
    if r['reason'] == 'no date, no size':
        log_refusal(args, now, r, outcome='flagged')
        sys.stderr.write('wq: sent, but rule 9 wants a size or a hold on every ask; '
                         'this one has neither (logged as flagged).\n')
    if r['due'] is not None:
        if r['old'] is not None:
            r['line'] = 'due set from size %s: %s -> %s' % (size_words(r['size_s']), r['old'], r['new'])
        else:
            r['line'] = 'due set from size %s: added %s' % (size_words(r['size_s']), r['new'])
        args.text = r['text']
    args.send_check = r
    return r


def check_proof(r):
    """What the event and the JSON output keep of the check (None for a note)."""
    if r is None or r['kind'] != 'ask':
        return None
    p = {'rule9': 'size' if r['due'] is not None else ('waits on' if r['waits'] else 'no date')}
    for k in ('date', 'size_s', 'due', 'old', 'new', 'line'):
        if r.get(k) is not None:
            p[k] = r[k]
    if r['due'] is not None:
        p['due_at'] = fmt_due(r['due'])
    return p


def refusals_path(args):
    """Next to the database, as wq finds it."""
    return os.path.join(os.path.dirname(os.path.abspath(args.db)), REFUSALS_LOG)


def log_refusal(args, now, r, outcome='refused'):
    rec = {'ts': int(now), 'at': fmt_time(now), 'from': args.frm, 'to': args.to, 'outcome': outcome,
           'who': args.who or os.environ.get('WQ_WHO'), 'reason': r['reason'],
           'text': args.text[:120]}
    if r['unreadable'] is not None:
        rec['unreadable'] = r['unreadable']
    line = (json.dumps(rec, sort_keys=True) + '\n').encode('utf-8')
    try:
        fd = os.open(refusals_path(args), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except OSError as e:
        sys.stderr.write('wq: (the refusal was not logged: %s)\n' % e)


# ---------------------------------------------------------------- commands

def need_who(args):
    who = args.who or os.environ.get('WQ_WHO')
    if not who or not who.strip():
        raise WqError('say who is making the change: --who NAME (or WQ_WHO)')
    return who.strip()


def now_of(args):
    if args.now is not None:
        return parse_time(args.now, time.time())
    if os.environ.get('WQ_NOW'):
        return parse_time(os.environ['WQ_NOW'], time.time())
    return int(time.time())


def cmd_add(args, ctx):
    who, now = need_who(args), now_of(args)
    kind = args.kind
    if kind == 'row' and not args.team:
        raise WqError('a row needs --team')
    if kind == 'ask' and not args.owner:
        raise WqError('an ask needs --owner')
    if kind == 'ask' and args.row is not None:
        raise WqError('an ask has no row number')
    if kind == 'row' and (args.sender or args.written):
        raise WqError('--sender and --written are for asks')
    team = args.team or args.owner
    owner = args.owner or team
    # --written: when the ask was written (an imported file's time). The event
    # still carries now: the change is made now, never back-dated.
    written = parse_time(args.written, now) if kind == 'ask' else None
    if kind == 'ask' and written is None:
        written = now
    if written is not None and written > now:
        raise WqError('--written is after --now')
    due = parse_time(args.due, now)
    if kind == 'ask' and due is None:
        due = written + ASK_DUE_S
    conn = connect(args.db, ctx)

    def tx(c):
        row_no = args.row
        if kind == 'row' and row_no is None:
            row_no = c.execute('SELECT COALESCE(MAX(row_no), 0) + 1 FROM items WHERE team=?',
                               (team,)).fetchone()[0]
        if kind == 'row' and c.execute('SELECT 1 FROM items WHERE team=? AND (row_no=? OR'
                                       ' row_label=?)', (team, row_no, str(row_no))).fetchone():
            raise Refused('%s:%d already exists' % (team, row_no))
        cur = c.execute(
            'INSERT INTO items (kind, team, row_no, row_label, owner, title, item_text, approved_by,'
            ' brief, status_text, source_file, sender, written, machine, max_attempts, due, state,'
            ' created, updated) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (kind, team, row_no if kind == 'row' else None,
             str(row_no) if kind == 'row' else None, owner, args.title or '',
             args.text or '', args.approved_by, args.brief, args.status_text, args.source_file,
             args.sender, written, 1 if args.machine else 0, args.max_attempts, due, 'ready', now, now))
        iid = cur.lastrowid
        ev = add_event(c, now, who, 'add', item_id=iid, to='ready', why=args.why or args.title)
        return iid, ev
    iid, ev = run_tx(conn, ctx, tx)
    p = item_change_payload(conn, ctx, iid, ev, 'add')
    emit(args, p, ['added %s: %s' % (label(p['item']), (p['item']['title'] or p['item']['item_text'] or '')[:100])])
    return 0


NOTE_CAP = 2000


def read_note(text, receipt=False):
    """--note: the words a queue file shows after the bare state, or in an Inbox strike's
    receipt. One line, and nothing that would cut the cell or the strike short."""
    if text is None:
        return None
    note = ' '.join(text.split())
    if not note:
        raise Refused('--note is empty')
    bad = [x for x in (('|', '~~', '(', ')') if receipt else ('|', '~~')) if x in note]
    if bad:
        raise Refused('--note can\'t hold %s: the line would not read back' % ' or '.join(bad))
    if re.search(r'\[\s*gate\b', note, re.I) or re.search(r'\bEarlier:\s*\(', note):
        raise Refused("--note can't hold a [gate: ...] tag or 'Earlier: (': say it in plain words")
    if len(note) > NOTE_CAP:
        raise Refused('--note is %d characters; the limit is %d' % (len(note), NOTE_CAP))
    return note


def noted(proof, note):
    """The event's proof with the note in it: no column holds a note, its event does."""
    return proof if note is None else dict(proof or {}, note=note)


def note_of(conn, item=None, inbox_id=None):
    """The note given with the move that put this item, or this Inbox entry, where it is now."""
    if item is not None:
        r = conn.execute('SELECT to_state, proof FROM events WHERE item_id=? AND to_state IS NOT NULL'
                         ' AND from_state IS NOT to_state ORDER BY id DESC LIMIT 1', (item['id'],)).fetchone()
        if r is None or r['to_state'] != item['state']:
            return None
    else:
        r = conn.execute("SELECT proof FROM events WHERE inbox_id=? AND action IN ('inbox_close', 'inbox_read',"
                         " 'move') ORDER BY id DESC LIMIT 1", (inbox_id,)).fetchone()
    proof = json.loads(r['proof']) if r is not None and r['proof'] else None
    return proof.get('note') if isinstance(proof, dict) else None


def _simple_move(args, ctx, action, to, sets_fn=None, check=None, why_required=False, check_in=None):
    who, now = need_who(args), now_of(args)
    why, note = args.why, read_note(args.note)
    if why_required and not (why and why.strip()):
        raise Refused('%s needs a reason (--why)' % action)
    conn = connect(args.db, ctx)

    def tx(c):
        item = get_item(c, args.item)
        if check:
            check(item)
        if check_in:
            check_in(c, item)
        sets, proof = sets_fn(item, now) if sets_fn else (None, None)
        ev = move_item(c, item, to, action, who, why, now, sets=sets, proof=noted(proof, note))
        return item['id'], item['state'], ev
    iid, frm, ev = run_tx(conn, ctx, tx)
    p = item_change_payload(conn, ctx, iid, ev, action)
    p['from'] = frm
    emit(args, p, ['%s: %s -> %s' % (label(p['item']), frm, p['item']['state'])])
    return 0


def _rows_only(action):
    def check(item):
        if item['kind'] == 'ask':
            raise Refused('%s is an ask: close it with wq close %d acted|superseded|dropped REF'
                          % (label(item), item['id']))
    return check


def cmd_start(args, ctx):
    who = need_who(args)
    if args.standing and args.lease_min:
        raise WqError('give --standing or --lease-min, not both')
    lease = args.lease_min * 60 if args.lease_min else DEFAULT_LEASE_S

    def sets(item, now):
        until = None if args.standing else now + lease   # no lease: work of weeks never shows as lapsed
        return {'held_by': who, 'lease_until': until}, {'lease_until': until}
    return _simple_move(args, ctx, 'start', 'in_progress', sets_fn=sets)


def cmd_renew(args, ctx):
    who, now = need_who(args), now_of(args)
    lease = args.lease_min * 60 if args.lease_min else DEFAULT_LEASE_S
    conn = connect(args.db, ctx)

    def tx(c):
        item = get_item(c, args.item)
        if item['state'] != 'in_progress':
            raise Refused('%s is %s, not in progress: nothing to renew' % (label(item), item['state']))
        if item['held_by'] != who:
            raise Refused('%s is held by %s, not %s' % (label(item), item['held_by'], who))
        cur = c.execute("UPDATE items SET lease_until=?, updated=? WHERE id=? AND state='in_progress'",
                        (now + lease, now, item['id']))
        if cur.rowcount != 1:
            raise Refused('%s changed under us; try again' % label(item))
        ev = add_event(c, now, who, 'renew', item_id=item['id'], frm='in_progress',
                       to='in_progress', why=args.why,
                       proof={'lease_until': now + lease, 'was': item['lease_until']})
        return item['id'], ev
    iid, ev = run_tx(conn, ctx, tx)
    p = item_change_payload(conn, ctx, iid, ev, 'renew')
    emit(args, p, ['%s: lease renewed to %s' % (label(p['item']), fmt_time(p['item']['lease_until']))])
    return 0


def _per_gate(values, n, name):
    """An option given once applies to every gate; given n times, one each."""
    values = values or []
    if not values:
        return [None] * n
    if len(values) == 1:
        return values * n
    if len(values) != n:
        raise WqError('give %s once, or once per gate (%d gates, %d %s)' % (name, n, len(values), name))
    return values


def zone_minute(t):
    return datetime.fromtimestamp(int(t), timezone.utc).astimezone(ZONE).strftime('%Y-%m-%d %H:%M')


NO_REASON = 'reason not recorded'


def reason_problem(reason):
    """Why a time gate's reason can't go in a [gate: ...] tag, or None. gate_check
    wants three words or more; the tag sits in a table cell, so ; ] [ | and line
    breaks would end the gate, the tag or the cell."""
    r = (reason or '').strip()
    if len(r.split()) < 3:
        return 'a time gate needs a reason of three words or more (--reason), as gate_check reads it'
    bad = [ch for ch in (';', ']', '[', '|', '\n', '\r') if ch in r]
    if bad:
        return 'a time gate reason cannot hold %s (it would break the [gate: ...] tag)' % ' '.join(
            repr(ch) for ch in bad)
    if EARLIER.search(r):
        return "a time gate reason cannot hold 'Earlier: (' (what follows it reads as the row's history)"
    return None


EARLIER = re.compile(r'\bEarlier:\s*\(', re.I)     # a Status keeps its old words after this (gate_check's HISTORY)


FILE_GATE = re.compile(r'[\w.-]+\.(?:md|tsv|json)', re.I)   # the names gate_check's parse() takes in a file gate


def name_problem(kind, arg):
    name = os.path.basename(arg)
    if kind == 'file' or os.sep in arg:              # a record file comes here as a full path (resolve_note)
        if not FILE_GATE.fullmatch(name):
            return ('a gate cannot name the file %r: gate_check reads letters, digits, _ . and - only,'
                    ' ending .md, .tsv or .json' % name)
    elif arg and not re.fullmatch(r'[\w-]+', arg):
        return 'a boss gate takes a card id, an ask (a-<n>) or a record file, not %r' % arg
    return None


def gate_text(kind, arg, after=None, reason=None):
    """A gate in the queue files' tag words, as gate_check's parse() reads them."""
    if kind == 'time':
        return 'time %s %s' % (zone_minute(arg), ' '.join((reason or NO_REASON).split()))
    if kind == 'file':
        return 'file %s%s' % (os.path.basename(arg), '' if after is None else ' after %s' % (
            datetime.fromtimestamp(int(after), timezone.utc).astimezone(ZONE).strftime('%Y-%m-%d %H:%M')))
    if kind == 'row':
        return 'row %s' % arg.replace(':', ' ', 1)
    if kind == 'boss':
        if not arg:
            return 'boss'
        if os.sep in arg or arg.endswith('.md'):
            return 'file %s' % os.path.basename(arg)
        return 'boss %s' % arg
    return '%s %s' % (kind, arg)


def resolve_note(arg):
    """A bare file name is a notes-folder file (gate_check reads it there), never
    one in the folder wq happens to run from. A path keeps its own place."""
    arg = os.path.expanduser(arg.strip())
    if os.sep not in arg:
        return os.path.join(NOTES_DIR, arg)
    return os.path.abspath(arg)


def file_says_waits(path):
    """gate_check's own says_waits(): the file's first sentence says the thing it
    names hasn't happened yet ('blocked', 'waits on', "hasn't started")."""
    import queue_import
    return queue_import.load_gate_check().says_waits(Path(path))


def read_block_gates(args, now):
    """The gates of one wq block: --gate KIND --on ARG, once per gate."""
    kinds, ons = args.gate or [], args.on or []
    if not kinds or len(kinds) != len(ons):
        raise WqError('give --gate KIND --on ARG once per gate (%d --gate, %d --on)' % (len(kinds), len(ons)))
    dues = _per_gate(args.gate_due, len(kinds), '--gate-due')
    afters = _per_gate(args.after, len(kinds), '--after')
    n_time = kinds.count('time')
    reasons = list(args.reason or [])
    if reasons and not n_time:
        raise WqError('--reason is for time gates')
    if len(reasons) > 1 and len(reasons) != n_time:
        raise WqError('give --reason once, or once per time gate (%d time gates, %d --reason)'
                      % (n_time, len(reasons)))
    if len(reasons) == 1:
        reasons = reasons * n_time
    out = []
    for kind, arg, due_s, after_s in zip(kinds, ons, dues, afters):
        reason = None
        if kind == 'time':
            reason = reasons.pop(0) if reasons else None
            t = parse_time(arg, now)
            why_not = reason_problem(reason)
            if why_not:
                raise Refused(why_not)
            reason = ' '.join(reason.split())
            arg = str(t)
            due = parse_time(due_s, now) if due_s else t
        else:
            if not due_s:
                raise WqError('a %s gate needs --gate-due' % kind)
            due = parse_time(due_s, now)
        after = None
        if kind == 'merge':
            m = re.fullmatch(r'#?(\d+)', arg.strip())
            if not m:
                raise WqError('a merge gate takes a PR number, not %r' % arg)
            arg = m.group(1)
        elif kind == 'file' or (kind == 'boss' and (os.sep in arg or arg.endswith('.md'))):
            arg = resolve_note(arg)
            if kind == 'file':
                # no --after: open as soon as the file is there, as gate_check does
                after = parse_time(after_s, now) if after_s else None
        elif kind == 'launch':
            if not re.fullmatch(r'l-[1-9]\d*', arg.strip()):
                raise WqError('a launch gate takes a launch id, l-<n>, not %r' % arg)
            arg = arg.strip()
        elif kind == 'row':
            if not re.fullmatch(r'#?\d+|' + ROW_REF, arg.strip()):
                raise WqError('a row gate takes an item id or team:row, not %r' % arg)
            arg = arg.strip().lstrip('#')
        elif kind == 'boss':
            arg = arg.strip()
        why_not = name_problem(kind, arg) if kind in ('file', 'boss') else None
        if why_not:
            raise Refused(why_not)
        out.append({'kind': kind, 'arg': arg, 'due': due, 'after': after,
                    'text': gate_text(kind, arg, after, reason)})
    return out


def insert_gates(c, item_id, gates, now):
    for pos, g in enumerate(gates, 1):
        c.execute('INSERT INTO gates (item_id, pos, kind, arg, text, due, after, created)'
                  ' VALUES (?,?,?,?,?,?,?,?)',
                  (item_id, pos, g['kind'], g['arg'], g.get('text'), g['due'], g.get('after'), now))


def block_hold(args):
    """wq block's hold, checked before anything else runs (wq.main calls it before
    the write-through takes its lock, so a refusal writes nothing at all)."""
    return read_hold(args.hold, args.hold_clock, args.hold_reason)


def cmd_block(args, ctx):
    hold = block_hold(args)
    now = now_of(args)
    gates = read_block_gates(args, now)
    who, why, note = need_who(args), args.why, read_note(args.note)
    conn = connect(args.db, ctx)

    def tx(c):
        item = get_item(c, args.item)
        for g in gates:
            if g['kind'] == 'row':
                # The named item must exist now; gates re-reads it on every pass.
                other = get_item(c, g['arg'])
                if other['id'] == item['id']:
                    raise Refused('%s cannot wait on itself' % label(item))
                named = other['kind'] == 'row' and not (other['row_seq'] or 1) > 1
                if named:
                    g['arg'] = row_ref(other)
                    g['text'] = gate_text('row', g['arg'])
                elif item['kind'] == 'row':
                    raise Refused("a row's gate cannot name %s: gate_check reads a team and a row number only%s" % (
                        label(other), ', and this number is used twice' if other['kind'] == 'row' else ''))
            elif item['kind'] == 'row' and (args.write_through or args.wt_dry_run) and os.sep in (g['arg'] or ''):
                homes = [os.path.realpath(d) for d in (NOTES_DIR, args.wt_notes_dir) if d]
                if os.path.realpath(os.path.dirname(g['arg'])) not in homes:
                    raise Refused("a row's gate names a file in the notes folder itself, not one in %s: nothing would"
                                  ' find it there' % os.path.dirname(g['arg']))
        if item['state'] not in MOVES or 'blocked' not in MOVES[item['state']]:
            raise Refused('%s: move %s -> blocked is not allowed' % (label(item), item['state']))
        insert_gates(c, item['id'], gates, now)
        proof = {'gates': [dict((k, g[k]) for k in ('kind', 'arg', 'due', 'after')) for g in gates],
                 'hold': hold}
        ev = move_item(c, item, 'blocked', 'block', who, why, now, sets=hold, proof=noted(proof, note))
        return item['id'], item['state'], ev
    iid, frm, ev = run_tx(conn, ctx, tx)
    p = item_change_payload(conn, ctx, iid, ev, 'block')
    p['from'] = frm
    emit(args, p, ['%s: %s -> blocked on %s (due %s); held by %s: %s' % (
        label(p['item']), frm, '; '.join('%s %s' % (g['kind'], g['arg']) for g in p['gates']),
        fmt_time(min(g['due'] for g in p['gates'])), hold_words(p['item']), p['item']['hold_reason'])])
    return 0


def cmd_hold(args, ctx):
    """State or change rule 9's hold on an item that is already blocked: only the
    three hold columns change. The gates (their due and created times), the
    state and the Status text are left as they are. One event, action 'hold',
    with the old and new hold. Refused for an item that isn't blocked (block it,
    with its hold, instead). The same hold again writes nothing."""
    hold = block_hold(args)
    who, now = need_who(args), now_of(args)
    conn = connect(args.db, ctx)

    def tx(c):
        item = get_item(c, args.item)
        if item['state'] != 'blocked':
            raise Refused('%s is %s, not blocked: a hold is stated when it is blocked (wq block ... --hold)'
                          % (label(item), item['state']))
        old = dict((k, item[k]) for k in HOLD_COLS)
        if old == hold:
            return item['id'], None, old
        cols = sorted(hold)
        cur = c.execute("UPDATE items SET %s, updated=? WHERE id=? AND state='blocked'"
                        % ', '.join('%s=?' % k for k in cols), [hold[k] for k in cols] + [now, item['id']])
        if cur.rowcount != 1:
            raise Refused('%s changed under us; try again' % label(item))
        ev = add_event(c, now, who, 'hold', item_id=item['id'], frm='blocked', to='blocked', why=args.why,
                       proof={'old': old, 'new': hold})
        return item['id'], ev, old
    iid, ev, old = run_tx(conn, ctx, tx)
    p = item_change_payload(conn, ctx, iid, ev, 'hold')
    p['old_hold'] = old
    p['unchanged'] = ev is None
    it = p['item']
    emit(args, p, ['%s: %s %s: %s' % (label(it), 'hold unchanged,' if ev is None else 'held by',
                                       hold_words(it), it['hold_reason'])])
    return 0


def cmd_park(args, ctx):
    return _simple_move(args, ctx, 'park', 'parked', why_required=True)


def cmd_done(args, ctx):
    return _simple_move(args, ctx, 'done', 'done', check=_rows_only('done'))


def cmd_drop(args, ctx):
    return _simple_move(args, ctx, 'drop', 'dropped', check=_rows_only('drop'), why_required=True)


def cmd_ready(args, ctx):
    def sets(item, now):
        s = {}
        if item['state'] == 'failed':
            s.update(attempts=0, next_try=None)
        return s, None
    conn = connect_ro(args.db)
    if any(g['kind'] == 'boss' and not g['met_at'] for g in active_gates(conn, get_item(conn, args.item)['id'])):
        raise Refused("this row waits on the boss's word: record the answer with wq boss answer, then run the sweep")
    return _simple_move(args, ctx, 'ready', 'ready', sets_fn=sets, why_required=True)


def cmd_fail(args, ctx):
    who, now = need_who(args), now_of(args)
    if not (args.why and args.why.strip()):
        raise Refused('fail needs the error (--why)')
    conn = connect(args.db, ctx)

    def tx(c):
        item = get_item(c, args.item)
        if item['kind'] == 'ask':
            raise Refused('%s is an ask: close it with wq close %d acted|superseded|dropped REF'
                          % (label(item), item['id']))
        if item['state'] != 'in_progress':
            raise Refused('%s: only an item in progress can fail (it is %s)'
                          % (label(item), item['state']))
        attempts = item['attempts'] + 1
        if item['machine'] and attempts <= item['max_attempts']:
            delay = RETRY_BASE_S * (2 ** (attempts - 1))
            to, next_try = 'ready', now + delay
            proof = {'attempt': attempts, 'retry_in_s': delay, 'next_try': next_try}
        else:
            to, next_try = 'failed', None
            proof = {'attempt': attempts,
                     'reason': 'out of retries' if item['machine'] else 'judgement work does not retry'}
        ev = move_item(c, item, to, 'fail', who, args.why, now,
                       sets={'attempts': attempts, 'next_try': next_try, 'last_error': args.why},
                       proof=proof)
        return item['id'], ev
    iid, ev = run_tx(conn, ctx, tx)
    p = item_change_payload(conn, ctx, iid, ev, 'fail')
    it = p['item']
    if it['state'] == 'ready':
        line = '%s: failed try %d, retry at %s' % (label(it), it['attempts'], fmt_time(it['next_try']))
    else:
        line = '%s: failed after %d tries' % (label(it), it['attempts'])
    emit(args, p, [line])
    return 0


def cmd_close(args, ctx):
    who, now = need_who(args), now_of(args)
    how, ref = args.how, (args.ref or '').strip()
    if not ref:
        raise Refused('close %s needs a reference or reason' % how)
    conn = connect(args.db, ctx)

    def tx(c):
        item = get_item(c, args.item)
        if item['kind'] != 'ask':
            raise Refused('%s is a row: use wq done or wq drop' % label(item))
        proof = {'how': how, 'ref': ref}
        if how == 'superseded':
            newer = get_item(c, ref)
            if newer['kind'] != 'ask' or newer['id'] == item['id']:
                raise Refused('superseded must name another ask, not %s' % ref)
            proof['ref'] = str(newer['id'])
        to = 'done' if how == 'acted' else 'dropped'
        ev = move_item(c, item, to, 'close', who, args.why or '%s %s' % (how, ref), now,
                       sets={'close_how': how, 'close_ref': proof['ref']}, proof=proof)
        return item['id'], item['state'], ev
    iid, frm, ev = run_tx(conn, ctx, tx)
    p = item_change_payload(conn, ctx, iid, ev, 'close')
    p['from'] = frm
    emit(args, p, ['%s: closed %s (%s)' % (label(p['item']), how, p['item']['close_ref'])])
    return 0


def cmd_inbox(args, ctx):
    if args.inbox_cmd == 'list':
        conn = connect_ro(args.db)
        q = 'SELECT * FROM inbox'
        params = []
        if args.team:
            q += ' WHERE to_team=?'
            params.append(args.team)
        rows = [item_dict(r) for r in conn.execute(q + ' ORDER BY id', params)]
        emit(args, {'ok': True, 'inbox': rows},
             ['inbox %d to %s from %s [%s] %s' % (r['id'], r['to_team'], r['from_team'],
                                                  r['state'], r['text']) for r in rows])
        return 0
    who, now = need_who(args), now_of(args)
    conn = connect(args.db, ctx)
    if args.inbox_cmd == 'add':
        def tx(c):
            cur = c.execute('INSERT INTO inbox (to_team, from_team, created, text, state, updated)'
                            " VALUES (?,?,?,?,'new',?)", (args.to, args.frm, now, args.text, now))
            ev = add_event(c, now, who, 'inbox', inbox_id=cur.lastrowid, to='new', why=args.text,
                           proof=check_proof(chk))
            return cur.lastrowid, ev
        chk = getattr(args, 'send_check', None)
        bid, ev = run_tx(conn, ctx, tx)
        row = item_dict(conn.execute('SELECT * FROM inbox WHERE id=?', (bid,)).fetchone())
        lines = ['inbox %d to %s from %s: new' % (bid, args.to, args.frm)]
        payload = {'ok': True, 'action': 'inbox', 'event_id': ev, 'inbox': row,
                   'busy_retries': ctx.busy_retries}
        if check_proof(chk) is not None:
            payload['send_check'] = check_proof(chk)
            if chk.get('line'):
                lines.append(chk['line'])
        emit(args, payload, lines)
        return 0
    if args.inbox_cmd == 'read':
        return _inbox_read(args, ctx, conn, who, now)
    # close
    ref, note = (args.ref or '').strip(), read_note(args.note, receipt=True)
    if not ref:
        raise Refused('closing an inbox ask needs a reference or reason')
    if note:
        import queue_import as qi
        if qi.read_receipt('- (%s) ~~ask~~' % note, now):
            raise Refused("--note reads as a rule 2 receipt ('read ..., no row'), so the next import would lose how"
                          ' this was closed: use `inbox read`, or other words')

    def tx(c):
        row = c.execute('SELECT * FROM inbox WHERE id=?', (args.id,)).fetchone()
        if row is None:
            raise WqError('no inbox entry %s' % args.id)
        if row['state'] != 'new':
            raise Refused('inbox %d is %s; only a new entry can close' % (row['id'], row['state']))
        cur = c.execute("UPDATE inbox SET state='closed', close_how=?, close_ref=?, updated=?,"
                        " closed=? WHERE id=? AND state='new'", (args.how, ref, now, now, row['id']))
        if cur.rowcount != 1:
            raise Refused('inbox %d changed under us; try again' % row['id'])
        ev = add_event(c, now, who, 'inbox_close', inbox_id=row['id'], frm='new', to='closed',
                       why=args.why or '%s %s' % (args.how, ref),
                       proof=noted({'how': args.how, 'ref': ref}, note))
        return row['id'], ev
    bid, ev = run_tx(conn, ctx, tx)
    row = item_dict(conn.execute('SELECT * FROM inbox WHERE id=?', (bid,)).fetchone())
    emit(args, {'ok': True, 'action': 'inbox_close', 'event_id': ev, 'inbox': row,
                'busy_retries': ctx.busy_retries},
         ['inbox %d: closed %s (%s)' % (bid, args.how, ref)])
    return 0


EXPECTS_NONE = re.compile(r'expects:\s*none\b', re.I)


def _inbox_read(args, ctx, conn, who, now):
    import queue_import as qi
    read_at = datetime.fromtimestamp(now - now % 60, ZONE).isoformat(timespec='seconds')
    note = read_note(args.note, receipt=True)
    receipt = qi.receipt_text(read_at, note)

    def tx(c):
        row = c.execute('SELECT * FROM inbox WHERE id=?', (args.id,)).fetchone()
        if row is None:
            raise WqError('no inbox entry %s' % args.id)
        if row['state'] != 'new':
            raise Refused('inbox %d is %s; only a new entry can be read' % (row['id'], row['state']))
        cur = c.execute("UPDATE inbox SET state='closed', close_how='read', close_ref=?, read_at=?, updated=?,"
                        " closed=? WHERE id=? AND state='new'", (receipt, read_at, now, now, row['id']))
        if cur.rowcount != 1:
            raise Refused('inbox %d changed under us; try again' % row['id'])
        ev = add_event(c, now, who, 'inbox_read', inbox_id=row['id'], frm='new', to='closed',
                       why=args.why or 'read, no row (rule 2)',
                       proof=noted({'how': 'read', 'ref': receipt, 'read_at': read_at}, note))
        return row['id'], ev
    bid, ev = run_tx(conn, ctx, tx)
    row = item_dict(conn.execute('SELECT * FROM inbox WHERE id=?', (bid,)).fetchone())
    emit(args, {'ok': True, 'action': 'inbox_read', 'event_id': ev, 'inbox': row,
                'expects_none': bool(EXPECTS_NONE.search(row['text'] or '')),
                'busy_retries': ctx.busy_retries},
         ['inbox %d: read %s' % (bid, receipt)])
    return 0


def cmd_move(args, ctx):
    who, now, note = need_who(args), now_of(args), read_note(args.note, receipt=True)
    conn = connect(args.db, ctx)

    def tx(c):
        b = c.execute('SELECT * FROM inbox WHERE id=?', (args.id,)).fetchone()
        if b is None:
            raise WqError('no inbox entry %s' % args.id)
        if b['state'] != 'new':
            raise Refused('inbox %d is %s; only a new entry can move' % (b['id'], b['state']))
        team = b['to_team']
        row_no = args.row
        if row_no is None:
            row_no = c.execute('SELECT COALESCE(MAX(row_no), 0) + 1 FROM items WHERE team=?',
                               (team,)).fetchone()[0]
        if c.execute('SELECT 1 FROM items WHERE team=? AND (row_no=? OR row_label=?)',
                     (team, row_no, str(row_no))).fetchone():
            raise Refused('%s:%d already exists' % (team, row_no))
        cur = c.execute(
            'INSERT INTO items (kind, team, row_no, row_label, owner, title, item_text, approved_by,'
            " state, created, updated) VALUES ('row',?,?,?,?,?,?,?,'ready',?,?)",
            (team, row_no, str(row_no), team, args.title or b['text'], b['text'], args.approved_by,
             now, now))
        iid = cur.lastrowid
        c.execute("UPDATE inbox SET state='moved', moved_item=?, updated=? WHERE id=?",
                  (iid, now, b['id']))
        ev = add_event(c, now, who, 'move', item_id=iid, inbox_id=b['id'], to='ready',
                       why=args.why or 'moved from inbox %d' % b['id'],
                       proof=noted({'inbox_from': 'new', 'inbox_to': 'moved', 'row': row_no}, note))
        return iid, ev
    iid, ev = run_tx(conn, ctx, tx)
    p = item_change_payload(conn, ctx, iid, ev, 'move')
    p['inbox_id'] = args.id
    emit(args, p, ['inbox %d moved to %s' % (args.id, label(p['item']))])
    return 0


# ---------------------------------------------------------------- gates

def read_merged(path):
    """PR numbers from a local file, one per line ('#123' or '123', text after is ignored)."""
    nums = set()
    with open(path) as f:
        for line in f:
            m = re.match(r'\s*#?(\d+)', line)
            if m:
                nums.add(m.group(1))
    return nums


def check_gate(conn, gate, now, merged, merged_err, cards_dir=None):
    """One gate. Return ('met', proof) | ('waiting', note) | ('unreadable', why)."""
    kind, arg = gate['kind'], gate['arg']
    if kind == 'prose':
        return 'unreadable', 'nothing can check this wait: %s. Write it as blocked [gate: time 2027-03-02 09:00 the reason], or file, row or merge' % (gate['text'] or '')
    if kind == 'time':
        try:
            t = parse_time(arg, now)
        except WqError as e:
            return 'unreadable', str(e)
        if now >= t:
            return 'met', {'kind': 'time', 'at': t, 'now': now}
        return 'waiting', 'until %s' % fmt_time(t)
    if kind == 'boss' and not arg:
        return 'waiting', "needs the boss's word (no card or record named)"
    if kind == 'boss' and ASK_ARG.fullmatch(arg):
        a = conn.execute('SELECT state, answered_at, record_file FROM asks WHERE id=?', (arg,)).fetchone()
        if a is None:
            return 'unreadable', 'there is no ask %s' % arg
        if a['state'] != 'answered':
            return 'waiting', 'ask %s is %s' % (arg, a['state'])
        said = ask_outcome(conn, arg)
        if said == 'yes':
            return 'met', {'kind': 'boss', 'ask': arg, 'record': a['record_file'], 'answered_at': a['answered_at']}
        if said == 'no':
            return 'waiting', 'their answer was no to %s: drop the row, or ask the COS' % arg
        return 'unreadable', 'ask %s is answered, but nothing says yes or no: read %s' % (arg, a['record_file'])
    if kind == 'boss' and not os.path.isabs(arg):
        # a card id, as gate_check reads it: open once the card is no longer open
        path = os.path.join(cards_dir or DEFAULT_CARDS_DIR, '%s.json' % arg)
        try:
            with open(path) as f:
                card = json.load(f)
            st = os.stat(path)
        except FileNotFoundError:
            return 'waiting', 'no card %s' % arg
        except (OSError, ValueError) as e:
            return 'unreadable', 'cannot read card %s: %s' % (path, e)
        if card.get('state') == 'open':
            return 'waiting', 'card %s is open' % arg
        if card.get('outcome') == 'no':
            return 'waiting', 'Boss said no on card %s: drop the row, or ask the COS' % arg
        return 'met', {'kind': 'boss', 'card': arg, 'state': card.get('state'),
                       'mtime': int(st.st_mtime)}
    if kind in ('file', 'boss'):
        done = os.path.join(os.path.dirname(arg), 'closed-' + os.path.basename(arg))
        if kind == 'file' and not os.path.exists(arg) and os.path.exists(done) and os.stat(done).st_ctime >= gate['created']:
            arg = done
        try:
            st = os.stat(arg)
        except FileNotFoundError:
            return 'waiting', 'no file %s' % arg
        except OSError as e:
            return 'unreadable', 'cannot read %s: %s' % (arg, e)
        if kind == 'boss':
            return 'met', {'kind': 'boss', 'record': arg, 'mtime': int(st.st_mtime)}
        after = gate['after']
        if after is not None and st.st_mtime <= after:
            return 'waiting', '%s not changed since %s' % (arg, fmt_time(after))
        try:
            waits = file_says_waits(arg)
        except Exception as e:  # gate_check could not be loaded: never open on a guess
            return 'unreadable', 'cannot run gate_check says_waits on %s: %s' % (arg, e)
        if waits:
            return 'waiting', '%s is in, but its first sentence says it still waits' % arg
        return 'met', {'kind': 'file', 'path': arg, 'mtime': int(st.st_mtime), 'after': after}
    if kind == 'row':
        try:
            other = get_item(conn, arg)
        except WqError as e:
            return 'unreadable', str(e)
        if other['state'] in ('done', 'dropped'):
            return 'met', {'kind': 'row', 'item': other['id'], 'state': other['state'],
                           'closed': other['closed']}
        return 'waiting', '%s is %s' % (label(other), other['state'])
    if kind == 'launch':
        try:
            r = conn.execute('SELECT id, state, read_file, updated_at FROM launches WHERE id=?', (arg,)).fetchone()
        except sqlite3.OperationalError as e:
            return 'unreadable', 'cannot read launch %s: %s' % (arg, e)
        if r is None:
            return 'unreadable', 'no launch %s' % arg
        if r['state'] == 'read':
            return 'met', {'kind': 'launch', 'launch': arg, 'state': 'read', 'read_file': r['read_file'],
                           'read_recorded': r['updated_at']}
        return 'waiting', 'launch %s is %s' % (arg, r['state'])
    if kind == 'merge':
        if merged_err:
            return 'unreadable', merged_err
        if not re.fullmatch(r'\d+', str(arg)):
            return 'unreadable', 'merge gate argument %r is not a PR number' % arg
        if arg in merged:
            return 'met', {'kind': 'merge', 'pr': int(arg), 'source': 'merged-file'}
        return 'waiting', 'PR #%s not in the merged list' % arg
    return 'unreadable', 'unknown gate kind %r' % kind


def _row_waits(conn, item_id):
    """The items a blocked item waits on through its row gates (ids it can resolve)."""
    out = []
    for g in conn.execute("SELECT g.arg FROM gates g JOIN items i ON i.id = g.item_id WHERE g.item_id=?"
                          " AND g.released IS NULL AND g.kind='row' AND i.state='blocked'"
                          ' ORDER BY g.pos, g.id', (item_id,)):
        try:
            out.append(get_item(conn, g['arg']))
        except WqError:
            continue
    return out


def circle_of(conn, item):
    """gate_check's circles(): a blocked item whose row gates lead back to itself. Returns 'it waits in a circle with <the first row it waits on>' or None."""
    first = _row_waits(conn, item['id'])
    seen, todo = set(), [o for o in first]
    while todo:
        x = todo.pop()
        if x['id'] == item['id']:
            o = first[0]
            return 'it waits in a circle with %s' % (row_ref(o) if o['kind'] == 'row' else label(o))
        if x['id'] not in seen:
            seen.add(x['id'])
            todo += _row_waits(conn, x['id'])
    return None


def check_item_gates(conn, item, now, merged, merged_err, cards_dir):
    """Every gate the item holds now. Returns (verdict, gates, results): met only when
    all are met; unreadable when any is, or when its row gates wait in a circle
    (gate_check lists those as unread); otherwise waiting."""
    gates = conn.execute('SELECT * FROM gates WHERE item_id=? AND released IS NULL ORDER BY pos, id',
                         (item['id'],)).fetchall()
    if not gates:
        return 'unreadable', gates, [('unreadable', 'blocked with no gate')]
    circle = circle_of(conn, item)
    if circle:
        return 'unreadable', gates, [('unreadable', circle)]
    results = [check_gate(conn, g, now, merged, merged_err, cards_dir) for g in gates]
    verdicts = set(r[0] for r in results)
    if 'unreadable' in verdicts:
        return 'unreadable', gates, results
    if verdicts == {'met'}:
        return 'met', gates, results
    return 'waiting', gates, results


def _kinds(gates):
    return '+'.join(g['kind'] for g in gates)


def cmd_gates(args, ctx):
    who = args.who or os.environ.get('WQ_WHO') or 'wq-gates'
    now = now_of(args)
    merged, merged_err = set(), None
    if args.merged_file:
        try:
            merged = read_merged(args.merged_file)
        except OSError as e:
            merged_err = 'cannot read merged file %s: %s' % (args.merged_file, e)
    else:
        merged_err = 'no --merged-file given (wq reads no network)'
    cards_dir = args.cards_dir
    conn = connect(args.db, ctx)
    blocked = conn.execute("SELECT * FROM items i WHERE state='blocked' AND NOT (in_file=0 AND EXISTS (SELECT 1 FROM"
                           " events e WHERE e.item_id=i.id AND e.action='import_gone')) ORDER BY id").fetchall()
    opened, waiting, unreadable = [], [], []
    for item in blocked:
        verdict, gates, results = check_item_gates(conn, item, now, merged, merged_err, cards_dir)
        if verdict == 'waiting':
            waiting.append({'item': item['id'], 'label': label(item), 'gate': _kinds(gates),
                            'note': '; '.join(info for v, info in results if v == 'waiting'),
                            'met': sum(1 for v, _ in results if v == 'met'), 'of': len(gates)})
            continue
        if verdict == 'unreadable':
            unreadable.append({'item': item['id'], 'label': label(item), 'gate': _kinds(gates),
                               'arg': '; '.join(str(g['arg']) for g in gates),
                               'why': '; '.join(info for v, info in results if v == 'unreadable')})
            continue
        gate_ids = [g['id'] for g in gates]

        def tx(c, item=item, gate_ids=gate_ids):
            fresh = c.execute("SELECT * FROM items WHERE id=? AND state='blocked'",
                              (item['id'],)).fetchone()
            if fresh is None:
                return None, None
            # decide again inside the transaction, so the proof is never stale
            verdict2, gates2, results2 = check_item_gates(c, fresh, now, merged, merged_err, cards_dir)
            if verdict2 != 'met' or [g['id'] for g in gates2] != gate_ids:
                return None, None
            proofs = []
            for g, (_, info2) in zip(gates2, results2):
                pr = dict(info2)
                pr['gate_arg'] = g['arg']
                pr.update(source='recorded', how='gate_pass')
                proofs.append(pr)
                c.execute('UPDATE gates SET met_at=?, proof=? WHERE id=?',
                          (now, json.dumps(pr, sort_keys=True), g['id']))
            if still_shut(c, fresh):
                return None, None   # it waited on their word before this wait, and never got a yes
            if len(proofs) == 1:
                proof = dict(proofs[0])
            else:
                proof = {'kind': 'all', 'gates': proofs}
            ev = move_item(c, fresh, 'ready', 'gate_open', who,
                           'gate met: %s' % _kinds(gates2) if len(gates2) == 1
                           else 'all %d gates met: %s' % (len(gates2), _kinds(gates2)),
                           now, proof=proof)
            return ev, proof
        ev, proof = run_tx(conn, ctx, tx)
        if ev is not None:
            opened.append({'item': item['id'], 'label': label(item), 'gate': _kinds(gates),
                           'event_id': ev, 'proof': proof})
    lines = ['opened %s: %s gate met' % (o['label'], o['gate']) for o in opened]
    lines += ['unreadable %s: %s gate %r: %s' % (u['label'], u['gate'], u['arg'], u['why'])
              for u in unreadable]
    lines += ['waiting %s: %s' % (w['label'], w['note']) for w in waiting]
    lines.append('%d opened, %d waiting, %d unreadable' % (len(opened), len(waiting), len(unreadable)))
    by_hand = [r['id'] for r in conn.execute("SELECT * FROM items WHERE kind='row' AND state IN ('ready', 'in_progress', 'blocked')")
               if still_shut(conn, r) and not (r['state'] == 'blocked' and any(g['kind'] == 'boss' for g in active_gates(conn, r['id'])))]
    emit(args, {'ok': True, 'opened': opened, 'opened_by_hand': by_hand, 'waiting': waiting, 'unreadable': unreadable,
                'busy_retries': ctx.busy_retries}, lines)
    return 0


# ---------------------------------------------------------------- overdue

OVERDUE_SQL = """
SELECT owner, since, reason, item_id, inbox_id, kind, ref, title FROM (
    SELECT i.owner, MIN(g.due) AS since, 'gate past due' AS reason, i.id AS item_id,
           NULL AS inbox_id, i.kind, i.team || ':' || COALESCE(i.row_label, '-') AS ref, i.title
      FROM items i JOIN gates g ON g.item_id = i.id AND g.released IS NULL AND g.met_at IS NULL
     WHERE i.state = 'blocked' AND g.due < :now
     GROUP BY i.id
    UNION ALL
    SELECT owner, due, 'past due', id, NULL, kind, team || ':' || row_label, title
      FROM items WHERE kind = 'row' AND state IN ('ready','in_progress','blocked','parked')
                   AND due IS NOT NULL AND due < :now
    UNION ALL
    SELECT owner, lease_until, 'lease lapsed (' || held_by || ')', id, NULL, kind,
           team || ':' || COALESCE(row_label, '-'), title
      FROM items WHERE state = 'in_progress' AND lease_until < :now
    UNION ALL
    SELECT owner, MAX(updated, COALESCE(next_try, 0)), 'ready, untouched 2h', id, NULL, kind,
           team || ':' || row_label, title
      FROM items WHERE kind = 'row' AND state = 'ready'
                   AND MAX(updated, COALESCE(next_try, 0)) < :now - :ready_idle
    UNION ALL
    SELECT to_team, created, 'inbox not moved in a day (from ' || from_team || ')', NULL, id,
           'inbox', to_team || ':inbox', text
      FROM inbox WHERE state = 'new' AND created < :now - :inbox_idle
    UNION ALL
    SELECT owner, updated, 'failed: ' || COALESCE(last_error, ''), id, NULL, kind,
           team || ':' || COALESCE(row_label, '-'), title
      FROM items WHERE state = 'failed'
    UNION ALL
    SELECT owner, due, 'ask owed, past due', id, NULL, kind, COALESCE(source_file, ''), title
      FROM items WHERE kind = 'ask' AND state IN ('ready','in_progress','blocked','parked')
                   AND due IS NOT NULL AND due < :now
) ORDER BY owner, since, COALESCE(item_id, 0), COALESCE(inbox_id, 0)
"""


def cmd_overdue(args, ctx):
    now = now_of(args)
    conn = connect_ro(args.db)
    rows = conn.execute(OVERDUE_SQL, {'now': now, 'ready_idle': READY_IDLE_S,
                                      'inbox_idle': INBOX_IDLE_S}).fetchall()
    owners = []
    by = {}
    for r in rows:
        if r['owner'] not in by:
            by[r['owner']] = []
            owners.append(r['owner'])
        by[r['owner']].append(dict((k, r[k]) for k in r.keys()))
    cap = args.cap
    out = {'ok': True, 'now': now, 'total': len(rows), 'owners': []}
    lines = []
    for o in owners:
        entries = by[o]
        shown = entries if not cap else entries[:cap]
        more = len(entries) - len(shown)
        out['owners'].append({'owner': o, 'count': len(entries), 'lines': shown, 'more': more})
        lines.append('== %s: %d ==' % (o, len(entries)))
        for e in shown:
            what = ('item %d' % e['item_id']) if e['item_id'] is not None else ('inbox %d' % e['inbox_id'])
            lines.append('  %s  %s  %s %s  %s' % (fmt_time(e['since']), e['reason'], what, e['ref'],
                                                  e['title']))
        if more:
            lines.append('  ... and %d more' % more)
    if not rows:
        lines.append('nothing overdue')
    emit(args, out, lines)
    return 0


# ---------------------------------------------------------------- reads

def cmd_show(args, ctx):
    conn = connect_ro(args.db)
    item = get_item(conn, args.item)
    evs = [item_dict(e) for e in conn.execute('SELECT * FROM events WHERE item_id=? ORDER BY id',
                                              (item['id'],))]
    lines = ['%s [%s] %s' % (label(item), item['state'], (item['title'] or item['item_text'] or '')[:100])]
    for e in evs:
        lines.append('  %s %s %s %s -> %s %s' % (fmt_time(e['ts']), e['who'], e['action'],
                                                 e['from_state'], e['to_state'], e['why'] or ''))
    emit(args, {'ok': True, 'item': item_dict(item), 'events': evs}, lines)
    return 0


def cmd_list(args, ctx):
    conn = connect_ro(args.db)
    q, params, where = 'SELECT * FROM items', [], []
    if args.team:
        where.append('team=?')
        params.append(args.team)
    if args.state:
        where.append('state=?')
        params.append(args.state)
    if args.kind:
        where.append('kind=?')
        params.append(args.kind)
    if where:
        q += ' WHERE ' + ' AND '.join(where)
    rows = [item_dict(r) for r in conn.execute(q + ' ORDER BY id', params)]
    emit(args, {'ok': True, 'items': rows},
         ['%s [%s] %s' % (label(r), r['state'], (r['title'] or r['item_text'] or '')[:100]) for r in rows])
    return 0


# ---------------------------------------------------------------- parser

def hold_words(item):
    """'clock (rhythm)', 'work', or 'no stated hold'."""
    if not item.get('hold_kind'):
        return 'no stated hold'
    if item.get('hold_clock'):
        return '%s (%s)' % (item['hold_kind'], item['hold_clock'])
    return item['hold_kind']


def gate_with_target(conn, g):
    """A gate as `wq holds` shows it."""
    out = {'kind': g['kind'], 'text': g['text'], 'due': g['due']}
    if g['kind'] == 'row':
        out['target'] = g['arg']
        try:
            t = get_item(conn, g['arg'])
            out['target_state'] = t['state']
        except WqError:
            out['target_state'] = None  # a target Work DB doesn't hold
    return out


def cmd_holds(args, ctx):
    """Open blocked rows with their rule 9 hold (read only). --bare: only those
    with no stated hold (hold_kind empty). Every row the database holds as blocked
    is listed, in its queue file or not (in_file says which)."""
    conn = connect_ro(args.db)
    try:
        have = [r[1] for r in conn.execute('PRAGMA table_info(items)')]
    except sqlite3.OperationalError as e:
        raise WqError('cannot read the database at %s (%s): if it is a copy, make it with the backup API'
                      ' and journal_mode=DELETE' % (args.db, e))
    if 'hold_kind' not in have:
        raise WqError('the database at %s is version %d: holds need version 6 (run any wq change on it, or'
                      ' an import, to migrate it)' % (args.db, conn.execute('PRAGMA user_version').fetchone()[0]))
    q = "SELECT * FROM items WHERE kind='row' AND state='blocked'"
    params = []
    if args.team:
        q += ' AND team=?'
        params.append(args.team)
    if args.bare:
        q += ' AND hold_kind IS NULL'
    q += ' ORDER BY team, row_no IS NULL, row_no, row_label, row_seq, id'
    rows, counts = [], {}
    for r in conn.execute(q, params).fetchall():
        it = item_dict(r)
        gates = active_gates(conn, it['id'])
        rows.append({'id': it['id'], 'team': it['team'], 'row': row_ref(it), 'row_label': it['row_label'],
                     'title': it['title'], 'in_file': it['in_file'],
                     'hold_kind': it['hold_kind'], 'hold_clock': it['hold_clock'],
                     'hold_reason': it['hold_reason'],
                     'gates': [gate_with_target(conn, g) for g in gates]})
        n = counts.setdefault(it['team'], {'blocked': 0, 'bare': 0, 'clock_no_kind': 0})
        n['blocked'] += 1
        if not it['hold_kind']:
            n['bare'] += 1
        elif it['hold_kind'] == 'clock' and not it['hold_clock']:
            n['clock_no_kind'] += 1
    lines = ['%s %s: %s%s  [%s]' % (
        r['row'], r['title'][:60], hold_words(r), ': %s' % r['hold_reason'] if r['hold_reason'] else '',
        '; '.join(g['text'] or g['kind'] for g in r['gates'])) for r in rows]
    lines.append('%d blocked row%s%s' % (len(rows), '' if len(rows) == 1 else 's',
                                         ' with no stated hold' if args.bare else ''))
    emit(args, {'ok': True, 'api': 1, 'bare_only': bool(args.bare), 'team': args.team, 'rows': rows,
                'counts': counts}, lines)
    return 0


def same_file(a, b):
    """One file under two names: other capitals, the data volume's path and a hard link included."""
    try:
        return os.path.samefile(a, b)
    except OSError:                                        # one of them isn't there yet
        return os.path.realpath(a) == os.path.realpath(b)


def is_live(db):
    if same_file(db, DEFAULT_DB):
        return True
    home = os.path.dirname(os.path.dirname(os.path.realpath(db)))
    return os.path.exists(os.path.join(home, 'queue', 'wq.py')) and same_file(db, os.path.join(home, 'wq-data', 'queue.db'))


def needs_files(args):
    """A change to the live database must write the queue files too. Asks live only
    in the database, so adding or closing one needs no file."""
    if not hasattr(args, 'write_through') or args.write_through or args.wt_dry_run:
        return
    if args.cmd == 'close' or (args.cmd == 'add' and args.kind == 'ask'):
        return
    if is_live(args.db):
        raise Refused('this changes the live database but not the queue files. Add --write-through --notes-dir <the'
                      " notes folder>, or --dry-run with them to look first. Nothing written")


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument('--db', default=DEFAULT_DB, help='database path (default %(default)s)')
    common.add_argument('--json', action='store_true', help='JSON output for scripts')
    common.add_argument('--who', help='who is making the change (or WQ_WHO)')
    common.add_argument('--now', help='clock override for tests and reruns (or WQ_NOW)')
    # The write-through, on change commands only (import and roundtrip have their own --notes-dir).
    wtp = argparse.ArgumentParser(add_help=False)
    wtp.add_argument('--write-through', action='store_true',
                     help="also rewrite the team's queue file in --notes-dir (see write_through.py)")
    wtp.add_argument('--notes-dir', dest='wt_notes_dir',
                     help='the notes folder whose cos-queue-<team>.md files the write-through rewrites;'
                     ' required with --write-through (no default)')
    wtp.add_argument('--lock-file', dest='wt_lock_file',
                     help='the write-through lock (or WQ_LOCK_FILE; default'
                     ' <notes-dir>/state/queue-write.lock)')
    wtp.add_argument('--dry-run', dest='wt_dry_run', action='store_true',
                     help='with --write-through: print the diff it would write, write nothing')

    p = argparse.ArgumentParser(prog='wq', description='The work queue')
    sub = p.add_subparsers(dest='cmd')
    sub.required = True

    a = sub.add_parser('add', parents=[common, wtp], help='add a row or an ask')
    a.add_argument('--kind', choices=('row', 'ask'), default='row')
    a.add_argument('--team')
    a.add_argument('--row', type=int)
    a.add_argument('--owner')
    a.add_argument('--title', default='')
    a.add_argument('--text', default='')
    a.add_argument('--approved-by')
    a.add_argument('--brief')
    a.add_argument('--status-text')
    a.add_argument('--source-file')
    a.add_argument('--sender', help='asks: the team (or boss) that sent it')
    a.add_argument('--written', help='asks: when it was written (default now); the event is still now')
    a.add_argument('--due')
    a.add_argument('--machine', action='store_true', help='a machine step: retries by itself')
    a.add_argument('--max-attempts', type=int, default=3)
    a.add_argument('--why')
    a.set_defaults(fn=cmd_add)

    note_help = ('the words the Status keeps after the bare state, as: "6:30 PM ZONE Dec 16: filed"; a later move'
                 ' drops them')
    receipt_help = 'the words in the strike\'s receipt'
    for name, fn, helptext in (('start', cmd_start, 'take an item, with a lease'),
                               ('renew', cmd_renew, 'renew your lease')):
        s = sub.add_parser(name, parents=[common, wtp], help=helptext)
        s.add_argument('item')
        s.add_argument('--lease-min', type=int)
        if name == 'start':
            s.add_argument('--standing', action='store_true', help='no lease: work that stays open for weeks')
            s.add_argument('--note', help=note_help)
        s.add_argument('--why')
        s.set_defaults(fn=fn)

    b = sub.add_parser('block', parents=[common, wtp], help='block an item on a gate')
    b.add_argument('item')
    b.add_argument('--gate', required=True, choices=GATE_KINDS, action='append',
                   help='a gate kind; give --gate KIND --on ARG once per gate (all must be met)')
    b.add_argument('--on', required=True, action='append',
                   help='time, path, PR number, item, or record path')
    b.add_argument('--gate-due', action='append',
                   help='when the wait is overdue (time gates default to the time); once, or once per gate')
    b.add_argument('--after', action='append',
                   help='file gates: the file must change after this (default: it need only exist); once, or once per gate')
    b.add_argument('--reason', action='append',
                   help='time gates: why that time, three words or more (gate_check); once, or once per time gate')
    # no argparse choices: a missing or unknown hold gets rule 9's own sentence (HOLD_REFUSED)
    b.add_argument('--hold', help='rule 9: what holds it: %s (required)' % ', '.join(HOLD_KINDS))
    b.add_argument('--hold-clock', help='with --hold clock (required then): %s' % ', '.join(HOLD_CLOCKS))
    b.add_argument('--hold-reason', help='why it is held (required)')
    b.add_argument('--note', help='the needs words: blocked (needs: NOTE) [gate: ...]')
    b.add_argument('--why')
    b.set_defaults(fn=cmd_block, precheck=block_hold)

    ho = sub.add_parser('hold', parents=[common, wtp], help="state or change a blocked item's rule 9 hold")
    ho.add_argument('item')
    ho.add_argument('--hold', help='what holds it: %s (required)' % ', '.join(HOLD_KINDS))
    ho.add_argument('--hold-clock', help='with --hold clock (required then): %s' % ', '.join(HOLD_CLOCKS))
    ho.add_argument('--hold-reason', help='why it is held (required)')
    ho.add_argument('--why')
    ho.set_defaults(fn=cmd_hold, precheck=block_hold)

    hl = sub.add_parser('holds', parents=[common], help='open blocked rows and their rule 9 hold (read only)')
    hl.add_argument('--team')
    hl.add_argument('--bare', action='store_true', help='only rows with no stated hold')
    hl.set_defaults(fn=cmd_holds)

    for name, fn, helptext in (('park', cmd_park, 'park on a decision (--why needed)'),
                               ('done', cmd_done, 'mark a row done'),
                               ('fail', cmd_fail, 'record a failed try (--why is the error)'),
                               ('drop', cmd_drop, 'drop a row (--why needed)'),
                               ('ready', cmd_ready, 'make an item ready by hand (--why needed)')):
        s = sub.add_parser(name, parents=[common, wtp], help=helptext)
        s.add_argument('item')
        if name != 'fail':
            s.add_argument('--note', help=note_help)
        s.add_argument('--why')
        s.set_defaults(fn=fn)

    c = sub.add_parser('close', parents=[common, wtp], help='close an ask')
    c.add_argument('item')
    c.add_argument('how', choices=CLOSE_HOWS)
    c.add_argument('ref', help='acted: the record/order/row; superseded: the newer ask; dropped: the reason')
    c.add_argument('--why')
    c.set_defaults(fn=cmd_close)

    ib = sub.add_parser('inbox', help='Inbox asks')
    isub = ib.add_subparsers(dest='inbox_cmd')
    isub.required = True
    ia = isub.add_parser('add', parents=[common, wtp],
                         help='send an ask or a note to a team\'s Inbox (rule 9 checks asks)')
    ia.add_argument('--to', required=True)
    ia.add_argument('--from', dest='frm', required=True)
    ia.add_argument('--text', required=True,
                    help='an ask with a by-date needs size: <amount> (2h, 30 min, 1.5 days; a range'
                    ' like 8 to 14 h takes its top: due = now + 1.5 x size, at least 1 h, written into'
                    ' the text) or waits on: <hold> (the date stays); one dated ask per bullet; an ask'
                    ' with neither a date nor a size is sent but flagged; expects: none is a note')
    ia.set_defaults(fn=cmd_inbox)
    ic = isub.add_parser('close', parents=[common, wtp])
    ic.add_argument('id', type=int)
    ic.add_argument('how', choices=CLOSE_HOWS)
    ic.add_argument('ref')
    ic.add_argument('--note', help=receipt_help)
    ic.add_argument('--why')
    ic.set_defaults(fn=cmd_inbox)
    ir = isub.add_parser('read', parents=[common, wtp],
                         help="a note read under rule 2: closes as read, '(read <time>, no row)'")
    ir.add_argument('id', type=int)
    ir.add_argument('--note', help=receipt_help + ': (read <time>, no row: NOTE)')
    ir.add_argument('--why')
    ir.set_defaults(fn=cmd_inbox)
    il = isub.add_parser('list', parents=[common])
    il.add_argument('--team')
    il.set_defaults(fn=cmd_inbox)
    import workdb_repairs
    workdb_repairs.add_parsers(sub, isub, common)

    m = sub.add_parser('move', parents=[common, wtp], help='move an Inbox ask to a new row')
    m.add_argument('id', type=int)
    m.add_argument('--row', type=int)
    m.add_argument('--title')
    m.add_argument('--approved-by')
    m.add_argument('--note', help=receipt_help + ': (moved to row N: NOTE)')
    m.add_argument('--why')
    m.set_defaults(fn=cmd_move)

    g = sub.add_parser('gates', parents=[common, wtp], help='a change: open every blocked item whose wait is met (--dry-run shows the first one only; none is opened)')
    g.add_argument('--merged-file', help='local file of merged change numbers; wq never goes online')
    g.add_argument('--cards-dir', help='where boss card ids are read (default %s)' % DEFAULT_CARDS_DIR)
    g.set_defaults(fn=cmd_gates)

    o = sub.add_parser('overdue', parents=[common], help='the overdue list (read only)')
    o.add_argument('--cap', type=int, help='lines per owner, plus a count of the rest')
    o.set_defaults(fn=cmd_overdue)

    sh = sub.add_parser('show', parents=[common], help='one item and its events (read only)')
    sh.add_argument('item')
    sh.set_defaults(fn=cmd_show)

    ls = sub.add_parser('list', parents=[common], help='items (read only)')
    ls.add_argument('--team')
    ls.add_argument('--state', choices=STATES)
    ls.add_argument('--kind', choices=('row', 'ask'))
    ls.set_defaults(fn=cmd_list)
    import queue_import
    queue_import.add_parsers(sub, common)
    import queue_report
    queue_report.add_parsers(sub, common)
    import boss
    boss.add_parsers(sub, common, wtp)
    return p


def main(argv=None):
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:
        # argparse exits 2 on a usage error; keep 2 for refused moves only
        return 0 if not e.code else EXIT_USAGE
    ctx = Ctx()
    try:
        needs_files(args)
        precheck = getattr(args, 'precheck', None)
        if precheck is not None:
            precheck(args)  # format checks that refuse before any lock, file or database is touched
        if args.cmd == 'inbox' and args.inbox_cmd == 'add':
            # rule 9: before the write-through's lock and import, so a refused send writes nothing
            need_who(args)
            check_send(args, now_of(args))
        if args.cmd != 'archive' and (getattr(args, 'write_through', False) or getattr(args, 'wt_dry_run', False)):
            import write_through
            return write_through.run(args, ctx)
        return args.fn(args, ctx)
    except FormatCheck as e:
        # printed as is: no 'wq: refused:' prefix, since this is not a permission refusal
        if getattr(args, 'json', False):
            print(json.dumps({'ok': False, 'error': str(e), 'code': e.code, 'refused': False,
                              'format_check': True, 'busy_retries': ctx.busy_retries}))
        sys.stderr.write('%s\n' % e)
        return e.code
    except WqError as e:
        if getattr(args, 'json', False):
            out = {'ok': False, 'error': str(e), 'code': e.code,
                   'refused': isinstance(e, Refused), 'busy_retries': ctx.busy_retries}
            if args.cmd == 'boss':
                out['api'] = 1
            print(json.dumps(out))
        else:
            sys.stderr.write('wq: %s%s\n' % ('refused: ' if isinstance(e, Refused) else '', e))
        return e.code
    except sqlite3.IntegrityError as e:
        msg = 'refused by the database: %s' % e
        if getattr(args, 'json', False):
            out = {'ok': False, 'error': msg, 'code': 2, 'refused': True, 'busy_retries': ctx.busy_retries}
            if args.cmd == 'boss':
                out['api'] = 1
            print(json.dumps(out))
        else:
            sys.stderr.write('wq: %s\n' % msg)
        return 2


if __name__ == '__main__':
    # Run as the module 'wq' (not __main__), so queue_import and this file share
    # one set of classes; under python3 -I the script's folder is not on the path.
    if HERE not in sys.path:
        sys.path.insert(0, HERE)
    import wq as _wq
    sys.exit(_wq.main())
