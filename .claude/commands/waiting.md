---
description: What needs you: first moves approved work along, then brings you one question at a time
---
This is for the chief of staff (`cos`). In any other session, say in one line which session this is and that `waiting` belongs in the cos session. Then stop.

1. Run `bin/waiting.py`. It moves every row whose wait is over, then prints what still waits on the boss, and anything that stopped working.
2. If it prints "Nothing is waiting on you." and nothing else, answer with exactly that line and stop.
3. Check each line before you show it. Already answered in a `cos-boss-` file, or not theirs to decide? Fix it yourself, or send it back to its team. A `consult-to-cos-` file goes to the right team's Inbox; its answer comes back as `cos-to-consult-<topic>.md`. Read the file behind each one that is left.
4. Open with one short line: how many things wait. Then give the most important one only:
   - a plain title, and two or three lines on what it is
   - what happens on a yes, and on a no
   - the choices, when there are more than two
   - **My pick:** one line, with the reason
   - one question, and "or say skip"
   Before you ask it, record it: `bin/wq boss file`, `open`, then `ask` (docs/work-db.md shows each). If it came from a team's file, rename that file `closed-<name>`, so it isn't counted twice.
5. When they answer, write their exact words and the time in `notes/cos-boss-<topic>.md`, run `bin/wq boss answer` with the same words, then `bin/sweep.py`. `--yes` opens the rows it held, `--no` drops them, and "not yet" is a skip. Tell them in one line what their answer started. Then give the next one.
6. "skip" means not now: `bin/wq boss skip a-1 --until "2027-03-03 09:00" --who cos`, with tomorrow at 9 unless they name a time. It comes back by itself then. Results that need no decision come last, as a short list they can answer with "ok".

An answer covers only the step the question named. Never approve, merge, deploy, spend or send on your own reading of it.
