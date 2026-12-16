#!/usr/bin/python3
"""Sets up the kit, one small step at a time. Each prints one line.

    setup.py notes [PATH]     make the notes folder (default: notes/ in the kit) and write its path to kit.json
    setup.py zone AREA/CITY   the zone every time is shown in, such as America/New_York
    setup.py name NAME        what the teams call you
    setup.py team TEAM ...    start a team: its to-do list, and its name in kit.json
    setup.py teams            one line per team you started
    setup.py check            add a test row in a scratch folder and read it back; your lists are left alone

Run any of them again whenever you like: nothing is ever overwritten but the one setting you name.
"""
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.environ.get('KIT_CONFIG') or os.path.join(ROOT, 'kit.json')
WQ = os.path.join(ROOT, 'workdb', 'wq.py')
OPEN = ('ready', 'in_progress', 'blocked', 'parked')
# Every answer the boss gives gets one line here, written by `bin/wq boss answer`.
LEDGER = 'boss-verdicts.tsv'
LEDGER_HEAD = ('when_at', 'source', 'record', 'answer', 'team', 'team_pick', 'boss_choice', 'verdict', 'kind', 'boss_words', 'basis',
               'mistake', 'rule', 'live_at', 'shipped_by', 'live_after')
QUEUE = """# %s to-do list

| # | Item | Approved by | Brief | Status |
|---|---|---|---|---|

## Inbox

Asks from other teams land here, one bullet each: `bin/wq inbox add --to <team> --from <team> --text "<ask>. expects: <file>; size: 2 h"`
"""


def local_zone():
    p = os.path.realpath('/etc/localtime')
    return p.split('/zoneinfo/')[1] if '/zoneinfo/' in p else 'America/New_York'


def load():
    if os.path.exists(PATH):
        with open(PATH, encoding='utf-8') as f:
            return json.load(f)
    return {'owner_name': 'Boss', 'time_zone': local_zone(), 'notes_dir': os.path.join(ROOT, 'notes'), 'teams': ['cos'],
            'backup_dir': '~/kit-backups'}


def save(conf):
    tmp = PATH + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(conf, f, indent=2, ensure_ascii=False)
        f.write('\n')
    os.replace(tmp, PATH)


def queue_file(conf, team):
    return os.path.join(os.path.expanduser(conf['notes_dir']), 'cos-queue-%s.md' % team)


def start(conf, team):
    p = queue_file(conf, team)
    if not os.path.exists(p):
        with open(p, 'x', encoding='utf-8') as f:
            f.write(QUEUE % ('Chief of staff' if team == 'cos' else team.capitalize()))


def wq(args, env=None):
    r = subprocess.run(['/usr/bin/python3', '-I', WQ] + args, capture_output=True, text=True, env=dict(os.environ, **(env or {})))
    if r.returncode:
        sys.exit('Work DB said: ' + (r.stderr.strip() or r.stdout.strip() or 'exit %d' % r.returncode))
    return r.stdout


def main(argv):
    if not argv or argv[0] in ('-h', '--help'):
        print(__doc__)
        return 0
    cmd, rest, conf = argv[0], argv[1:], load()
    if cmd == 'notes':
        if rest:
            conf['notes_dir'] = os.path.abspath(os.path.expanduser(rest[0]))
        d = os.path.expanduser(conf['notes_dir'])
        os.makedirs(os.path.join(d, 'state'), exist_ok=True)
        for t in conf['teams']:
            start(conf, t)
        if not os.path.exists(os.path.join(d, LEDGER)):
            with open(os.path.join(d, LEDGER), 'x', encoding='utf-8') as f:
                f.write('\t'.join(LEDGER_HEAD) + '\n')
        save(conf)
        print(d)
    elif cmd == 'zone' and len(rest) == 1:
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(rest[0])
        except Exception:
            sys.exit('%s is not a zone this Mac knows. Use a name such as America/New_York or Europe/London.' % rest[0])
        conf['time_zone'] = rest[0]
        save(conf)
        print(rest[0])
    elif cmd == 'name' and rest:
        conf['owner_name'] = ' '.join(rest)
        save(conf)
        print(conf['owner_name'])
    elif cmd == 'team' and rest:
        have = sorted(f[:-3] for f in os.listdir(os.path.join(ROOT, 'charters')) if f.endswith('.md'))
        if not os.path.isdir(os.path.expanduser(conf['notes_dir'])):
            sys.exit('Make the notes folder first: python3 bin/setup.py notes')
        for t in rest:
            t = t.lower()
            if not re.fullmatch(r'[a-z]+', t) or t in ('boss', 'teams', 'all', 'sweep'):
                sys.exit('%s can not be a team name: use lowercase letters only.' % t)
            if t not in have:
                sys.exit('There is no charters/%s.md. Copy one of these first: %s' % (t, ', '.join(have)))
            if t not in conf['teams']:
                conf['teams'].append(t)
            start(conf, t)
        save(conf)
        print('started: ' + ', '.join(conf['teams']))
    elif cmd == 'teams':
        wq(['import', '--notes-dir', os.path.expanduser(conf['notes_dir'])])
        for t in conf['teams']:
            rows = json.loads(wq(['list', '--team', t, '--kind', 'row', '--json'])).get('items', [])
            print('%s: %d open' % (t, sum(r['state'] in OPEN for r in rows)))
    elif cmd == 'check':
        with tempfile.TemporaryDirectory() as d:
            c = dict(conf, notes_dir=os.path.join(d, 'notes'), teams=['cos'])
            os.makedirs(os.path.join(c['notes_dir'], 'state'))
            start(c, 'cos')
            kj = os.path.join(d, 'kit.json')
            with open(kj, 'w') as f:
                json.dump(c, f)
            env = {'KIT_CONFIG': kj}
            wq(['import', '--notes-dir', c['notes_dir']], env)
            wq(['add', '--kind', 'row', '--team', 'cos', '--row', '1', '--text', 'a test row', '--approved-by', 'test', '--brief', 'none',
                '--status-text', 'ready', '--who', 'setup', '--write-through', '--notes-dir', c['notes_dir']], env)
            with open(queue_file(c, 'cos')) as f:
                line = [l.strip() for l in f if 'a test row' in l]
            got = json.loads(wq(['list', '--team', 'cos', '--json'], env)).get('items', [])
            if len(line) != 1 or len(got) != 1:
                sys.exit('Work DB did not read the test row back.')
            print(line[0])
    else:
        print(__doc__)
        return 0 if cmd in ('help', '-h', '--help') else 2
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
