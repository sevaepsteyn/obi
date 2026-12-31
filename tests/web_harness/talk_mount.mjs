// Headless mount of the CHAT widget (161): which inputs are usable for a given /voice.json, and
// whether a typed question reaches POST /api/turn. The DOM is a stub just wide enough for talk.js.
//
// Usage: node talk_mount.mjs <path-to-talk.js> <voice.json body | http-401>
// Output (last line): {typing, mic, posted, unavailable}.
const [, , modulePath, voiceJson] = process.argv;

function element() {
  const found = new Map();
  const listeners = {};
  const el = {
    children: [], listeners, className: '', textContent: '', innerHTML: '', value: '', title: '',
    placeholder: '', disabled: false, hidden: false, style: {}, dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains: () => false },
    appendChild(child) { el.children.push(child); return child; },
    insertBefore(child) { el.children.push(child); return child; },
    replaceChildren() { el.children = []; },
    querySelector(selector) {
      if (!found.has(selector)) found.set(selector, element());
      return found.get(selector);
    },
    addEventListener(type, fn) { listeners[type] = fn; },
    removeEventListener() {}, setAttribute() {}, setPointerCapture() {}, focus() {}, remove() {},
  };
  return el;
}

globalThis.document = Object.assign(element(), { createElement: () => element() });
globalThis.window = globalThis;

const posted = [];
globalThis.fetch = async (url, options) => {
  if (url === '/voice.json') {
    return voiceJson === 'http-401'
      ? new Response('{"error": "sign in required"}', { status: 401 })
      : new Response(voiceJson);
  }
  posted.push(options.body.get('text'));
  return new Response('{"event": "answer", "text": "yes"}\n');
};

const module = await import(modulePath);
const host = element();
const mount = module.mount ?? module.default?.mount ?? module.default;
await mount(host, { params: {}, setName() {}, autofocus: false });

const ask = host.querySelector('.talk-ask');
ask.value = 'is north-gw up?';
ask.listeners.keydown?.({ key: 'Enter' });
await new Promise((resolve) => setTimeout(resolve, 20));

const log = host.querySelector('.talk-log');
console.log(JSON.stringify({
  typing: !ask.disabled,
  mic: !host.querySelector('.talk-mic').disabled,
  posted,
  unavailable: log.children.filter((c) => c.className === 'talk-unavailable').length,
}));
process.exit(0);
