{% load static %}/*
 * Fazakkir service worker.
 *
 * Keeps the app shell available offline and feeds the in-app player from a
 * local cache for any recording — a whole video file or a whole MP3 — that
 * the user chose to "Save offline".
 */
const SHELL_CACHE = "fazakkir-shell-v14";
const MEDIA_CACHE = "fazakkir-media-v1";
const OFFLINE_URL = "{% url 'videos:offline' %}";

function asset(path) {
    return new URL(path, self.location.origin).href;
}

const SHELL_ASSETS = [
    "{% static 'css/variables.css' %}",
    "{% static 'css/base.css' %}",
    "{% static 'css/rtl.css' %}",
    "{% static 'css/navbar.css' %}",
    "{% static 'css/search.css' %}",
    "{% static 'css/messages.css' %}",
    "{% static 'css/buttons.css' %}",
    "{% static 'css/forms.css' %}",
    "{% static 'css/confirm.css' %}",
    "{% static 'css/videos.css' %}",
    "{% static 'css/install.css' %}",
    "{% static 'css/orators.css' %}",
    "{% static 'css/offline.css' %}",
    "{% static 'js/theme.js' %}",
    "{% static 'js/navbar.js' %}",
    "{% static 'js/confirm.js' %}",
    "{% static 'js/offline.js' %}",
    "{% static 'js/install-prompt.js' %}",
    "{% static 'js/notifications.js' %}",
    "{% static 'icons/icon.svg' %}",
    "{% static 'img/dmwm-logo-usa.jpg' %}",
    "{% static 'img/al-janna.jpg' %}",
    "{% static 'img/splash/mame-maodo.png' %}",
    "{% static 'img/splash/mame-babacar.png' %}",
    "{% static 'img/splash/seydi-ahmad-tidiany.png' %}",
    "{% static 'img/splash/cheikh-omar.png' %}",
].map(asset);

// The offline page is cached without cookies. It is a public shell, and a
// cookie-bearing request here would sign the visitor in as a second guest while
// the page they are looking at is still using the first one, rotating the CSRF
// cookie and making their next save fail.
function cacheOfflinePage() {
    return fetch(OFFLINE_URL, { credentials: "omit", cache: "reload" })
        .then((response) => {
            if (!response || !response.ok) return;
            return caches
                .open(SHELL_CACHE)
                .then((cache) => cache.put(OFFLINE_URL, response));
        })
        .catch(() => {
            // The rest of the app still works offline even without this page.
        });
}

self.addEventListener("install", (event) => {
    event.waitUntil(
        caches
            .open(SHELL_CACHE)
            .then((cache) => cache.addAll(SHELL_ASSETS))
            .then(cacheOfflinePage)
            .then(() => self.skipWaiting())
    );
});

self.addEventListener("activate", (event) => {
    event.waitUntil(
        caches
            .keys()
            .then((keys) =>
                Promise.all(
                    keys
                        .filter((key) => key !== SHELL_CACHE && key !== MEDIA_CACHE)
                        .map((key) => caches.delete(key))
                )
            )
            .then(() => self.clients.claim())
    );
});

/* A clicked message notification opens (or returns to) the conversation. */
self.addEventListener("notificationclick", (event) => {
    event.notification.close();
    const data = event.notification.data || {};
    let target;
    try {
        target = new URL(data.url || "/", self.location.origin).href;
    } catch (error) {
        target = self.location.origin + "/";
    }
    event.waitUntil(
        self.clients
            .matchAll({ type: "window", includeUncontrolled: true })
            .then((windows) => {
                const sameOrigin = windows.filter(
                    (client) => new URL(client.url).origin === self.location.origin
                );
                const exact = sameOrigin.find((client) => client.url === target);
                if (exact && "focus" in exact) return exact.focus();
                const available = sameOrigin.find(
                    (client) => "focus" in client && "navigate" in client
                );
                if (available) {
                    return available.focus().then(() => available.navigate(target));
                }
                return self.clients.openWindow(target);
            })
    );
});

self.addEventListener("fetch", (event) => {
    const request = event.request;
    if (request.method !== "GET") return;

    const url = new URL(request.url);

    // Media streamed through Django: serve saved files from the media cache.
    // A saved video (video-stream) and a saved MP3 (audio-stream) are both
    // stored complete under their canonical URL here; partial byte ranges
    // are sliced out of the cached body below, never stored.
    if (
        url.origin === self.location.origin &&
        /\/(audio-stream|video-stream)\/?$/.test(url.pathname)
    ) {
        event.respondWith(serveMedia(request));
        return;
    }

    // Page navigations: go to the network, fall back to the offline library.
    if (request.mode === "navigate") {
        event.respondWith(
            fetch(request).catch(() =>
                caches.match(OFFLINE_URL).then((cached) => cached || caches.match(request))
            )
        );
        return;
    }

    // Static assets: always fresh when online, cached when offline.
    if (url.origin === self.location.origin && url.pathname.indexOf("/static/") === 0) {
        event.respondWith(networkFirst(request));
        return;
    }

    // Thumbnails kept next to a saved recording: serve the stored copy when
    // there is one (it is what makes the offline cards show their pictures
    // without a connection); everything else goes straight to the network.
    if (request.destination === "image") {
        event.respondWith(serveSavedImage(request));
    }
});

// Serves a saved recording's thumbnail from the media cache when offline.
// Online, the stable /<id>/thumbnail/ address is fetched and its picture
// kept next to the recording for next time — best effort, since a
// cross-origin response without CORS can be displayed but not stored.
async function serveSavedImage(request) {
    const cache = await caches.open(MEDIA_CACHE);
    const cached = await cache.match(request.url, { ignoreSearch: true });
    if (cached) return cached;

    let response;
    try {
        response = await fetch(request.url, { mode: "cors" });
    } catch (e) {
        response = await fetch(request);
    }
    if (
        response &&
        response.ok &&
        /\/thumbnail\/?$/.test(new URL(request.url).pathname)
    ) {
        try {
            await cache.put(request.url, response.clone());
        } catch (e) {
            /* storing is best effort; the picture still shows online */
        }
    }
    return response;
}

async function serveMedia(request) {
    const cache = await caches.open(MEDIA_CACHE);
    const cached = await cache.match(request.url, { ignoreSearch: true });
    if (!cached) return fetch(request);
    return responseWithRange(request, cached);
}

/* The <audio> element asks for byte ranges; slice the cached body to match. */
async function responseWithRange(request, response) {
    const range = request.headers.get("range");
    if (!range) return response;

    const match = /^bytes=(\d+)-(\d*)$/.exec(range.trim());
    if (!match) return response;

    const buffer = await response.clone().arrayBuffer();
    const total = buffer.byteLength;
    const start = parseInt(match[1], 10);
    let end = match[2] ? parseInt(match[2], 10) : total - 1;

    if (isNaN(start) || start >= total) {
        return new Response(null, {
            status: 416,
            headers: { "Content-Range": "bytes */" + total },
        });
    }
    if (isNaN(end) || end >= total) end = total - 1;

    const slice = buffer.slice(start, end + 1);
    return new Response(slice, {
        status: 206,
        headers: {
            "Content-Type":
                response.headers.get("Content-Type") ||
                (request.url.indexOf("video-stream") !== -1
                    ? "video/mp4"
                    : "audio/mpeg"),
            "Content-Range": "bytes " + start + "-" + end + "/" + total,
            "Content-Length": String(slice.byteLength),
            "Accept-Ranges": "bytes",
        },
    });
}

async function networkFirst(request) {
    const cache = await caches.open(SHELL_CACHE);
    try {
        const response = await fetch(request);
        if (response && response.ok && response.type === "basic") {
            cache.put(request, response.clone());
        }
        return response;
    } catch (error) {
        const cached = await cache.match(request, { ignoreSearch: true });
        if (cached) return cached;
        throw error;
    }
}
