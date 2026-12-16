"""bin/wq runs this: a change also rewrites the team's to-do file, so the file and the database never part.

`boss answer` needs --yes or --no as well: a yes lets the rows it held open, a no drops them."""
import os
import subprocess
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import kitconf  # noqa: E402

CHANGES = {'add', 'start', 'renew', 'block', 'hold', 'park', 'done', 'fail', 'drop', 'ready', 'close', 'move', 'gates'}
NEEDS_NOTES = {'import', 'roundtrip'}
TWO_WORDS = {('inbox', 'add'), ('inbox', 'close'), ('inbox', 'read'), ('boss', 'file'), ('boss', 'withdraw'), ('boss', 'answer'), ('boss', 'ack')}
args = sys.argv[1:]
if args[:2] == ['boss', 'answer'] and '-h' not in args and '--help' not in args:
    if ('--no' in args) == ('--yes' in args):
        sys.exit('refused: say what the answer means for the rows it holds. --yes opens them, --no drops them. "Not yet" is neither: use boss skip.')
if args[:1] == ['add'] or args[:2] == ['inbox', 'add']:
    if any('|' in a for a in args):
        sys.exit('refused: a | would split the row into more columns. Write it another way.')
if args[:1] == ['boss'] and '--until' in args[:-1]:   # a plain time is in your zone
    i = args.index('--until') + 1
    try:
        args[i] = datetime.strptime(args[i], '%Y-%m-%d %H:%M').replace(tzinfo=kitconf.ZONE).isoformat()
    except ValueError:
        pass   # already a full time, or wq says what is wrong with it
if args and '-h' not in args and '--help' not in args and '--notes-dir' not in args:
    if args[0] in CHANGES or tuple(args[:2]) in TWO_WORDS or args[:3] == ['boss', 'launch', 'read']:
        args += ['--write-through', '--notes-dir', kitconf.NOTES]
    elif args[0] in NEEDS_NOTES:
        args += ['--notes-dir', kitconf.NOTES]
wq = os.path.join(kitconf.ROOT, 'workdb', 'wq.py')
if args and args[0] != 'import' and '--db' not in args and not os.path.exists(os.path.join(kitconf.STATE, 'queue.db')):   # the first command of all: read the files in
    subprocess.run(['/usr/bin/python3', '-I', wq, 'import', '--notes-dir', kitconf.NOTES], stdout=subprocess.DEVNULL)
os.execv('/usr/bin/python3', ['/usr/bin/python3', '-I', wq] + args)
