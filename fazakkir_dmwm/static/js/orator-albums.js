/*
 * Orator photo albums: upload previews + drag-and-drop, the gallery
 * lightbox, and confirmation dialogs for destructive admin actions.
 *
 * Dropzones are <label class="album-dropzone"> elements wrapping a file
 * input; previews go into the [data-photo-preview] element inside the same
 * form. The lightbox reads its pictures from the [data-album-photo]
 * figures on the page, so the markup stays the single source of truth.
 */
(function () {
    "use strict";

    /* --- Upload: preview chosen pictures, accept drops ------------------- */

    function renderPreview(form, input) {
        var box = form.querySelector("[data-photo-preview]");
        if (!box) return;
        box.innerHTML = "";
        Array.prototype.forEach.call(input.files || [], function (file) {
            var figure = document.createElement("figure");
            var img = document.createElement("img");
            img.alt = "";
            img.loading = "lazy";
            img.src = URL.createObjectURL(file);
            img.onload = function () { URL.revokeObjectURL(img.src); };
            var caption = document.createElement("figcaption");
            caption.textContent = file.name;
            caption.title = file.name;
            figure.appendChild(img);
            figure.appendChild(caption);
            box.appendChild(figure);
        });
    }

    document.querySelectorAll("form[data-photo-upload]").forEach(function (form) {
        var input = form.querySelector('input[type="file"][multiple]');
        var dropzone = form.querySelector(".album-dropzone");
        if (!input) return;

        input.addEventListener("change", function () {
            renderPreview(form, input);
        });

        if (dropzone && window.DataTransfer) {
            ["dragenter", "dragover"].forEach(function (eventName) {
                dropzone.addEventListener(eventName, function (event) {
                    event.preventDefault();
                    dropzone.classList.add("is-dragging");
                });
            });
            ["dragleave", "drop"].forEach(function (eventName) {
                dropzone.addEventListener(eventName, function (event) {
                    event.preventDefault();
                    dropzone.classList.remove("is-dragging");
                });
            });
            dropzone.addEventListener("drop", function (event) {
                var files = event.dataTransfer && event.dataTransfer.files;
                if (!files || !files.length) return;
                var transfer = new DataTransfer();
                Array.prototype.forEach.call(files, function (file) {
                    if (file.type.indexOf("image/") === 0) transfer.items.add(file);
                });
                if (transfer.files.length) {
                    input.files = transfer.files;
                    renderPreview(form, input);
                }
            });
        }

        form.addEventListener("submit", function () {
            var button = form.querySelector('[type="submit"]');
            if (button) {
                button.disabled = true;
                button.dataset.label = button.textContent;
                button.textContent = button.dataset.uploading || button.textContent;
            }
        });
    });

    /* --- Destructive actions ask first (fazakkirConfirm, from base) ------ */

    document.querySelectorAll("form[data-confirm]").forEach(function (form) {
        form.addEventListener("submit", function (event) {
            if (form.dataset.confirmed === "1" || typeof window.fazakkirConfirm !== "function") return;
            event.preventDefault();
            window.fazakkirConfirm({
                title: form.dataset.confirmTitle || form.dataset.confirm || "Are you sure?",
                message: form.dataset.confirmMessage || "",
                confirmLabel: form.dataset.confirmLabel || "Delete",
            }).then(function (ok) {
                if (!ok) return;
                form.dataset.confirmed = "1";
                form.submit();
            });
        });
    });

    /* --- Lightbox ---------------------------------------------------------- */

    var figures = Array.prototype.slice.call(
        document.querySelectorAll("[data-album-photo]")
    );
    var lightbox = document.getElementById("albumLightbox");
    if (!figures.length || !lightbox) return;

    var image = lightbox.querySelector(".album-lightbox-img");
    var captionEl = lightbox.querySelector(".album-lightbox-caption");
    var counterEl = lightbox.querySelector(".album-lightbox-counter");
    var downloadEl = lightbox.querySelector(".album-lightbox-download");
    var prevBtn = lightbox.querySelector(".album-lightbox-prev");
    var nextBtn = lightbox.querySelector(".album-lightbox-next");
    var closeBtn = lightbox.querySelector(".album-lightbox-close");
    var current = 0;
    var lastFocused = null;

    function show(index) {
        current = (index + figures.length) % figures.length;
        var figure = figures[current];
        image.src = figure.dataset.full || "";
        image.alt = figure.dataset.caption || "";
        captionEl.textContent = figure.dataset.caption || "";
        captionEl.hidden = !figure.dataset.caption;
        counterEl.textContent = (current + 1) + " / " + figures.length;
        if (figure.dataset.download) {
            downloadEl.href = figure.dataset.download;
            downloadEl.hidden = false;
        } else {
            downloadEl.hidden = true;
        }
        prevBtn.hidden = figures.length < 2;
        nextBtn.hidden = figures.length < 2;
    }

    function open(index) {
        lastFocused = document.activeElement;
        show(index);
        lightbox.hidden = false;
        document.body.style.overflow = "hidden";
        closeBtn.focus();
    }

    function close() {
        lightbox.hidden = true;
        document.body.style.overflow = "";
        if (lastFocused && lastFocused.focus) lastFocused.focus();
    }

    figures.forEach(function (figure, index) {
        var button = figure.querySelector("[data-album-open]");
        if (button) {
            button.addEventListener("click", function () { open(index); });
        }
    });

    prevBtn.addEventListener("click", function () { show(current - 1); });
    nextBtn.addEventListener("click", function () { show(current + 1); });
    closeBtn.addEventListener("click", close);
    lightbox.addEventListener("click", function (event) {
        if (event.target === lightbox) close();
    });

    document.addEventListener("keydown", function (event) {
        if (lightbox.hidden) return;
        if (event.key === "Escape") close();
        else if (event.key === "ArrowLeft") show(current - 1);
        else if (event.key === "ArrowRight") show(current + 1);
    });

    /* Swipe left/right through the pictures on touch screens. */
    var touchX = null;
    lightbox.addEventListener("touchstart", function (event) {
        touchX = event.changedTouches[0].clientX;
    }, { passive: true });
    lightbox.addEventListener("touchend", function (event) {
        if (touchX === null) return;
        var dx = event.changedTouches[0].clientX - touchX;
        if (Math.abs(dx) > 48) show(current + (dx < 0 ? 1 : -1));
        touchX = null;
    }, { passive: true });
})();
