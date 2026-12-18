#!/usr/bin/python3 -I
"""Work DB for other scripts: each call runs wq with --json and returns its JSON. It never reads the database file, so a change
inside the database can't break a script that uses this.

    import workdb
    workdb.list(team='eng')"""
import json
import os
import subprocess
import sys

API = 1
WQ = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'wq.py')
TIMEOUT = 120


class WorkDBError(RuntimeError):
    pass


def call(*args, db=None, who=None, now=None, timeout=TIMEOUT):
    """Run `wq <args> --json` and return the parsed reply; raise WorkDBError on a refusal or a reply off contract."""
    cmd = [sys.executable if sys.executable else '/usr/bin/python3', '-I', WQ] + [str(a) for a in args] + ['--json']
    for flag, v in (('--db', db), ('--who', who), ('--now', now)):
        if v is not None:
            cmd += [flag, str(v)]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise WorkDBError('wq %s timed out after %d s' % (' '.join(map(str, args[:2])), timeout))
    try:
        reply = json.loads(p.stdout)
    except ValueError:
        raise WorkDBError('wq %s: no JSON reply (exit %d): %s' % (' '.join(map(str, args[:2])), p.returncode,
                                                                  (p.stderr or p.stdout).strip()[:300]))
    if not isinstance(reply, dict) or reply.get('api') != API:
        raise WorkDBError('wq %s: reply is not api %d' % (' '.join(map(str, args[:2])), API))
    if p.returncode or 'error' in reply:
        raise WorkDBError(str(reply.get('error') or 'exit %d' % p.returncode))
    return reply


def _opt(name, v):
    return [name, v] if v is not None else []


def asks(state=None, **kw):
    return call('boss', 'list', *_opt('--state', state), **kw)['asks']


def ask(ask_id, **kw):
    return call('boss', 'show', ask_id, **kw)


def grants(**kw):
    return call('boss', 'grant', 'list', **kw)['grants']


def launches(state=None, **kw):
    return call('boss', 'launch', 'list', *_opt('--state', state), **kw)['launches']


def ack(file, words, record, how='typed', **kw):
    return call('boss', 'ack', '--file', file, '--words', words, '--record', record, '--how', how, **kw)


def answer(ask_id, words, record, outcome, how='typed', **kw):
    """outcome: 'yes' lets the rows the ask held open, 'no' drops them."""
    if outcome not in ('yes', 'no'):
        raise ValueError("outcome is 'yes' or 'no', not %r" % (outcome,))
    return call('boss', 'answer', ask_id, '--words', words, '--record', record, '--how', how, '--' + outcome, **kw)
