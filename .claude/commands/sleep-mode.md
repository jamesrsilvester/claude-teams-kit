---
description: Keep background work to a minimum until a time you name
---
Use this when the Claude plan is nearly used up, or when the boss wants quiet. Arguments: `$ARGUMENTS` (a time, `off`, or nothing).

- A time: run `bin/sleep_mode.py on --until "YYYY-MM-DD HH:MM"`, in the zone in `kit.json`. If they said "until it resets" and you don't know when, ask for the time their plan page shows.
- `off`: run `bin/sleep_mode.py off`.
- Nothing: run `bin/sleep_mode.py status` and say in one line whether it's on and until when.

While it's on, the wake script wakes a team only for a file that opens `alert:`, and teams finish only what is in progress (rule 39). It ends by itself at the time you set.
