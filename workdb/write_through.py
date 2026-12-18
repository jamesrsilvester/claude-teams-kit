"""wq's write-through: the database becomes the one writer of the queue files. Standard library only, Python 3.9.

Turned on per command with --write-through and --notes-dir N (there is no
env var to turn it on, and no default notes folder: the caller names the folder
it writes). Without --write-through every command is unchanged: the database
only.

One change, with the write-through on:
  1. Take an exclusive fcntl.flock on the lock file: --lock-file, else
     WQ_LOCK_FILE, else <notes-dir>/state/queue-write.lock. The wait is bounded by wq.WRITE_CAP_S, then Busy (exit 3).
  2. Inside the change's own BEGIN IMMEDIATE transaction (wq.run_tx calls
     begin() before the change and finish() after it):
     a. For the change's team, read cos-queue-<team>.md once. If its sha256 or
        size differ from what the database last read (docs.sha256, docs.bytes),
        import those bytes first (queue_import.import_team) and record a
        file_import event on the item or Inbox entry being changed.
     b. Render the team from the database and compare with the bytes read, as
        the read-back check does. Not identical: refuse (exit 2), nothing written.
     c. The change runs, as it does without the write-through.
     d. Render again. Every line not belonging to an item or Inbox entry the
        change touched (its events say which) must be the same line, in the
        same order; no touched line may vanish. Otherwise refuse.
     e. The new bytes must read back: rows where the database has rows (the
        same label), bullets where it has bullets, and gate_check's rows() must
        agree with ours, as the importer checks.
     f. Record the layout (doc_lines), the written row and bullet text, and the
        new sha256 and size in docs, so the next import sees no change. A Status written with --note must also map back to the row's state and gates.
     g. Re-read the file; if it changed since step a (a hand edit mid-change),
        give up (Busy, nothing written). Else write a temp file in the same
        folder (the file's mode kept), fsync, os.replace.
  3. Commit. If the commit fails, the old bytes are put back. Release the lock.

--dry-run runs all of it, prints the unified diff it would write (in the
payload's 'diffs' with --json), then rolls the transaction back: no file, no
database change, no lock file.

Asks (add --kind ask, close) have no queue file: the write-through has nothing
to write for them. gates can open rows in several teams: each opened row is its
own transaction and rewrites its own team's file."""
import difflib
import errno
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time

import wq
import queue_import as qi

LOCK_ENV = 'WQ_LOCK_FILE'
LOCK_REL = os.path.join('state', 'queue-write.lock')
LOCK_POLL_S = 0.02
ITEM_CMDS = ('cmd_start', 'cmd_renew', 'cmd_block', 'cmd_park', 'cmd_done', 'cmd_fail', 'cmd_drop',
             'cmd_ready', 'cmd_close', 'cmd_hold')
KIND_OF_KEY = {'item': 'row', 'inbox': 'bullet'}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def queue_file(notes, team):
    return os.path.join(notes, 'cos-queue-%s.md' % team)


def same_queue_file(was, path):
    """One queue file in one folder. The folder may be spelled with other capitals; the file itself is never matched by
    what it holds or links to."""
    return os.path.realpath(was) == os.path.realpath(path) or (
        os.path.basename(was) == os.path.basename(path) and not os.path.islink(path)
        and wq.same_file(os.path.dirname(was), os.path.dirname(path)))


def lock_path(args, notes):
    return args.wt_lock_file or os.environ.get(LOCK_ENV) or os.path.join(notes, LOCK_REL)


# ---------------------------------------------------------------- lock

class FileLock(object):
    def __init__(self, path):
        self.path = os.path.abspath(path)
        self.fd = None

    def acquire(self, cap_s=None):
        cap_s = wq.WRITE_CAP_S if cap_s is None else cap_s
        left = wq.remaining_s()
        if left is not None:
            cap_s = min(cap_s, max(0.0, left))
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        start = time.monotonic()
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.fd = fd
                return
            except OSError as e:
                if e.errno not in (errno.EWOULDBLOCK, errno.EAGAIN, errno.EACCES):
                    os.close(fd)
                    raise
            if time.monotonic() - start > cap_s:
                os.close(fd)
                raise wq.Busy('the write-through lock %s stayed held: gave up after %.1f s (cap %g s)'
                              % (self.path, time.monotonic() - start, cap_s))
            time.sleep(LOCK_POLL_S)

    def release(self):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None


# ---------------------------------------------------------------- the file

def atomic_write(path, data, mode):
    """Write data to a temp file in path's folder, fsync, keep mode, os.replace. The temp file never outlives the call."""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix='.%s.' % os.path.basename(path), suffix='.wq-tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, stat.S_IMODE(mode))
        os.replace(tmp, path)
        tmp = None
    finally:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass


def unified(team, old, new):
    name = 'cos-queue-%s.md' % team
    return '\n'.join(difflib.unified_diff(old.decode('utf-8').split('\n'), new.decode('utf-8').split('\n'),
                                          'a/' + name, 'b/' + name, lineterm=''))


# ---------------------------------------------------------------- the write-through

class WriteThrough(object):
    def __init__(self, args, notes):
        self.args = args
        self.notes = notes
        self.dry_run = bool(args.wt_dry_run)
        self.now = wq.now_of(args)
        self._gcmod = None
        self.files = {}  # team -> what this command did to its file (the report)
        self._reset()

    def _reset(self):
        self.state = {}      # team -> {'path', 'data', 'mode', 'before', 'imported'}
        self.late = set()    # item ids whose new lines go out in a second pass over the files
        self.bad = {}        # team -> why its file can't be written now
        self.mark = None     # the last event id before the change
        self.pending = []    # teams imported first whose event waits for the change's subject
        self.written = []    # (path, old bytes, mode, new bytes): files replaced in this attempt
        self.second = None   # how many of them the first pass wrote, once a second pass starts
        self.attempt = {}    # team -> report entry for this attempt

    def gc(self):
        if self._gcmod is None:
            self._gcmod = qi.load_gate_check()
        return self._gcmod

    # ---- scope: which team's file a change can touch

    def scope(self, c):
        """(teams to check, the subject named before the change, strict). Strict:
        any problem with a team's file refuses at once. gates is not strict: it
        checks every team the database has read, and refuses only when it opens a
        row in a team whose file is not in order."""
        a = self.args
        fn = a.fn.__name__
        if fn == 'cmd_add':
            return ([a.team] if a.kind == 'row' and a.team else []), None, True
        if fn in ITEM_CMDS:
            ref = str(a.item).strip()
            m = re.fullmatch(r'#?(\d+)', ref)
            if m:
                r = c.execute('SELECT team, kind FROM items WHERE id=?', (int(m.group(1)),)).fetchone()
                teams = [r['team']] if r is not None and r['kind'] == 'row' else []
            else:
                m = re.fullmatch(wq.ROW_REF, ref)
                teams = [m.group(1)] if m else []
            return teams, ('item', ref), True
        if fn in ('cmd_inbox', 'cmd_move'):
            if fn == 'cmd_inbox' and a.inbox_cmd == 'add':
                return [a.to], None, True
            r = c.execute('SELECT to_team FROM inbox WHERE id=?', (a.id,)).fetchone()
            return ([r['to_team']] if r is not None else []), ('inbox', a.id), True
        if fn == 'cmd_boss_file':
            teams = sorted(set(h.strip().partition(':')[0].lower() for h in (a.holds or [])))
            return teams, None, True
        if fn == 'cmd_boss_answer':
            # the owning team gets the Inbox bullet. On a yes the held rows' gates are marked met in
            # the database only, so their files do not change; on a no those rows are dropped
            # and any row that waits on one is held, in whatever team: every file is read first
            r = c.execute('SELECT owner_team FROM asks WHERE id=?', (a.ask,)).fetchone()
            if r is None or not a.no:
                return ([r['owner_team']] if r is not None else []), None, True
            return sorted(set([r['owner_team']] + [h['team'] for h in c.execute(
                'SELECT team FROM docs UNION SELECT team FROM ask_holds WHERE ask_id=?', (a.ask,))])), None, False
        if fn == 'cmd_boss_ack':
            import boss
            team = boss.ack_team(a.file)
            return ([team] if team else []), None, True
        if fn == 'cmd_boss_move':
            if a.boss_cmd != 'withdraw':
                return [], None, True
            return [r['team'] for r in c.execute('SELECT DISTINCT team FROM ask_holds WHERE ask_id=? ORDER BY team',
                                                 (a.ask,))], None, True
        if fn == 'cmd_launch_move':
            if a.launch_cmd != 'read':
                return [], None, True
            # Data's read: a bullet to each team with a row waiting on the launch
            return [r['team'] for r in c.execute(
                "SELECT DISTINCT i.team FROM items i JOIN gates g ON g.item_id = i.id WHERE g.kind='launch'"
                " AND g.arg=? AND g.released IS NULL AND i.kind='row' AND i.in_file=1 ORDER BY i.team",
                (a.launch,))], None, True
        if fn == 'cmd_gates':
            return [r['team'] for r in c.execute('SELECT team FROM docs ORDER BY team')], None, False
        raise wq.WqError('the write-through does not cover wq %s' % a.cmd)

    def subject(self, c, target):
        """The item or Inbox entry a change names, as (kind, row), or None."""
        if target is None:
            return None
        kind, ref = target
        if kind == 'item':
            try:
                return 'item', wq.get_item(c, ref)
            except wq.WqError:
                return None
        r = c.execute('SELECT * FROM inbox WHERE id=?', (ref,)).fetchone()
        return ('inbox', r) if r is not None else None

    # ---- the hooks wq.run_tx calls

    def begin(self, c):
        self._reset()
        teams, target, strict = self.scope(c)
        for team in teams:
            self.prepare(c, team)
            if strict and team in self.bad:
                raise wq.Refused(self.bad[team])
        subj = self.subject(c, target)
        for team in teams:
            st = self.state.get(team)
            if st is None or st['imported'] is None:
                continue
            if subj is not None and self.team_of(subj) == team:
                self.import_event(c, team, subj)
            else:
                self.pending.append(team)
        self.mark = c.execute('SELECT COALESCE(MAX(id), 0) FROM events').fetchone()[0]

    def prepare(self, c, team):
        """Read the team's file once; import it if it changed since the database
        last read it; check the database renders it byte for byte."""
        path = queue_file(self.notes, team)
        name = os.path.basename(path)
        if team not in qi.TEAMS:
            self.bad[team] = '%s is not a team with a queue file; nothing written' % team
            return
        doc = c.execute('SELECT * FROM docs WHERE team=?', (team,)).fetchone()
        if doc is not None and not same_queue_file(doc['path'], path):
            self.bad[team] = ('the database read %s from %s, not from %s; nothing written'
                              % (name, doc['path'], path))
            return
        try:
            st = os.stat(path)
            with open(path, 'rb') as f:
                data = f.read()
        except FileNotFoundError:
            self.bad[team] = 'no queue file at %s; the write-through never creates one' % path
            return
        imported = None
        if doc is None or doc['sha256'] != sha256(data) or doc['bytes'] != len(data):
            try:
                counts = qi.import_team(c, self.gc(), team, data, path, self.notes, self.now, qi.IMPORT_WHO)
            except wq.WqError as e:
                self.bad[team] = 'cannot import %s, which changed since wq last read it: %s' % (name, e)
                return
            imported = {'counts': counts, 'sha256_was': doc['sha256'] if doc is not None else None,
                        'bytes_was': doc['bytes'] if doc is not None else None,
                        'sha256': sha256(data), 'bytes': len(data)}
        before = qi.render_team_lines(c, team)
        text = '\n'.join(line for _, line in before).encode('utf-8')
        if text != data:
            d = qi.first_difference(data, text)
            self.bad[team] = ('the database does not render %s as it stands (line %d: file %r, database %r):'
                              ' a change made without --write-through? Nothing written'
                              % (name, d['line'], d['source'], d['rendered']))
            return
        self.state[team] = {'path': path, 'data': data, 'mode': st.st_mode, 'before': before,
                            'imported': imported}

    @staticmethod
    def team_of(subj):
        kind, r = subj
        if kind == 'item':
            return r['team'] if r['kind'] == 'row' else None
        return r['to_team']

    def import_event(self, c, team, subj):
        kind, r = subj
        imp = self.state[team]['imported']
        proof = {'team': team, 'file': os.path.basename(self.state[team]['path']), 'counts': imp['counts'],
                 'sha256_was': imp['sha256_was'], 'bytes_was': imp['bytes_was'],
                 'sha256': imp['sha256'], 'bytes': imp['bytes']}
        why = 'cos-queue-%s.md changed since wq last read it: imported before the change' % team
        if kind == 'item':
            wq.add_event(c, self.now, qi.IMPORT_WHO, 'file_import', item_id=r['id'], frm=r['state'],
                         to=r['state'], why=why, proof=proof)
        else:
            wq.add_event(c, self.now, qi.IMPORT_WHO, 'file_import', inbox_id=r['id'], frm=r['state'],
                         to=r['state'], why=why, proof=proof)

    def finish(self, c):
        touched = {}  # team -> set of keys
        subjects = {}  # team -> the first subject the change touched there
        for e in c.execute('SELECT item_id, inbox_id FROM events WHERE id > ? ORDER BY id', (self.mark,)).fetchall():
            if e['item_id'] is not None:
                r = c.execute('SELECT * FROM items WHERE id=?', (e['item_id'],)).fetchone()
                if r['kind'] == 'row':
                    if not r['in_file'] and r['state'] not in ('done', 'dropped') and c.execute(
                            "SELECT 1 FROM events WHERE item_id=? AND action='archive'", (r['id'],)).fetchone():
                        # open work nobody would see: its line is in the archive, not in the queue file
                        raise wq.Refused("%s's row %s is in the archive, so opening it would show nowhere. Add a new row"
                                         ' that names it; nothing written' % (r['team'], r['row_label']))
                    touched.setdefault(r['team'], set()).add(('item', r['id']))
                    subjects.setdefault(r['team'], ('item', r['id']))
            if e['inbox_id'] is not None:
                r = c.execute('SELECT * FROM inbox WHERE id=?', (e['inbox_id'],)).fetchone()
                touched.setdefault(r['to_team'], set()).add(('inbox', r['id']))
                subjects.setdefault(r['to_team'], ('inbox', r['id']))
        changes, first = {}, {}
        for team in sorted(touched):
            keys = touched[team]
            if team in self.bad:
                raise wq.Refused(self.bad[team])
            if team not in self.state:
                raise wq.Refused('the change touched %s, which the write-through did not check; nothing written'
                                 % team)
            st = self.state[team]
            after = qi.render_team_lines(c, team)
            self.check_only(team, st['before'], after, keys)
            had = set(k for k, _ in st['before'])
            if any(k[0] == 'inbox' and k not in had and qi.old_place(after, k) for k in keys):
                raise wq.Refused("%s's queue file holds an ask with these very words under an older Inbox heading."
                                 ' Nothing was written. Change or add a word to send it again' % team)
            new = '\n'.join(line for _, line in after).encode('utf-8')
            if new == st['data']:
                continue
            recs = self.check_reads_back(c, team, new, after)
            self.absorb(c, team, after, recs, keys)
            again = qi.render_team(c, team).encode('utf-8')
            if again != new:
                raise wq.WqError('write-through: %s does not render the same after its layout was recorded;'
                                 ' nothing written' % os.path.basename(st['path']))
            c.execute('UPDATE docs SET path=?, sha256=?, bytes=? WHERE team=?',
                      (st['path'], sha256(new), len(new), team))
            changes[team] = new
            late = set(('item', i) for i in self.late)
            if late & set(k for k, _ in after):
                was = dict((k, re.sub(r'\[gate:[^\]]*\]', lambda m: re.sub(r'\brow\s+[\w-]+\s+[^\s;\]]+', 'boss', m.group(0)), line))
                           for k, line in st['before'] if k in late)
                first[team] = '\n'.join(was.get(k, line) for k, line in after).encode('utf-8')
        for team in self.pending:
            if team in subjects:
                kind, rid = subjects[team]
                table = 'items' if kind == 'item' else 'inbox'
                self.import_event(c, team, (kind, c.execute('SELECT * FROM %s WHERE id=?' % table,
                                                            (rid,)).fetchone()))
        if self.dry_run:
            raise wq.DryRun(dict((t, unified(t, self.state[t]['data'], new)) for t, new in changes.items()))
        for team, st in self.state.items():
            entry = {'file': st['path'], 'written': team in changes,
                     'imported_first': st['imported']['counts'] if st['imported'] else None}
            if team in changes:
                entry.update(sha256=sha256(changes[team]), bytes=len(changes[team]))
            if entry['written'] or entry['imported_first'] or team in touched:
                self.attempt[team] = entry
        for team in sorted(changes):
            self.replace(team, first.get(team, changes[team]))
        self.second = len(self.written)
        for team in sorted(first):
            self.state[team]['data'] = first[team]
            self.replace(team, changes[team])

    def check_only(self, team, before, after, keys):
        """Every line outside the change's own rows and bullets stays as it was."""
        name = 'cos-queue-%s.md' % team
        rest_b = [x for x in before if x[0] not in keys]
        rest_a = [x for x in after if x[0] not in keys]
        if rest_b != rest_a:
            n = next((i for i, (x, y) in enumerate(zip(rest_b, rest_a)) if x != y), min(len(rest_b), len(rest_a)))
            raise wq.Refused('the render would change %s beyond this change (line %r); nothing written'
                             % (name, (rest_a[n][1] if n < len(rest_a) else rest_b[n][1])[:120]))
        had = set(k for k, _ in before if k in keys)
        if not had <= set(k for k, _ in after):
            raise wq.Refused('the render would drop a line of %s; nothing written' % name)

    def check_reads_back(self, c, team, new, after):
        """The new bytes read back as the database has them, and gate_check reads
        the same rows."""
        name = 'cos-queue-%s.md' % team
        recs = qi.parse_queue(new.decode('utf-8'))
        if len(recs) != len(after):
            raise wq.Refused('%s would not read back line for line; nothing written' % name)
        for i, ((key, line), rec) in enumerate(zip(after, recs)):
            want = KIND_OF_KEY.get(key[0])
            if want is None:
                continue  # a text line is written as it was read
            if rec['kind'] != want:
                raise wq.Refused('line %d of %s would not read back as a %s: %r; nothing written'
                                 % (i + 1, name, want, line[:120]))
            if want == 'bullet':
                # a bullet must read back in the state the database gives it: text
                # holding '~~' or 'moved to row N' would read as closed or moved
                st = c.execute('SELECT state FROM inbox WHERE id=?', (key[1],)).fetchone()['state']
                got = qi.parse_bullet(line)['state']
                cref = c.execute('SELECT close_ref FROM inbox WHERE id=?', (key[1],)).fetchone()['close_ref'] or ''
                if got == 'moved' and st == 'closed' and cref.startswith('struck in ') and ': moved to row ' in cref:
                    got = st
                if got != st:
                    raise wq.Refused('line %d of %s would read back as a %s bullet, not %s: %r; nothing written'
                                     % (i + 1, name, got, st, line[:120]))
            if want == 'row':
                it = c.execute('SELECT * FROM items WHERE id=?', (key[1],)).fetchone()
                if it['status_moved'] and wq.note_of(c, it):
                    got = qi.map_status(self.gc(), rec['cells'][4], self.notes, self.now)
                    if got['state'] != it['state'] or got.get('gate_faults') or \
                            qi.gate_words(got['gates']) != qi.gate_words(
                                [{'text': qi.writer_gate_text(c, g)} for g in wq.active_gates(c, it['id'])]):
                        raise wq.Refused('the Status %r would not read back as %s; nothing written'
                                         % (rec['cells'][4][:120], it['state']))
                if (rec['label'], rec['seq']) != (it['row_label'], it['row_seq']):
                    raise wq.Refused('line %d of %s would read back as row %s~%d, not %s~%d; nothing written'
                                     % (i + 1, name, rec['label'], rec['seq'], it['row_label'], it['row_seq']))
        # a row wq adds takes a number no other row in the file has (an unread row's
        # number is in the file but not among the database's rows)
        had = set(k for k, _ in self.state[team]['before'])
        labels = [r['label'] for r in recs if r['kind'] == 'row']
        for i, ((key, line), rec) in enumerate(zip(after, recs)):
            if key[0] == 'item' and key not in had and labels.count(rec['label']) > 1:
                raise wq.Refused('row %s is already in %s (a row wq has not read?); the new row would make'
                                 ' two; nothing written' % (rec['label'], name))
        mine = [(r['cells'][0], r['cells'][1], r['cells'][4]) for r in recs if r['kind'] == 'row']
        if mine != qi.gc_rows_of(self.gc(), team, new):
            raise wq.Refused('gate_check would read the rows of %s differently; nothing written' % name)
        return recs

    def absorb(self, c, team, after, recs, keys):
        """Record what is now in the file, as an import of it would: the layout,
        and each written row and bullet as read. The next import then sees no
        change, and a row or bullet wq added is matched, never added twice."""
        c.execute('DELETE FROM doc_lines WHERE team=?', (team,))
        for pos, ((key, line), rec) in enumerate(zip(after, recs)):
            kind, ref = key
            if kind == 'text':
                c.execute("INSERT INTO doc_lines (team, pos, kind, text) VALUES (?,?,'text',?)", (team, pos, line))
                continue
            if kind == 'item':
                c.execute("INSERT INTO doc_lines (team, pos, kind, item_id) VALUES (?,?,'row',?)", (team, pos, ref))
                it = c.execute('SELECT * FROM items WHERE id=?', (ref,)).fetchone()
                if key not in keys and it['in_file']:
                    continue
                cells = rec['cells']
                canonical = '| ' + ' | '.join(cells) + ' |'
                upd = {'item_text': cells[1], 'approved_by': cells[2], 'brief': cells[3], 'status_text': cells[4],
                       'status_state': it['state'], 'status_moved': 0,
                       'row_raw': None if line == canonical else line, 'in_file': 1}
                cols = sorted(upd)
                c.execute('UPDATE items SET %s WHERE id=?' % ', '.join('%s=?' % k for k in cols),
                          [upd[k] for k in cols] + [ref])
                continue
            c.execute("INSERT INTO doc_lines (team, pos, kind, inbox_id) VALUES (?,?,'inbox',?)", (team, pos, ref))
            e = c.execute('SELECT * FROM inbox WHERE id=?', (ref,)).fetchone()
            if key not in keys and e['in_file'] and e['bkey'] is not None:
                continue
            upd = {'line_raw': line, 'line_state': e['state'], 'bkey': rec['bkey'], 'bseq': rec['bseq'],
                   'in_file': 1}
            cols = sorted(upd)
            try:
                c.execute('UPDATE inbox SET %s WHERE id=?' % ', '.join('%s=?' % k for k in cols),
                          [upd[k] for k in cols] + [ref])
            except sqlite3.IntegrityError:
                raise wq.Refused("%s's Inbox held an ask with these very words before, and its line is gone from the file."
                                 ' Nothing was written. Change or add a word to send it again' % team)

    def replace(self, team, new):
        st = self.state[team]
        path = st['path']
        try:
            with open(path, 'rb') as f:
                current = f.read()
        except FileNotFoundError:
            current = None
        if current != st['data']:
            raise wq.Busy('%s changed while the change was being made (a hand edit?): nothing written;'
                          ' run it again' % os.path.basename(path))
        atomic_write(path, new, st['mode'])
        self.written.append((path, st['data'], st['mode'], new))

    def committed(self):
        self.written = []  # committed: nothing after this may put an old file back
        for team, entry in self.attempt.items():
            prev = self.files.get(team)
            if prev is not None:
                entry['writes'] = prev.get('writes', 0) + (1 if entry['written'] else 0)
                entry['written'] = entry['written'] or prev['written']
                entry['imported_first'] = entry['imported_first'] or prev['imported_first']
                if 'sha256' not in entry and 'sha256' in prev:
                    entry.update(sha256=prev['sha256'], bytes=prev['bytes'])
            else:
                entry['writes'] = 1 if entry['written'] else 0
            self.files[team] = entry
        self.written = []
        self.attempt = {}

    def rolled_back(self):
        """The transaction did not commit: put back any file this attempt replaced, unless someone edited it since. An edited file from the second pass keeps its dropped rows, so the files written before it stay too: they hold
        the rows that wait on those. That is how a kill leaves them, and a rerun finishes it."""
        for n, (path, old, mode, new) in reversed(list(enumerate(self.written))):
            try:
                with open(path, 'rb') as f:
                    if f.read() != new:
                        sys.stderr.write('wq: %s was edited by hand while this ran, so it was not put back: it holds that edit'
                                         ' and this run\'s lines. Run the command again\n' % path)
                        if self.second is not None and n >= self.second:
                            break
                        continue
                atomic_write(path, old, mode)
            except OSError as e:
                sys.stderr.write('wq: write-through could not put %s back after a failed commit: %s\n' % (path, e))
        self.written = []
        self.attempt = {}

    # ---- the report on the command's payload

    def report(self):
        out = {'notes_dir': self.notes, 'files': self.files}
        if qi.word_list_fault():
            out['word_list'] = qi.word_list_fault()
        return out

    def report_lines(self):
        out = []
        for team in sorted(self.files):
            f = self.files[team]
            if f['imported_first']:
                out.append('imported %s first: it changed since wq last read it' % os.path.basename(f['file']))
            if f['written']:
                out.append('wrote %s (%d bytes)' % (f['file'], f['bytes']))
        if qi.word_list_fault():
            out.append(qi.word_list_fault())
        return out


def run(args, ctx):
    """wq.main hands a change command here when --write-through is on."""
    if not args.write_through:
        raise wq.WqError('--dry-run is for the write-through: give --write-through too')
    if not args.wt_notes_dir:
        raise wq.WqError('--write-through needs --notes-dir: the folder whose queue files it rewrites (no default)')
    notes = os.path.realpath(os.path.abspath(args.wt_notes_dir))
    if not os.path.isdir(notes):
        raise wq.WqError('no notes folder at %s' % notes)
    wt = WriteThrough(args, notes)
    try:                     # Ops's two files are read before the lock: a slow one holds up no other writer
        wt.gc()
    except wq.WqError:
        pass                 # a change that needs it refuses when it uses it; a renew, which writes no file, goes on
    qi.load_reason_kind()
    lock = None
    wq.set_deadline(time.monotonic() + wq.WT_DEADLINE_S)
    if not wt.dry_run:
        lock = FileLock(lock_path(args, notes))
        try:
            lock.acquire()
        except BaseException:
            wq.set_deadline(None)  # the finally below isn't reached yet
            raise
    ctx.wt = wt
    args.wt_obj = wt
    try:
        try:
            return args.fn(args, ctx)
        except wq.DryRun as e:
            payload = {'ok': True, 'dry_run': True, 'action': args.cmd, 'diffs': e.diffs,
                       'busy_retries': ctx.busy_retries}
            if args.cmd == 'boss':
                payload.update(api=1, action='boss %s' % args.boss_cmd)
            if args.json:
                print(json.dumps(payload, sort_keys=True))
            elif e.diffs:
                for team in sorted(e.diffs):
                    print(e.diffs[team])
            else:
                print('dry run: no queue file would change')
            return 0
    finally:
        ctx.wt = None
        wq.set_deadline(None)
        if lock is not None:
            lock.release()
