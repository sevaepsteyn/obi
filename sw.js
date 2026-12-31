// obi's service worker (feature 166): shows push notifications, and nothing else. It caches nothing.

self.addEventListener('push', (event) => {
  let note = {};
  try {
    note = event.data.json();
  } catch {
    /* an unreadable message still has to show something, or the browser revokes the permission */
  }
  event.waitUntil(self.registration.showNotification(note.title || 'obi', {
    body: note.body || 'Something changed: open obi.',
    tag: note.tag || 'obi', // one notification per incident: news replaces it
    renotify: true,
    icon: '/icon-192.png',
  }));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  event.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    if (open.length) return open[0].focus();
    return self.clients.openWindow('/?w=inc');
  })());
});
