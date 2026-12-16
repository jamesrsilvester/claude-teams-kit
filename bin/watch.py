#!/usr/bin/python3
"""Watches the other jobs, since a job that stops can't say so. Tells you once a day for each one that went quiet.

    watch.py    one pass; prints what is wrong, or "all jobs are running"
"""
import sys

import common
from common import kitconf

# the state file each job writes, and how many hours may pass before it is late
JOBS = {'sweep': ('sweep.json', 3), 'backup': ('backup.json', 30), 'archive': ('archive.json', 30), 'wake': ('wake.json', 1)}


def wrong():
    out = {}
    for job, (name, limit) in JOBS.items():
        s = common.state(name)
        age = common.hours_since(s.get('ran'))
        if age is None or age > limit:
            out[job] = 'The %s job has not run for %s.' % (job, 'a while' if age is None else '%d hours' % age)
        elif s.get('error'):
            out[job] = 'The %s job ran and stopped on an error: %s' % (job, s['error'])
    return out


def late():
    """What is wrong, leaving out a job that has had no chance to run since the jobs were loaded."""
    up = common.hours_since(common.state('watch.json').get('first')) or 0
    return {k: v for k, v in wrong().items() if 'has not run' not in v or up > (30 if k in ('backup', 'archive') else 1)}


def main():
    now, st = kitconf.now(), common.state('watch.json')
    if not st.get('first'):
        st = {'first': now.isoformat()}
        common.save_state('watch.json', st)
    bad, told, today = late(), {}, now.strftime('%Y-%m-%d')
    for job, line in bad.items():
        if st.get('told', {}).get(job) != today:
            common.notify(line)
        told[job] = today
        print(line)
    common.save_state('watch.json', {'first': st['first'], 'ran': now.isoformat(), 'bad': bad, 'told': told})
    if not bad:
        print('all jobs are running')
    return 0


if __name__ == '__main__':
    sys.exit(main())
