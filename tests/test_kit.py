#!/usr/bin/python3
"""The kit's own tests: python3 tests/test_kit.py. They work in a scratch copy and never touch your notes, jobs or sessions."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = '/usr/bin/python3'
ZONES = ('America/New_York', 'Asia/Kolkata', 'Pacific/Auckland')


class Kit(unittest.TestCase):
    zone = ZONES[0]

    def setUp(self):
        self.d = os.path.realpath(tempfile.mkdtemp())
        self.k = os.path.join(self.d, 'kit')
        shutil.copytree(ROOT, self.k, ignore=shutil.ignore_patterns('notes', 'kit.json', '.git', '__pycache__'))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(('KIT_', 'WQ_'))}
        self.env.update(KIT_QUIET='1', HOME=self.d)
        self.run_('bin/setup.py', 'notes')
        self.run_('bin/setup.py', 'zone', self.zone)
        self.run_('bin/setup.py', 'team', 'eng', 'design')

    def tearDown(self):
        shutil.rmtree(self.d)

    def run_(self, script, *args, ok=True, **env):
        cmd = [os.path.join(self.k, script)] if script == 'bin/wq' else [PY, os.path.join(self.k, script)]
        r = subprocess.run(cmd + list(args), capture_output=True, text=True, env=dict(self.env, **env), cwd=self.k)
        if ok:
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def wq(self, *args, **kw):
        return self.run_('bin/wq', *args, **kw)

    def note(self, name, text=None, age=0):
        p = os.path.join(self.k, 'notes', name)
        if text is not None:
            with open(p, 'w') as f:
                f.write(text)
            if age:
                os.utime(p, (time.time() - age,) * 2)
        with open(p) as f:
            return f.read()

    def add(self, team, n, text):
        out = self.wq('add', '--kind', 'row', '--team', team, '--row', str(n), '--text', text, '--approved-by', 'boss, typed', '--brief', 'none',
                      '--status-text', 'ready', '--who', team)
        return out.split('item ')[1].split()[0]

    def status(self, team, n):
        return next(l for l in self.note('cos-queue-%s.md' % team).splitlines() if l.startswith('| %d |' % n)).split('|')[5].strip()

    def nudges(self):
        return json.loads(self.note('state/nudges.json'))


class Flow(Kit):
    def test_the_setup_steps_print_what_the_guide_says(self):
        self.assertEqual(self.run_('bin/setup.py', 'notes').strip(), os.path.join(self.k, 'notes'))
        self.assertEqual(self.run_('bin/setup.py', 'zone', 'Europe/London').strip(), 'Europe/London')
        self.assertEqual(self.run_('bin/setup.py', 'check').strip(), '| 1 | a test row | test | none | ready |')
        self.assertEqual(self.run_('bin/setup.py', 'teams').splitlines(), ['cos: 0 open', 'eng: 0 open', 'design: 0 open'])
        self.assertEqual(self.run_('bin/waiting.py').strip(), 'Nothing is waiting on you.')

    def test_a_question_holds_a_row_until_it_is_answered(self):
        i = self.add('design', 1, 'Pick the colors')
        self.wq('block', i, '--gate', 'boss', '--on', '', '--gate-due', '2099-01-05 10:00', '--hold', 'boss', '--hold-reason', 'which of two', '--who', 'design')
        self.wq('boss', 'file', '--kind', 'decision', '--team', 'design', '--title', 'Pick the palette', '--proposed', 'Blue?', '--holds', 'design:1', '--who', 'cos')
        self.wq('boss', 'open', 'a-1', '--who', 'cos')
        self.wq('boss', 'ask', 'a-1', '--who', 'cos')
        self.assertIn('1 waiting on you:\n1. a-1, design: Pick the palette', self.run_('bin/waiting.py'))
        self.assertIn('blocked', self.status('design', 1))
        self.note('cos-boss-palette.md', 'The boss typed, word for word:\n\n> yes, blue\n')
        self.wq('boss', 'answer', 'a-1', '--words', 'yes, blue', '--how', 'typed', '--record', 'cos-boss-palette.md', '--yes', '--who', 'cos')
        self.assertEqual(self.run_('bin/waiting.py').strip(), 'Nothing is waiting on you.')
        self.assertEqual(self.status('design', 1), 'ready')
        self.assertIn('Row 1 is ready', self.nudges()['design'][0])
        self.assertIn('yes, blue', self.note('boss-verdicts.tsv'))

    def test_only_the_chief_of_staff_records_an_answer(self):
        self.wq('boss', 'file', '--kind', 'decision', '--team', 'eng', '--title', 'X', '--who', 'eng')
        self.note('cos-boss-x.md', '> yes\n')
        self.wq('boss', 'open', 'a-1', '--who', 'cos')
        self.wq('boss', 'ask', 'a-1', '--who', 'cos')
        out = self.wq('boss', 'answer', 'a-1', '--words', 'yes', '--how', 'typed', '--record', 'cos-boss-x.md', '--yes', '--who', 'eng', ok=False)
        self.assertIn('refused', out)

    def test_file_and_row_waits_open_by_themselves(self):
        a, b = self.add('eng', 1, 'Build it'), self.add('eng', 2, 'Then this')
        hold = ['--gate-due', '2099-01-05 10:00', '--hold', 'work', '--hold-reason', 'the sketch first', '--who', 'eng']
        self.wq('block', a, '--gate', 'file', '--on', 'design-to-eng-page.md', *hold)
        self.wq('block', b, '--gate', 'row', '--on', 'eng:1', *hold)
        self.run_('bin/sweep.py')
        self.assertTrue(self.status('eng', 1).startswith('blocked'))
        self.note('design-to-eng-page.md', 'result: the sketch\n')
        self.run_('bin/sweep.py')
        self.assertEqual(self.status('eng', 1), 'ready')
        self.wq('start', a, '--who', 'eng')
        self.wq('done', a, '--why', 'done: built', '--who', 'eng')
        self.run_('bin/sweep.py')
        self.assertEqual((self.status('eng', 1), self.status('eng', 2)), ('done', 'ready'))

    def ask(self, holds=()):
        self.wq('boss', 'file', '--kind', 'decision', '--team', 'eng', '--title', 'Pick one', *[x for h in holds for x in ('--holds', h)], '--who', 'cos')
        self.wq('boss', 'open', 'a-1', '--who', 'cos')
        self.wq('boss', 'ask', 'a-1', '--who', 'cos')

    def test_a_skipped_question_comes_back_at_its_time(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(self.zone))
        self.ask()
        self.wq('boss', 'skip', 'a-1', '--until', (now + timedelta(days=1)).strftime('%Y-%m-%d %H:%M'), '--who', 'cos')
        self.assertEqual(self.run_('bin/waiting.py').strip(), 'Nothing is waiting on you.')
        self.wq('boss', 'unskip', 'a-1', '--who', 'cos')
        self.wq('boss', 'skip', 'a-1', '--until', (now - timedelta(minutes=2)).strftime('%Y-%m-%d %H:%M'), '--who', 'cos')
        self.assertIn('1. a-1, eng: Pick one', self.run_('bin/waiting.py'))
        self.run_('bin/sweep.py')
        self.assertEqual(len([x for x in self.nudges()['cos'] if 'Question a-1 is back' in x]), 1)

    def test_a_recorded_answer_leaves_no_task_behind(self):
        self.ask()
        self.note('cos-boss-one.md', '> yes\n')
        self.run_('bin/sweep.py')
        self.wq('boss', 'answer', 'a-1', '--words', 'yes', '--how', 'typed', '--record', 'cos-boss-one.md', '--yes', '--who', 'cos')
        self.run_('bin/sweep.py')
        asks = json.loads(self.wq('list', '--kind', 'ask', '--team', 'cos', '--json').splitlines()[-1])['items']
        self.assertEqual([(x['source_file'], x['state']) for x in asks], [('cos-boss-one.md', 'done')])

    def test_only_an_answer_opens_a_row_that_waits_on_one(self):
        i = self.add('eng', 1, 'Build it')
        self.wq('block', i, '--gate', 'boss', '--on', '', '--gate-due', '2099-01-05 10:00', '--hold', 'boss', '--hold-reason', 'which', '--who', 'eng')
        self.assertIn('refused', self.wq('ready', i, '--why', 'tonight', '--who', 'cos', ok=False))
        self.ask(['eng:1'])
        self.assertIn('refused', self.wq('ready', i, '--why', 'tonight', '--who', 'cos', ok=False))
        self.assertTrue(self.status('eng', 1).startswith('blocked'))

    def test_a_file_renamed_closed_still_opens_the_row(self):
        i = self.add('eng', 1, 'Build it')
        self.wq('block', i, '--gate', 'file', '--on', 'design-to-eng-page.md', '--gate-due', '2099-01-05 10:00', '--hold', 'work', '--hold-reason', 'x', '--who', 'eng')
        self.note('closed-design-to-eng-page.md', 'result: the sketch\n')
        self.run_('bin/sweep.py')
        self.assertEqual(self.status('eng', 1), 'ready')
        self.assertRegex(self.nudges()['eng'][0], r'Row 1 is ready, its wait is over at \d+:\d\d [AP]M')

    def test_list_and_show_give_a_row_its_words(self):
        i = self.add('eng', 1, 'Build the first page')
        self.assertIn('Build the first page', self.wq('list', '--team', 'eng'))
        self.assertIn('Build the first page', self.wq('show', i))

    def test_the_commands_the_guide_shows(self):
        for n, text in ((1, 'From eng: sketch it. expects: design-to-eng-x.md; size: 1 h'), (2, 'From eng: look at this'), (3, 'From eng: a note. expects: none')):
            self.wq('inbox', 'add', '--to', 'design', '--from', 'eng', '--text', text, '--who', 'eng')
        self.assertIn('sketch it', self.wq('inbox', 'list', '--team', 'design'))
        self.wq('move', '1', '--who', 'design')
        self.wq('inbox', 'close', '2', 'acted', 'row 1', '--who', 'design')
        self.wq('inbox', 'read', '3', '--who', 'design')
        i = self.add('eng', 1, 'Build it')
        self.wq('start', i, '--who', 'eng')
        self.wq('renew', i, '--who', 'eng')
        self.wq('block', i, '--gate', 'merge', '--on', '41', '--gate-due', '2099-03-02 17:00', '--hold', 'work', '--hold-reason', 'the form', '--who', 'eng')
        self.note('consult-to-cos-x.md', 'proposal: consult\n')
        self.assertEqual(self.run_('bin/waiting.py').strip(), 'Nothing is waiting on you.')

    def hold_for_the_boss(self):
        i = self.add('eng', 1, 'Go live')
        self.wq('block', i, '--gate', 'boss', '--on', '', '--gate-due', '2099-03-02 17:00', '--hold', 'boss', '--hold-reason', 'their word', '--who', 'eng')
        self.wq('boss', 'file', '--kind', 'decision', '--team', 'eng', '--title', 'Go live', '--proposed', 'Go?', '--holds', 'eng:1', '--who', 'cos')
        self.wq('boss', 'open', 'a-1', '--who', 'cos')
        self.wq('boss', 'ask', 'a-1', '--who', 'cos')
        self.note('cos-boss-live.md', 'no, not yet\n')
        return i

    def answer(self, words, *means, **kw):
        return self.wq('boss', 'answer', 'a-1', '--words', words, '--how', 'typed', '--record', 'cos-boss-live.md', *means, '--who', 'cos', **kw)

    def test_a_no_drops_the_row_and_it_never_opens(self):
        self.hold_for_the_boss()
        self.note('cos-boss-live.md', 'no, too risky\n')
        self.answer('no, too risky', '--no')
        self.assertTrue(self.status('eng', 1).startswith('withdrawn'))
        self.assertNotIn('is ready', self.run_('bin/sweep.py', '--print'))
        self.assertTrue(self.status('eng', 1).startswith('withdrawn'))
        self.assertIn('their answer was no: no, too risky', self.wq('show', '1'))
        self.assertNotIn('gate check opens', self.note('cos-queue-eng.md'))
        self.assertIn('their answer was no to a-1', self.wq('ready', '1', '--why', 'x', '--who', 'eng', ok=False))

    def test_no_team_command_opens_a_row_the_boss_put_off(self):
        self.hold_for_the_boss()
        self.wq('boss', 'skip', 'a-1', '--until', '2099-03-03 09:00', '--who', 'cos')
        self.wq('boss', 'skip', 'a-1', '--until', '2099-03-04 09:00', '--who', 'cos')
        self.wq('park', '1', '--why', 'later', '--who', 'eng')
        self.assertIn('never got a yes', self.wq('ready', '1', '--why', 'now', '--who', 'eng', ok=False))
        self.wq('block', '1', '--gate', 'time', '--on', '2020-03-02 09:00', '--gate-due', '2099-03-02 17:00', '--hold', 'clock', '--hold-clock', 'outside', '--hold-reason', 'x', '--reason', 'the shop opens then', '--who', 'eng')
        self.assertIn('eng: eng row 1 no longer waits on the boss, but they never said yes', self.run_('bin/sweep.py', '--print'))
        self.assertTrue(self.status('eng', 1).startswith('blocked'))

    def test_a_yes_counts_for_a_row_parked_meanwhile(self):
        self.hold_for_the_boss()
        self.wq('park', '1', '--why', 'later', '--who', 'eng')
        self.note('cos-boss-live.md', 'go ahead\n')
        self.assertIn('their team runs bin/wq ready: eng:1', self.answer('go ahead', '--yes'))
        told = [l for l in self.note('cos-queue-eng.md').splitlines() if 'the boss answered' in l][0]
        self.assertIn('run bin/wq ready on it, with --why', told)
        self.assertNotIn('expects: none', told)   # the team has something to do
        self.run_('bin/sweep.py')
        self.assertTrue(self.status('eng', 1).startswith('parked'))
        self.wq('ready', '1', '--why', 'the boss said yes', '--who', 'eng')
        self.wq('start', '1', '--who', 'eng')
        self.assertNotIn('never said yes', self.run_('bin/sweep.py', '--print'))

    def test_a_row_opened_by_hand_is_named_and_will_not_start(self):
        self.hold_for_the_boss()
        p = self.note('cos-queue-eng.md')
        self.note('cos-queue-eng.md', p.replace(self.status('eng', 1), 'ready'))
        out = self.run_('bin/sweep.py', '--print')
        for t in ('cos', 'eng'):
            self.assertIn(t + ': eng row 1 no longer waits on the boss, but they never said yes to it', out)
        self.assertIn('never got a yes', self.wq('start', '1', '--who', 'eng', ok=False))
        self.wq('start', '1', '--who', 'cos')
        self.assertNotIn('never said yes', self.run_('bin/sweep.py', '--print'))

    def test_their_words_are_matched_whole(self):
        self.hold_for_the_boss()
        self.note('cos-boss-live.md', 'not yet\n')
        self.assertIn('does not hold their words', self.answer('no', '--no', ok=False))

    def test_a_bar_in_a_row_is_refused_in_plain_words(self):
        for a in (('add', '--kind', 'row', '--team', 'eng', '--text'), ('inbox', 'add', '--to', 'eng', '--from', 'cos', '--text')):
            self.assertIn('a | would split the row', self.wq(*a, 'this | that', '--who', 'cos', ok=False))

    def test_an_answer_must_say_yes_or_no(self):
        self.hold_for_the_boss()
        for means in ((), ('--yes', '--no')):
            self.assertIn('refused: say what the answer means', self.answer('no, not yet', *means, ok=False))
        self.run_('bin/sweep.py')
        self.assertTrue(self.status('eng', 1).startswith('blocked'))

    def test_a_no_that_is_refused_drops_nothing(self):
        self.hold_for_the_boss()
        self.assertIn('refused', self.answer('words that are not in the record', '--no', ok=False))
        self.assertTrue(self.status('eng', 1).startswith('blocked'))

    def test_a_yes_reaches_the_team_with_the_row(self):
        self.hold_for_the_boss()
        self.note('cos-boss-live.md', 'yes, the short one\n')
        self.answer('yes, the short one', '--yes')
        self.assertIn('Go live. The boss said: "yes, the short one"', self.run_('bin/sweep.py', '--print'))
        self.assertEqual(self.status('eng', 1), 'ready')

    def test_a_row_typed_wrong_by_hand_is_named(self):
        self.add('eng', 1, 'Build it')
        p = self.note('cos-queue-eng.md')
        at = p.index('| 1 |')
        self.note('cos-queue-eng.md', p[:at] + '| 7 | Odd | x | none | banana |\n| 8 | This | that | x | none | ready |\n' + p[at:])
        out = self.run_('bin/sweep.py', '--print')
        self.assertIn("eng: Work DB can't read row 7 in its to-do file: its Status starts 'banana'. Start it with ready", out)
        self.assertIn("eng: Work DB can't read row 8 in its to-do file: it has 6 columns", out)
        self.assertNotIn('read row 1 ', out)

    def test_an_old_closed_file_does_not_open_a_new_wait(self):
        self.note('closed-design-to-eng-x.md', 'result: round one\n')
        time.sleep(1.1)
        i = self.add('eng', 1, 'Round two')
        self.wq('block', i, '--gate', 'file', '--on', 'design-to-eng-x.md', '--gate-due', '2099-03-02 17:00', '--hold', 'work', '--hold-reason', 'a sketch', '--who', 'eng')
        self.run_('bin/sweep.py')
        self.assertTrue(self.status('eng', 1).startswith('blocked'))

    def test_a_wait_that_can_not_open_says_why(self):
        i = self.add('eng', 1, 'After the merge')
        self.wq('block', i, '--gate', 'merge', '--on', '41', '--gate-due', '2099-03-02 17:00', '--hold', 'work', '--hold-reason', 'the form', '--who', 'eng')
        i = self.add('eng', 2, 'After the sketch')
        self.wq('block', i, '--gate', 'file', '--on', 'design-to-eng-x.md', '--gate-due', '2099-03-02 17:00', '--hold', 'work', '--hold-reason', 'a sketch', '--who', 'eng')
        self.note('design-to-eng-x.md', 'blocked: waits on the logo\n')
        out = self.run_('bin/sweep.py', '--print')
        self.assertIn('eng: Row 1 stays shut: it waits on a merge, and kit.json names no "repo"', out)
        self.assertIn('eng: Row 2 stays shut: design-to-eng-x.md is in, but its first sentence says it still waits', out)

    def test_the_first_command_needs_no_sweep(self):
        db = os.path.join(self.k, 'notes', 'state', 'queue.db')
        if os.path.exists(db):
            os.remove(db)
        self.assertNotIn('no database', self.wq('list'))
        self.assertIn('Build it', self.wq('add', '--kind', 'row', '--team', 'eng', '--text', 'Build it', '--approved-by', 'boss, typed', '--brief', 'none', '--status-text', 'ready', '--who', 'cos'))

    def test_every_command_in_the_guide_is_whole(self):
        """Each one is known to wq as typed: --help after it must not fail on an unknown word."""
        import re
        import shlex
        with open(os.path.join(ROOT, 'docs', 'work-db.md')) as f:
            found = re.findall(r'(?m)^(?:- `)?bin/wq ([^`\n]+)', f.read())
        self.assertGreater(len(found), 18)
        for line in found:
            out = self.wq(*shlex.split(line), ok=False)
            self.assertNotIn('unrecognized', out, line)
            self.assertNotIn('usage:', out, line)

    def test_a_time_wait_uses_your_zone(self):
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo(self.zone))
        for n, t in ((1, now - timedelta(minutes=2)), (2, now + timedelta(minutes=30))):
            i = self.add('eng', n, 'At its time')
            self.wq('block', i, '--gate', 'time', '--on', t.strftime('%Y-%m-%d %H:%M'), '--reason', 'the week of numbers ends', '--hold', 'clock',
                    '--hold-clock', 'window', '--hold-reason', 'the numbers', '--who', 'eng')
        self.run_('bin/sweep.py')
        self.assertEqual(self.status('eng', 1), 'ready')
        self.assertTrue(self.status('eng', 2).startswith('blocked'))

    def test_a_copy_is_never_written_over_your_notes(self):
        self.add('eng', 1, 'Build it')
        p = os.path.join(self.k, 'notes', 'cos-queue-eng.md')
        before = self.note('cos-queue-eng.md')
        link = os.path.join(self.d, 'link')
        os.symlink(os.path.join(self.k, 'notes'), link)
        for bad in (p, os.path.join(self.k, 'notes', 'other.md'), os.path.join(link, 'cos-queue-eng.md')):
            self.assertIn('will not write', self.wq('render', '--team', 'eng', '--out', bad, ok=False))
        self.assertIn('refused', self.wq('roundtrip', '--scratch', os.path.join(self.k, 'notes', 'x'), ok=False))
        self.assertEqual(self.note('cos-queue-eng.md'), before)

    def test_a_hand_edit_is_read_and_the_files_match(self):
        self.add('eng', 1, 'Build it')
        p = os.path.join(self.k, 'notes', 'cos-queue-eng.md')
        with open(p) as f:
            s = f.read()
        with open(p, 'w') as f:
            f.write(s.replace('Build it', 'Build it well'))
        self.run_('bin/sweep.py')
        self.assertIn('Build it well', self.wq('show', '1', '--json') + self.wq('list', '--team', 'eng', '--json'))
        self.assertIn('3 of 3 files identical', self.wq('roundtrip', '--scratch', os.path.join(self.d, 'rt')))


class FlowIndia(Flow):
    zone = ZONES[1]


class FlowAuckland(Flow):
    zone = ZONES[2]


class Jobs(Kit):
    def test_the_sweep_finds_stalled_work(self):
        self.note('eng-to-design-old.md', 'proposal: a new table\n', age=2 * 86400)
        self.note('../charters/design.md', 'x\n' * 130)
        out = self.run_('bin/sweep.py', '--print')
        for want in ('a new table. Act on it, then rename it closed-eng-to-design-old.md', 'eng: eng-to-design-old.md has no "Work DB:" line', 'design: Its charter is 130 lines'):
            self.assertIn(want, out)
        self.assertEqual(out.count('rename it closed-'), 1)

    def test_the_wake_script_picks_who_to_wake(self):
        self.assertEqual(self.run_('bin/wake.py', '--dry-run').strip(), '')
        self.note('cos-to-eng-go.md', 'proposal: build it\n')
        self.wq('inbox', 'add', '--to', 'design', '--from', 'eng', '--text', 'From eng: for your notes. expects: none', '--who', 'eng')
        self.assertEqual(self.run_('bin/wake.py', '--dry-run').strip(), 'would wake eng: 1 new')
        self.run_('bin/sleep_mode.py', 'on', '--until', '2099-01-01 08:00')
        self.assertEqual(self.run_('bin/wake.py', '--dry-run').strip(), '')
        self.note('ops-to-eng-down.md', 'alert: the site is down\n')
        self.assertEqual(self.run_('bin/wake.py', '--dry-run').strip(), 'would wake eng: 1 new')

    def fake_claude(self, success):
        """A stand-in for the claude command: it prints the stream a real send prints."""
        p = os.path.join(self.d, 'bin')
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, 'claude'), 'w') as f:
            f.write('''#!/usr/bin/python3
import json, sys
text = sys.stdin.read().split('BEGIN\\n', 1)[1].rsplit('\\nEND', 1)[0]
print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 't', 'name': 'SendMessage', 'input': {'to': 'eng', 'message': text}}]}}))
print(json.dumps({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 't', 'content': json.dumps({'success': %s})}]}}))
''' % success)
        os.chmod(os.path.join(p, 'claude'), 0o755)
        return {'PATH': p + ':' + self.env['PATH']}

    def session(self, name, *records):
        p = os.path.join(self.d, '.claude', 'projects', 'x')
        os.makedirs(p, exist_ok=True)
        with open(os.path.join(p, name + '.jsonl'), 'w') as f:
            for r in ({'type': 'custom-title', 'customTitle': name},) + records:
                f.write(json.dumps(r, separators=(',', ':')) + '\n')

    def test_a_wake_is_sent_once_and_only_to_an_idle_session(self):
        path = self.fake_claude(True)
        self.note('cos-to-eng-go.md', 'proposal: build it\n')
        self.session('eng', {'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'x', 'name': 'Bash'}]}})
        self.assertEqual(self.run_('bin/wake.py', **path).strip(), '')
        self.session('eng', {'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'done'}]}})
        self.assertIn('woke eng: 1 new', self.run_('bin/wake.py', **path))
        self.assertEqual(self.run_('bin/wake.py', **path).strip(), '')

    def test_a_refused_send_is_not_called_a_wake_and_reaches_you_after_three(self):
        path = self.fake_claude(False)
        self.session('eng')
        self.note('cos-to-eng-go.md', 'result: x\n')
        for _ in range(3):
            self.assertIn('could not wake eng', self.run_('bin/wake.py', **path))
        self.assertIn('The eng session could not be woken', self.run_('bin/waiting.py'))

    def test_a_missing_session_says_what_to_do(self):
        self.note('cos-to-eng-go.md', 'result: x\n')
        self.assertIn('there is no session named "eng". Start one', self.run_('bin/wake.py', **self.fake_claude(True)))

    def test_the_backup_is_whole_and_stops_at_a_key(self):
        self.assertIn('files', self.run_('bin/backup.py'))
        self.assertIn('whole', self.run_('bin/backup.py', '--check'))
        secret = 'AKIA' + 'ABCDEFGHIJKLMNOP'
        self.note('eng-to-cos-x.md', 'the key is %s\n' % secret)
        self.assertIn('no backup: 1 possible key', self.run_('bin/backup.py', ok=False))
        found = self.note('backup-to-cos-key-found.md')
        self.assertIn('eng-to-cos-x.md holds what looks like an AWS key', found)
        self.assertNotIn(secret, found)

    def test_the_archive_moves_only_old_closed_files(self):
        old = 30 * 86400
        for n, age in (('closed-eng-to-cos-a.md', old), ('closed-eng-to-cos-b.md', 60), ('eng-to-cos-c.md', old), ('cos-boss-d.md', old)):
            self.note(n, 'result: x\n', age=age)
        self.assertIn('1 moved', self.run_('bin/archive.py'))
        left = set(os.listdir(os.path.join(self.k, 'notes')))
        self.assertTrue({'closed-eng-to-cos-b.md', 'eng-to-cos-c.md', 'cos-boss-d.md'} <= left)
        self.assertNotIn('closed-eng-to-cos-a.md', left)

    def test_the_watch_names_a_job_that_stopped(self):
        self.assertIn('all jobs are running', self.run_('bin/watch.py'))
        self.note('state/watch.json', json.dumps({'first': '2020-01-01T00:00:00+00:00'}))
        self.assertIn('The backup job has not run for a while.', self.run_('bin/watch.py'))

    @unittest.skipUnless(os.path.exists('/usr/bin/plutil'), 'needs a Mac')
    def test_the_job_files_are_good(self):
        out = self.run_('bin/jobs.py', 'render', os.path.join(self.d, 'plists'))
        self.assertEqual(out.count(': ok'), 6)


class Parts(unittest.TestCase):
    def test_each_charter_is_short_and_has_its_start_message(self):
        names = [f for f in os.listdir(os.path.join(ROOT, 'charters')) if f.endswith('.md')]
        self.assertGreaterEqual(len(names), 10)
        for n in names:
            with open(os.path.join(ROOT, 'charters', n)) as f:
                s = f.read()
            self.assertLess(s.count('\n'), 150, n)
            self.assertIn('**Start message.**', s, n)

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_the_change_check(self):
        r = subprocess.run(['node', '--test', os.path.join(ROOT, 'github/.github/scripts/check_change.test.mjs')], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)


if __name__ == '__main__':
    if sys.version_info < (3, 9):
        sys.exit('This needs Python 3.9 or newer.')
    unittest.main()
