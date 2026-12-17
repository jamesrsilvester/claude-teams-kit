# Setting up the kit

This guide sets up the kit on your Mac, one step at a time. Each step ends with a check you run, and what it should print. If a check prints something else, stop there and ask Claude in this folder.

Two things to know first:
- Leave this Mac on. Scheduled checks only run while it's awake.
- Ten teams use a lot of Claude, so start with three or four.

## 1. Check that Python works
The kit's scripts use the Python that comes with your Mac.

Run:
```
python3 -I -c "import sqlite3, json; print('ok')"
```
It should print: `ok`

If a box offers to install the command line developer tools, click Install and wait for it to finish. If one asks you to agree to the Xcode license, agree. Then run the check again.

## 2. Install three tools
The kit uses GitHub's command-line tool, Node for the review scripts, and Claude's command-line tool to wake your teams. Install all three with Homebrew (brew.sh has the one-line installer):
```
brew install gh node
brew install --cask claude-code
```
Run:
```
gh --version && node --version && claude --version
```
It should print a line starting `gh version`, a line starting `v`, and a line ending `(Claude Code)`.

Now run `claude` once, sign in with your own Claude plan, and type `/exit`.

## 3. Sign in to GitHub
Run `gh auth login` and follow its steps, with your own GitHub account.

Run:
```
gh auth status
```
It should print a line with `Logged in to github.com`.

## 4. Get the kit
This puts your own copy on your Mac. What you change in it stays with you.

Run:
```
gh repo clone jamesrsilvester/claude-teams-kit ~/kit
```
Keep it in your home folder, where this command puts it. Documents and Desktop can sync to iCloud, which breaks the database, and the Mac blocks scheduled jobs from reading them.

Check:
```
ls ~/kit
```
It should print these names:
```
CLAUDE.md  LICENSE  README.md  SETUP.md  VERSION  bin  charters  docs  github  jobs  kitconf.py  rules  tests  workdb
```

**Clone it, don't fork it.** A fork of this kit is public, and so is everything you push to it, like your teams' charters. If you want your copy on GitHub too, push it to a new private repo of your own.

## 5. Make your notes folder
Teams hand each other work as short files in one folder. Git doesn't track it.

Run:
```
cd ~/kit
python3 bin/setup.py notes
```
It should print the notes folder's full path, ending `/kit/notes`.

Then tell the teams what to call you:
```
python3 bin/setup.py name "Your Name"
```
It should print your name. Stay in this folder for the steps below.

## 6. Set your time zone
Every time the teams show you is in your zone.

Run this with your own zone:
```
python3 bin/setup.py zone America/New_York
```
It should print your zone.

## 7. Check Work DB
Work DB is the small database that tracks every team's to-do list. This check adds a test row in a scratch folder, reads it back, and leaves your real lists alone.

Run:
```
python3 bin/setup.py check
```
It should print: `| 1 | a test row | test | none | ready |`

## 8. Open Claude and start your chief of staff
1. Install the Claude desktop app and sign in with your own Claude plan.
2. Open the Code tab, and start a session in `~/kit`.
3. Rename the session to `cos`, in lowercase. The wake script finds each team by its session's name.
4. Pick how much it may do without asking you, in the permission menu by the message box. **Auto** suits a team that gets woken while you're away: on **Manual**, it stops at its first command and waits for your click. The rules tell every team to wait for your typed yes for merges, money or anything sent to people.

   **That rule is an instruction to Claude, not a lock.** Claude can get it wrong, and words in a web page or a file it reads could steer it while you're away. Use Manual for any team that can reach a live site, money or people's data, and don't leave passwords or keys where a team can read them.
5. Paste in the start message at the bottom of `charters/cos.md`.

Check: in that session, type `/waiting`. It should answer: `Nothing is waiting on you.`

## 9. Add two or three teams
Start with the work you do most, like Engineering and Design. Each team has a charter template in `charters/`. Read it, and change its goal and what it owns to fit your work.

Run this with the teams you chose:
```
python3 bin/setup.py team eng design
```
It should print: `started: cos, eng, design`

Then start a session in `~/kit` for each one, as you did in step 8. Name each after its team (`eng`, `design`). Pick its permission setting, and paste the start message from its charter.

Check:
```
python3 bin/setup.py teams
```
It should print one line for each team, such as `eng: 0 open`.

## 10. Keep the Mac awake
Run:
```
python3 bin/jobs.py load awake
```
It should print: `awake: on`

Keep the display on while any browser test runs. If the display sleeps, those tests freeze.

## 11. Turn on the scheduled checks and the wake script
These find stalled work, wake a team when a file lands for it, and back up your records every night.

Run:
```
python3 bin/jobs.py load
```
It should print five lines: `sweep: on`, `watch: on`, `backup: on`, `archive: on` and `wake: on`.

Check that a team can be woken:
```
python3 bin/wake.py --test cos
```
It should print `sent to cos`, and your chief of staff's session answers "got it".

To turn the five jobs off again: `python3 bin/jobs.py unload`. The keep-awake job stays on until you run `python3 bin/jobs.py unload awake`.

## 12. Send your first ask
In your chief of staff's session, type what you want built first, in a sentence or two. It turns that into an order for your teams and comes back with one question at a time.

Check: within a few minutes, a file addressed to one of your teams shows up in `notes/`.

That's it. From here, type `/waiting` whenever you want to know what needs you.

**If you have other projects:** to ask your teams for advice from any Claude session, run this once. Then type `/consult` there.
```
mkdir -p ~/.claude/commands && cp ~/kit/.claude/commands/consult.md ~/.claude/commands/
```

---

## If something stops
- **A team doesn't wake.** Run `python3 bin/wake.py --test eng` (use that team's name instead of `eng`). It says what's wrong. Usual causes: the session isn't named after the team, or the Claude app was closed. Rename the session, or open it once in the Claude app.
- **A job stopped.** Run `python3 bin/jobs.py check` (add `awake` to check keep-awake). To start one that's off, run `python3 bin/jobs.py load` (for keep-awake, `python3 bin/jobs.py load awake`). Each job's log is in `notes/state/logs/`.
- **You want your notes back.** Each backup in `~/kit-backups` is one file. Double-click it to unpack it.
- **Your Claude plan is running low.** Type `/sleep-mode` in the chief of staff's session.
