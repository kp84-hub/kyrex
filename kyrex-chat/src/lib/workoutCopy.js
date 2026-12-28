const dateLabel = new Intl.DateTimeFormat('en-US', {
  month: 'short', day: 'numeric', timeZone: 'UTC',
});
const days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];

function titleCase(text) {
  if (/[a-z]/.test(text)) return text;
  return text.replace(/[A-Z]+(?:['’][A-Z]+)?/g, word =>
    /^(?:NYE|NYD|HIIT|AMRAP|EMOM|TRX|KB|DB|BB|WOD|RPE|PR|RX|AM|PM|FT|USA|HYROX|II|III|IV)$/.test(word)
      ? word : word[0] + word.slice(1).toLowerCase());
}

// Only change manual handoffs. The reviewed send payload stays byte-for-byte intact.
export function workoutCopy(text) {
  if (!text?.startsWith('#L6Workout')) return text;
  const lines = text.trimEnd().split(/\r?\n/);
  if (lines.length !== 15 || lines[0] !== '#L6Workout' || lines[1] ||
      lines[2] !== '🏋️ Level 6 — Workout Week') return text;

  const rows = [];
  for (const [i, weekday] of days.entries()) {
    const match = lines[3 + i * 2].match(/^(\w+) (\d{4}-\d\d-\d\d) — (.+)$/);
    const trainer = lines[4 + i * 2].match(/^Trainer: (.+)$/);
    if (!match || match[1] !== weekday || !trainer) return text;
    const date = new Date(match[2] + 'T00:00:00Z');
    if (date.getUTCDay() !== i + 1 || date.toISOString().slice(0, 10) !== match[2] ||
        (i && date - rows[i - 1].date !== 86400000)) return text;
    rows.push({ date, day: weekday.slice(0, 3), label: dateLabel.format(date),
      details: match[3], trainer: trainer[1] });
  }

  const slot = '8:30 AM · ';
  const shared = rows.every(row => row.details.startsWith(slot));
  const header = '🏋️ Level 6 · ' + rows[0].label + ' – ' + rows[5].label +
    (shared ? ' · 8:30 AM' : '');
  const blocks = rows.map(({ day, label, details, trainer }) => {
    const workout = shared ? details.slice(slot.length) : details;
    const [title, ...notes] = workout.split(' · ');
    return day + ', ' + label + ' · ' + trainer + '\n' + [titleCase(title), ...notes].join(' · ');
  });
  return [header, ...blocks, '#L6Workout'].join('\n\n');
}
