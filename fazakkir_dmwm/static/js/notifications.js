/**
 * Site-wide message notifications.
 *
 * Polls the signed-in account's unread conversations so the Messages badges in
 * the navbar and dashboard tabs stay current on every page, and raises a small
 * toast (plus a browser notification when the visitor allowed them) when a new
 * message arrives. The messages pages already refresh their own lists through
 * messages.js, which announces changes with the "fz:messages-changed" event so
 * the badges catch up straight away. Visitors only see their own conversations;
 * staff only see threads with the administrators where a visitor wrote last.
 */
(function () {
    "use strict";

    var script = document.currentScript;
    if (!script) {
        var scripts = document.querySelectorAll("script[data-notify-url]");
        script = scripts.length ? scripts[scripts.length - 1] : null;
    }
    if (!script) return;
    var url = script.getAttribute("data-notify-url");
    if (!url) return;

    var POLL_MS = 15000;
    var MAX_BACKOFF_MS = 60000;
    var TOAST_MS = 8000;
    var TOAST_LEAVE_MS = 220;
    var MAX_TOASTS = 4;
    var REGION_LABEL = script.getAttribute("data-notify-region") || "Notifications";
    var titleTemplate = script.getAttribute("data-notify-title") || "%(name)s";
    var dismissLabel = script.getAttribute("data-notify-dismiss") || "Dismiss";
    var enableLabel = script.getAttribute("data-notify-enable") || "";
    var onLabel = script.getAttribute("data-notify-on") || "";
    var blockedLabel = script.getAttribute("data-notify-blocked") || "";
    var iconUrl = script.getAttribute("data-notify-icon") || "";
    var ADMIN_ICON =
        '<svg viewBox="0 0 24 24" focusable="false"><path d="M12 2 4 5v6c0 5.25 3.4 10.1 8 11 4.6-.9 8-5.75 8-11V5z"/></svg>';
    var CLOSE_ICON =
        '<svg viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M19 6.41 17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/></svg>';

    var seen = {};
    var baseline = false;
    var unread = 0;
    var baseTitle = cleanTitle(document.title);
    var failures = 0;
    var busy = false;
    var queued = false;
    var timer = null;

    function format(template, name) {
        return String(template).replace("%(name)s", name);
    }

    function cleanTitle(text) {
        return String(text || "").replace(/^\(\d+\+?\)\s*/, "");
    }

    /* --- Badges and tab title ------------------------------------------- */

    function updateBadges() {
        var links = document.querySelectorAll("[data-messages-link]");
        for (var index = 0; index < links.length; index++) {
            var link = links[index];
            var badge = link.querySelector("[data-unread-badge]");
            if (unread > 0) {
                if (!badge) {
                    badge = document.createElement("span");
                    badge.className = "nav-messages-count";
                    badge.setAttribute("data-unread-badge", "");
                    link.appendChild(badge);
                }
                var text = String(unread);
                if (badge.textContent !== text) badge.textContent = text;
            } else if (badge) {
                badge.remove();
            }
        }
    }

    function updateTitle() {
        document.title = unread > 0 ? "(" + unread + ") " + baseTitle : baseTitle;
    }

    function refreshChrome() {
        updateBadges();
        updateTitle();
    }

    /* --- In-page toasts -------------------------------------------------- */

    function toaster() {
        var box = document.getElementById("fzMsgToaster");
        if (!box) {
            box = document.createElement("div");
            box.id = "fzMsgToaster";
            box.className = "fz-msg-toaster";
            box.setAttribute("role", "region");
            box.setAttribute("aria-label", REGION_LABEL);
            box.setAttribute("aria-live", "polite");
            document.body.appendChild(box);
        }
        return box;
    }

    function dismissToast(toast) {
        if (!toast || toast.classList.contains("is-leaving")) return;
        toast.classList.add("is-leaving");
        setTimeout(function () {
            if (toast.parentNode) toast.parentNode.removeChild(toast);
        }, TOAST_LEAVE_MS);
    }

    function avatarNode(avatar) {
        var node = document.createElement("span");
        var tone = avatar && typeof avatar.tone === "number" ? avatar.tone : 0;
        node.className =
            "msg-avatar fz-msg-toast-avatar msg-tone-" +
            tone +
            (avatar && avatar.icon ? " is-admin" : "");
        node.setAttribute("aria-hidden", "true");
        if (avatar && avatar.icon) node.innerHTML = ADMIN_ICON;
        else node.textContent = (avatar && avatar.initial) || "?";
        return node;
    }

    function showToast(item) {
        var box = toaster();
        var toast = document.createElement("div");
        toast.className = "fz-msg-toast";
        toast.setAttribute("data-conversation", String(item.conversation));

        var link = document.createElement("a");
        link.className = "fz-msg-toast-link";
        link.href = item.url;

        var body = document.createElement("span");
        body.className = "fz-msg-toast-body";
        var title = document.createElement("span");
        title.className = "fz-msg-toast-title";
        title.textContent = format(titleTemplate, item.sender);
        var preview = document.createElement("span");
        preview.className = "fz-msg-toast-preview";
        preview.textContent = item.preview;
        body.appendChild(title);
        body.appendChild(preview);

        link.appendChild(avatarNode(item.avatar));
        link.appendChild(body);
        link.addEventListener("click", function () {
            dismissToast(toast);
        });

        var close = document.createElement("button");
        close.type = "button";
        close.className = "fz-msg-toast-close";
        close.setAttribute("aria-label", dismissLabel);
        close.title = dismissLabel;
        close.innerHTML = CLOSE_ICON;
        close.addEventListener("click", function (event) {
            event.preventDefault();
            event.stopPropagation();
            dismissToast(toast);
        });

        toast.appendChild(link);
        toast.appendChild(close);
        box.appendChild(toast);
        while (box.children.length > MAX_TOASTS) {
            box.removeChild(box.firstChild);
        }

        var removeTimer = null;
        function scheduleRemove(delay) {
            clearTimeout(removeTimer);
            removeTimer = setTimeout(function () {
                dismissToast(toast);
            }, delay);
        }
        toast.addEventListener("mouseenter", function () {
            clearTimeout(removeTimer);
        });
        toast.addEventListener("mouseleave", function () {
            scheduleRemove(3000);
        });
        toast.addEventListener("focusin", function () {
            clearTimeout(removeTimer);
        });
        toast.addEventListener("focusout", function () {
            scheduleRemove(3000);
        });
        scheduleRemove(TOAST_MS);
    }

    /* --- Browser notifications ------------------------------------------ */

    function browserNotify(item) {
        if (!hasBrowserNotifications() || Notification.permission !== "granted") return;
        var heading = format(titleTemplate, item.sender);
        var options = {
            body: item.preview,
            tag: "fz-message-" + item.conversation,
            data: { url: item.url, conversation: item.conversation },
        };
        if (iconUrl) options.icon = iconUrl;

        function fallback() {
            try {
                var note = new Notification(heading, options);
                note.onclick = function () {
                    window.focus();
                    window.location.href = item.url;
                    note.close();
                };
            } catch (error) {
                /* the browser refused a page-level notification */
            }
        }

        if (navigator.serviceWorker && navigator.serviceWorker.ready) {
            navigator.serviceWorker.ready
                .then(function (registration) {
                    if (registration && typeof registration.showNotification === "function") {
                        return registration.showNotification(heading, options).catch(fallback);
                    }
                    fallback();
                    return undefined;
                })
                .catch(fallback);
        } else {
            fallback();
        }
    }

    /* --- Permission toggle on the messages pages ------------------------ */

    function hasBrowserNotifications() {
        if (typeof window.Notification === "undefined") return false;
        if (Notification.permission !== "default") return true;
        return typeof Notification.requestPermission === "function";
    }

    function updateToggles() {
        var buttons = document.querySelectorAll("[data-notify-toggle]");
        if (!buttons.length) return;
        var supported = hasBrowserNotifications();
        var permission = supported ? Notification.permission : "unsupported";
        for (var index = 0; index < buttons.length; index++) {
            var button = buttons[index];
            if (!supported) {
                button.hidden = true;
                continue;
            }
            button.hidden = false;
            var text = button.querySelector("[data-notify-toggle-text]");
            var label =
                permission === "granted"
                    ? onLabel
                    : permission === "denied"
                      ? blockedLabel
                      : enableLabel;
            if (text && label) text.textContent = label;
            button.disabled = permission !== "default";
            button.classList.toggle("is-on", permission === "granted");
            button.classList.toggle("is-blocked", permission === "denied");
            button.setAttribute("data-permission", permission);
        }
    }

    function askPermission() {
        return new Promise(function (resolve) {
            var settled = false;
            function finish(value) {
                if (settled) return;
                settled = true;
                resolve(value);
            }
            try {
                var result = Notification.requestPermission(finish);
                if (result && typeof result.then === "function") {
                    result.then(finish, function () {
                        finish("denied");
                    });
                }
            } catch (error) {
                finish("denied");
            }
        });
    }

    document.addEventListener("click", function (event) {
        var target = event.target;
        var button = target && target.closest ? target.closest("[data-notify-toggle]") : null;
        if (!button || button.disabled) return;
        if (!hasBrowserNotifications() || Notification.permission !== "default") return;
        askPermission().then(function () {
            updateToggles();
        });
    });

    /* --- Polling --------------------------------------------------------- */

    function announce(item) {
        var thread = document.getElementById("msgThread");
        var active = thread ? thread.getAttribute("data-conversation-id") : "";
        var reading =
            active && String(active) === String(item.conversation) && !document.hidden;
        if (reading) return;
        showToast(item);
        browserNotify(item);
    }

    function apply(data) {
        unread = Math.max(0, parseInt(data && data.unread, 10) || 0);
        refreshChrome();
        var items = data && data.items && data.items.length ? data.items : [];
        if (!baseline) {
            baseline = true;
            for (var index = 0; index < items.length; index++) {
                if (items[index] && items[index].id !== undefined) seen[items[index].id] = true;
            }
            return;
        }
        for (var position = 0; position < items.length; position++) {
            var item = items[position];
            if (!item || item.id === undefined || seen[item.id]) continue;
            seen[item.id] = true;
            announce(item);
        }
    }

    function schedule(delay) {
        clearTimeout(timer);
        timer = setTimeout(poll, delay);
    }

    function poll() {
        busy = true;
        queued = false;
        fetch(url, {
            credentials: "same-origin",
            cache: "no-store",
            headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
        })
            .then(function (response) {
                if (!response.ok) throw new Error("HTTP " + response.status);
                return response.json();
            })
            .then(function (data) {
                failures = 0;
                apply(data);
            })
            .catch(function () {
                failures += 1;
            })
            .then(function () {
                busy = false;
                updateToggles();
                if (queued) refresh();
                else schedule(Math.min(POLL_MS * (failures + 1), MAX_BACKOFF_MS));
            });
    }

    function refresh() {
        if (busy) {
            queued = true;
            return;
        }
        clearTimeout(timer);
        poll();
    }

    document.addEventListener("fz:messages-changed", refresh);
    document.addEventListener("fz:page", function () {
        baseTitle = cleanTitle(document.title);
        refreshChrome();
        updateToggles();
    });
    document.addEventListener("visibilitychange", function () {
        if (!document.hidden) refresh();
    });
    window.addEventListener("online", refresh);
    window.addEventListener("pageshow", function (event) {
        if (event.persisted) refresh();
    });

    refreshChrome();
    updateToggles();
    refresh();
})();
