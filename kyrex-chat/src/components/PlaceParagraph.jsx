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
      <Places places={result.places} />
      {(result.tail || more.length > 0) && <p className="place-notes">{result.tail}{more}</p>}
    </>
  );
}

function Places({ places, tag: List = 'ul', ...props }) {
  return (
    <List {...props} className="place-list" role="list">
      {places.map(({ name, address, duration, note }, index) => (
        <li key={index}>
          <div className="place-title"><strong>{name}</strong> <span>{duration}</span></div>
          <div className="place-address">{address}</div>
          {note && <div>{note}</div>}
        </li>
      ))}
    </List>
  );
}

const durationPattern = /(?:~|≈|(?:roughly|about|around|approximately)\s+(?:an?\s+)?)?\d{1,3}(?:\s*[–-]\s*\d{1,3})?[\s-]*min(?:ute)?s?\b(?:\s+walk)?/i;
const clean = value => value.replace(/^[\s—–,:·-]+/, '').trim();
const meaningful = children => React.Children.toArray(children)
  .filter(child => typeof child !== 'string' || child.trim());

function placeItem(item) {
  if (item.type !== 'li' || item.props.className) return null;
  let parts = meaningful(item.props.children);
  if (parts.length === 1 && parts[0].type === PlaceParagraph) {
    parts = meaningful(parts[0].props.children);
  }
  const [title, ...details] = parts;
  if (title?.type !== 'strong' || typeof details[0] !== 'string') return null;
  const text = details.shift();
  const match = durationPattern.exec(text);
  if (!match) return null;
  let address = clean(text.slice(0, match.index)).replace(/[,·—–]\s*$/, '');
  let tail = text.slice(match.index + match[0].length);
  // Also support the coordinator's time-first format with a hard line break.
  if (!address && !tail.trim() && details[0]?.type === 'br' && typeof details[1] === 'string') {
    details.shift();
    const line = details.shift().trim();
    const split = line.search(/(?:\s+[—–·]\s+|\.\s+|,\s+)/);
    address = split < 0 ? line : line.slice(0, split);
    tail = split < 0 ? '' : line.slice(split);
  }
  if (!/^\d/.test(address) || address.length > 200 || (tail && !/^[\s.,—–·]/.test(tail))) return null;
  const time = match[0].replace(/^(roughly|about|around|approximately)\s+(?:an?\s+)?/i, '~')
    .replace(/[\s-]*min(?:ute)?s?(?:\s+walk)?$/i, ' min');
  const source = tail.endsWith('(') && details.length === 2
    && details[0]?.props?.href && details[1] === ')';
  const description = clean((source ? tail.slice(0, -1) : tail).replace(/^\.\s*/, ''));
  return { name: title.props.children, address, duration: time,
    note: <>{description}{source ? <div className="place-source">{details[0]}</div>
      : <>{description && details.length ? ' ' : ''}{details}</>}</> };
}

export function PlaceList({ node, children, ...props }) {
  const List = node.tagName;
  const places = meaningful(children).map(placeItem);
  if (places.length < 2 || !places.every(Boolean) || props.className) {
    return <List {...props}>{children}</List>;
  }
  return <Places {...props} tag={List} places={places} />;
}
