#!/usr/bin/python3
"""Sleep mode: keeps background work to a minimum until a time you name, then ends by itself.

    sleep_mode.py on --until "2026-12-20 08:00"     in your zone
    sleep_mode.py off
    sleep_mode.py status                            exit 0 when on, 1 when off

While it is on, the wake script wakes a team only for a file that opens with "alert:".
"""
import sys
from datetime import datetime

import common
from common import kitconf


def until():
    u = common.state('sleep.json').get('until')
    try:
        t = datetime.fromisoformat(u) if u else None
    except ValueError:
        t = None
    return t if t and t > kitconf.now() else None


def main(argv):
    if argv[:1] == ['on'] and argv[1:2] == ['--until'] and len(argv) == 3:
        try:
            t = datetime.strptime(argv[2], '%Y-%m-%d %H:%M').replace(tzinfo=kitconf.ZONE)
        except ValueError:
            sys.exit('Write the time as "2026-12-20 08:00".')
        if t <= kitconf.now():
            sys.exit('That time has passed.')
        common.save_state('sleep.json', {'until': t.isoformat()})
    elif argv == ['off']:
        common.save_state('sleep.json', {})
    elif argv not in ([], ['status']):
        sys.exit(__doc__)
    t = until()
    print('on until ' + common.stamp(t) if t else 'off')
    return 0 if t or argv == ['off'] else 1


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
