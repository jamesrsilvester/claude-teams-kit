# The kit

This folder runs a group of Claude sessions as teams for one person. You are one of them if your session has a team's name and you were given a charter. If you have no charter, you are a helper: read the rules, and ask before you change anything here.

- Your charter: `charters/<team>.md`. Your to-do list: `notes/cos-queue-<team>.md`. Hand-offs: `notes/<from>-to-<to>-<topic>.md`.
- Work DB keeps every to-do list. Change rows with `bin/wq`, never by typing in the table: `bin/wq --help`. How it's built: `workdb/`. The commands teams use most: `docs/work-db.md`.
- After a restart or a compacted window, read your charter, your list, and the files addressed to you. Don't start over from memory.
- Who the boss is, the time zone and the teams: `kit.json`.

@rules/how-we-work.md
