import React, { memo, useId } from 'react';

// Fixed curves move on the compositor. Audio updates scale the whole ribbon,
// independent of the message reveal loop and the microphone sample rate.
const Ribbon = memo(function Ribbon({ quiet }) {
  const id = useId().replace(/:/g, '');
  const gradient = part => 'url(#' + id + part + ')';
  const groups = quiet ? [[60, -78, 26, -18]] : [[112, -76, 65, -124], [-80, 84, -30, 105], [56, -112, 20, 64]];
  return <svg viewBox="0 0 420 180" preserveAspectRatio="none" focusable="false">
    <defs>
      <linearGradient id={id + 'ink'}>
        <stop stopColor="#006fff" stopOpacity="0" />
        <stop offset=".2" stopColor="#138aff" />
        <stop offset=".49" stopColor="#08e5ff" />
        <stop offset=".72" stopColor="#1680ff" />
        <stop offset="1" stopColor="#1450ff" stopOpacity="0" />
      </linearGradient>
      <filter id={id + 'blur'} x="-20%" y="-90%" width="140%" height="280%"><feGaussianBlur stdDeviation="6" /></filter>
    </defs>
    {groups.map(([a,b,c,d], index) => {
      const line = f => {
        const left = a + (c-a)*f, right = b + (d-b)*f;
        return quiet
          ? 'M-20 90 C85 ' + (90+left) + ' 114 ' + (90+left) + ' 211 90 S342 ' + (90+right) + ' 440 90'
          : 'M-20 90 C48 90 60 ' + (90+left) + ' 136 90 S213 ' + (90+right) + ' 282 90 S360 ' + (90+left*.4) + ' 440 90';
      };
      return <g key={index} className="wave-thread" fill="none" stroke={gradient('ink')}>
        <path d={line(0)} filter={gradient('blur')} strokeWidth={quiet ? 5 : 9} opacity=".48" />
        {Array.from({ length: 23 }, (_, i) => <path key={i} d={line(i/22)}
          strokeWidth={i ? .65 : 1.6} opacity={i ? .06 + .28 * (1-i/22) : 1} />)}
      </g>;
    })}
  </svg>;
});

export default function Wave({ quiet = false, level = 0, phase }) {
  const scale = ['recording', 'listening', 'followup'].includes(phase)
    ? .58 + Math.min(1, level/35) * .62 : 1;
  return <div className={quiet ? 'kyrex-wave quiet' : 'kyrex-wave'} aria-hidden="true" data-phase={phase}>
    <div style={{ transform: 'scaleY(' + scale + ')' }}><Ribbon quiet={quiet} /></div>
  </div>;
}
