---
description: Close the day and give each team work for the night
---
This is for the chief of staff (`cos`). In any other session, say so in one line and stop. "Good night" means run this in full.

1. Run `bin/waiting.py` and `bin/sweep.py --print`, and act on what they find.
2. Show the day's close: what is in progress and will finish by itself, and what waits on the boss and stays put.
3. Show the night as a table: team, the approved rows it will work in order, what will be there in the morning. Work ends built and checked, not merged. Nothing tonight goes live, spends money or reaches a real person.
4. List anything finished that needs only their word, one line each with what a yes does. One question for all of them, and they can name the ones they mean.
5. End with one question: "Start the night? (all, name the teams, or none)"

On their yes, add a row for anything new in the table (`bin/wq add`, docs/work-db.md), with a brief for each. Rows that are ready already need nothing. Leave a row that waits on something alone: it opens by itself. The wake script starts them. Then stay quiet until morning, when `catch-up` is the first thing they see.

If their Claude plan is nearly used up, suggest `sleep-mode` instead. The Mac has to stay on and awake.
