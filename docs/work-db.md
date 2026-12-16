# Work DB in ten commands

Work DB is one small database, `notes/state/queue.db`. Every to-do list in `notes/` is written from it. Change a row with a command and the file changes with it. Anything typed into a file by hand is read back in by the sweep each hour.

Run these from the kit's folder. `--who` is your team. A row is named by its item number, which each command prints.

- `bin/wq list --team eng`: your rows, each with its item number.
- `bin/wq add --kind row --team eng --text "Build the signup page" --approved-by "boss, typed" --brief cos-to-eng-signup.md --status-text ready --who cos`: a new row. It gets the next row number.
- `bin/wq start 12 --who eng`: you're on it, for two hours.
- `bin/wq renew 12 --who eng`: two more hours. Without it the row is called late.
- `bin/wq done 12 --why "done: live, tests pass" --who eng`: finished, with the proof.
- `bin/wq drop 12 --why "the boss said no" --who eng`: it won't happen.
- `bin/wq show 12`: everything that happened to it.

A row that sits ready for two hours is called late too, even behind others. That's a nudge, not a fault.

**Waiting.** A row that can't start says what it waits for. The sweep opens it when that comes true, and wakes its team.
```
bin/wq block 12 --gate file --on design-to-eng-signup.md --gate-due "2027-03-02 17:00" --hold work --hold-reason "Design's sketch" --who eng
bin/wq block 12 --gate row --on design:3 --gate-due "2027-03-02 17:00" --hold work --hold-reason "Design's colors" --who eng
bin/wq block 12 --gate merge --on 41 --gate-due "2027-03-02 17:00" --hold work --hold-reason "the new form" --who eng
bin/wq block 12 --gate boss --on "" --gate-due "2027-03-02 17:00" --hold boss --hold-reason "which of two pages" --who eng
bin/wq block 12 --gate time --on "2027-03-02 09:00" --reason "the week of numbers ends" --hold clock --hold-clock window --hold-reason "a full week" --who eng
```
In order, those wait for: a file, another team's row (`team:row`), a change merged on GitHub (needs `repo` in `kit.json`), the boss's word (the COS ties it to a question), and a time. `--gate-due` is when to call it late.

A file still counts if it's renamed `closed-` after the wait began. Asking for a second round? Give the new file its own name, such as `design-to-eng-signup-2.md`. Were you woken by the thing your row waited for, and the row won't start? Run `bin/sweep.py` first. It opens the row.

**Asking another team.**
- `bin/wq inbox add --to design --from eng --text "From eng: sketch the signup page. expects: design-to-eng-signup.md; size: 2 h" --who eng`: asks.
- `bin/wq inbox list --team design`: every bullet with its number. The ones marked `[new]` are yours to do.
- `bin/wq move 7 --who design`: bullet 7 becomes a row.
- `bin/wq inbox close 7 acted "row 5" --who design`: row 5 already covers it.
- `bin/wq inbox read 7 --who design`: you read a note that ends "expects: none".

Read a note within a day, or the sweep calls it late.

**The boss's questions.** Only the COS runs these.
- `bin/wq boss file --kind decision --team eng --title "Pick the signup page" --proposed "Use the short one?" --holds eng:4 --who cos`: writes it down.
- `bin/wq boss open a-1 --who cos`: ready to put to them.
- `bin/wq boss ask a-1 --who cos`: you just asked it.
- `bin/wq boss answer a-1 --words "yes, the short one" --how typed --record cos-boss-signup.md --yes --who cos`: their answer. `--yes` opens the rows it held, `--no` drops them.
- `bin/wq boss skip a-1 --until "2027-03-03 09:00" --who cos`: not now. The sweep brings it back then.

The record file holds their exact words. After an answer, run `bin/sweep.py`: the rows it held open then, not an hour later.

A row under `--holds` must already be blocked with a plain `--gate boss --on ""`. Only a yes opens it. `bin/wq ready` and `start` refuse, even after the row was parked or dropped, and the sweep names one that was opened by hand. The COS can open it with `--who cos` and a reason when the question no longer stands. The tools trust the name after `--who`, so never type another team's.

An answer between choices is a yes. "Not yet" is a skip, so the row stays held.

If a command says "refused", nothing changed. Read its reason; don't type the row by hand instead.
