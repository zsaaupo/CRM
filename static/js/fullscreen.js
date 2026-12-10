const TOGGLE = "[data-fullscreen-toggle]";
const FRAME = "[data-workspace-frame]";
const embedded = window.frameElement?.matches(FRAME);
const owner = embedded ? window.parent : window;
const fullscreenDocument = owner.document;

function updateFullscreenToggles() {
    const root = fullscreenDocument.documentElement;
    const supported = typeof root.requestFullscreen === "function"
        && typeof fullscreenDocument.exitFullscreen === "function"
        && fullscreenDocument.fullscreenEnabled !== false;
    const active = fullscreenDocument.fullscreenElement === root;
    const label = supported ? (active ? "Exit full screen" : "Enter full screen") : "Full screen is unavailable";
    const frameDocument = fullscreenDocument.querySelector(FRAME)?.contentDocument;
    for (const page of [fullscreenDocument, frameDocument]) {
        page?.querySelectorAll(TOGGLE).forEach(button => {
            button.disabled = !supported;
            button.setAttribute("aria-pressed", String(active));
            button.setAttribute("aria-label", label);
            button.title = label;
        });
    }
}

function keepWorkspaceInFullscreen() {
    const root = document.documentElement;
    const originalButton = document.querySelector(TOGGLE);
    const loginPath = new URL(originalButton.dataset.workspaceLoginUrl, location.href).pathname;
    const initialPage = {url: location.href, title: document.title};
    let frame;

    const canRoute = () => document.fullscreenElement === root && frame?.hidden;
    const isWorkspaceUrl = url => url.origin === location.origin && url.pathname !== loginPath;
    const inCurrentWindow = target => !target || target.toLowerCase() === "_self";

    function createFrame() {
        if (frame) return;
        frame = document.createElement("iframe");
        frame.className = "workspace-frame";
        frame.dataset.workspaceFrame = "";
        frame.name = "emanager-workspace";
        frame.title = "eManager workspace";
        frame.hidden = true;
        // Keep an initial history entry so Back can reveal the original page without reloading it.
        frame.srcdoc = "<!doctype html><title>eManager workspace</title>";
        const fallbackToggle = originalButton.cloneNode(true);
        fallbackToggle.classList.add("workspace-frame-toggle");
        fallbackToggle.hidden = true;

        function syncPage() {
            const page = frame.contentDocument;
            const initial = page && (page.URL === "about:srcdoc" || page.URL === "about:blank");
            if (!initial && page && new URL(page.URL).pathname === loginPath) {
                location.replace(page.URL);
                return;
            }

            const wasHidden = frame.hidden;
            frame.hidden = Boolean(initial);
            document.body.classList.toggle("workspace-frame-open", !initial);
            fallbackToggle.hidden = Boolean(initial || page?.querySelector(TOGGLE));

            const url = initial ? initialPage.url : page?.URL;
            if (url && url !== location.href) history.replaceState(history.state, "", url);
            document.title = initial ? initialPage.title : page?.title || initialPage.title;
            updateFullscreenToggles();
            if (wasHidden && !initial) frame.focus();
        }

        frame.addEventListener("load", () => {
            syncPage();
            if (frame.contentDocument) {
                frame.contentWindow.addEventListener("pageshow", syncPage);
                frame.contentWindow.addEventListener("hashchange", syncPage);
            }
        });
        document.body.append(frame, fallbackToggle);
    }

    document.addEventListener("fullscreenchange", () => {
        if (document.fullscreenElement === root) createFrame();
        updateFullscreenToggles();
    });
    document.addEventListener("fullscreenerror", updateFullscreenToggles);

    window.addEventListener("click", event => {
        if (!canRoute() || event.defaultPrevented || event.button !== 0
            || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const link = event.target.closest?.("a[href]");
        if (!link || link.hasAttribute("download") || !inCurrentWindow(link.target)) return;
        const url = new URL(link.href, location.href);
        if (!isWorkspaceUrl(url)) return;
        if (link.getAttribute("href").startsWith("#")
            || (url.hash && url.origin + url.pathname + url.search === location.origin + location.pathname + location.search)) return;
        event.preventDefault();
        frame.contentWindow.location.assign(url.href);
    });

    window.addEventListener("submit", event => {
        if (!canRoute() || event.defaultPrevented) return;
        const form = event.target;
        const submitter = event.submitter;
        // Let the browser submit the original form into the frame, including files and the clicked button's value.
        const target = submitter?.getAttribute("formtarget") ?? form.getAttribute("target");
        const method = submitter?.getAttribute("formmethod") ?? form.getAttribute("method");
        const action = submitter?.getAttribute("formaction") ?? form.getAttribute("action");
        const url = new URL(action || location.href, document.baseURI);
        if (method?.toLowerCase() === "dialog" || !inCurrentWindow(target) || !isWorkspaceUrl(url)) return;
        const control = submitter?.hasAttribute("formtarget") ? submitter : form;
        const attribute = control === form ? "target" : "formtarget";
        const previous = control.getAttribute(attribute);
        control.setAttribute(attribute, frame.name);
        setTimeout(() => {
            if (previous === null) control.removeAttribute(attribute);
            else control.setAttribute(attribute, previous);
        }, 0);
    });

    // Some workspace actions navigate through location.assign(), replace() or reload().
    window.navigation?.addEventListener("navigate", event => {
        if (!canRoute() || !event.cancelable || !event.canIntercept || event.destination.sameDocument
            || event.navigationType === "traverse" || event.downloadRequest !== null || event.formData) return;
        const url = new URL(event.destination.url);
        if (!isWorkspaceUrl(url)) return;
        event.preventDefault();
        if (event.navigationType === "replace" || event.navigationType === "reload") {
            frame.contentWindow.location.replace(url.href);
        } else {
            frame.contentWindow.location.assign(url.href);
        }
    });
}

document.addEventListener("click", async event => {
    const button = event.target.closest?.(TOGGLE);
    if (!button || button.disabled) return;

    try {
        if (fullscreenDocument.fullscreenElement === fullscreenDocument.documentElement) {
            await fullscreenDocument.exitFullscreen();
        } else {
            await fullscreenDocument.documentElement.requestFullscreen();
        }
    } catch {
        updateFullscreenToggles();
    }
});

if (!embedded) keepWorkspaceInFullscreen();
updateFullscreenToggles();
