# The kit

A way to run several Claude sessions as one small company. You talk to one of them, the chief of staff. It turns what you ask for into work for the others, and brings back one question at a time.

**Start with [SETUP.md](SETUP.md).** Twelve steps, each with a check. Questions: ask Claude in this folder.

## How it works
- **Teams** are Claude sessions, each with a charter: its goal, its field, and what it may decide alone. Ten templates are in `charters/`. Start with two or three.
- **Files** are how teams talk. `eng-to-design-signup.md` in `notes/` is Engineering asking Design for something.
- **Work DB** keeps every team's to-do list, and opens a row when the thing it waited for happens.
- **The wake script** tells a session when there's something new for it, so you don't carry messages.
- **The sweep** looks every hour for work that stalled.
- **You** decide what's hard to undo. Merges, money, sign-in, people's data and anything sent to a real person wait for your typed yes. That's an instruction to Claude, not a lock: step 8 of the setup guide says what to watch for. The parts in `github/` let a few small kinds of change, like tests and docs, be marked to merge once their checks pass. To keep those for yourself too, set them to `false` in `classes.json`.

## What you type in the chief of staff's session
| Type | You get |
|---|---|
| `/waiting` | What needs you, one question at a time |
| `/catch-up` | What happened since you last typed |
| `/overnight` | The day closed, and work lined up for the night |
| `/sleep-mode` | Quiet until a time you name |
| `/consult` | In a session for another project: advice from your teams. Copy it there first: setup guide, the end of step 12 |

Plain words work too: "what's waiting on me?"

## What's here
| | |
|---|---|
| `rules/` | How the teams work, about 40 short rules, and how to write a good ask |
| `charters/` | Ten team templates, each with its start message |
| `notes/` | Yours: hand-offs, to-do lists and Work DB. Git ignores it |
| `kit.json` | Yours: your name, zone, teams and folders. Git ignores it |
| `bin/` | Setup, the wake script, the sweep, the backup and the rest |
| `workdb/` | Work DB itself |
| `jobs/` | The scheduled jobs, off until you load them |
| `github/` | Parts to copy into your app's own repo |
| `docs/` | Work DB in ten commands; running checks on your own Mac |
| `tests/` | `python3 tests/test_kit.py` |

## Good to know
- It needs a Mac that stays on, a Claude plan with room for several sessions, and Python 3.9 or newer (the Mac's own is fine).
- It uses your Claude plan, never a pay-per-call key. The wake script sends one small message for each wake.
- The Claude app pauses a session's own messages to other sessions after about ten between your messages. The wake script starts its own short session for each message, at most 6 an hour for each team. To find a team's session by name, it reads the Claude session files on this Mac.
- After you quit the Claude app, open each team's session once, so it can be woken again.
- Backups stay on this Mac, in `~/kit-backups`. Copy them to another disk now and then.
- This is a copy made on one day. Newer versions don't arrive by themselves, and it's yours to change under the MIT licence in `LICENSE`. Clone it, don't fork it: a fork is public.
