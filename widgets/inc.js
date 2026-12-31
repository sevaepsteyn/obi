// INC (feature 164) — the incident inbox via /api/incidents.json: what is down, what was, and what
// nobody has seen yet. Opening an incident marks it as seen, for everyone who uses this obi.

import { createBoard, formatDuration, labeledFields } from '../boards.js';
import { CHANGED, alertsLabel, alertsOn, markSeen, setAlerts, watchIncidents } from '../incidents.js';
import { createPanel, createStatusLine } from '../kit.js';
import { pushOff, pushOn, pushState } from '../push.js';

const time = (iso) => (iso ? `${iso.slice(5, 10)} ${iso.slice(11, 16)}` : '');

function lasted(incident) {
  const end = incident.ended ? Date.parse(incident.ended) : Date.now();
  return formatDuration(end - Date.parse(incident.began));
}

function lines(title, texts, className = '') {
  const wrap = document.createElement('div');
  wrap.className = 'wf-section';
  const heading = document.createElement('div');
  heading.className = 'wf-section-title';
  heading.textContent = title;
  wrap.appendChild(heading);
  for (const text of texts) {
    const line = document.createElement('div');
    line.className = `wf-text ${className}`;
    line.textContent = text;
    wrap.appendChild(line);
  }
  return wrap;
}

function report(incident, onUnseen) {
  const root = document.createElement('div');
  root.className = 'wf-report';
  root.appendChild(lines(incident.id, [incident.headline, ...incident.details]));
  root.appendChild(lines('News', [...incident.news].reverse().map(
    (n) => `${time(n.at)}  ${n.text}${n.new ? '  (new)' : ''}`)));
  root.appendChild(lines('Affected', incident.affected));
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'kit-btn';
  button.textContent = 'mark as new again';
  button.addEventListener('click', onUnseen);
  root.appendChild(button);
  return root;
}

export async function mount(host, ctx) {
  let incidents = [];
  const tools = document.createElement('div');
  tools.className = 'inc-tools';
  const all = document.createElement('button');
  const alerts = document.createElement('button');
  for (const button of [all, alerts]) {
    button.type = 'button';
    button.className = 'kit-btn';
    tools.appendChild(button);
  }
  all.textContent = 'mark all as seen';
  alerts.textContent = alertsLabel();
  alerts.title = 'sound and desktop notification in this browser, while obi is open in it';
  host.appendChild(tools);
  const warning = createStatusLine(host); // why the list may be incomplete
  const failure = createStatusLine(host);
  const panel = createPanel(host, ctx, { modal: true });

  async function mark(which, seen = true) {
    try {
      await markSeen(Object.fromEntries(which.map((i) => [i.id, i.last])), seen);
      failure.set(null);
    } catch (err) {
      failure.set(`not saved (${err.message}): it still counts as ${seen ? 'new' : 'seen'}`, 'warn');
    }
  }

  all.addEventListener('click', () => mark(incidents.filter((i) => i.new)));
  alerts.addEventListener('click', async () => {
    await setAlerts(!alertsOn());
    alerts.textContent = alertsLabel();
  });

  // 166: notifications that arrive with obi closed. The button exists only when this obi sends them.
  const push = document.createElement('button');
  push.type = 'button';
  push.className = 'kit-btn';
  let phone = null;
  async function showPush() {
    try {
      phone = await pushState();
    } catch {
      return; // unreachable or signed out: the board says so
    }
    push.textContent = phone.on ? 'push to this device: on' : 'push to this device: off';
    if (phone.offered) tools.appendChild(push);
  }
  push.addEventListener('click', async () => {
    push.disabled = true;
    try {
      await (phone.on ? pushOff() : pushOn(phone.key));
      failure.set(null);
    } catch (err) {
      failure.set(`push not changed: ${err.message}`, 'warn');
    }
    await showPush();
    push.disabled = false;
  });
  showPush();

  const board = createBoard(host, ctx, {
    source: { kind: 'api', url: '/api/incidents.json' },
    pollMs: 15 * 1000,
    none: 'no incidents in the last 30 days',
    columns: [
      { key: 'new', label: 'new', width: '5ch', color: () => 'kit-c-warn' },
      { key: 'since', label: 'since', width: '12ch' },
      { key: 'state', label: 'state', width: '7ch',
        color: (value) => (value === 'down' ? 'kit-c-down' : 'kit-c-ok') },
      { key: 'lasted', label: 'lasted', width: '9ch' },
      { key: 'what', label: 'what' },
      { key: 'id', label: 'id', width: '10ch' },
    ],
    rows: (payload) => {
      incidents = payload.incidents;
      warning.set(payload.warning, 'warn');
      all.disabled = !payload.new;
      return incidents.map((incident) => ({
        new: incident.new ? '●' : '',
        since: time(incident.began),
        state: incident.down ? 'down' : 'over',
        lasted: lasted(incident),
        what: [incident.headline, ...incident.details].join(' · '),
        id: incident.id,
        _incident: incident,
      }));
    },
    onRowClick: ({ _incident: incident }) => {
      if (!incident) return;
      panel.open({
        title: incident.headline,
        body: report(incident, async () => {
          panel.close();
          await mark([incident], false);
        }),
      });
      if (incident.new) mark([incident]);
    },
    contextFor: ({ row, columns }) => ({
      subject: `incident ${row.id}`,
      elementText: labeledFields(row, columns),
    }),
    counts: (payload) => `${incidents.filter((i) => i.down).length} open · ${payload.new} new`,
  });

  const refresh = () => board.refresh();
  window.addEventListener(CHANGED, refresh);
  // The workspace's bar already watches; on a page of its own this window has to.
  const watch = ctx.mode === 'fullscreen' ? watchIncidents() : null;

  return {
    unmount() {
      watch?.stop();
      window.removeEventListener(CHANGED, refresh);
      panel.destroy();
      board.unmount();
    },
  };
}
