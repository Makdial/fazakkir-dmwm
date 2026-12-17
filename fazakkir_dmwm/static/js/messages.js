/**
 * Private message threads: show the newest message on arrival, and let
 * Ctrl+Enter (Cmd+Enter on a Mac) send the message being written.
 */
(function () {
    const thread = document.getElementById("msgThread");
    if (thread) thread.scrollTop = thread.scrollHeight;

    const composer = document.getElementById("msgComposer");
    if (!composer) return;
    composer.addEventListener("keydown", function (event) {
        if (event.key === "Enter" && (event.ctrlKey || event.metaKey)) {
            event.preventDefault();
            composer.requestSubmit();
        }
    });
})();
