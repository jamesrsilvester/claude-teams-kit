"""The kit's one settings file, kit.json, read here and nowhere else.

owner_name   the name people call you by
time_zone    an IANA name such as America/New_York; a time written with no zone is read in it
notes_dir    where the teams' files, queues and the work database live ("~" works); kept out of the repo
teams        the teams you run, cos first
sessions     optional: a team's session name when it isn't the team's own name, such as {"cos": "Chief of staff"}
backup_dir   where the nightly backup goes
repo         optional: owner/name of your app on GitHub; the sweep then watches its own runner, if it has one

KIT_CONFIG names another file (the tests use it).
"""
import json
import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.abspath(__file__))
PATH = os.environ.get('KIT_CONFIG') or os.path.join(ROOT, 'kit.json')
if not os.path.exists(PATH):
    raise SystemExit('no kit.json yet: run  python3 %s/bin/setup.py notes' % ROOT)
with open(PATH, encoding='utf-8') as _f:
    CONF = json.load(_f)
OWNER = CONF['owner_name']
ZONE_NAME = CONF['time_zone']
try:
    ZONE = ZoneInfo(ZONE_NAME)
except Exception:
    raise SystemExit('kit.json: %r is not a time zone this Mac knows; use a name such as America/New_York' % ZONE_NAME)
NOTES = os.path.expanduser(CONF['notes_dir'])
TEAMS = tuple(CONF['teams'])          # cos among them
WORK_TEAMS = tuple(t for t in TEAMS if t != 'cos')
SESSIONS = {t: CONF.get('sessions', {}).get(t, t) for t in TEAMS}
BACKUPS = os.path.expanduser(CONF.get('backup_dir') or '~/kit-backups')
REPO = CONF.get('repo') or ''
STATE = os.path.join(NOTES, "state")  # the database, its lock and the jobs' own files

# How a time's zone is written in the files: ET, CT, MT or PT where people say that, else the zone's own letters.
_SHORT = {'America/New_York': 'ET', 'America/Detroit': 'ET', 'America/Chicago': 'CT', 'America/Denver': 'MT',
          'America/Boise': 'MT', 'America/Los_Angeles': 'PT'}
_LETTERS = []
for _m in (1, 7):
    _z = datetime(2026, _m, 1, tzinfo=ZONE).strftime('%Z')
    if _z not in _LETTERS:
        _LETTERS.append(_z)
LABEL = _SHORT.get(ZONE_NAME) or (_LETTERS[0] if len(_LETTERS) == 1 and _LETTERS[0].isalpha() else 'local')
ZONE_WORDS = '|'.join(re.escape(w) for w in sorted({LABEL, *_LETTERS}, key=len, reverse=True))


def now():
    return datetime.now(ZONE)
