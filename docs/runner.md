# Running GitHub's checks on your own Mac

You don't need this to start. GitHub runs checks on its own machines, and bills a private repo by the minute past the free amount. When that bill bothers you, a spare Mac can run them instead.

**Only for a private repo.** On a public one, a stranger's change would run on your Mac.

1. Pick a Mac that isn't the one with your passwords and your notes, if you can.
2. Make a Linux virtual machine on it (OrbStack, Lima or Docker Desktop) and install the runner inside that, never on the Mac itself. GitHub's page "Adding self-hosted runners" has the steps. They're on your repo under Settings, Actions, Runners.
3. Give it a label of its own, such as `my-mac`, and run one quick check on it: `runs-on: my-mac`.
4. Put `"repo": "owner/name"` in `kit.json`. The sweep then tells Ops when the runner goes offline.

Keep these rules:
- **Checks only.** Anything that deploys, or holds a live key, stays on GitHub's machines. A change under review can run any code it likes on the runner.
- Give each job a time limit (`timeout-minutes`), and `persist-credentials: false` on every checkout.
- Pin container images by their digest, not only a tag.
- One runner does one job at a time, so checks wait in line. When the Mac sleeps they wait until it wakes. To go back, change `runs-on` to `ubuntu-latest`.
- Only System or Ops changes this, and the boss says yes first (rule 24.2).
