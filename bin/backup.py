#!/usr/bin/python3
"""The nightly backup: your notes, Work DB, rules, charters and settings, in one dated file.

    backup.py            make tonight's backup
    backup.py --check    unpack the newest one in a scratch folder and prove it is whole

It reads every file for passwords and keys first. One find stops the night: nothing is written, and an alert names the file
and the kind of key, never the key. Keeps the last KEEP. Copy the folder to another disk now and then: a backup on the same
Mac doesn't survive losing the Mac.
"""
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import tarfile
import tempfile

import common
from common import kitconf

KEEP = 14
KEYS = [(k, re.compile(p)) for k, p in (
    ('a private key', r'-----BEGIN [A-Z ]*PRIVATE KEY-----'), ('a Google key', r'\bAIza[0-9A-Za-z_\-]{30,}'),
    ('an AWS key', r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b'), ('a Claude key', r'\bsk-ant-[\w\-]{20,}'), ('a GitHub token', r'\b(?:gh[pousr]_\w{30,}|github_pat_\w{30,})'),
    ('a Slack token', r'\bxox[abposr]-[\w-]{10,}'), ('a Stripe key', r'\b[sr]k_(?:live|test)_\w{16,}'),
    ('a password or secret', r'(?i)\b(?:password|passwd|client_secret|api_key|secret_key)\b["\']?\s*[:=]\s*["\']?[^\s"\'<{$]{12,}'))]
SKIP = {'__pycache__', '.git', 'node_modules'}


def files():
    """[(name in the backup, path)]"""
    out = []
    for label, root in (('notes', kitconf.NOTES), ('rules', os.path.join(kitconf.ROOT, 'rules')), ('charters', os.path.join(kitconf.ROOT, 'charters'))):
        for d, dirs, names in os.walk(root):
            dirs[:] = [x for x in dirs if x not in SKIP]
            for n in names:
                p = os.path.join(d, n)
                if os.path.isfile(p) and not os.path.islink(p) and not n.endswith(('.lock', '-wal', '-shm', '.tmp')):
                    out.append((os.path.join(label, os.path.relpath(p, root)), p))
    return sorted(out + [('kit.json', kitconf.PATH)])


def snapshot(path):
    """A whole copy of a database that may be in use."""
    with tempfile.TemporaryDirectory() as d:
        copy = os.path.join(d, 'copy.db')
        a, b = sqlite3.connect('file:%s?mode=ro' % path.replace('?', '%3f'), uri=True), sqlite3.connect(copy)
        with b:
            a.backup(b)
        ok = b.execute('PRAGMA integrity_check').fetchone()[0]
        a.close()
        b.close()
        if ok != 'ok':
            raise RuntimeError('%s is damaged: %s' % (os.path.basename(path), ok))
        with open(copy, 'rb') as f:
            return f.read()


def make():
    got, finds = [], []
    for name, p in files():
        if name.endswith('.db'):
            data = snapshot(p)
        else:
            with open(p, 'rb') as f:
                data = f.read()
        text = data.decode('utf-8', 'ignore')
        finds += ['%s holds what looks like %s' % (name, k) for k, rx in KEYS if rx.search(text)]
        got.append((name, data))
    if finds:
        p = os.path.join(kitconf.NOTES, 'backup-to-cos-key-found.md')
        with open(p, 'w', encoding='utf-8') as f:
            f.write('alert: the backup stopped. A key or password may be in your notes\n\n' + ''.join('- %s\n' % x for x in finds)
                    + '\nTake it out of the file, change that key where it was made, then run bin/backup.py again.\n')
        raise RuntimeError('%d possible keys found; see backup-to-cos-key-found.md' % len(finds))
    os.makedirs(kitconf.BACKUPS, mode=0o700, exist_ok=True)
    out = os.path.join(kitconf.BACKUPS, 'kit-%s.tar.gz' % kitconf.now().strftime('%Y-%m-%d'))
    man = json.dumps({n: hashlib.sha256(d).hexdigest() for n, d in got}, indent=1).encode()
    with tarfile.open(out + '.tmp', 'w:gz') as t:
        for n, d in got + [('MANIFEST.json', man)]:
            i = tarfile.TarInfo(n)
            i.size, i.mode, i.mtime = len(d), 0o600, int(kitconf.now().timestamp())
            t.addfile(i, io.BytesIO(d))
    os.chmod(out + '.tmp', 0o600)
    os.replace(out + '.tmp', out)
    check(out)
    mine = sorted(n for n in os.listdir(kitconf.BACKUPS) if re.fullmatch(r'kit-\d{4}-\d\d-\d\d\.tar\.gz', n))
    for n in mine[:-KEEP]:
        os.unlink(os.path.join(kitconf.BACKUPS, n))
    return out, len(got)


def check(path):
    with tarfile.open(path) as t:
        man = json.load(t.extractfile('MANIFEST.json'))
        names = set(t.getnames()) - {'MANIFEST.json'}
        bad = [n for n, h in man.items() if n not in names or hashlib.sha256(t.extractfile(n).read()).hexdigest() != h]
        if bad or names != set(man):
            raise RuntimeError('the backup does not match its list: %s' % ', '.join(sorted(bad)[:5]))
        for n in names:
            if n.endswith('.db'):
                with tempfile.TemporaryDirectory() as d:
                    with open(os.path.join(d, 'copy.db'), 'wb') as f:
                        f.write(t.extractfile(n).read())
                    db = sqlite3.connect(f.name)
                    ok = db.execute('PRAGMA integrity_check').fetchone()[0]
                    db.close()
                    if ok != 'ok':
                        raise RuntimeError('%s does not open' % n)
    return len(names)


def main(argv):
    if argv == ['--check']:
        have = sorted(n for n in os.listdir(kitconf.BACKUPS) if n.startswith('kit-') and n.endswith('.tar.gz')) if os.path.isdir(kitconf.BACKUPS) else []
        if not have:
            print('no backup yet')
            return 1
        print('%s: %d files, whole' % (have[-1], check(os.path.join(kitconf.BACKUPS, have[-1]))))
        return 0
    st = {'ran': kitconf.now().isoformat(), 'error': None}
    try:
        out, n = make()
        print('%s: %d files' % (out, n))
    except Exception as e:
        st['error'] = str(e)[:300]
        print('no backup: ' + st['error'])
    common.save_state('backup.json', st)
    return 1 if st['error'] else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
