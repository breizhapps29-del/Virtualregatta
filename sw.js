// Routage Jules Verne : la page est toujours rechargée depuis le réseau quand il est là,
// et la dernière version enregistrée sert de secours sans réseau. La météo n'est jamais mise en cache ici.
const CACHE = 'routage-jv-v1', SHARE = 'routage-share';
self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(['./', 'index.html', 'manifest.webmanifest', 'icon-192.png', 'icon-512.png'])).catch(() => {}));
  self.skipWaiting();
});
self.addEventListener('activate', e => {
  e.waitUntil(caches.keys().then(ks => Promise.all(ks.filter(k => k !== CACHE && k !== SHARE).map(k => caches.delete(k)))).then(() => self.clients.claim()));
});
// Capture partagée depuis Android (menu Partager → Routage VR) : on garde les images, puis on ouvre l'appli qui les lit.
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'POST' || !url.pathname.endsWith('/share-target')) return;
  e.respondWith((async () => {
    try {
      const fd = await e.request.formData(), files = fd.getAll('shots').filter(f => f && f.size);
      const c = await caches.open(SHARE); for (const k of await c.keys()) await c.delete(k);
      let i = 0;
      for (const f of files) await c.put(new Request('./shared/' + (i++)), new Response(f, { headers: { 'content-type': f.type || 'image/png', 'x-name': encodeURIComponent(f.name || 'capture.png'), 'x-lm': String(f.lastModified || Date.now()) } }));
    } catch (err) {}
    return Response.redirect(new URL('./?share=1', self.registration.scope).href, 303);
  })());
});
self.addEventListener('fetch', e => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== 'GET' || url.origin !== self.location.origin) return;
  e.respondWith(fetch(req, { cache: 'no-store' }).then(res => {
    if (res.ok) { const copy = res.clone(); caches.open(CACHE).then(c => c.put(req, copy)); }
    return res;
  }).catch(() => caches.match(req).then(r => r || caches.match('index.html'))));
});
