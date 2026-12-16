// Reads a change's description and its list of files, and says what doesn't fit.
//
//   node check_change.mjs <file with one changed path per line>     checks the description in $GITHUB_EVENT_PATH
//   node check_change.mjs --who <file with one changed path per line>     only names the reviewers
//
// It warns and exits 0, unless CHANGE_CHECK_REQUIRED is 'true'. The description is read from the event file, never
// from a ${{ }} in the workflow, so nothing typed into it can run as a command. Node only; nothing to install.
import { appendFileSync, readFileSync } from 'node:fs';
import { dirname, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const CLASSES = join(dirname(fileURLToPath(import.meta.url)), '..', 'classes.json');
const hit = (path, patterns = []) => patterns.some((p) => new RegExp(p).test(path));

export function readForm(text) {
  const body = (text ?? '').replace(/<!--[\s\S]*?-->/g, '');
  const line = (key) => {
    const m = body.match(new RegExp(`^[ \\t]*\\**${key}:\\**[ \\t]*(.*?)[ \\t]*$`, 'im'));
    return m && m[1] && !/^<[^>]*>/.test(m[1]) ? m[1] : null;
  };
  const names = line('reviewers');
  return {
    kind: line('class')?.split(/[\s(,;]/)[0] ?? null,
    row: line('row'),
    merge: line('merge'),
    reviewers: names === null ? null : /^none\b/i.test(names) ? [] : names.toLowerCase().split(/[,&]|\band\b/).map((x) => x.trim()).filter(Boolean),
    measure: line('measure'),
    undo: line('undo'),
  };
}

export function reviewersFor(files, cfg, kind) {
  const who = new Set(cfg.classes[kind]?.reviewers ?? []);
  if (cfg.classes[kind]?.only) return [...who];
  for (const r of cfg.reviewers_by_path) if (files.some((f) => hit(f, r.paths))) r.reviewers.forEach((x) => who.add(x));
  return [...who].sort();
}

export function check(text, files, cfg) {
  const form = readForm(text);
  const out = [];
  const c = cfg.classes[form.kind];
  if (!form.kind) out.push('No "class:" line. Name the kind of change; the list is in .github/classes.json.');
  else if (!c) out.push(`"${form.kind}" is not a kind of change in classes.json. Use one of: ${Object.keys(cfg.classes).join(', ')}.`);
  if (!form.row) out.push('No "row:" line. Name the row this came from, such as "eng row 12".');
  const guarded = files.filter((f) => hit(f, cfg.protected));
  if (c) {
    const stray = c.only ? files.filter((f) => !hit(f, c.only)) : [];
    if (stray.length) out.push(`A "${form.kind}" change can't hold these files: ${stray.slice(0, 5).join(', ')}.`);
    if (guarded.length && form.kind !== 'gated') out.push(`These files need the kind "gated" and the boss's typed word: ${guarded.slice(0, 5).join(', ')}.`);
    if (/^on green\b/i.test(form.merge ?? '') && (!c.merge_on_green || guarded.length)) out.push('This change can\'t say "merge: on green".');
    if (form.kind === 'feature' && !form.measure) out.push('No "Measure:" line. Say what is counted and when it is read, or none and why.');
    if (!c.only && !form.undo) out.push('No "Undo:" line. Say how to take this back.');
    const missing = reviewersFor(files, cfg, form.kind).filter((r) => !(form.reviewers ?? []).includes(r));
    if (missing.length) out.push(`Name these reviewers too: ${missing.join(', ')}.`);
  }
  return out;
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) {
  const who = process.argv[2] === '--who';
  const files = readFileSync(process.argv[who ? 3 : 2], 'utf8').split('\n').map((x) => x.trim()).filter(Boolean);
  const cfg = JSON.parse(readFileSync(CLASSES, 'utf8'));
  if (who) {
    console.log(reviewersFor(files, cfg).join(', ') || 'none');
  } else {
    const event = JSON.parse(readFileSync(process.env.GITHUB_EVENT_PATH, 'utf8'));
    const found = check(event.pull_request?.body, files, cfg);
    for (const f of found) console.log(`::warning::${f}`);
    const text = found.length ? found.map((f) => `- ${f}`).join('\n') : 'The description fits the change.';
    if (process.env.GITHUB_STEP_SUMMARY) appendFileSync(process.env.GITHUB_STEP_SUMMARY, `${text}\n`);
    else console.log(text);
    process.exitCode = found.length && process.env.CHANGE_CHECK_REQUIRED === 'true' ? 1 : 0;
  }
}
