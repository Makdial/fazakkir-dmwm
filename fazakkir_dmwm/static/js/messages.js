/**
 * Private messages. The newest message stays in view, and the reply box grows
 * as it is typed in. Enter sends the message and Shift+Enter starts a new line
 * (on touch screens Enter always starts a new line). A message the server
 * refuses stays in the box, so nothing typed is lost.
 */
(function () {
    "use strict";

    var thread = document.getElementById("msgThread");
    if (thread) thread.scrollTop = thread.scrollHeight;

    var composer = document.getElementById("msgComposer");
    if (!composer) return;

    var field = composer.querySelector("textarea");
    var button = composer.querySelector(".msg-send");
    var counter = composer.querySelector(".msg-count");
    var MAX_HEIGHT = 160;
    var NEAR_LIMIT = 200;
    var touch = window.matchMedia("(hover: none)").matches;

    var store = null;
    try {
        store = window.sessionStorage;
    } catch (error) {
        store = null;
    }
    var draftKey = "fz-message-draft:" + window.location.pathname;
    var pendingKey = draftKey + ":pending";

    if (store) {
        var refused = document.querySelector(".messages .error") !== null;
        if (store.getItem(pendingKey)) {
            store.removeItem(pendingKey);
            if (!refused) store.removeItem(draftKey);
        }
        var draft = store.getItem(draftKey);
        if (draft) field.value = draft;
    }

    function resize() {
        field.style.height = "auto";
        var border = field.offsetHeight - field.clientHeight;
        var wanted = field.scrollHeight + border;
        field.style.height = Math.min(wanted, MAX_HEIGHT) + "px";
        field.style.overflowY = wanted > MAX_HEIGHT ? "auto" : "hidden";
    }

    function update() {
        var length = field.value.length;
        var left = field.maxLength - length;
        button.disabled = !field.value.trim();
        if (counter) {
            counter.hidden = left > NEAR_LIMIT;
            counter.textContent = length + " / " + field.maxLength;
            counter.classList.toggle("is-near", left <= 50);
        }
        resize();
    }

    field.addEventListener("input", function () {
        if (store) {
            if (field.value) store.setItem(draftKey, field.value);
            else store.removeItem(draftKey);
        }
        update();
    });

    field.addEventListener("keydown", function (event) {
        if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
        if (touch && !event.ctrlKey && !event.metaKey) return;
        event.preventDefault();
        if (!field.value.trim()) return;
        if (composer.requestSubmit) composer.requestSubmit();
        else button.click();
    });

    composer.addEventListener("submit", function (event) {
        if (!field.value.trim()) {
            event.preventDefault();
            return;
        }
        if (store) store.setItem(pendingKey, "1");
        button.disabled = true;
    });

    window.addEventListener("pageshow", update);

    update();
    if (!touch) field.focus({ preventScroll: true });
})();
