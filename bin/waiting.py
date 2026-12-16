#!/usr/bin/python3
"""What needs you, in one list: questions and rows held for the boss, files that ask for a decision, and anything broken.

It runs the sweep first, so a row whose wait is over has already moved. It answers nothing and approves nothing.

    waiting.py            the list
    waiting.py --quiet    only the count
"""
import sys

import common
import sweep
import watch
from common import kitconf


def found():
    out, shown = [], set()
    for a in common.wq('boss', 'list')['asks']:
        if a['state'] in ('filed', 'open', 'asked'):
            shown.update(a['holds'])
            out.append(('decision', '%s, %s: %s' % (a['id'], a['owner_team'], a['title'])))
        elif a['state'] in ('skipped', 'held'):
            shown.update(a['holds'])
    for team in kitconf.TEAMS:
        try:
            with open('%s/cos-queue-%s.md' % (kitconf.NOTES, team), encoding='utf-8') as f:
                rows = [[c.strip() for c in l.strip().strip('|').split('|')] for l in f if l.startswith('|')]
        except OSError:
            continue
        for c in rows:
            if len(c) == 5 and '%s:%s' % (team, c[0]) not in shown and (c[4].lower().lstrip('* ').startswith('needs boss') or '[gate: boss' in c[4].lower()):
                out.append(('decision', '%s row %s: %s' % (team, c[0], c[1])))
    for src, dst, name, path in common.handoffs():
        head = common.first_line(path)
        if head.lower().startswith('proposal: consult'):
            continue   # for the COS to pass on, not for the boss
        if dst == 'cos' and head.lower().startswith(('needs input:', 'proposal:', 'alert:')):
            out.append(('alert' if head.lower().startswith('alert:') else 'decision', '%s (%s)' % (head[:200], name)))
    for w in common.state('wake.json').get('stuck', {}).values():
        out.append(('broken', w))
    if common.state('watch.json').get('first'):   # only once the jobs were loaded
        out += [('broken', w) for w in watch.late().values()]
    return sorted(out, key=lambda x: ('alert', 'broken', 'decision').index(x[0]))


def main(argv):
    if sweep.main([]):
        print('The sweep broke, so this list may be old.')
    items = found()
    if argv == ['--quiet']:
        print(len(items))
    elif not items:
        print('Nothing is waiting on you.')
    else:
        print('%d waiting on you:' % len(items))
        for n, (kind, text) in enumerate(items, 1):
            print('%d. %s%s' % (n, '' if kind == 'decision' or text.lower().startswith(kind + ':') else kind + ': ', text))
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
