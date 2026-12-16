# Parts for your app's own repo

These don't run in the kit. Copy the `.github` folder here into your app's repo, then change `classes.json` to match its folders.

- `pull_request_template.md`: the form a team fills in to describe a change.
- `classes.json`: the kinds of change, which files fit each kind, and which teams review it.
- `scripts/check_change.mjs`: reads the form and the changed files, says what doesn't fit, and names the reviewers.
- `workflows/change-check.yml`: runs that script on each change. It only warns until you set `CHANGE_CHECK_REQUIRED` to `'true'`.

Try it in your app's folder before you push:
```
(git diff --name-only main; git ls-files --others --exclude-standard) > /tmp/files.txt
node .github/scripts/check_change.mjs --who /tmp/files.txt
node --test .github/scripts/check_change.test.mjs
```
