// Signing this browser up for push notifications (feature 166): they arrive with obi closed.

const bytes = (text) => Uint8Array.from(
  atob(text.replace(/-/g, '+').replace(/_/g, '/')), (c) => c.charCodeAt(0));

export function deviceLabel(agent = navigator.userAgent) {
  const device = ['iPhone', 'iPad', 'Android', 'Macintosh', 'Windows', 'Linux']
    .find((name) => agent.includes(name)) ?? 'device';
  const browser = [['Edg/', 'Edge'], ['Firefox/', 'Firefox'], ['Chrome/', 'Chrome'], ['Safari/', 'Safari']]
    .find(([mark]) => agent.includes(mark))?.[1];
  return [device.replace('Macintosh', 'Mac'), browser].filter(Boolean).join(', ');
}

async function subscription() {
  const worker = await navigator.serviceWorker?.getRegistration('/');
  return (await worker?.pushManager?.getSubscription()) ?? null;
}

// { offered, on }: does this obi send push at all, and does this browser get it?
export async function pushState() {
  const response = await fetch('/api/push.json', { cache: 'no-store' });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const { enabled, key } = await response.json();
  return { offered: enabled, key, on: enabled && Boolean(await subscription()) };
}

async function tell(sub, on) {
  const response = await fetch('/api/push', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ subscription: sub.toJSON(), label: deviceLabel(), on }),
  });
  if (!response.ok) throw new Error((await response.json()).error ?? `HTTP ${response.status}`);
}

// Call from a click: the browser asks for permission. Throws with words for the operator.
export async function pushOn(key) {
  if (!('serviceWorker' in navigator)) throw new Error('this browser cannot get notifications from this address');
  if (!('PushManager' in window)) {
    throw new Error(/iPhone|iPad/.test(navigator.userAgent)
      ? 'on an iPhone, first use Share, then Add to Home Screen, and open obi from there'
      : 'this browser has no push notifications');
  }
  if (await Notification.requestPermission() !== 'granted') {
    throw new Error("notifications are blocked: allow them in the browser's settings for this site");
  }
  let worker;
  try {
    worker = await navigator.serviceWorker.register('/sw.js');
    await navigator.serviceWorker.ready;
  } catch {
    throw new Error('the browser refused: push needs an address whose certificate it trusts');
  }
  const wanted = { userVisibleOnly: true, applicationServerKey: bytes(key) };
  let sub;
  try {
    sub = await worker.pushManager.subscribe(wanted);
  } catch (err) {
    if (err.name !== 'InvalidStateError') throw err;
    await (await worker.pushManager.getSubscription())?.unsubscribe(); // made for an older key
    sub = await worker.pushManager.subscribe(wanted);
  }
  await tell(sub, true);
}

export async function pushOff() {
  const sub = await subscription();
  if (!sub) return;
  await tell(sub, false);
  await sub.unsubscribe();
}
