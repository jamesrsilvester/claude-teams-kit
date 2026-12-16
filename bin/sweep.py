#!/usr/bin/python3
"""The hourly sweep: finds work that stalled and wakes its owner through the wake script. Starts and merges nothing itself.

    sweep.py            one pass
    sweep.py --print    one pass, and print what it found

It checks: waits that are over (the row opens), waits that can't be read, rows opened by hand without the boss's yes, skipped questions whose time has come, asks past their time, rows in progress with no move for a day, files nobody
closed in a day, lines Work DB could not read, charters near their size cap, proposals with no "Work DB:" line, a git lock
left behind, and your own GitHub runner if you have one. Each finding goes once to the team that owns it.
"""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

import common
from common import kitconf

DAY = 86400
CAP_LINES, WARN_LINES, CAP_BYTES = 150, 120, 18 * 1024


def merged_file():
    """The numbers of merged changes, from GitHub, for rows that wait on a merge. None when there is no repo to ask."""
    if not kitconf.REPO:
        return None
    r = subprocess.run(['/usr/bin/env', 'gh', 'pr', 'list', '-R', kitconf.REPO, '--state', 'merged', '--limit', '200', '--json', 'number'],
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        return None
    p = os.path.join(kitconf.STATE, 'merged.txt')
    with open(p, 'w') as f:
        f.write(''.join('%d\n' % x['number'] for x in json.loads(r.stdout or '[]')))
    return p


def questions():
    """Brings back each skipped question whose time has come, and closes the ask that each record of an answer made for itself."""
    out, asks = [], common.wq('boss', 'list')['asks']
    for a in asks:
        if a['state'] in ('skipped', 'held') and a['until_at'] and datetime.fromisoformat(a['until_at']) <= kitconf.now():
            common.wq('boss', 'unskip' if a['state'] == 'skipped' else 'unhold', a['id'], '--who', 'cos')
            out.append(('cos', 'Question %s is back, its time has come: %s' % (a['id'], a['title'][:100])))
    records = {a['record_file']: a['id'] for a in asks if a['state'] == 'answered' and a['record_file']}
    for x in common.wq('list', '--kind', 'ask', '--team', 'cos')['items']:
        if x['state'] not in ('done', 'dropped') and x['source_file'] in records:
            common.wq('close', x['id'], 'acted', records[x['source_file']], '--who', 'cos')
    return out


def unread(result):
    """Lines typed into a to-do file by hand that Work DB could not read, so nobody is working on them."""
    out = [(x['team'], "Work DB can't read %s %s in its to-do file: %s" % (x['source'], x['ref'].split(':')[-1], x['why'])) for x in result.get('summary', {}).get('unread', [])]
    for team in kitconf.TEAMS:
        try:
            with open(os.path.join(kitconf.NOTES, 'cos-queue-%s.md' % team), encoding='utf-8') as f:
                lines = f.read().splitlines()
        except OSError:
            continue
        for l in lines:
            n = re.match(r'\|\s*([\w.-]+)\s*\|', l)
            cells = len(re.split(r'(?<!\\)\|', l.strip().strip('|')))
            if n and n[1] != '#' and not re.fullmatch('-+', n[1]) and cells != 5:
                out.append((team, "Work DB can't read row %s in its to-do file: it has %d columns, not 5. Is there a | in its words?" % (n[1], cells)))
    return out


def look():
    """[(team, line)]"""
    out, now = [], time.time()
    out += unread(common.wq('import', '--notes-dir', kitconf.NOTES))
    out += questions()
    merged = merged_file()
    opened = common.wq('gates', '--write-through', '--notes-dir', kitconf.NOTES, '--who', 'sweep', *(['--merged-file', merged] if merged else []))
    rows, clock = common.wq('list', '--kind', 'row').get('items', []), common.stamp().split(', ')[1]
    by_id = {r['id']: r for r in rows}
    said = {a['id']: a['boss_words'] for a in common.wq('boss', 'list')['asks'] if a['state'] == 'answered'}
    for o in opened['opened']:
        r = by_id.get(o['item'])
        if r:
            words = [said[p['ask']] for p in o['proof'].get('gates', [o['proof']]) if said.get(p.get('ask'))]
            out.append((r['team'], 'Row %s is ready, its wait is over at %s: %s%s' % (r['row_label'], clock, (r['title'] or r['item_text'])[:100], ''.join(
                '. The boss said: "%s"' % ' '.join(w.split())[:200] for w in words))))
    for o in opened['unreadable'] + [x for x in opened['waiting'] if 'says it still waits' in x['note']]:
        r = by_id.get(o['item'])
        if r:
            why = o.get('why') or os.path.basename(o['note'])
            if not merged and 'merge' in o['gate'].split('+') and 'merged' in why:
                why = 'it waits on a merge, and GitHub could not be asked. Check "repo" in kit.json, and gh auth status' if kitconf.REPO else 'it waits on a merge, and kit.json names no "repo"'
            out.append((r['team'], 'Row %s stays shut: %s' % (r['row_label'], why)))
    for i in opened['opened_by_hand']:
        r = by_id.get(i)
        if r:
            for t in sorted({r['team'], 'cos'}):
                out.append((t, "%s row %s no longer waits on the boss, but they never said yes to it. Set its Status to blocked [gate: boss], or withdrawn: %s" % (r['team'], r['row_label'], (r['title'] or r['item_text'])[:100])))
    for r in rows:
        moved = r.get('updated') or r.get('created')
        if r['state'] == 'in_progress' and isinstance(moved, (int, float)) and now - moved > DAY:
            out.append((r['team'], 'Row %s has been in progress over a day with no move: %s' % (r['row_label'], (r['title'] or r['item_text'])[:100])))
    for o in common.wq('overdue')['owners']:
        for x in o['lines']:
            r = by_id.get(x['item_id'])
            what = (r or {}).get('title') or (r or {}).get('item_text') or x['title'] or ''
            out.append((o['owner'], 'Late, %s: %s, %s%s' % (x['reason'], x['ref'], what[:100], '. Act on it, then rename it closed-%s' % x['ref'] if common.HANDOFF.match(x['ref']) else '')))
    late = {x['ref'] for o in common.wq('overdue')['owners'] for x in o['lines']}
    for src, dst, name, path in common.handoffs():
        head = common.first_line(path).lower()
        if dst in kitconf.TEAMS and name not in late and now - os.stat(path).st_mtime > DAY:
            out.append((dst, 'Open over a day: %s. Act on it, then rename it closed-%s' % (name, name)))
        if head.startswith('proposal:') and dst in kitconf.TEAMS:
            with open(path, encoding='utf-8', errors='replace') as f:
                if 'work db:' not in f.read().lower() and src in kitconf.TEAMS:
                    out.append((src, '%s has no "Work DB:" line (rule 41)' % name))
    for team in kitconf.TEAMS:
        p = os.path.join(kitconf.ROOT, 'charters', team + '.md')
        if os.path.exists(p):
            with open(p, encoding='utf-8') as f:
                text = f.read()
            n = text.count('\n')
            if n > WARN_LINES or len(text.encode()) > CAP_BYTES:
                out.append((team, 'Its charter is %d lines, %d KB. The cap is %d lines and 18 KB: move old lines out.' % (n, len(text.encode()) // 1024, CAP_LINES)))
    lock = os.path.join(kitconf.ROOT, '.git', 'index.lock')
    if os.path.exists(lock) and now - os.stat(lock).st_mtime > 600:
        out.append(('cos', 'Git left a lock behind, so nothing can be committed: %s. Delete it if no git command is running.' % lock))
    if kitconf.REPO:
        r = subprocess.run(['/usr/bin/env', 'gh', 'api', 'repos/%s/actions/runners' % kitconf.REPO], capture_output=True, text=True, timeout=60)
        for x in json.loads(r.stdout).get('runners', []) if r.returncode == 0 else ():
            if x.get('status') != 'online':
                out.append(('ops' if 'ops' in kitconf.TEAMS else 'cos', 'Your GitHub runner %s is offline, so checks wait for it.' % x.get('name')))
    return [(t if t in kitconf.TEAMS else 'cos', line) for t, line in out]


def main(argv):
    os.makedirs(kitconf.STATE, exist_ok=True)
    try:
        found, error = look(), None
    except Exception as e:   # the watch reads this: a sweep that breaks must be seen
        found, error = [], '%s: %s' % (type(e).__name__, str(e)[:300])
    was, today = common.state('nudges.json'), kitconf.now().strftime('%b %d').replace(' 0', ' ')
    nudges = {}
    for team, line in found:
        old = [x for x in was.get(team, []) if x.startswith(line + ' (')]
        nudges.setdefault(team, []).append(old[0] if old and old[0].endswith('(%s)' % today) else '%s (%s)' % (line, today))
    if not error:
        for team, lines in was.items():   # a row that opened, or a question that came back, is named for the rest of its day
            nudges.setdefault(team, []).extend(x for x in lines if ('its wait is over' in x or 'its time has come' in x) and x.endswith('(%s)' % today) and x not in nudges.get(team, []))
        common.save_state('nudges.json', nudges)
    common.save_state('sweep.json', {'ran': kitconf.now().isoformat(), 'found': len(found), 'error': error})
    if error:
        print('the sweep broke: ' + error)
    elif '--print' in argv:
        for team, line in found:
            print('%s: %s' % (team, line))
        print('%d found' % len(found))
    return 1 if error else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
