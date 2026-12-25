// sw.js: minimal service worker. Chrome needs one to offer "Install app",
// which is what puts Pi Slicer in Android's Share sheet. It caches nothing:
// slicing needs the Pi anyway, so every request goes straight to the network.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));
self.addEventListener("fetch", () => {});
