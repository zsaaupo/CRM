import { APIError, getJSON, postJSON } from "../../js/api.js";

const HOSTNAME_LABEL_RE = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$/;
const IPV4_RE = /^(?:\d{1,3}\.){3}\d{1,3}$/;

export function isValidMailHost(value) {
    const host = String(value || "").trim();
    if (!host || host.length > 253 || /\s/.test(host)) return false;
    if (IPV4_RE.test(host)) {
        return host.split(".").every((octet) => Number(octet) >= 0 && Number(octet) <= 255);
    }
    if (host.includes(":")) {
        return /^[0-9A-Fa-f:]+$/.test(host) && host.includes(":");
    }
    const normalized = host.endsWith(".") && host.length > 1 ? host.slice(0, -1) : host;
    const labels = normalized.split(".");
    if (labels.some((label) => !HOSTNAME_LABEL_RE.test(label))) return false;
    if (labels.length > 1 && /^\d+$/.test(labels[labels.length - 1])) return false;
    return true;
}

const panel = document.querySelector("[data-mail-settings]");
if (panel) {
    const apiUrl = panel.dataset.apiUrl;
    const canChange = panel.dataset.canChange === "yes";
    const form = panel.querySelector("[data-mail-form]");
    const fields = panel.querySelector("[data-mail-fields]");
    const status = panel.querySelector("[data-mail-status]");
    const summary = panel.querySelector("[data-mail-summary]");
    const retry = panel.querySelector("[data-mail-retry]");
    const submit = panel.querySelector("[data-mail-submit]");
    const passwordHint = panel.querySelector("[data-mail-password-hint]");
    const csrfToken = form.elements.namedItem("csrfmiddlewaretoken").value;

    const fieldNames = [
        "mail_driver", "mail_host", "mail_port", "mail_address",
        "mail_from_name", "username", "password", "encryption",
    ];

    let loaded = false;
    let busy = false;
    let hasSavedPassword = false;

    function clearFeedback() {
        form.querySelectorAll("[data-error-for]").forEach((node) => {
            node.hidden = true;
            node.textContent = "";
        });
        form.querySelectorAll("[aria-invalid]").forEach((node) => node.removeAttribute("aria-invalid"));
        status.hidden = true;
        status.textContent = "";
        delete status.dataset.tone;
    }

    function setStatus(message, tone = "error") {
        if (!message) {
            status.hidden = true;
            status.textContent = "";
            delete status.dataset.tone;
            return;
        }
        status.textContent = message;
        if (tone === "info") delete status.dataset.tone;
        else status.dataset.tone = tone;
        status.hidden = false;
    }

    function setFieldError(name, message) {
        const input = form.elements.namedItem(name);
        const error = [...form.querySelectorAll("[data-error-for]")].find((node) => node.dataset.errorFor === name);
        if (!input || !error) return false;
        input.setAttribute("aria-invalid", "true");
        error.textContent = message;
        error.hidden = false;
        return true;
    }

    function updateControls() {
        fields.disabled = !loaded || busy || !canChange;
        if (submit) {
            submit.disabled = !loaded || busy;
            const label = submit.querySelector("[data-button-label]");
            const spinner = submit.querySelector("[data-button-spinner]");
            if (label) label.textContent = busy ? submit.dataset.loadingLabel : "Save mail settings";
            if (spinner) spinner.hidden = !busy;
        }
        form.setAttribute("aria-busy", String(busy));
    }

    function applyState(data) {
        hasSavedPassword = Boolean(data.has_password);
        form.elements.namedItem("mail_driver").value = data.mail_driver || "smtp";
        form.elements.namedItem("mail_host").value = data.mail_host || "";
        form.elements.namedItem("mail_port").value = data.mail_port ?? "";
        form.elements.namedItem("mail_address").value = data.mail_address || "";
        form.elements.namedItem("mail_from_name").value = data.mail_from_name || "";
        form.elements.namedItem("username").value = data.username || "";
        form.elements.namedItem("encryption").value = data.encryption || "tls";

        const passwordInput = form.elements.namedItem("password");
        passwordInput.value = "";
        passwordInput.required = !hasSavedPassword;
        passwordInput.placeholder = hasSavedPassword
            ? "Configured — enter a new password to change"
            : "••••••••••••";
        passwordHint.hidden = !hasSavedPassword;

        summary.textContent = data.is_configured
            ? `Active mailer: ${data.mail_driver.toUpperCase()} (${data.mail_host}:${data.mail_port})`
                + (data.modified_by ? ` · Last updated by ${data.modified_by}` : "")
            : "Not configured in database yet. Outbound email uses the environment (.env) or default mailer until saved.";
    }

    function validateForm() {
        let firstInvalid = null;
        for (const name of fieldNames) {
            const input = form.elements.namedItem(name);
            input.setCustomValidity("");
            const raw = input.value;
            const trimmed = raw.trim();

            if (name === "password") {
                if (!raw && !hasSavedPassword) {
                    input.setCustomValidity("This field is required.");
                } else if (raw && !trimmed) {
                    input.setCustomValidity("Enter a valid password.");
                }
            } else if (!trimmed) {
                input.setCustomValidity("This field is required.");
            } else if (name === "mail_host" && !isValidMailHost(trimmed)) {
                input.setCustomValidity("Enter a valid hostname or IP address.");
            } else if (name === "mail_port") {
                const port = Number(trimmed);
                if (!Number.isInteger(port) || port < 1 || port > 65535) {
                    input.setCustomValidity("Enter a valid port number between 1 and 65535.");
                }
            }

            if (!input.checkValidity()) {
                setFieldError(name, input.validationMessage);
                firstInvalid ??= input;
            }
        }
        if (firstInvalid) {
            setStatus("Please check the highlighted fields.");
            firstInvalid.focus();
            return false;
        }
        return true;
    }

    function showRequestError(error) {
        const general = [];
        let hasFieldErrors = false;
        if (error instanceof APIError) {
            for (const [name, value] of Object.entries(error.errors || {})) {
                const message = Array.isArray(value) ? value.join(" ") : String(value);
                if (setFieldError(name, message)) hasFieldErrors = true;
                else general.push(message);
            }
        }
        setStatus(
            general.join(" ") || (hasFieldErrors
                ? "Please check the highlighted fields."
                : error.message || "Could not save email settings."),
        );
        const target = form.querySelector('[aria-invalid="true"]') || status;
        target.focus();
    }

    async function loadSettings() {
        if (busy) return;
        busy = true;
        retry.hidden = true;
        clearFeedback();
        summary.textContent = "Loading email settings…";
        updateControls();
        try {
            const data = await getJSON(apiUrl);
            loaded = true;
            applyState(data);
        } catch (error) {
            loaded = false;
            retry.hidden = false;
            summary.textContent = "Email settings could not be loaded.";
            setStatus(error.message || "Could not load email settings.");
        } finally {
            busy = false;
            updateControls();
        }
    }

    const passwordToggle = form.querySelector("[data-password-toggle]");
    passwordToggle?.addEventListener("click", () => {
        const input = document.getElementById(passwordToggle.dataset.passwordToggle);
        const showing = input.type === "password";
        input.type = showing ? "text" : "password";
        passwordToggle.textContent = showing ? "Hide" : "Show";
        passwordToggle.setAttribute("aria-pressed", String(showing));
        passwordToggle.setAttribute("aria-label", `${showing ? "Hide" : "Show"} password`);
    });

    retry.addEventListener("click", loadSettings);

    if (canChange) {
        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (!loaded || busy) return;
            clearFeedback();
            if (!validateForm()) return;

            const payload = {
                mail_driver: form.elements.namedItem("mail_driver").value,
                mail_host: form.elements.namedItem("mail_host").value.trim(),
                mail_port: Number(form.elements.namedItem("mail_port").value.trim()),
                mail_address: form.elements.namedItem("mail_address").value.trim(),
                mail_from_name: form.elements.namedItem("mail_from_name").value.trim(),
                username: form.elements.namedItem("username").value.trim(),
                encryption: form.elements.namedItem("encryption").value,
            };
            const password = form.elements.namedItem("password").value;
            if (password) payload.password = password;

            busy = true;
            updateControls();
            try {
                const response = await postJSON(apiUrl, payload, csrfToken);
                applyState(response);
                setStatus(response.message || "Mail settings saved successfully.", "success");
            } catch (error) {
                showRequestError(error);
            } finally {
                busy = false;
                updateControls();
            }
        });
    }

    loadSettings();
}
