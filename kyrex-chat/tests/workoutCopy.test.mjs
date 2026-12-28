import assert from 'node:assert/strict';
import { workoutCopy } from '../src/lib/workoutCopy.js';

const days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
const titles = ['UPPER BODY LADDERS', 'PUSH/PULL', 'MUSCULAR ENDURANCE TRAINING',
  'ROCKIN’ NYE FULL BODY SPECIAL', 'NEW YEAR, NEW GOALS, NEW YOU', 'METABOLIC MAYHEM'];
const raw = ['#L6Workout', '', '🏋️ Level 6 — Workout Week', ...days.flatMap((day, i) => [
  day + ' ' + new Date(Date.UTC(2026, 11, 28 + i)).toISOString().slice(0, 10) + ' — 8:30 AM · ' + titles[i],
  'Trainer: Coach ' + i,
])].join('\n');
const result = workoutCopy(raw);
assert.equal(result, `🏋️ Level 6 · Dec 28 – Jan 2 · 8:30 AM

Mon, Dec 28 · Coach 0
Upper Body Ladders

Tue, Dec 29 · Coach 1
Push/Pull

Wed, Dec 30 · Coach 2
Muscular Endurance Training

Thu, Dec 31 · Coach 3
Rockin’ NYE Full Body Special

Fri, Jan 1 · Coach 4
New Year, New Goals, New You

Sat, Jan 2 · Coach 5
Metabolic Mayhem

#L6Workout`);
assert.equal(workoutCopy(raw.replaceAll('\n', '\r\n')), result);
assert.equal(workoutCopy(result), result);
const special = workoutCopy(raw.replace('8:30 AM · UPPER', '8:30 AM only · UPPER'));
assert.equal(special.split('\n')[0], '🏋️ Level 6 · Dec 28 – Jan 2');
assert.equal(special.match(/8:30 AM/g).length, 6);
assert.ok(special.includes('8:30 AM only · UPPER BODY LADDERS'));
for (const input of [raw.replace('12-29', '12-30'), raw.replace('12-29', '99-99'),
    raw.replace('Trainer:', 'Warning:'), raw + '\nConflict', 'Other message',
    raw.replace('#L6Workout', 'Level 6 — Incomplete workout preview')]) {
  assert.equal(workoutCopy(input), input);
}
export { raw, result };
