/*
 * "Install the app" prompt.
 *
 * Fazakkir is installable (manifest + service worker), but browsers only
 * fire their own install UI when they feel like it, and on iPhone/iPad —
 * where there is no install prompt at all — never. This shows one calm,
 * dismissible banner:
 *
 * - Chromium/Android/desktop: when the browser offers its install event,
 *   an Install button triggers the real system dialog.
 * - iPhone/iPad Safari: the same banner with the Share → Add to Home
 *   Screen steps, since that is the only way to install there.
 *
 * A visitor who dismisses it (or installs) is never nagged again, and the
 * banner never appears inside the installed app itself.
 */
(function () {
    "use strict";

    var DISMISS_KEY = "fazakkir-install-dismissed";

    var deferredPrompt = null;
    var banner = null;
    var initialized = false;

    function isStandalone() {
        if (window.matchMedia && window.matchMedia("(display-mode: standalone)").matches) {
            return true;
        }
        return window.navigator.standalone === true;
    }

    function wasDismissed() {
        try {
            return localStorage.getItem(DISMISS_KEY) === "1";
        } catch (e) {
            return false;
        }
    }

    function rememberDismissed() {
        try {
            localStorage.setItem(DISMISS_KEY, "1");
        } catch (e) {
            /* storage unavailable; the banner simply stays quiet this visit */
        }
    }

    function isIos() {
        var ua = navigator.userAgent || "";
        return /iphone|ipad|ipod/i.test(ua);
    }

    function hide() {
        if (banner) banner.hidden = true;
    }

    function show() {
        if (!banner || isStandalone() || wasDismissed()) return;
        banner.hidden = false;
    }

    function init() {
        if (initialized) return;
        initialized = true;

        banner = document.getElementById("installBanner");
        if (!banner) return;

        var accept = document.getElementById("installAccept");
        var dismiss = document.getElementById("installDismiss");
        var text = document.getElementById("installText");

        if (dismiss) {
            dismiss.addEventListener("click", function () {
                rememberDismissed();
                hide();
            });
        }

        if (accept) {
            accept.addEventListener("click", function () {
                if (!deferredPrompt) return;
                deferredPrompt.prompt();
                var choice = deferredPrompt.userChoice;
                deferredPrompt = null;
                hide();
                if (choice && typeof choice.then === "function") {
                    choice.then(function (result) {
                        if (result && result.outcome === "accepted") {
                            rememberDismissed();
                        }
                    });
                }
            });
        }

        // Chromium fires this when its install criteria are met; taking the
        // event over lets the banner's own button run the system dialog.
        window.addEventListener("beforeinstallprompt", function (event) {
            event.preventDefault();
            deferredPrompt = event;
            show();
        });

        window.addEventListener("appinstalled", function () {
            rememberDismissed();
            hide();
        });

        // iOS Safari has no install prompt to defer, so explain the manual
        // steps instead — but only where they can actually be followed.
        if (isIos() && !isStandalone() && !wasDismissed()) {
            if (text && banner.getAttribute("data-ios-text")) {
                text.textContent = banner.getAttribute("data-ios-text");
            }
            if (accept) accept.hidden = true;
            show();
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
