// Headless run of the incident badge and alerts (164): one poll per payload.
//
// Usage: node incidents_headless.mjs <path-to-incidents.js> <on|off> <json array of payloads>
// Output (last line): [{badge, title, notes}], one per payload.
const [, , modulePath, alerts, payloads] = process.argv;

const listeners = {};
globalThis.window = {
  addEventListener: (type, fn) => { listeners[type] = fn; },
  removeEventListener() {}, dispatchEvent() {}, focus() {},
};
globalThis.document = { title: 'obi' };
Object.defineProperty(globalThis, 'localStorage', { value: { getItem: () => alerts } });
let notes = [];
globalThis.Notification = class {
  static permission = 'granted';
  constructor(title) { notes.push(title); }
};
const queue = JSON.parse(payloads);
const count = queue.length;
globalThis.fetch = async () => new Response(JSON.stringify(queue.shift()));

const { CHANGED, watchIncidents } = await import(modulePath);
const button = { addEventListener() {} };
const out = [];
watchIncidents({ button });
for (let i = 0; i < count; i += 1) {
  if (i) listeners[CHANGED]();
  await new Promise((resolve) => setTimeout(resolve, 10));
  out.push({ badge: button.textContent, title: document.title, notes });
  notes = [];
}
console.log(JSON.stringify(out));
process.exit(0);
