import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { check, readForm, reviewersFor } from './check_change.mjs';

const cfg = JSON.parse(readFileSync(new URL('../classes.json', import.meta.url), 'utf8'));
const form = (o = {}) => Object.entries({ class: 'fix', row: 'eng row 4', merge: "the boss's word", reviewers: 'none', '**Undo': '** revert it', ...o })
  .map(([k, v]) => (k.startsWith('**') ? `${k}:${v}` : `${k}: ${v}`)).join('\n');

test('a whole form on a plain file has no finding', () => assert.deepEqual(check(form(), ['src/a.ts'], cfg), []));
test('the empty template fills nothing in', () => {
  const f = readForm(readFileSync(new URL('../pull_request_template.md', import.meta.url), 'utf8'));
  assert.deepEqual([f.kind, f.row, f.merge, f.reviewers, f.measure, f.undo], [null, null, null, null, null, null]);
});
test('an unknown kind is named', () => assert.match(check(form({ class: 'misc' }), ['src/a.ts'], cfg)[0], /"misc" is not/));
test('docs can not carry code', () => assert.match(check(form({ class: 'docs' }), ['README.md', 'src/a.ts'], cfg)[0], /src\/a\.ts/));
test('a data rule needs the gated kind, its reviewers, and no merge on green', () => {
  const got = check(form({ class: 'words', merge: 'on green', reviewers: 'content' }), ['db.rules'], cfg).join(' ');
  assert.match(got, /"gated"/);
  assert.match(got, /on green/);
  assert.match(got, /eng, ops/);
});
test('a feature says how it is measured', () => assert.match(check(form({ class: 'feature' }), ['src/a.ts'], cfg).join(' '), /Measure/));
test('reviewers come from the files', () => assert.deepEqual(reviewersFor(['src/pages/Home.tsx', 'src/ui/x.css'], cfg), ['content', 'design']));
test('a missing description is a finding, not a crash', () => assert.ok(check(null, [], cfg).length >= 2));
