#!/usr/bin/python3
"""Keeps the notes folder readable: files closed over DAYS days ago move to notes/archive/<year-month>/. Deletes nothing.

    archive.py            move them
    archive.py --dry-run  name them

A file is closed when its name starts with closed- or kept-. One that an open row or Inbox bullet still names stays, and so
does every record of the boss's words (cos-boss-...).
"""
import os
import shutil
import sys
import time

import common
from common import kitconf

DAYS = 7


def due():
    text = ''
    for team in kitconf.TEAMS:
        try:
            with open(os.path.join(kitconf.NOTES, 'cos-queue-%s.md' % team), encoding='utf-8') as f:
                text += ''.join(l for l in f if '| done' not in l.lower() and '~~' not in l)
        except OSError:
            pass
    return sorted(e.name for e in os.scandir(kitconf.NOTES)
                  if e.is_file(follow_symlinks=False) and e.name.startswith(common.CLOSED) and e.name.endswith('.md')
                  and time.time() - e.stat().st_mtime > DAYS * 86400 and e.name not in text and e.name.split('-', 1)[1] not in text)


def main(argv):
    names, st = due(), {'ran': kitconf.now().isoformat(), 'error': None}
    if argv == ['--dry-run']:
        print('\n'.join(names) or 'nothing to move')
        return 0
    try:
        common.wq('import', '--notes-dir', kitconf.NOTES)   # Work DB reads each file before it moves
        for n in names:
            src = os.path.join(kitconf.NOTES, n)
            d = os.path.join(kitconf.NOTES, 'archive', time.strftime('%Y-%m', time.localtime(os.stat(src).st_mtime)))
            os.makedirs(d, exist_ok=True)
            to, k = os.path.join(d, n), 2
            while os.path.exists(to):
                to, k = os.path.join(d, '%s-%d.md' % (n[:-3], k)), k + 1
            shutil.move(src, to)
        print('%d moved' % len(names))
    except Exception as e:
        st['error'] = str(e)[:300]
        print('stopped: ' + st['error'])
    common.save_state('archive.json', st)
    return 1 if st['error'] else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
