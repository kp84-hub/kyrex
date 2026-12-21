import React from 'react';

// Older answers sometimes put a whole shortlist into one sentence. Only
// reflow a complete run of named places with numbered addresses and times.
// Keep Markdown links and other inline elements intact in the trailing notes.
function shortlist(text) {
  if (!text || text.length > 12000 || !text.includes('(')) return null;
  const start = text.indexOf(': ');
  if (start < 1 || start > 300) return null;
  const places = [];
  let rest = text.slice(start + 2);
  while (rest) {
    const item = /^([^(),;\n]{1,100}) \((\d[^()\n]{1,350})\)/u.exec(rest);
    if (!item) return null;
    const [, name, details] = item;
    const time = /,\s*((?:~|≈|about\s+)?\d{1,3}(?:\s*[–-]\s*\d{1,3})?\s*min(?:ute)?s?\b(?:\s+walk)?)(?=\s*[,—–]|$)/i.exec(details);
    if (!time) return null;
    places.push({
      name, address: details.slice(0, time.index), duration: time[1],
      note: details.slice(time.index + time[0].length).replace(/^\s*[,—–]\s*/, ''),
    });
    rest = rest.slice(item[0].length);
    if (!rest || /^\.(?:\s|$)/.test(rest)) break;
    const separator = /^(?:,\s+(?:and\s+)?|\s+and\s+|;\s+)/i.exec(rest);
    if (!separator) return null;
    rest = rest.slice(separator[0].length);
    if (!rest) return null;
  }
  if (places.length < 2) return null;
  return { intro: text.slice(0, start + 1), places, tail: rest.replace(/^\.\s*/, '') };
}

export default function PlaceParagraph({ node, children, ...props }) {
  const [first, ...more] = React.Children.toArray(children);
  const result = typeof first === 'string' && shortlist(first);
  if (!result) return <p {...props}>{children}</p>;
  return (
    <>
      <p>{result.intro}</p>
      <ul className="place-list" role="list">
        {result.places.map(({ name, address, duration, note }, index) => (
          <li key={index}>
            <div className="place-title"><strong>{name}</strong> <span>{duration}</span></div>
            <div className="place-address">{address}</div>
            {note && <div>{note}</div>}
          </li>
        ))}
      </ul>
      {(result.tail || more.length > 0) && <p className="place-notes">{result.tail}{more}</p>}
    </>
  );
}
