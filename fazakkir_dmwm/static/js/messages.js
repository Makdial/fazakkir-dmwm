/**
 * Private messages. A message is sent in the background, and the open thread
 * and the conversation list refresh by themselves, so new messages and read
 * receipts appear without a reload. Enter sends the message and Shift+Enter
 * starts a new line (on touch screens Enter always starts a new line). A message
 * the server refuses goes back into the box, so nothing typed is lost. The video
 * button inserts a video's link at the cursor, and the microphone records a
 * voice message and sends it when recording stops.
 */
(function () {
    "use strict";

    var POLL_MS = 4000;
    var MAX_BACKOFF_MS = 30000;
    var NEAR_BOTTOM_PX = 80;
    var MAX_HEIGHT = 160;
    var NEAR_LIMIT = 200;
    var SEARCH_DELAY_MS = 250;

    var thread = document.getElementById("msgThread");
    var list = document.querySelector("[data-live-list]");
    if (!thread && !list) return;

    var jump = document.getElementById("msgJump");
    var updatesUrl = thread
        ? thread.getAttribute("data-updates-url")
        : list.getAttribute("data-list-updates");
    var version = thread ? thread.getAttribute("data-version") : "";
    var pending = [];
    var timer = null;
    var busy = false;
    var queued = false;
    var failures = 0;

    function has(value) {
        return value !== null && value !== undefined;
    }

    function nearBottom() {
        return thread.scrollHeight - thread.scrollTop - thread.clientHeight <= NEAR_BOTTOM_PX;
    }

    function scrollDown() {
        thread.scrollTop = thread.scrollHeight;
        if (jump) jump.hidden = true;
    }

    function lastId() {
        var items = thread.querySelectorAll("[data-id]");
        return items.length ? items[items.length - 1].getAttribute("data-id") : "";
    }

    /* Messages still being sent stay at the end of the thread after a refresh. */
    function settle() {
        pending = pending.filter(function (node) {
            if (node.hasAttribute("data-done")) {
                node.remove();
                return false;
            }
            thread.appendChild(node);
            return true;
        });
    }

    function apply(data) {
        if (thread) {
            var replaced = has(data.thread_html);
            var before = replaced ? lastId() : "";
            var stick = replaced && nearBottom();
            if (replaced) thread.innerHTML = data.thread_html;
            settle();
            if (replaced && lastId() !== before) {
                if (stick) scrollDown();
                else if (jump) jump.hidden = false;
            }
            if (data.thread_version) version = data.thread_version;
        }
        var current = document.querySelector("[data-live-list]");
        if (current && has(data.sidebar_html)) current.outerHTML = data.sidebar_html;
    }

    function schedule(delay) {
        clearTimeout(timer);
        timer = setTimeout(poll, delay);
    }

    function refresh() {
        if (busy) {
            queued = true;
            return;
        }
        clearTimeout(timer);
        poll();
    }

    function poll() {
        if (document.hidden) return;
        busy = true;
        queued = false;
        var params = new URLSearchParams();
        if (thread) params.set("thread", version);
        var sidebar = document.querySelector("[data-live-list]");
        if (sidebar) params.set("sidebar", sidebar.getAttribute("data-version") || "");
        fetch(updatesUrl + "?" + params.toString(), {
            credentials: "same-origin",
            headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
        })
            .then(function (response) {
                if (!response.ok) throw new Error("HTTP " + response.status);
                return response.json();
            })
            .then(function (data) {
                failures = 0;
                apply(data);
                // Let the site-wide badge and notification poll refresh at once.
                if (has(data.thread_html) || has(data.sidebar_html)) {
                    document.dispatchEvent(new CustomEvent("fz:messages-changed"));
                }
            })
            .catch(function () {
                failures += 1;
            })
            .then(function () {
                busy = false;
                if (queued) refresh();
                else schedule(Math.min(POLL_MS * (1 + failures), MAX_BACKOFF_MS));
            });
    }

    if (thread) {
        scrollDown();
        thread.addEventListener("scroll", function () {
            if (jump && nearBottom()) jump.hidden = true;
        });
    }
    if (jump) jump.addEventListener("click", scrollDown);
    document.addEventListener("visibilitychange", function () {
        if (!document.hidden) refresh();
    });
    schedule(POLL_MS);

    var composer = document.getElementById("msgComposer");
    if (composer && thread) setupComposer(composer);

    function setupComposer(composer) {
        var field = composer.querySelector("textarea");
        var button = composer.querySelector(".msg-send");
        var counter = composer.querySelector(".msg-count");
        var errorLine = composer.querySelector(".msg-error");
        var tool = composer.querySelector("[data-video-tool]");
        var audioTool = composer.querySelector("[data-audio-tool]");
        var recordingBar = composer.querySelector(".msg-recording");
        var recordingTime = composer.querySelector(".msg-recording-time");
        var recordingCancel = composer.querySelector(".msg-recording-cancel");
        var picker = composer.querySelector(".msg-picker");
        var search = picker.querySelector(".msg-picker-search");
        var closeButton = picker.querySelector(".msg-picker-close");
        var caption = picker.querySelector(".msg-picker-caption");
        var results = picker.querySelector(".msg-picker-list");
        var noResults = picker.querySelector(".msg-picker-empty");
        var noResultsText = noResults.textContent;
        var touch = window.matchMedia("(hover: none)").matches;
        var draftKey = "fz-message-draft:" + window.location.pathname;
        var searchTimer = null;
        var searchSeq = 0;
        var recorder = null;
        var mediaStream = null;
        var audioChunks = [];
        var recordedType = "audio/webm";
        var recordingStartedAt = 0;
        var recordingTimer = null;
        var discardRecording = false;
        var maxSeconds = parseInt(composer.getAttribute("data-max-seconds"), 10) || 180;
        var recordLabel = audioTool ? audioTool.getAttribute("aria-label") || "" : "";
        var stopLabel = audioTool ? audioTool.getAttribute("data-stop-label") || recordLabel : "";
        var canRecord = Boolean(
            audioTool &&
                recordingBar &&
                navigator.mediaDevices &&
                navigator.mediaDevices.getUserMedia &&
                window.MediaRecorder
        );
        if (canRecord) audioTool.hidden = false;

        var store = null;
        try {
            store = window.sessionStorage;
        } catch (error) {
            store = null;
        }

        function saveDraft() {
            if (!store) return;
            if (field.value) store.setItem(draftKey, field.value);
            else store.removeItem(draftKey);
        }

        function showError(text) {
            errorLine.textContent = text;
            errorLine.hidden = false;
        }

        function clearError() {
            errorLine.hidden = true;
            errorLine.textContent = "";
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
            button.disabled = Boolean(recorder) || !field.value.trim();
            if (counter) {
                counter.hidden = left > NEAR_LIMIT;
                counter.textContent = length + " / " + field.maxLength;
                counter.classList.toggle("is-near", left <= 50);
            }
            resize();
        }

        function addPending(text) {
            var empty = thread.querySelector(".msg-thread-empty");
            if (empty) empty.remove();
            var node = document.createElement("div");
            node.className = "msg-pending";
            var bubble = document.createElement("div");
            bubble.className = "msg-pending-bubble";
            bubble.textContent = text;
            var label = document.createElement("p");
            label.className = "msg-pending-label";
            label.textContent = composer.getAttribute("data-sending") || "";
            node.appendChild(bubble);
            node.appendChild(label);
            thread.appendChild(node);
            pending.push(node);
            return node;
        }

        function parseReply(response) {
            return response.json().then(
                function (payload) {
                    return {
                        ok: response.ok && !!payload && payload.ok === true,
                        error: payload ? payload.error : "",
                    };
                },
                function () {
                    return { ok: false, error: "" };
                }
            );
        }

        function sendMessage() {
            var original = field.value;
            var form = new FormData(composer);
            var node = addPending(original.trim());
            clearError();
            field.value = "";
            saveDraft();
            update();
            scrollDown();
            fetch(composer.action, {
                method: "POST",
                body: form,
                credentials: "same-origin",
                headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
            })
                .then(parseReply, function () {
                    return { ok: false, error: "" };
                })
                .then(function (result) {
                    node.setAttribute("data-done", "");
                    if (result.ok) {
                        refresh();
                        return;
                    }
                    if (!field.value.trim()) field.value = original;
                    saveDraft();
                    update();
                    showError(result.error || composer.getAttribute("data-error"));
                    settle();
                    field.focus();
                });
        }

        function formatDuration(seconds) {
            var total = Math.max(0, Math.floor(seconds));
            var minutes = Math.floor(total / 60);
            var rest = total % 60;
            return minutes + ":" + (rest < 10 ? "0" : "") + rest;
        }

        function releaseStream() {
            if (!mediaStream) return;
            var tracks = mediaStream.getTracks();
            for (var index = 0; index < tracks.length; index++) tracks[index].stop();
            mediaStream = null;
        }

        function resetRecordingUI() {
            clearInterval(recordingTimer);
            recordingTimer = null;
            composer.classList.remove("is-recording");
            if (recordingBar) recordingBar.hidden = true;
            if (audioTool) {
                audioTool.classList.remove("is-recording");
                audioTool.setAttribute("aria-pressed", "false");
                audioTool.setAttribute("aria-label", recordLabel);
                audioTool.setAttribute("title", recordLabel);
            }
            field.disabled = false;
            update();
        }

        function sendAudio(blob, seconds) {
            var template = composer.getAttribute("data-voice-duration") || "";
            var durationText = formatDuration(seconds);
            var pendingText = template.indexOf("%(length)s") !== -1
                ? template.replace("%(length)s", durationText)
                : (composer.getAttribute("data-voice") || "") + " (" + durationText + ")";
            var node = addPending(pendingText);
            clearError();
            scrollDown();

            var form = new FormData();
            var token = composer.querySelector('input[name="csrfmiddlewaretoken"]');
            if (token) form.append("csrfmiddlewaretoken", token.value);
            var type = blob.type || "audio/webm";
            var extension = "webm";
            if (type.indexOf("mp4") !== -1) extension = "m4a";
            else if (type.indexOf("ogg") !== -1) extension = "ogg";
            form.append("audio", blob, "voice-note." + extension);
            form.append("duration", String(seconds));

            fetch(composer.action, {
                method: "POST",
                body: form,
                credentials: "same-origin",
                headers: { Accept: "application/json", "X-Requested-With": "XMLHttpRequest" },
            })
                .then(parseReply, function () {
                    return { ok: false, error: "" };
                })
                .then(function (result) {
                    node.setAttribute("data-done", "");
                    if (result.ok) {
                        refresh();
                        return;
                    }
                    showError(result.error || composer.getAttribute("data-error"));
                    settle();
                });
        }

        function updateRecordingTime() {
            if (!recorder) return;
            var elapsed = (Date.now() - recordingStartedAt) / 1000;
            if (recordingTime) recordingTime.textContent = formatDuration(elapsed);
            if (elapsed >= maxSeconds) stopRecording(false);
        }

        function startRecording() {
            if (!canRecord || recorder) return;
            clearError();
            if (picker && !picker.hidden) closePicker(false);
            navigator.mediaDevices.getUserMedia({ audio: true }).then(
                function (stream) {
                    if (recorder || !canRecord) {
                        var stray = stream.getTracks();
                        for (var index = 0; index < stray.length; index++) stray[index].stop();
                        return;
                    }
                    mediaStream = stream;
                    audioChunks = [];
                    discardRecording = false;
                    var options = {};
                    var choices = [
                        "audio/webm;codecs=opus",
                        "audio/webm",
                        "audio/ogg;codecs=opus",
                        "audio/mp4",
                    ];
                    if (window.MediaRecorder.isTypeSupported) {
                        for (var choice = 0; choice < choices.length; choice++) {
                            if (window.MediaRecorder.isTypeSupported(choices[choice])) {
                                options.mimeType = choices[choice];
                                break;
                            }
                        }
                    }
                    try {
                        recorder = options.mimeType
                            ? new MediaRecorder(stream, options)
                            : new MediaRecorder(stream);
                    } catch (error) {
                        releaseStream();
                        showError(composer.getAttribute("data-record-error"));
                        return;
                    }
                    recordedType = recorder.mimeType || options.mimeType || "audio/webm";
                    recorder.addEventListener("dataavailable", function (event) {
                        if (event.data && event.data.size) audioChunks.push(event.data);
                    });
                    recorder.addEventListener("stop", function () {
                        var chunks = audioChunks;
                        var type = recordedType;
                        var discarded = discardRecording;
                        var seconds = Math.max(
                            1,
                            Math.round((Date.now() - recordingStartedAt) / 1000)
                        );
                        audioChunks = [];
                        discardRecording = false;
                        recorder = null;
                        releaseStream();
                        resetRecordingUI();
                        if (discarded || !chunks.length) return;
                        var blob = new Blob(chunks, { type: type });
                        if (!blob.size) {
                            showError(composer.getAttribute("data-record-error"));
                            return;
                        }
                        sendAudio(blob, seconds);
                    });
                    recorder.addEventListener("error", function () {
                        showError(composer.getAttribute("data-record-error"));
                        stopRecording(true);
                    });
                    recordingStartedAt = Date.now();
                    recorder.start();
                    composer.classList.add("is-recording");
                    recordingBar.hidden = false;
                    if (recordingTime) recordingTime.textContent = "0:00";
                    audioTool.setAttribute("aria-pressed", "true");
                    audioTool.classList.add("is-recording");
                    audioTool.setAttribute("aria-label", stopLabel);
                    audioTool.setAttribute("title", stopLabel);
                    field.disabled = true;
                    button.disabled = true;
                    recordingTimer = setInterval(updateRecordingTime, 250);
                },
                function () {
                    showError(composer.getAttribute("data-mic-error"));
                }
            );
        }

        function stopRecording(cancel) {
            if (!recorder) return;
            discardRecording = Boolean(cancel);
            clearInterval(recordingTimer);
            recordingTimer = null;
            try {
                recorder.stop();
            } catch (error) {
                recorder = null;
                releaseStream();
                resetRecordingUI();
            }
        }

        function showVideos(items) {
            results.textContent = "";
            for (var index = 0; index < items.length; index++) {
                results.appendChild(videoItem(items[index]));
            }
            noResults.textContent = noResultsText;
            noResults.hidden = items.length > 0;
        }

        function videoItem(video) {
            var row = document.createElement("li");
            var choice = document.createElement("button");
            choice.type = "button";
            choice.className = "msg-picker-item";
            choice.addEventListener("click", function () {
                insertLink(video.url);
            });

            var thumb = document.createElement("span");
            thumb.className = "msg-picker-thumb";
            if (video.image) {
                var image = document.createElement("img");
                image.src = video.image;
                image.alt = "";
                image.loading = "lazy";
                image.referrerPolicy = "no-referrer";
                thumb.appendChild(image);
            }

            var text = document.createElement("span");
            text.className = "msg-picker-text";
            var title = document.createElement("span");
            title.className = "msg-picker-title";
            title.textContent = video.title;
            var channel = document.createElement("span");
            channel.className = "msg-picker-channel";
            channel.textContent = video.channel;
            text.appendChild(title);
            text.appendChild(channel);

            choice.appendChild(thumb);
            choice.appendChild(text);
            row.appendChild(choice);
            return row;
        }

        function loadVideos(query) {
            var seq = ++searchSeq;
            caption.hidden = query !== "";
            var url = composer.getAttribute("data-video-search");
            if (query) url += "?q=" + encodeURIComponent(query);
            fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } })
                .then(function (response) {
                    if (!response.ok) throw new Error("HTTP " + response.status);
                    return response.json();
                })
                .then(function (data) {
                    if (seq === searchSeq) showVideos(data.results || []);
                })
                .catch(function () {
                    if (seq !== searchSeq) return;
                    showVideos([]);
                    noResults.textContent = composer.getAttribute("data-error");
                });
        }

        function openPicker() {
            picker.hidden = false;
            tool.setAttribute("aria-expanded", "true");
            loadVideos(search.value.trim());
            search.focus();
        }

        function closePicker(returnFocus) {
            picker.hidden = true;
            tool.setAttribute("aria-expanded", "false");
            if (returnFocus) tool.focus();
        }

        function insertLink(url) {
            var before = field.value.slice(0, field.selectionStart);
            var after = field.value.slice(field.selectionEnd);
            var lead = before && !/\s$/.test(before) ? " " : "";
            var tail = after && !/^\s/.test(after) ? " " : "";
            if (before.length + lead.length + url.length + tail.length + after.length > field.maxLength) {
                showError(composer.getAttribute("data-too-long"));
                return;
            }
            field.value = before + lead + url + tail + after;
            var caret = before.length + lead.length + url.length;
            field.setSelectionRange(caret, caret);
            clearError();
            saveDraft();
            update();
            closePicker(false);
            field.focus();
        }

        field.addEventListener("input", function () {
            clearError();
            saveDraft();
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
            event.preventDefault();
            if (field.value.trim()) sendMessage();
        });

        tool.addEventListener("click", function () {
            if (picker.hidden) openPicker();
            else closePicker(true);
        });

        if (audioTool) {
            audioTool.addEventListener("click", function () {
                if (recorder) stopRecording(false);
                else startRecording();
            });
        }

        if (recordingCancel) {
            recordingCancel.addEventListener("click", function () {
                stopRecording(true);
            });
        }

        window.addEventListener("pagehide", function () {
            if (recorder) stopRecording(true);
            releaseStream();
        });

        closeButton.addEventListener("click", function () {
            closePicker(true);
        });

        picker.addEventListener("keydown", function (event) {
            if (event.key !== "Escape") return;
            event.preventDefault();
            closePicker(true);
        });

        search.addEventListener("input", function () {
            clearTimeout(searchTimer);
            searchTimer = setTimeout(function () {
                searchTimer = null;
                loadVideos(search.value.trim());
            }, SEARCH_DELAY_MS);
        });

        search.addEventListener("keydown", function (event) {
            if (event.key !== "Enter") return;
            event.preventDefault();
            var first = results.querySelector(".msg-picker-item");
            if (first && searchTimer === null) first.click();
        });

        document.addEventListener("pointerdown", function (event) {
            if (picker.hidden || picker.contains(event.target) || tool.contains(event.target)) return;
            closePicker(false);
        });

        if (store) {
            var draft = store.getItem(draftKey);
            if (draft) field.value = draft;
        }
        window.addEventListener("pageshow", update);
        update();
        if (!touch) field.focus({ preventScroll: true });
    }
})();
