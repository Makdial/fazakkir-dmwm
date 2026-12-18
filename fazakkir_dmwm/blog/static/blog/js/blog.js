/*
 * Behaviour for the blog pages: text size, copy link, print, bookmarks, sorting
 * and the confirmation dialogs of the admin area. Everything is progressive:
 * without this script the pages still read, sort and submit normally.
 */
(function () {
    "use strict";

    var SCALE_KEY = "fz-blog-scale";
    var BOOKMARKS_KEY = "fz-blog-bookmarks";

    function store(key) {
        try { return window.localStorage.getItem(key); } catch (e) { return null; }
    }

    function save(key, value) {
        try { window.localStorage.setItem(key, value); } catch (e) { /* storage unavailable */ }
    }

    function readBookmarks() {
        try { return JSON.parse(store(BOOKMARKS_KEY) || "[]"); } catch (e) { return []; }
    }

    function writeBookmarks(list) {
        save(BOOKMARKS_KEY, JSON.stringify(list));
    }

    /* Text size of an article: A- and A+ scale the body and the choice is remembered. */
    function initTextSize() {
        var article = document.querySelector("[data-bl-article]");
        if (!article) return;

        var scale = parseFloat(store(SCALE_KEY)) || 1;
        var apply = function (value) {
            scale = Math.min(1.5, Math.max(0.85, Math.round(value * 100) / 100));
            article.style.setProperty("--bl-scale", String(scale));
            save(SCALE_KEY, String(scale));
        };
        apply(scale);

        document.querySelectorAll("[data-bl-size]").forEach(function (button) {
            button.addEventListener("click", function () {
                apply(scale + Number(button.dataset.blSize) * 0.1);
            });
        });
    }

    function copyText(text) {
        if (navigator.clipboard && window.isSecureContext) {
            return navigator.clipboard.writeText(text);
        }
        return new Promise(function (resolve, reject) {
            var area = document.createElement("textarea");
            area.value = text;
            area.setAttribute("readonly", "");
            area.style.position = "fixed";
            area.style.opacity = "0";
            document.body.appendChild(area);
            area.select();
            try {
                if (document.execCommand("copy")) resolve();
                else reject(new Error("copy refused"));
            } catch (error) {
                reject(error);
            } finally {
                area.remove();
            }
        });
    }

    function initCopy() {
        document.querySelectorAll("[data-bl-copy]").forEach(function (button) {
            var label = button.textContent;
            button.addEventListener("click", function () {
                copyText(button.dataset.blCopy).then(function () {
                    button.textContent = button.dataset.blCopied || label;
                    window.setTimeout(function () { button.textContent = label; }, 2000);
                }).catch(function () { /* the address stays in the address bar */ });
            });
        });
    }

    function initPrint() {
        document.querySelectorAll("[data-bl-print]").forEach(function (button) {
            button.addEventListener("click", function () { window.print(); });
        });
    }

    /* Bookmarks live in this browser only, so they need no account. */
    function renderSaved() {
        var panel = document.querySelector("[data-bl-saved]");
        if (!panel) return;
        var list = panel.querySelector("[data-bl-saved-list]");
        var items = readBookmarks();
        list.textContent = "";
        panel.hidden = items.length === 0;
        items.forEach(function (item) {
            var li = document.createElement("li");
            var link = document.createElement("a");
            link.href = item.url;
            link.textContent = item.title;
            li.appendChild(link);
            list.appendChild(li);
        });
    }

    function initBookmarks() {
        var buttons = document.querySelectorAll("[data-bl-bookmark]");
        var sync = function (button) {
            var saved = readBookmarks().some(function (item) { return item.url === button.dataset.blUrl; });
            button.setAttribute("aria-pressed", saved ? "true" : "false");
            button.textContent = saved ? button.dataset.blSavedLabel : button.dataset.blLabel;
        };
        buttons.forEach(function (button) {
            button.dataset.blLabel = button.textContent;
            sync(button);
            button.addEventListener("click", function () {
                var items = readBookmarks();
                var exists = items.some(function (item) { return item.url === button.dataset.blUrl; });
                items = exists
                    ? items.filter(function (item) { return item.url !== button.dataset.blUrl; })
                    : [{ url: button.dataset.blUrl, title: button.dataset.blTitle }].concat(items).slice(0, 30);
                writeBookmarks(items);
                buttons.forEach(sync);
            });
        });
        renderSaved();
    }

    /* Sorting submits its form as soon as a new order is picked. */
    function initAutoSubmit() {
        document.querySelectorAll("select[data-autosubmit]").forEach(function (select) {
            select.addEventListener("change", function () { select.form.submit(); });
        });
    }

    function confirmThen(form, options, proceed) {
        if (typeof window.fazakkirConfirm !== "function") {
            proceed();
            return;
        }
        window.fazakkirConfirm(options).then(function (ok) {
            if (!ok) return;
            proceed();
        });
    }

    /* Destructive forms ask first; the dialog comes from base.html (confirm.js). */
    function initConfirmForms() {
        document.querySelectorAll("form[data-confirm]").forEach(function (form) {
            form.addEventListener("submit", function (event) {
                if (form.dataset.confirmed === "1") return;
                event.preventDefault();
                confirmThen(form, {
                    title: form.dataset.confirmTitle || "",
                    message: form.dataset.confirmMessage || "",
                    confirmLabel: form.dataset.confirmLabel || "",
                    danger: true,
                }, function () {
                    form.dataset.confirmed = "1";
                    if (form.requestSubmit) form.requestSubmit();
                    else form.submit();
                });
            });
        });
    }

    /* The bulk form on the article list: select all, and confirm before deleting. */
    function initBulk() {
        var form = document.querySelector("form[data-bl-bulk]");
        if (!form) return;

        var all = form.querySelector("[data-bl-check-all]");
        if (all) {
            all.addEventListener("change", function () {
                form.querySelectorAll("input[name='ids']").forEach(function (box) {
                    box.checked = all.checked;
                });
            });
        }

        form.addEventListener("submit", function (event) {
            var action = form.querySelector("select[name='action']");
            var selected = form.querySelectorAll("input[name='ids']:checked").length;
            if (!selected) {
                event.preventDefault();
                return;
            }
            if (action && action.value === "delete" && form.dataset.confirmed !== "1") {
                event.preventDefault();
                confirmThen(form, {
                    title: form.dataset.deleteTitle || "",
                    message: form.dataset.deleteMessage || "",
                    confirmLabel: form.dataset.deleteLabel || "",
                    danger: true,
                }, function () {
                    form.dataset.confirmed = "1";
                    form.submit();
                });
            }
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        initTextSize();
        initCopy();
        initPrint();
        initBookmarks();
        initAutoSubmit();
        initConfirmForms();
        initBulk();
    });
})();
