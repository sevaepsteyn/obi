// New-incident badge and alerts (feature 164): what /api/incidents.json says nobody has seen yet.
//
// The bar's badge is always on. Sound and desktop notification are opt-in per browser, because a
// browser allows both only after a click. A page that has just loaded stays silent about what was
// already waiting: only news that arrives later alerts.

import { createPoller } from './kit.js';

const POLL_MS = 15 * 1000;
const ALERT_KEY = 'obi-web-incident-alerts';
export const CHANGED = 'obi-incidents-changed';

export function alertsOn() {
  try {
    return localStorage.getItem(ALERT_KEY) === 'on';
  } catch {
    return false;
  }
}

function storeAlerts(on) {
  try {
    if (on) localStorage.setItem(ALERT_KEY, 'on');
    else localStorage.removeItem(ALERT_KEY);
  } catch {
    /* storage denied: alerts stay off after a reload */
  }
}

let audio = null;
export async function beep() {
  try {
    audio ??= new AudioContext();
    if (audio.state === 'suspended') await audio.resume();
    for (const [at, hz] of [[0, 660], [0.18, 880]]) {
      const tone = audio.createOscillator();
      const level = audio.createGain();
      tone.frequency.value = hz;
      level.gain.setValueAtTime(0.2, audio.currentTime + at);
      level.gain.exponentialRampToValueAtTime(0.001, audio.currentTime + at + 0.16);
      tone.connect(level).connect(audio.destination);
      tone.start(audio.currentTime + at);
      tone.stop(audio.currentTime + at + 0.17);
    }
  } catch {
    /* no audio here: the badge still shows */
  }
}

function canNotify() {
  return typeof Notification !== 'undefined' && Notification.permission === 'granted';
}

// Called from a click, so the browser lets it ask and play. The beep is the test.
export async function setAlerts(on) {
  storeAlerts(on);
  if (!on) return;
  const sounded = beep();
  if (typeof Notification !== 'undefined' && Notification.permission === 'default') {
    await Notification.requestPermission();
  }
  await sounded;
}

export function alertsLabel() {
  if (!alertsOn()) return 'alerts: off';
  return canNotify() ? 'alerts: on' : 'alerts: sound only';
}

// The incidents with unseen news that arrived after `since`, and what each one's latest news says.
export function arrivals(payload, since) {
  return (payload.incidents ?? []).flatMap((incident) => {
    const fresh = incident.news.filter((n) => n.new && n.id > since);
    if (!fresh.length) return [];
    const last = fresh[fresh.length - 1].text;
    return [{ id: incident.id, title: incident.headline, text: last === 'Reported' ? incident.details[0] ?? '' : last }];
  });
}

export function badgeLabel(payload) {
  if (payload.new) return `▲ ${payload.new} new`;
  const down = (payload.incidents ?? []).filter((i) => i.down).length;
  return down ? `▲ ${down} open` : '';
}

export async function markSeen(incidents, seen = true) {
  const response = await fetch('/api/incidents-seen', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ incidents, seen }),
  });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  window.dispatchEvent(new Event(CHANGED));
}

// Poll, show the count in `button` (when there is one) and in the page title, alert on arrivals.
export function watchIncidents({ button = null, onOpen = null } = {}) {
  let known = null; // the newest news this page has already accounted for
  const title = document.title;

  function alertOn(fresh) {
    beep();
    if (!canNotify()) return;
    for (const { id, title: heading, text } of fresh.slice(0, 3)) {
      try {
        const note = new Notification(heading, { body: text, tag: id }); // one per incident
        note.onclick = () => {
          window.focus();
          onOpen?.();
          note.close();
        };
      } catch {
        return; // Android allows these only from a service worker
      }
    }
  }

  const poller = createPoller(async () => {
    let payload;
    try {
      const response = await fetch('/api/incidents.json', { cache: 'no-store' });
      if (!response.ok) return;
      payload = await response.json();
    } catch {
      return; // the bar's own probe says when the server is unreachable
    }
    if (button) {
      button.textContent = badgeLabel(payload);
      button.hidden = !button.textContent;
      button.className = payload.new ? 'new' : '';
    }
    document.title = payload.new ? `(${payload.new}) ${title}` : title;
    const fresh = known === null ? [] : arrivals(payload, known);
    known = Math.max(known ?? 0, payload.newest);
    if (fresh.length && alertsOn()) alertOn(fresh);
  }, POLL_MS);

  const poke = () => poller.poke();
  window.addEventListener(CHANGED, poke);
  button?.addEventListener('click', () => onOpen?.());
  return {
    stop() {
      poller.stop();
      window.removeEventListener(CHANGED, poke);
      document.title = title;
    },
  };
}
