/*
 * Offline support helpers.
 *
 * - Registers the service worker so the app shell loads without a connection.
 * - Wires the "Save offline" button on a video page to the browser cache.
 * - Renders the saved-audio library on the /offline/ page and drives its
 *   shared audio player.
 *
 * The library intentionally keeps using the same localStorage key and media
 * cache as before, so downloads saved by older versions keep working.
 */
(function () {
    "use strict";

    var MEDIA_CACHE = "fazakkir-media-v1";
    var STORE_KEY = "fazakkir-offline";
    var PROGRESS_KEY = "fazakkir-offline-progress";
    var PREFS_KEY = "fazakkir-offline-prefs";

    var RATES = [0.75, 1, 1.25, 1.5, 2];
    var SORTS = ["recent", "oldest", "title", "duration"];

    var ICONS = {
        play:
            '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" focusable="false">' +
            '<path d="M8 5.14v13.72c0 .9 1 1.45 1.75.97l10.5-6.86a1.14 1.14 0 0 0 0-1.94L9.75 4.17A1.14 1.14 0 0 0 8 5.14Z"/>' +
            "</svg>",
        pause:
            '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true" focusable="false">' +
            '<path d="M7 5h4v14H7zM13 5h4v14h-4z"/>' +
            "</svg>",
        volume:
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" ' +
            'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
            '<path d="M11 5 6.5 9H3v6h3.5L11 19V5Z"/>' +
            '<path d="M15.5 8.5a5 5 0 0 1 0 7"/>' +
            '<path d="M18 5.5a9 9 0 0 1 0 13"/>' +
            "</svg>",
        muted:
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" ' +
            'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
            '<path d="M11 5 6.5 9H3v6h3.5L11 19V5Z"/>' +
            '<path d="m16 9 5 5m0-5-5 5"/>' +
            "</svg>",
        headphones:
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" ' +
            'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true" focusable="false">' +
            '<path d="M4 13v-1a8 8 0 0 1 16 0v1"/>' +
            '<rect x="3.5" y="13" width="4.5" height="8" rx="2.2"/>' +
            '<rect x="16" y="13" width="4.5" height="8" rx="2.2"/>' +
            "</svg>",
        search:
            '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" ' +
            'stroke-linecap="round" aria-hidden="true" focusable="false">' +
            '<circle cx="11" cy="11" r="7"/>' +
            '<path d="m20 20-3.5-3.5"/>' +
            "</svg>",
    };

    var STRING_DEFAULTS = {
        empty: "You have not saved any audio yet.",
        emptyTitle: "Nothing saved yet",
        emptyAction: "Browse videos",
        browseUrl: "/",
        noResultsTitle: "No matches",
        noResults: "No saved audio matches your search.",
        clearSearch: "Clear search",
        remove: "Remove download",
        removeTitle: "Remove this download?",
        removeMessage:
            "The saved audio will be deleted from this device. You can download it again later.",
        removeAll: "Remove all",
        removeAllTitle: "Remove all downloads?",
        removeAllMessage:
            "Every saved audio file will be deleted from this device. You can download them again later.",
        play: "Play",
        pause: "Pause",
        playing: "Playing",
        paused: "Paused",
        of: "of",
        saved: "Saved",
        titleFallback: "Audio",
        statusOnline: "Saved offline",
        statusOffline: "Offline",
        removed: "Download removed from this device.",
        cleared: "All offline downloads have been removed.",
        clearError: "Could not remove the download. Try again.",
        playError:
            "This download could not be played. It may have been removed from this device.",
        mute: "Mute",
        unmute: "Unmute",
        kindVideo: "Video",
        kindAudio: "Audio",
        repeat: "Repeat",
        repeatStart: "Set repeat start",
        repeatEnd: "Set repeat end",
        repeatClear: "Clear A-B repeat",
    };

    /* --- Small helpers ------------------------------------------------------ */

    function hasOwn(object, key) {
        return Object.prototype.hasOwnProperty.call(object, key);
    }

    function readJSON(key, fallback) {
        try {
            var raw = localStorage.getItem(key);
            if (!raw) return fallback;
            var value = JSON.parse(raw);
            return value === null || value === undefined ? fallback : value;
        } catch (e) {
            return fallback;
        }
    }

    function writeJSON(key, value) {
        try {
            localStorage.setItem(key, JSON.stringify(value));
        } catch (e) {
            /* storage unavailable */
        }
    }

    function readStore() {
        var list = readJSON(STORE_KEY, []);
        return Array.isArray(list) ? list : [];
    }

    function writeStore(list) {
        writeJSON(STORE_KEY, list);
    }

    function upsert(entry) {
        var list = readStore().filter(function (item) {
            return item.url !== entry.url;
        });
        list.unshift(entry);
        writeStore(list);
    }

    function remove(url) {
        writeStore(
            readStore().filter(function (item) {
                return item.url !== url;
            })
        );
    }

    function readProgress() {
        var map = readJSON(PROGRESS_KEY, {});
        return map && typeof map === "object" && !Array.isArray(map) ? map : {};
    }

    function getProgress(url) {
        var seconds = Number(readProgress()[url]);
        return isFinite(seconds) && seconds > 0 ? seconds : 0;
    }

    function setProgress(url, seconds) {
        if (!url || !isFinite(seconds) || seconds <= 0) return;
        var map = readProgress();
        map[url] = seconds;
        writeJSON(PROGRESS_KEY, map);
    }

    function removeProgress(url) {
        var map = readProgress();
        if (!hasOwn(map, url)) return;
        delete map[url];
        writeJSON(PROGRESS_KEY, map);
    }

    function readPrefs() {
        var stored = readJSON(PREFS_KEY, {});
        if (!stored || typeof stored !== "object") stored = {};

        var rate = Number(stored.rate);
        if (RATES.indexOf(rate) === -1) rate = 1;

        var volume = Number(stored.volume);
        if (!isFinite(volume)) volume = 1;
        volume = Math.max(0, Math.min(1, volume));

        var sort = SORTS.indexOf(stored.sort) === -1 ? "recent" : stored.sort;

        return {
            rate: rate,
            volume: volume,
            muted: Boolean(stored.muted),
            sort: sort,
            loop: Boolean(stored.loop),
        };
    }

    function writePrefs(prefs) {
        writeJSON(PREFS_KEY, prefs);
    }

    function mediaCache() {
        if (!("caches" in window)) return Promise.resolve(null);
        return caches.open(MEDIA_CACHE);
    }

    function isSaved(url) {
        return mediaCache().then(function (cache) {
            if (!cache) return false;
            return cache.match(url, { ignoreSearch: true }).then(Boolean);
        });
    }

    function itemKind(item) {
        if (item && item.kind === "video") return "video";
        if (item && item.kind === "audio") return "audio";
        var url = item && item.url ? String(item.url) : "";
        return url.indexOf("/video-stream/") !== -1 ? "video" : "audio";
    }

    // The stable same-origin thumbnail address for a saved entry. Entries
    // saved before thumbnails were stored have none, but their stream URL
    // still carries the recording id it can be derived from — on desktop
    // and mobile alike — instead of relying on a signed link that expires.
    function thumbUrlFor(item) {
        if (item && item.thumb) return item.thumb;
        var url = item && item.url ? String(item.url) : "";
        var match = /\/(\d+)\/(?:audio-stream|video-stream)\/?$/.exec(url);
        return match ? "/" + match[1] + "/thumbnail/" : "";
    }

    // Reads a response body to the very end, reporting how much has arrived
    // so a whole-video save can show its progress instead of leaving the
    // visitor staring at a button that may take minutes on a slow line.
    function readResponseBody(response, expected, onProgress) {
        if (
            !response.body ||
            typeof response.body.getReader !== "function" ||
            typeof onProgress !== "function"
        ) {
            return response.arrayBuffer().then(function (buffer) {
                if (typeof onProgress === "function") {
                    onProgress(buffer.byteLength, expected);
                }
                return buffer;
            });
        }
        var reader = response.body.getReader();
        var parts = [];
        var received = 0;
        function pump() {
            return reader.read().then(function (result) {
                if (result.done) {
                    var out = new Uint8Array(received);
                    var offset = 0;
                    parts.forEach(function (part) {
                        out.set(part, offset);
                        offset += part.byteLength;
                    });
                    return out.buffer;
                }
                parts.push(result.value);
                received += result.value.byteLength;
                onProgress(received, expected);
                return pump();
            });
        }
        return pump();
    }

    function save(url, title, kind, thumb, onProgress, channel) {
        // The request carries no Range header, so the stream endpoints answer
        // with the complete file. Anything else — above all a 206 partial
        // response — must never be stored as though it were the whole
        // recording, so the save only proceeds on a full 200 whose body we
        // have read to the very last byte and checked against the length the
        // server announced.
        return fetch(url, { credentials: "same-origin", cache: "no-store" })
            .then(function (response) {
                if (!response || response.status !== 200) {
                    throw new Error("download failed");
                }
                var expected = Number(response.headers.get("Content-Length"));
                var contentType =
                    response.headers.get("Content-Type") ||
                    (kind === "video" ? "video/mp4" : "audio/mpeg");
                return readResponseBody(response, expected, onProgress).then(function (buffer) {
                    if (!buffer || buffer.byteLength === 0) {
                        throw new Error("download failed");
                    }
                    if (
                        isFinite(expected) &&
                        expected > 0 &&
                        buffer.byteLength !== expected
                    ) {
                        throw new Error("incomplete download");
                    }
                    return mediaCache().then(function (cache) {
                        if (!cache) throw new Error("cache unavailable");
                        var stored = new Response(buffer, {
                            headers: { "Content-Type": contentType },
                        });
                        return cache.put(url, stored).then(function () {
                            upsert({
                                url: url,
                                title: title,
                                channel: channel || "",
                                savedAt: Date.now(),
                                size: buffer.byteLength,
                                kind:
                                    kind === "video" || kind === "audio"
                                        ? kind
                                        : itemKind({ url: url }),
                                thumb: thumb || "",
                            });
                            if (!thumb) return;
                            // Best effort: keep a copy of the thumbnail so the
                            // card still shows it with no connection. A failed
                            // image fetch never undoes the completed media save.
                            return fetch(thumb, { mode: "cors" })
                                .then(function (imageResponse) {
                                    if (imageResponse && imageResponse.ok) {
                                        return cache.put(thumb, imageResponse.clone());
                                    }
                                })
                                .catch(function () {
                                    /* gradient cover art remains the fallback */
                                });
                        });
                    });
                });
            });
    }

    function drop(url) {
        return mediaCache()
            .then(function (cache) {
                if (cache) return cache.delete(url, { ignoreSearch: true });
            })
            .then(function () {
                remove(url);
                removeProgress(url);
            });
    }

    function dropAll(urls) {
        return mediaCache()
            .then(function (cache) {
                if (!cache) return;
                return Promise.all(
                    urls.map(function (url) {
                        return cache.delete(url, { ignoreSearch: true }).catch(function () {
                            return false;
                        });
                    })
                );
            })
            .then(function () {
                writeStore([]);
                writeJSON(PROGRESS_KEY, {});
            });
    }

    function camelToKebab(name) {
        return name.replace(/[A-Z]/g, function (letter) {
            return "-" + letter.toLowerCase();
        });
    }

    function readStrings(library) {
        var strings = {};
        Object.keys(STRING_DEFAULTS).forEach(function (key) {
            var value = library.getAttribute("data-" + camelToKebab(key));
            strings[key] = value || STRING_DEFAULTS[key];
        });
        return strings;
    }

    function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function safeTitle(item, fallback) {
        var title = item && item.title ? String(item.title).trim() : "";
        return title || fallback || STRING_DEFAULTS.titleFallback;
    }

    function firstLetter(title) {
        var text = String(title || "").trim();
        if (!text) return "♪";
        try {
            if (typeof Array.from === "function") return Array.from(text)[0];
        } catch (e) {
            /* fall through to charAt */
        }
        return text.charAt(0);
    }

    function hashString(text) {
        var hash = 0;
        var value = String(text || "audio");
        for (var i = 0; i < value.length; i += 1) {
            hash = ((hash << 5) - hash + value.charCodeAt(i)) | 0;
        }
        return Math.abs(hash);
    }

    function coverGradient(title) {
        var hue = hashString(title) % 360;
        var hue2 = (hue + 38) % 360;
        return (
            "linear-gradient(135deg, hsl(" +
            hue +
            " 68% 47%), hsl(" +
            hue2 +
            " 62% 31%))"
        );
    }

    function pad(value) {
        return value < 10 ? "0" + value : String(value);
    }

    function formatTime(seconds) {
        var total = Number(seconds);
        if (!isFinite(total) || total < 0) return "—";
        total = Math.floor(total);
        var hours = Math.floor(total / 3600);
        var minutes = Math.floor((total % 3600) / 60);
        var rest = total % 60;
        if (hours > 0) return hours + ":" + pad(minutes) + ":" + pad(rest);
        return minutes + ":" + pad(rest);
    }

    function formatBytes(bytes) {
        var total = Number(bytes);
        if (!isFinite(total) || total <= 0) return "—";
        var units = ["B", "KB", "MB", "GB"];
        var index = 0;
        while (total >= 1024 && index < units.length - 1) {
            total /= 1024;
            index += 1;
        }
        var rounded = index === 0 || total >= 10 ? Math.round(total) : Math.round(total * 10) / 10;
        return rounded + " " + units[index];
    }

    function formatDate(timestamp) {
        var time = Number(timestamp);
        if (!isFinite(time) || time <= 0) return "";
        var date = new Date(time);
        if (isNaN(date.getTime())) return "";
        var language = document.documentElement.lang || navigator.language || undefined;
        try {
            return new Intl.DateTimeFormat(language, {
                day: "numeric",
                month: "short",
                year: "numeric",
            }).format(date);
        } catch (e) {
            return date.toLocaleDateString();
        }
    }

    function confirmAction(options) {
        if (typeof window.fazakkirConfirm === "function") {
            return window.fazakkirConfirm(options);
        }
        var message = options.title || "";
        if (options.message) message += "\n\n" + options.message;
        return Promise.resolve(window.confirm(message));
    }

    /* --- Video page: the "Save offline" button ------------------------------ */

    function setupToggle(button) {
        if (button._fzOfflineToggle) return;
        button._fzOfflineToggle = true;

        var url = button.getAttribute("data-offline-url");
        var kind =
            button.getAttribute("data-offline-kind") ||
            (url && url.indexOf("/video-stream/") !== -1 ? "video" : "audio");
        var thumb = button.getAttribute("data-offline-thumb") || "";
        var channel = button.getAttribute("data-offline-channel") || "";
        var title = button.getAttribute("data-offline-title") || document.title;
        var labelSave = button.getAttribute("data-label-save") || "Save offline";
        var labelSaved = button.getAttribute("data-label-saved") || "Saved offline";
        var labelRemove = button.getAttribute("data-label-remove") || "Remove download";
        var labelError =
            button.getAttribute("data-label-error") ||
            "Could not update the offline copy. Check your connection.";

        if (!url || !("caches" in window)) {
            button.style.display = "none";
            return;
        }

        function render(saved) {
            button.setAttribute("data-saved", saved ? "1" : "0");
            button.classList.toggle("is-saved", saved);
            button.textContent = saved ? "✓ " + labelSaved : "⤓ " + labelSave;
            button.title = saved ? labelRemove : labelSave;
        }

        isSaved(url).then(render);

        button.addEventListener("click", function () {
            var saved = button.getAttribute("data-saved") === "1";

            // Removing a saved track throws away data the visitor downloaded on
            // purpose, possibly over a metered connection. Ask first, and do
            // nothing at all if they cancel.
            var ask = saved
                ? (typeof window.fazakkirConfirm === "function"
                      ? window.fazakkirConfirm({
                            title: labelRemove,
                            message:
                                button.getAttribute("data-label-remove-detail") ||
                                "The saved audio will be deleted from this device and " +
                                    "will need to be downloaded again to listen offline.",
                            confirmLabel: labelRemove,
                        })
                      : Promise.resolve(
                            window.confirm(
                                labelRemove +
                                    "\n\n" +
                                    (button.getAttribute("data-label-remove-detail") ||
                                        "The saved audio will be deleted from this device and " +
                                            "will need to be downloaded again to listen offline.")
                            )
                        ))
                : Promise.resolve(true);

            ask.then(function (ok) {
                if (!ok) return;
                button.disabled = true;
                var finished = false;
                var action = saved
                    ? drop(url)
                    : save(url, title, kind, thumb, function (received, total) {
                          var pct =
                              isFinite(total) && total > 0
                                  ? Math.round((received / total) * 100)
                                  : 0;
                          button.textContent =
                              labelSave + "… " + (pct > 0 ? pct + "%" : "");
                      }, channel);
                return action
                    .then(function () {
                        finished = true;
                        render(!saved);
                    })
                    .catch(function () {
                        window.alert(labelError);
                    })
                    .then(function () {
                        // A failed save must not leave its "Saving… 42%"
                        // caption stuck on the button.
                        if (!finished) render(saved);
                        button.disabled = false;
                    });
            });
        });
    }

    /* --- /offline/ page: the saved-audio library ---------------------------- */

    function renderLibrary(library) {
        var audio = document.getElementById("offlineAudio");
        var player = document.getElementById("offlinePlayer");
        var page = document.getElementById("offlinePage");

        if (!audio || !player) return null;

        var strings = readStrings(library);
        var prefs = readPrefs();

        var refs = {
            count: document.getElementById("offlineCount"),
            size: document.getElementById("offlineSize"),
            status: document.getElementById("offlineStatus"),
            statusText: document.getElementById("offlineStatusText"),
            playAll: document.getElementById("offlinePlayAll"),
            shuffle: document.getElementById("offlineShuffle"),
            search: document.getElementById("offlineSearch"),
            searchClear: document.getElementById("offlineSearchClear"),
            sort: document.getElementById("offlineSort"),
            clearAll: document.getElementById("offlineClearAll"),
            player: player,
            currentTime: document.getElementById("offlinePlayerCurrent"),
            duration: document.getElementById("offlinePlayerDuration"),
            seek: document.getElementById("offlinePlayerSeek"),
            toggle: document.getElementById("offlinePlayerToggle"),
            prev: document.getElementById("offlinePlayerPrev"),
            back: document.getElementById("offlinePlayerBack"),
            forward: document.getElementById("offlinePlayerForward"),
            next: document.getElementById("offlinePlayerNext"),
            rate: document.getElementById("offlinePlayerRate"),
            loop: document.getElementById("offlinePlayerLoop"),
            ab: document.getElementById("offlinePlayerAb"),
            mute: document.getElementById("offlinePlayerMute"),
            volume: document.getElementById("offlinePlayerVolume"),
            close: document.getElementById("offlinePlayerClose"),
            cover: document.getElementById("offlinePlayerCover"),
            title: document.getElementById("offlinePlayerTitle"),
            sub: document.getElementById("offlinePlayerSub"),
            toasts: document.getElementById("offlineToasts"),
        };

        var storedItems = readStore().filter(function (item) {
            return item && typeof item.url === "string" && item.url;
        });
        var thumbBackfilled = false;
        storedItems.forEach(function (item) {
            if (!item.thumb) {
                var derivedThumb = thumbUrlFor(item);
                if (derivedThumb) {
                    item.thumb = derivedThumb;
                    thumbBackfilled = true;
                }
            }
        });

        var state = {
            items: storedItems,
            view: [],
            query: "",
            sort: prefs.sort,
            shuffle: false,
            loopOne: prefs.loop,
            abStart: null,
            abEnd: null,
            current: null,
            cards: {},
            activeCard: null,
            seeking: false,
            sizesHydrated: false,
            durationQueued: {},
            persistTimer: null,
            prefsTimer: null,
            progressAt: 0,
            destroyed: false,
        };

        if (thumbBackfilled) writeStore(storedItems);

        var durationObserver = null;
        var durationAudio = null;
        var durationQueue = [];
        var durationLoading = false;
        var toastTimers = [];

        /* --- Rendering ----------------------------------------------------- */

        function updateStats() {
            var total = 0;
            var known = 0;
            state.items.forEach(function (item) {
                var size = Number(item.size);
                if (isFinite(size) && size > 0) {
                    total += size;
                    known += 1;
                }
            });
            if (refs.count) refs.count.textContent = String(state.items.length);
            if (refs.size) {
                if (total <= 0) {
                    refs.size.textContent = "—";
                } else {
                    refs.size.textContent =
                        (known < state.items.length ? "~" : "") + formatBytes(total);
                }
            }
        }

        function updateNetworkStatus() {
            var online = navigator.onLine !== false;
            if (refs.statusText) {
                refs.statusText.textContent = online
                    ? strings.statusOnline
                    : strings.statusOffline;
            }
            if (refs.status) refs.status.classList.toggle("is-offline", !online);
        }

        function syncToolbar() {
            var hasItems = state.view.length > 0;
            if (refs.playAll) refs.playAll.disabled = !hasItems;
            if (refs.shuffle) {
                refs.shuffle.disabled = !hasItems;
                refs.shuffle.classList.toggle("is-active", state.shuffle);
                refs.shuffle.setAttribute("aria-pressed", state.shuffle ? "true" : "false");
            }
            if (refs.clearAll) refs.clearAll.hidden = state.items.length === 0;
            if (refs.searchClear) refs.searchClear.hidden = state.query.length === 0;
        }

        function buildEmptyState() {
            var card = el("div", "offline-empty-card");
            var icon = el("span", "offline-empty-icon");
            icon.innerHTML = ICONS.headphones;
            card.appendChild(icon);
            card.appendChild(el("h2", "", strings.emptyTitle));
            card.appendChild(el("p", "", strings.empty));

            var action = el("a", "offline-action offline-action-primary", strings.emptyAction);
            action.href = strings.browseUrl || "/";
            card.appendChild(action);
            return card;
        }

        function buildNoResults() {
            var card = el("div", "offline-empty-card");
            var icon = el("span", "offline-empty-icon");
            icon.innerHTML = ICONS.search;
            card.appendChild(icon);
            card.appendChild(el("h2", "", strings.noResultsTitle));
            card.appendChild(el("p", "", strings.noResults));

            var action = el("button", "offline-action", strings.clearSearch);
            action.type = "button";
            action.addEventListener("click", clearSearch);
            card.appendChild(action);
            return card;
        }

        function addSeparator(meta) {
            var separator = el("span", "offline-meta-sep", "·");
            separator.setAttribute("aria-hidden", "true");
            meta.appendChild(separator);
        }

        function buildCard(item) {
            var title = safeTitle(item, strings.titleFallback);
            var card = el("article", "offline-card");
            card.setAttribute("data-url", item.url);

            var cover = el("button", "offline-cover");
            cover.type = "button";
            cover.style.backgroundImage = coverGradient(item.title);
            cover.title = title;
            cover.setAttribute("aria-label", strings.play + " " + title);

            var letter = el("span", "offline-cover-letter", firstLetter(item.title));
            letter.setAttribute("aria-hidden", "true");

            var badge = el("span", "offline-cover-badge");
            badge.setAttribute("aria-hidden", "true");
            badge.appendChild(el("span", "offline-cover-play"));
            var equalizer = el("span", "offline-eq");
            for (var i = 0; i < 4; i += 1) equalizer.appendChild(el("i"));
            badge.appendChild(equalizer);

            cover.appendChild(letter);

            // The recording's own thumbnail, when one was stored with the
            // save. It sits over the gradient letter and removes itself if
            // it cannot be loaded (for example a long-expired signed URL),
            // leaving the generated cover art as the fallback.
            if (item.thumb) {
                var thumbImg = document.createElement("img");
                thumbImg.className = "offline-cover-img";
                thumbImg.src = item.thumb;
                thumbImg.alt = "";
                thumbImg.loading = "lazy";
                thumbImg.setAttribute("aria-hidden", "true");
                thumbImg.addEventListener("error", function () {
                    if (thumbImg.parentNode) {
                        thumbImg.parentNode.removeChild(thumbImg);
                    }
                });
                cover.appendChild(thumbImg);
            }

            cover.appendChild(badge);
            cover.addEventListener("click", function () {
                toggleItem(item);
            });

            var body = el("div", "offline-card-body");
            var top = el("div", "offline-card-top");

            var heading = el("h2", "offline-card-title", title);
            heading.setAttribute("dir", "auto");
            heading.title = title;

            var removeButton = el("button", "offline-remove", "✕");
            removeButton.type = "button";
            removeButton.title = strings.remove;
            removeButton.setAttribute("aria-label", strings.remove + " " + title);
            removeButton.addEventListener("click", function (event) {
                event.stopPropagation();
                askRemove(item);
            });

            top.appendChild(heading);
            top.appendChild(removeButton);

            var meta = el("p", "offline-card-meta");
            var duration = el(
                "span",
                "offline-meta-duration",
                item.duration ? formatTime(item.duration) : "—"
            );
            var size = el(
                "span",
                "offline-meta-size",
                item.size ? formatBytes(item.size) : "—"
            );
            var channelSpan = null;
            if (item.channel) {
                channelSpan = el("span", "offline-meta-channel", item.channel);
                channelSpan.setAttribute("dir", "auto");
                meta.appendChild(channelSpan);
                addSeparator(meta);
            }
            meta.appendChild(
                el(
                    "span",
                    "offline-meta-kind",
                    itemKind(item) === "video" ? strings.kindVideo : strings.kindAudio
                )
            );
            addSeparator(meta);
            meta.appendChild(duration);
            addSeparator(meta);
            meta.appendChild(size);

            if (item.savedAt) {
                var savedDate = formatDate(item.savedAt);
                if (savedDate) {
                    addSeparator(meta);
                    meta.appendChild(
                        el("span", "offline-meta-saved", strings.saved + " " + savedDate)
                    );
                }
            }

            var progress = el("div", "offline-card-progress");
            progress.hidden = true;
            var rail = el("span", "offline-card-rail");
            var fill = el("span", "offline-card-fill");
            rail.appendChild(fill);
            progress.appendChild(rail);

            body.appendChild(top);
            body.appendChild(meta);
            body.appendChild(progress);
            card.appendChild(cover);
            card.appendChild(body);

            return {
                item: item,
                card: card,
                cover: cover,
                title: heading,
                channel: channelSpan,
                duration: duration,
                size: size,
                remove: removeButton,
                progress: progress,
                fill: fill,
            };
        }

        function sortView() {
            var query = state.query.toLocaleLowerCase();

            var items = state.items.filter(function (item) {
                if (!query) return true;
                return (
                    String(item.title || "") +
                    " " +
                    String(item.channel || "")
                )
                    .toLocaleLowerCase()
                    .indexOf(query) !== -1;
            });

            var language = document.documentElement.lang || undefined;

            items.sort(function (a, b) {
                if (state.sort === "oldest") {
                    return (Number(a.savedAt) || 0) - (Number(b.savedAt) || 0);
                }
                if (state.sort === "title") {
                    return String(a.title || "").localeCompare(
                        String(b.title || ""),
                        language,
                        { sensitivity: "base" }
                    );
                }
                if (state.sort === "duration") {
                    return (Number(b.duration) || 0) - (Number(a.duration) || 0);
                }
                return (Number(b.savedAt) || 0) - (Number(a.savedAt) || 0);
            });

            state.view = items;
        }

        function render() {
            sortView();
            library.innerHTML = "";
            state.cards = {};
            state.activeCard = null;

            if (!state.items.length) {
                library.appendChild(buildEmptyState());
                syncToolbar();
                updateStats();
                return;
            }

            if (!state.view.length) {
                library.appendChild(buildNoResults());
                syncToolbar();
                updateStats();
                return;
            }

            var fragment = document.createDocumentFragment();
            state.view.forEach(function (item) {
                var cardRefs = buildCard(item);
                state.cards[item.url] = cardRefs;
                fragment.appendChild(cardRefs.card);
            });
            library.appendChild(fragment);

            syncToolbar();
            updateStats();
            observeDurations();
            refreshActiveCards();
            updatePlayerSub();
            hydrateSizes();
            hydrateSpeakers();
        }

        function refreshActiveCards() {
            var currentUrl = state.current ? state.current.url : null;
            var playing = Boolean(currentUrl) && !audio.paused && !audio.ended;

            Object.keys(state.cards).forEach(function (url) {
                var cardRefs = state.cards[url];
                var active = url === currentUrl;
                cardRefs.card.classList.toggle("is-active", active);
                cardRefs.card.classList.toggle("is-playing", active && playing);
                cardRefs.progress.hidden = !active;
                cardRefs.cover.setAttribute(
                    "aria-label",
                    (active && playing ? strings.pause : strings.play) +
                        " " +
                        safeTitle(cardRefs.item, strings.titleFallback)
                );
            });

            state.activeCard = currentUrl ? state.cards[currentUrl] || null : null;
            updateCardProgress();
        }

        function updateCardProgress() {
            if (!state.activeCard) return;
            var duration = Number(audio.duration);
            var percent =
                isFinite(duration) && duration > 0
                    ? (audio.currentTime / duration) * 100
                    : 0;
            state.activeCard.fill.style.width =
                Math.max(0, Math.min(100, percent)) + "%";
        }

        /* --- Size and duration hydration ----------------------------------- */

        function schedulePersist() {
            if (state.persistTimer) clearTimeout(state.persistTimer);
            state.persistTimer = setTimeout(function () {
                state.persistTimer = null;
                writeStore(state.items);
            }, 250);
        }

        function hydrateSizes() {
            if (state.sizesHydrated) return;
            state.sizesHydrated = true;
            if (!("caches" in window)) return;

            var missing = state.items.filter(function (item) {
                return !(Number(item.size) > 0);
            });
            if (!missing.length) return;

            caches
                .open(MEDIA_CACHE)
                .then(function (cache) {
                    missing.forEach(function (item) {
                        cache
                            .match(item.url, { ignoreSearch: true })
                            .then(function (response) {
                                if (!response) return;
                                var length = Number(
                                    response.headers.get("Content-Length")
                                );
                                if (!(length > 0)) return;
                                item.size = length;
                                var cardRefs = state.cards[item.url];
                                if (cardRefs) cardRefs.size.textContent = formatBytes(length);
                                updateStats();
                                schedulePersist();
                            })
                            .catch(function () {
                                /* a missing header just leaves the size blank */
                            });
                    });
                })
                .catch(function () {
                    /* cache unavailable */
                });
        }

        /* Refresh each saved card's title/speaker from the server when
           online, so an orator reassigned by an administrator (or a renamed
           recording) is reflected here instead of the save-time snapshot. */
        function hydrateSpeakers() {
            if (state.speakersHydrated) return;
            state.speakersHydrated = true;
            if (!navigator.onLine) return;
            state.items.forEach(function (item) {
                var match = /\/(\d+)\/(?:audio|video)-stream\/?/.exec(item.url || "");
                if (!match) return;
                fetch("/" + match[1] + "/meta/", {
                    credentials: "same-origin",
                    cache: "no-store",
                })
                    .then(function (response) {
                        return response.ok ? response.json() : null;
                    })
                    .then(function (data) {
                        if (!data) return;
                        var dirty = false;
                        if (data.channel && data.channel !== item.channel) {
                            item.channel = data.channel;
                            dirty = true;
                        }
                        if (data.title && data.title !== item.title) {
                            item.title = data.title;
                            dirty = true;
                        }
                        if (!dirty) return;
                        var cardRefs = state.cards[item.url];
                        if (cardRefs) {
                            cardRefs.title.textContent = safeTitle(
                                item,
                                strings.titleFallback
                            );
                            if (cardRefs.channel) {
                                cardRefs.channel.textContent = item.channel || "";
                            }
                        }
                        schedulePersist();
                    })
                    .catch(function () {
                        /* offline or deleted: keep the saved copy as-is */
                    });
            });
        }

        function observeDurations() {
            if (durationObserver) {
                durationObserver.disconnect();
                durationObserver = null;
            }

            var pending = [];
            Object.keys(state.cards).forEach(function (url) {
                var cardRefs = state.cards[url];
                if (cardRefs.item.duration || state.durationQueued[url]) return;
                pending.push(cardRefs);
            });
            if (!pending.length) return;

            if (!("IntersectionObserver" in window)) {
                pending.forEach(queueDuration);
                return;
            }

            durationObserver = new IntersectionObserver(
                function (entries) {
                    entries.forEach(function (entry) {
                        if (!entry.isIntersecting) return;
                        durationObserver.unobserve(entry.target);
                        var url = entry.target.getAttribute("data-url");
                        var cardRefs = url ? state.cards[url] : null;
                        if (cardRefs) queueDuration(cardRefs);
                    });
                },
                { rootMargin: "160px" }
            );

            pending.forEach(function (cardRefs) {
                durationObserver.observe(cardRefs.card);
            });
        }

        function queueDuration(cardRefs) {
            var item = cardRefs && cardRefs.item;
            if (!item || item.duration || state.durationQueued[item.url]) return;
            state.durationQueued[item.url] = true;
            durationQueue.push(item);
            pumpDurationQueue();
        }

        function pumpDurationQueue() {
            if (durationLoading || !durationQueue.length) return;

            var item = durationQueue.shift();
            durationLoading = true;

            // A video file's duration is read reliably only by a <video>
            // probe, so swap the probe element when the kind changes.
            var probeTag = itemKind(item) === "video" ? "video" : "audio";
            if (
                !durationAudio ||
                durationAudio.tagName.toLowerCase() !== probeTag
            ) {
                durationAudio = document.createElement(probeTag);
                durationAudio.preload = "metadata";
            }

            var finished = false;
            var timer = null;

            function done() {
                if (finished) return;
                finished = true;
                durationLoading = false;
                if (timer) clearTimeout(timer);
                durationAudio.removeEventListener("loadedmetadata", onLoaded);
                durationAudio.removeEventListener("error", onError);
                durationAudio.removeAttribute("src");
                try {
                    durationAudio.load();
                } catch (e) {
                    /* ignore */
                }
                pumpDurationQueue();
            }

            function onLoaded() {
                var duration = Number(durationAudio.duration);
                if (isFinite(duration) && duration > 0) {
                    item.duration = duration;
                    var cardRefs = state.cards[item.url];
                    if (cardRefs) cardRefs.duration.textContent = formatTime(duration);
                    if (state.current && state.current.url === item.url) {
                        updatePlayerDuration();
                    }
                    schedulePersist();
                    if (state.sort === "duration") render();
                }
                done();
            }

            function onError() {
                done();
            }

            durationAudio.addEventListener("loadedmetadata", onLoaded);
            durationAudio.addEventListener("error", onError);
            durationAudio.src = item.url;
            durationAudio.load();
            timer = setTimeout(done, 10000);
        }

        /* --- Player -------------------------------------------------------- */

        function showPlayer() {
            player.hidden = false;
            if (page) page.classList.add("has-player");
        }

        function hidePlayer() {
            player.hidden = true;
            if (page) page.classList.remove("has-player");
        }

        function updatePlayerTrack() {
            var item = state.current;
            if (!item) {
                refs.title.textContent = "—";
                refs.title.title = "";
                refs.cover.textContent = "♪";
                refs.cover.style.backgroundImage = "";
                refs.sub.textContent = "";
                return;
            }
            var title = safeTitle(item, strings.titleFallback);
            refs.title.textContent = title;
            refs.title.title = title;
            if (item.thumb) {
                refs.cover.textContent = "";
                refs.cover.style.backgroundImage =
                    'url("' +
                    String(item.thumb)
                        .replace(/\\/g, "%5C")
                        .replace(/"/g, "%22")
                        .replace(/\(/g, "%28")
                        .replace(/\)/g, "%29") +
                    '")';
            } else {
                refs.cover.textContent = firstLetter(item.title);
                refs.cover.style.backgroundImage = coverGradient(item.title);
            }
            updatePlayerSub();
        }

        function updatePlayerSub() {
            if (!refs.sub) return;
            if (!state.current) {
                refs.sub.textContent = "";
                return;
            }
            var playing = !audio.paused && !audio.ended;
            var text = playing ? strings.playing : strings.paused;
            var index = -1;
            for (var i = 0; i < state.view.length; i += 1) {
                if (state.view[i].url === state.current.url) {
                    index = i;
                    break;
                }
            }
            if (index >= 0) {
                text +=
                    " · " +
                    (index + 1) +
                    " " +
                    strings.of +
                    " " +
                    state.view.length;
            }
            refs.sub.textContent = text;
        }

        function updatePlayButton() {
            var playing = Boolean(state.current) && !audio.paused && !audio.ended;
            refs.toggle.innerHTML = playing ? ICONS.pause : ICONS.play;
            refs.toggle.setAttribute("aria-label", playing ? strings.pause : strings.play);
            refs.toggle.title = playing ? strings.pause : strings.play;
            refreshActiveCards();
            updatePlayerSub();
        }

        function updatePlayerDuration() {
            var duration = Number(audio.duration);
            var known = isFinite(duration) && duration > 0;
            refs.seek.disabled = !known;
            refs.duration.textContent = known ? formatTime(duration) : "0:00";
            updateProgressUI();
        }

        function updateProgressUI() {
            var duration = Number(audio.duration);
            var current = Number(audio.currentTime) || 0;
            var percent =
                isFinite(duration) && duration > 0
                    ? Math.max(0, Math.min(1, current / duration))
                    : 0;

            if (!state.seeking) {
                refs.seek.value = String(Math.round(percent * 1000));
            }
            refs.seek.style.setProperty("--fill", (percent * 100).toFixed(2) + "%");
            refs.currentTime.textContent = formatTime(current);
            if (!isFinite(duration) || duration <= 0) {
                refs.duration.textContent = "0:00";
            } else {
                refs.duration.textContent = formatTime(duration);
            }
            updateCardProgress();
        }

        /* --- Lock screen / notification media controls ------------------- */

        var mediaSessionDirect = false;
        var mediaSessionPositionAt = 0;

        function mediaSessionSupported() {
            return "mediaSession" in navigator;
        }

        function setMediaMetadata(item) {
            if (!mediaSessionSupported() || typeof window.MediaMetadata !== "function") {
                return;
            }
            try {
                var metadata = {
                    title: safeTitle(item, strings.titleFallback),
                    artist: "Fazakkir",
                    album: "Fazakkir",
                };
                if (item && item.thumb) {
                    metadata.artwork = [
                        { src: item.thumb, sizes: "512x512", type: "image/jpeg" },
                    ];
                }
                navigator.mediaSession.metadata = new window.MediaMetadata(metadata);
            } catch (e) {
                /* the metadata API is optional */
            }
        }

        // Keeps the phone's media notification truthful: play/pause state and
        // the scrub position always follow the dock.
        function syncMediaSessionState(force) {
            if (!mediaSessionSupported() || !state.current) return;
            try {
                navigator.mediaSession.playbackState =
                    !audio.paused && !audio.ended ? "playing" : "paused";
            } catch (e) {
                /* ignore */
            }
            var now = Date.now();
            if (!force && now - mediaSessionPositionAt < 1000) return;
            mediaSessionPositionAt = now;
            var duration = Number(audio.duration);
            if (!isFinite(duration) || duration <= 0) return;
            try {
                navigator.mediaSession.setPositionState({
                    duration: duration,
                    playbackRate: Number(audio.playbackRate) || 1,
                    position: Math.min(Number(audio.currentTime) || 0, duration),
                });
            } catch (e) {
                /* setPositionState is not implemented everywhere */
            }
        }

        function seekToPosition(seconds) {
            var duration = Number(audio.duration);
            if (!isFinite(duration) || duration <= 0 || !isFinite(seconds)) return;
            try {
                audio.currentTime = Math.max(0, Math.min(duration, seconds));
            } catch (e) {
                /* ignore */
            }
            updateProgressUI();
            syncMediaSessionState(true);
        }

        function offlineMediaHandlers() {
            return {
                play: function () {
                    togglePlayback();
                },
                pause: function () {
                    if (!audio.paused) audio.pause();
                },
                seekbackward: function () {
                    seekBy(-10);
                },
                seekforward: function () {
                    seekBy(10);
                },
                seekto: function (details) {
                    if (details) seekToPosition(Number(details.seekTime));
                },
                previoustrack: function () {
                    playPrevious();
                },
                nexttrack: function () {
                    playNext(false);
                },
                stop: function () {
                    closePlayer();
                },
            };
        }

        // While the offline dock is the active player, the phone's media
        // controls drive it. The site player owns the OS handler registration
        // and delegates to us, so handing control back (null) restores its
        // own behaviour untouched; the direct path is only a fallback for a
        // page where the site player never loaded.
        function registerMediaSession() {
            if (!mediaSessionSupported()) return;
            var handlers = offlineMediaHandlers();
            if (
                window.FZ &&
                window.FZ.player &&
                typeof window.FZ.player.setExternalMediaHandlers === "function"
            ) {
                window.FZ.player.setExternalMediaHandlers(handlers);
                mediaSessionDirect = false;
                return;
            }
            mediaSessionDirect = true;
            Object.keys(handlers).forEach(function (action) {
                try {
                    navigator.mediaSession.setActionHandler(action, handlers[action]);
                } catch (e) {
                    /* unsupported actions throw */
                }
            });
        }

        function releaseMediaSession() {
            if (!mediaSessionSupported()) return;
            if (mediaSessionDirect) {
                mediaSessionDirect = false;
                Object.keys(offlineMediaHandlers()).forEach(function (action) {
                    try {
                        navigator.mediaSession.setActionHandler(action, null);
                    } catch (e) {
                        /* ignore */
                    }
                });
                try {
                    navigator.mediaSession.metadata = null;
                } catch (e) {
                    /* ignore */
                }
                return;
            }
            if (
                window.FZ &&
                window.FZ.player &&
                typeof window.FZ.player.setExternalMediaHandlers === "function"
            ) {
                window.FZ.player.setExternalMediaHandlers(null);
            }
        }

        function saveCurrentProgress() {
            if (!state.current) return;
            var current = Number(audio.currentTime);
            if (!isFinite(current)) return;
            var duration = Number(audio.duration);
            if (
                audio.ended ||
                (isFinite(duration) && duration > 0 && current >= duration - 1)
            ) {
                removeProgress(state.current.url);
                return;
            }
            if (current > 3) setProgress(state.current.url, current);
        }

        function playItem(item, shouldPlay) {
            if (!item) return;

            if (state.current && state.current.url === item.url) {
                if (shouldPlay) beginPlayback();
                return;
            }

            saveCurrentProgress();

            // The site-wide player lives outside the page and would otherwise
            // keep playing over the offline track.
            if (
                window.FZ &&
                window.FZ.player &&
                typeof window.FZ.player.isPlaying === "function" &&
                window.FZ.player.isPlaying() &&
                typeof window.FZ.player.close === "function"
            ) {
                try {
                    window.FZ.player.close();
                } catch (e) {
                    /* ignore */
                }
            }

            state.current = item;
            resetRepeatPoints();
            audio.pause();
            // One media element drives the dock: it is a <video>, so a saved
            // video shows its picture in the dock while a saved audio file
            // plays through the same custom controls from a visually hidden
            // (but still rendered) element — mobile browsers pause media
            // that is display:none when the screen goes dark, and keep
            // rendered-but-invisible media sounding in the background.
            audio.hidden = false;
            player.classList.toggle("is-audio", itemKind(item) === "audio");
            player.classList.toggle("is-video", itemKind(item) === "video");
            if (page) {
                page.classList.toggle("has-video-player", itemKind(item) === "video");
            }
            audio.src = item.url;
            audio.playbackRate = prefs.rate;
            audio.volume = prefs.volume;
            audio.muted = prefs.muted;
            try {
                audio.load();
            } catch (e) {
                /* ignore */
            }

            showPlayer();
            updatePlayerTrack();
            refs.seek.value = "0";
            refs.seek.style.setProperty("--fill", "0%");
            refs.seek.disabled = true;
            refs.currentTime.textContent = "0:00";
            refs.duration.textContent = "0:00";
            setMediaMetadata(item);
            registerMediaSession();
            syncMediaSessionState(true);
            refreshActiveCards();

            if (shouldPlay) beginPlayback();
        }

        function beginPlayback() {
            if (!state.current) return;
            var attempt = audio.play();
            if (attempt && typeof attempt.catch === "function") {
                attempt.catch(function (error) {
                    if (error && error.name === "NotAllowedError") {
                        updatePlayButton();
                        return;
                    }
                    showToast(strings.playError);
                    updatePlayButton();
                });
            }
            updatePlayButton();
        }

        function togglePlayback() {
            if (!state.current) {
                if (state.view.length) playItem(state.view[0], true);
                return;
            }
            if (audio.paused || audio.ended) {
                if (audio.ended) {
                    try {
                        audio.currentTime = 0;
                    } catch (e) {
                        /* ignore */
                    }
                }
                beginPlayback();
            } else {
                audio.pause();
            }
        }

        function toggleItem(item) {
            if (state.current && state.current.url === item.url) {
                togglePlayback();
            } else {
                playItem(item, true);
            }
        }

        function randomItem(list, excludeUrl) {
            if (!list.length) return null;
            var pool = list.filter(function (item) {
                return item.url !== excludeUrl;
            });
            if (!pool.length) pool = list;
            return pool[Math.floor(Math.random() * pool.length)] || list[0];
        }

        function playNext(auto) {
            if (!state.view.length) {
                if (auto) updatePlayButton();
                return;
            }

            var currentUrl = state.current ? state.current.url : null;

            if (state.shuffle) {
                var shuffled = randomItem(state.view, currentUrl);
                if (shuffled) {
                    if (shuffled.url === currentUrl && state.view.length === 1) {
                        if (auto) updatePlayButton();
                        return;
                    }
                    playItem(shuffled, true);
                }
                return;
            }

            var index = -1;
            for (var i = 0; i < state.view.length; i += 1) {
                if (state.view[i].url === currentUrl) {
                    index = i;
                    break;
                }
            }

            if (index === -1) {
                playItem(state.view[0], true);
                return;
            }
            if (index < state.view.length - 1) {
                playItem(state.view[index + 1], true);
                return;
            }
            if (!auto) {
                playItem(state.view[0], true);
            } else {
                updatePlayButton();
            }
        }

        function playPrevious() {
            if (!state.view.length) return;

            if (state.current && audio.currentTime > 5) {
                try {
                    audio.currentTime = 0;
                } catch (e) {
                    /* ignore */
                }
                updateProgressUI();
                return;
            }

            var currentUrl = state.current ? state.current.url : null;
            var index = -1;
            for (var i = 0; i < state.view.length; i += 1) {
                if (state.view[i].url === currentUrl) {
                    index = i;
                    break;
                }
            }

            var previous;
            if (index === -1) {
                previous = state.view[0];
            } else {
                previous = state.view[(index - 1 + state.view.length) % state.view.length];
            }
            if (previous) playItem(previous, true);
        }

        function seekBy(seconds) {
            if (!state.current) return;
            var duration = Number(audio.duration);
            if (!isFinite(duration) || duration <= 0) return;
            try {
                audio.currentTime = Math.max(
                    0,
                    Math.min(duration, (Number(audio.currentTime) || 0) + seconds)
                );
            } catch (e) {
                /* ignore */
            }
            updateProgressUI();
        }

        function refreshRepeatButtons() {
            if (refs.loop) {
                refs.loop.classList.toggle("is-active", state.loopOne);
                refs.loop.setAttribute(
                    "aria-pressed",
                    state.loopOne ? "true" : "false"
                );
                refs.loop.title = strings.repeat;
            }
            if (refs.ab) {
                var abOn = state.abStart !== null;
                refs.ab.classList.toggle("is-active", abOn);
                refs.ab.setAttribute("aria-pressed", abOn ? "true" : "false");
                var abLabel =
                    state.abEnd !== null
                        ? strings.repeatClear
                        : abOn
                          ? strings.repeatEnd
                          : strings.repeatStart;
                refs.ab.setAttribute("aria-label", abLabel);
                refs.ab.title = abLabel;
            }
        }

        function toggleRepeatLoopOffline() {
            state.loopOne = !state.loopOne;
            prefs.loop = state.loopOne;
            scheduleSavePrefs();
            refreshRepeatButtons();
        }

        // Same three-beat pattern as the site player: set A, set B, clear.
        function pressRepeatAbOffline() {
            var now = Number(audio.currentTime) || 0;
            if (state.abStart === null) {
                state.abStart = now;
                state.abEnd = null;
            } else if (state.abEnd === null) {
                if (now > state.abStart) state.abEnd = now;
                else state.abStart = now;
            } else {
                state.abStart = null;
                state.abEnd = null;
            }
            refreshRepeatButtons();
        }

        function resetRepeatPoints() {
            state.abStart = null;
            state.abEnd = null;
            refreshRepeatButtons();
        }

        function toggleMute() {
            audio.muted = !audio.muted;
            updateVolumeUI();
            scheduleSavePrefs();
        }

        function updateVolumeUI() {
            var muted = audio.muted || audio.volume === 0;
            refs.mute.innerHTML = muted ? ICONS.muted : ICONS.volume;
            refs.mute.setAttribute("aria-label", muted ? strings.unmute : strings.mute);
            refs.mute.title = muted ? strings.unmute : strings.mute;
            refs.volume.value = String(audio.volume);
        }

        function scheduleSavePrefs() {
            if (state.prefsTimer) clearTimeout(state.prefsTimer);
            state.prefsTimer = setTimeout(function () {
                state.prefsTimer = null;
                prefs.rate = audio.playbackRate;
                prefs.volume = audio.volume;
                prefs.muted = audio.muted;
                prefs.sort = state.sort;
                prefs.loop = state.loopOne;
                writePrefs(prefs);
            }, 250);
        }

        function closePlayer() {
            if (state.current) saveCurrentProgress();
            audio.pause();
            try {
                audio.removeAttribute("src");
                audio.load();
            } catch (e) {
                /* ignore */
            }
            state.current = null;
            resetRepeatPoints();
            audio.hidden = true;
            player.classList.remove("is-audio", "is-video");
            if (page) page.classList.remove("has-video-player");
            hidePlayer();
            releaseMediaSession();
            updatePlayerTrack();
            updatePlayButton();
        }

        /* --- Removal ------------------------------------------------------- */

        function askRemove(item) {
            var options = {
                title: strings.removeTitle,
                message:
                    strings.removeMessage +
                    "\n\n" +
                    safeTitle(item, strings.titleFallback),
                confirmLabel: strings.remove,
            };
            var ask =
                typeof window.fazakkirConfirm === "function"
                    ? window.fazakkirConfirm(options)
                    : Promise.resolve(
                          window.confirm(options.title + "\n\n" + options.message)
                      );

            ask.then(function (ok) {
                if (!ok) return;

                var cardRefs = state.cards[item.url];
                if (cardRefs && cardRefs.remove) cardRefs.remove.disabled = true;

                drop(item.url)
                    .then(function () {
                        if (state.current && state.current.url === item.url) {
                            closePlayer();
                        }
                        state.items = state.items.filter(function (entry) {
                            return entry.url !== item.url;
                        });
                        writeStore(state.items);
                        render();
                        showToast(strings.removed);
                    })
                    .catch(function () {
                        if (cardRefs && cardRefs.remove) cardRefs.remove.disabled = false;
                        showToast(strings.clearError);
                    });
            });
        }

        function askRemoveAll() {
            if (!state.items.length) return;

            confirmAction({
                title: strings.removeAllTitle,
                message: strings.removeAllMessage,
                confirmLabel: strings.removeAll,
            }).then(function (ok) {
                if (!ok) return;

                if (refs.clearAll) refs.clearAll.disabled = true;
                var urls = state.items.map(function (item) {
                    return item.url;
                });

                dropAll(urls)
                    .then(function () {
                        closePlayer();
                        state.items = [];
                        state.query = "";
                        if (refs.search) refs.search.value = "";
                        render();
                        showToast(strings.cleared);
                    })
                    .catch(function () {
                        showToast(strings.clearError);
                    })
                    .then(function () {
                        if (refs.clearAll) refs.clearAll.disabled = false;
                    });
            });
        }

        /* --- Toasts -------------------------------------------------------- */

        function showToast(message) {
            if (!refs.toasts || !message) return;
            var toast = el("div", "offline-toast", message);
            refs.toasts.appendChild(toast);

            requestAnimationFrame(function () {
                toast.classList.add("is-visible");
            });

            toastTimers.push(
                setTimeout(function () {
                    toast.classList.remove("is-visible");
                    setTimeout(function () {
                        if (toast.parentNode) toast.parentNode.removeChild(toast);
                    }, 220);
                }, 3200)
            );
        }

        function clearSearch() {
            state.query = "";
            if (refs.search) refs.search.value = "";
            render();
            if (refs.search) refs.search.focus();
        }

        /* --- Wiring -------------------------------------------------------- */

        audio.volume = prefs.volume;
        audio.muted = prefs.muted;
        audio.playbackRate = prefs.rate;
        if (refs.rate) refs.rate.value = String(prefs.rate);
        if (refs.sort) refs.sort.value = state.sort;
        if (refs.search && refs.search.value) state.query = refs.search.value;
        updateVolumeUI();
        refreshRepeatButtons();
        updateNetworkStatus();

        if (refs.search) {
            refs.search.addEventListener("input", function () {
                state.query = refs.search.value;
                render();
            });
        }

        if (refs.searchClear) {
            refs.searchClear.addEventListener("click", clearSearch);
        }

        if (refs.sort) {
            refs.sort.addEventListener("change", function () {
                state.sort = SORTS.indexOf(refs.sort.value) === -1 ? "recent" : refs.sort.value;
                scheduleSavePrefs();
                render();
            });
        }

        if (refs.playAll) {
            refs.playAll.addEventListener("click", function () {
                if (!state.view.length) return;
                state.shuffle = false;
                syncToolbar();
                playItem(state.view[0], true);
            });
        }

        if (refs.shuffle) {
            refs.shuffle.addEventListener("click", function () {
                if (!state.view.length) return;
                state.shuffle = !state.shuffle;
                syncToolbar();
                if (state.shuffle) {
                    var next = randomItem(
                        state.view,
                        state.current ? state.current.url : null
                    );
                    if (next) playItem(next, true);
                }
            });
        }

        if (refs.clearAll) {
            refs.clearAll.addEventListener("click", askRemoveAll);
        }

        if (refs.toggle) {
            refs.toggle.addEventListener("click", togglePlayback);
        }

        if (refs.prev) {
            refs.prev.addEventListener("click", playPrevious);
        }

        if (refs.next) {
            refs.next.addEventListener("click", function () {
                playNext(false);
            });
        }

        if (refs.back) {
            refs.back.addEventListener("click", function () {
                seekBy(-10);
            });
        }

        if (refs.forward) {
            refs.forward.addEventListener("click", function () {
                seekBy(10);
            });
        }

        if (refs.seek) {
            refs.seek.addEventListener("input", function () {
                state.seeking = true;
                var duration = Number(audio.duration);
                var ratio = Number(refs.seek.value) / 1000;
                if (isFinite(duration) && duration > 0) {
                    try {
                        audio.currentTime = ratio * duration;
                    } catch (e) {
                        /* ignore */
                    }
                }
                refs.seek.style.setProperty("--fill", (ratio * 100).toFixed(2) + "%");
                refs.currentTime.textContent = formatTime(ratio * duration);
                updateCardProgress();
            });
            refs.seek.addEventListener("change", function () {
                state.seeking = false;
                updateProgressUI();
            });
        }

        if (refs.volume) {
            refs.volume.addEventListener("input", function () {
                audio.volume = Number(refs.volume.value);
                audio.muted = false;
                updateVolumeUI();
                scheduleSavePrefs();
            });
        }

        if (refs.mute) {
            refs.mute.addEventListener("click", toggleMute);
        }

        if (refs.rate) {
            refs.rate.addEventListener("change", function () {
                var rate = Number(refs.rate.value);
                if (!isFinite(rate) || rate <= 0) rate = 1;
                audio.playbackRate = rate;
                prefs.rate = rate;
                scheduleSavePrefs();
            });
        }

        if (refs.loop) {
            refs.loop.addEventListener("click", toggleRepeatLoopOffline);
        }

        if (refs.ab) {
            refs.ab.addEventListener("click", pressRepeatAbOffline);
        }

        if (refs.close) {
            refs.close.addEventListener("click", closePlayer);
        }

        audio.addEventListener("play", function () {
            updatePlayButton();
            syncMediaSessionState(true);
        });

        audio.addEventListener("pause", function () {
            saveCurrentProgress();
            updatePlayButton();
            syncMediaSessionState(true);
        });

        audio.addEventListener("loadedmetadata", function () {
            if (!state.current) return;
            var duration = Number(audio.duration);

            if (isFinite(duration) && duration > 0) {
                state.current.duration = duration;
                var cardRefs = state.cards[state.current.url];
                if (cardRefs) cardRefs.duration.textContent = formatTime(duration);
                schedulePersist();
            }

            var resume = getProgress(state.current.url);
            if (
                resume > 3 &&
                (!isFinite(duration) || duration <= 0 || resume < duration - 2)
            ) {
                try {
                    audio.currentTime = resume;
                } catch (e) {
                    /* ignore */
                }
            }

            updatePlayerDuration();
            updatePlayerSub();
            syncMediaSessionState(true);
        });

        audio.addEventListener("timeupdate", function () {
            if (
                state.abEnd !== null &&
                !state.seeking &&
                Number(audio.currentTime) >= state.abEnd
            ) {
                try {
                    audio.currentTime = state.abStart;
                } catch (e) {
                    /* ignore */
                }
            }
            updateProgressUI();
            syncMediaSessionState();
            if (!audio.paused) {
                var now = Date.now();
                if (now - state.progressAt > 5000) {
                    state.progressAt = now;
                    saveCurrentProgress();
                }
            }
        });

        audio.addEventListener("durationchange", function () {
            updatePlayerDuration();
            syncMediaSessionState(true);
        });

        audio.addEventListener("seeked", function () {
            updateProgressUI();
            syncMediaSessionState(true);
        });

        audio.addEventListener("ended", function () {
            if (state.loopOne && state.current) {
                try {
                    audio.currentTime = 0;
                } catch (e) {
                    /* ignore */
                }
                beginPlayback();
                return;
            }
            if (state.current) removeProgress(state.current.url);
            updatePlayButton();
            playNext(true);
            syncMediaSessionState(true);
        });

        audio.addEventListener("error", function () {
            if (!state.current) return;
            showToast(strings.playError);
            updatePlayButton();
        });

        audio.addEventListener("volumechange", function () {
            prefs.volume = audio.volume;
            prefs.muted = audio.muted;
            updateVolumeUI();
            scheduleSavePrefs();
        });

        audio.addEventListener("ratechange", function () {
            var rate = Number(audio.playbackRate);
            prefs.rate = rate;
            if (refs.rate && RATES.indexOf(rate) !== -1) refs.rate.value = String(rate);
            scheduleSavePrefs();
            syncMediaSessionState(true);
        });

        function onKeydown(event) {
            if (!state.current) return;
            if (event.ctrlKey || event.metaKey || event.altKey) return;

            var tag = (event.target.tagName || "").toLowerCase();
            if (
                tag === "input" ||
                tag === "textarea" ||
                tag === "select" ||
                tag === "button" ||
                tag === "a"
            ) {
                return;
            }

            if (event.key === " " || event.key === "k" || event.key === "K") {
                event.preventDefault();
                togglePlayback();
            } else if (event.key === "ArrowRight") {
                event.preventDefault();
                seekBy(10);
            } else if (event.key === "ArrowLeft") {
                event.preventDefault();
                seekBy(-10);
            } else if (event.key === "l" || event.key === "L") {
                event.preventDefault();
                toggleRepeatLoopOffline();
            } else if (
                event.key === "a" ||
                event.key === "A" ||
                event.key === "b" ||
                event.key === "B"
            ) {
                event.preventDefault();
                pressRepeatAbOffline();
            } else if (event.key === "m" || event.key === "M") {
                event.preventDefault();
                toggleMute();
            }
        }

        function onVisibilityChange() {
            if (document.hidden) saveCurrentProgress();
            if (document.hidden && state.persistTimer) {
                clearTimeout(state.persistTimer);
                state.persistTimer = null;
                writeStore(state.items);
            }
        }

        function onBeforeUnload() {
            saveCurrentProgress();
            if (state.persistTimer) {
                clearTimeout(state.persistTimer);
                state.persistTimer = null;
                writeStore(state.items);
            }
        }

        window.addEventListener("online", updateNetworkStatus);
        window.addEventListener("offline", updateNetworkStatus);
        window.addEventListener("beforeunload", onBeforeUnload);
        document.addEventListener("keydown", onKeydown);
        document.addEventListener("visibilitychange", onVisibilityChange);

        render();

        function destroy() {
            if (state.destroyed) return;
            state.destroyed = true;

            saveCurrentProgress();
            if (state.persistTimer) {
                clearTimeout(state.persistTimer);
                state.persistTimer = null;
                writeStore(state.items);
            }
            if (state.prefsTimer) clearTimeout(state.prefsTimer);

            if (durationObserver) {
                durationObserver.disconnect();
                durationObserver = null;
            }
            durationQueue = [];
            if (durationAudio) {
                durationAudio.removeAttribute("src");
                try {
                    durationAudio.load();
                } catch (e) {
                    /* ignore */
                }
            }

            audio.pause();
            try {
                audio.removeAttribute("src");
                audio.load();
            } catch (e) {
                /* ignore */
            }
            releaseMediaSession();

            toastTimers.forEach(function (timer) {
                clearTimeout(timer);
            });
            toastTimers = [];

            window.removeEventListener("online", updateNetworkStatus);
            window.removeEventListener("offline", updateNetworkStatus);
            window.removeEventListener("beforeunload", onBeforeUnload);
            document.removeEventListener("keydown", onKeydown);
            document.removeEventListener("visibilitychange", onVisibilityChange);

            if (library._fzOfflineLibrary === controller) {
                delete library._fzOfflineLibrary;
            }
        }

        var controller = {
            library: library,
            destroy: destroy,
        };
        library._fzOfflineLibrary = controller;
        return controller;
    }

    /* --- Start-up ---------------------------------------------------------- */

    var activeLibrary = null;

    function init() {
        if ("serviceWorker" in navigator) {
            navigator.serviceWorker.register("/sw.js").catch(function () {
                /* offline support is unavailable (e.g. insecure origin) */
            });
        }

        Array.prototype.forEach.call(
            document.querySelectorAll("[data-offline-url]"),
            setupToggle
        );

        var library = document.getElementById("offlineList");
        if (library) {
            if (
                activeLibrary &&
                activeLibrary.library === library
            ) {
                return;
            }
            if (activeLibrary) activeLibrary.destroy();
            activeLibrary = renderLibrary(library);
        } else if (activeLibrary) {
            activeLibrary.destroy();
            activeLibrary = null;
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }

    // A page shown by nav.js arrives without running this script again, so its
    // save buttons and saved-audio library are wired up here.
    document.addEventListener("fz:page", init);
})();
