const FULLSCREEN_TOGGLE_SELECTOR = "[data-fullscreen-toggle]";

function updateFullscreenToggle() {
    const isFullscreen = Boolean(document.fullscreenElement);
    const isSupported = typeof document.documentElement.requestFullscreen === "function"
        && typeof document.exitFullscreen === "function"
        && document.fullscreenEnabled !== false;
    const label = isFullscreen ? "Exit full screen" : "Enter full screen";

    document.querySelectorAll(FULLSCREEN_TOGGLE_SELECTOR).forEach((button) => {
        button.disabled = !isSupported;
        button.setAttribute("aria-pressed", String(isFullscreen));
        button.setAttribute("aria-label", isSupported ? label : "Full screen is unavailable");
        button.setAttribute("title", isSupported ? label : "Full screen is unavailable");
    });
}

document.addEventListener("click", (event) => {
    const button = event.target.closest?.(FULLSCREEN_TOGGLE_SELECTOR);
    if (!button || button.disabled) return;

    const action = document.fullscreenElement
        ? document.exitFullscreen()
        : document.documentElement.requestFullscreen();

    action?.catch?.(() => updateFullscreenToggle());
});

document.addEventListener("fullscreenchange", updateFullscreenToggle);
document.addEventListener("fullscreenerror", updateFullscreenToggle);
updateFullscreenToggle();
