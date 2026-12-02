import { APIError, getJSON, postJSON } from "../../js/api.js";

const panel = document.querySelector("[data-sms-settings]");
if (panel) {
    const apiUrl = panel.dataset.apiUrl;
    const canChange = panel.dataset.canChange === "yes";
    const form = panel.querySelector("[data-sms-form]");
    const fields = panel.querySelector("[data-sms-fields]");
    const status = panel.querySelector("[data-sms-status]");
    const summary = panel.querySelector("[data-sms-summary]");
    const retry = panel.querySelector("[data-sms-retry]");
    const submit = panel.querySelector("[data-sms-submit]");
    const providerInput = form.elements.namedItem("provider");
    const defaultInput = form.elements.namedItem("is_default");
    const credentialsContainer = panel.querySelector("[data-sms-credentials]");
    const csrfToken = form.elements.namedItem("csrfmiddlewaretoken").value;

    let providers = [];
    let providerById = new Map();
    let selectedProviderId = "";
    let loaded = false;
    let busy = false;
    const drafts = new Map();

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
        status.textContent = message || "";
        if (!message || tone === "info") delete status.dataset.tone;
        else status.dataset.tone = tone;
        status.hidden = !message;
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

    function showRequestError(error) {
        const general = [];
        let hasFieldErrors = false;
        if (error instanceof APIError) {
            const addErrors = (errors, prefix = "") => {
                for (const [name, value] of Object.entries(errors || {})) {
                    if (value && typeof value === "object" && !Array.isArray(value)) {
                        addErrors(value, prefix ? `${prefix}.${name}` : name);
                        continue;
                    }
                    const fieldName = prefix ? `${prefix}.${name}` : name;
                    const inputName = fieldName.startsWith("credentials.")
                        ? fieldName.slice("credentials.".length)
                        : fieldName;
                    const message = Array.isArray(value) ? value.join(" ") : String(value);
                    if (setFieldError(form, inputName, message)) hasFieldErrors = true;
                    else general.push(message);
                }
            };
            addErrors(error.errors);
        }
        setStatus(general.join(" ") || (hasFieldErrors
            ? "Please check the highlighted fields."
            : error.message || "Could not save SMS gateway settings."));
        (form.querySelector('[aria-invalid="true"]') || status).focus();
    }

    function updateControls() {
        fields.disabled = !loaded || busy || !canChange;
        if (submit) {
            submit.disabled = !loaded || busy;
            const label = submit.querySelector("[data-button-label]");
            const spinner = submit.querySelector("[data-button-spinner]");
            if (label) label.textContent = busy ? submit.dataset.loadingLabel : "Save SMS gateway";
            if (spinner) spinner.hidden = !busy;
        }
        form.setAttribute("aria-busy", String(busy));
    }

    function captureDraft(providerId) {
        if (!providerId) return;
        const credentials = {};
        credentialsContainer.querySelectorAll("[data-sms-credential]").forEach((input) => {
            credentials[input.name] = input.value;
        });
        drafts.set(providerId, credentials);
    }

    function renderCredentials(provider) {
        credentialsContainer.replaceChildren();
        if (!provider) return;
        const draft = drafts.get(provider.id) || {};
        for (const field of provider.fields) {
            const wrapper = document.createElement("div");
            const label = document.createElement("label");
            const input = document.createElement(field.type === "select" ? "select" : "input");
            const hint = document.createElement("p");
            const error = document.createElement("p");
            const errorId = `sms-${field.key}-error`;
            const inputId = `sms-${field.key}`;

            label.className = "form-label";
            label.htmlFor = inputId;
            label.textContent = field.label;
            if (field.required) {
                const required = document.createElement("span");
                required.setAttribute("aria-hidden", "true");
                required.textContent = " *";
                label.append(required);
            }

            input.id = inputId;
            input.name = field.key;
            input.className = "form-input";
            if (field.type === "select") {
                (field.options || []).forEach((optionValue) => {
                    const option = document.createElement("option");
                    option.value = optionValue;
                    option.textContent = optionValue;
                    input.append(option);
                });
            } else {
                input.type = field.secret ? "password" : "text";
                input.autocomplete = field.secret ? "new-password" : "off";
                input.maxLength = 4096;
                input.spellcheck = false;
                input.placeholder = field.secret && field.has_value
                    ? "Saved — leave blank to keep"
                    : field.placeholder || "Enter value";
            }
            input.value = draft[field.key] ?? field.value ?? field.default ?? "";
            input.required = Boolean(field.required && !(field.secret && field.has_value));
            input.setAttribute("aria-describedby", `${errorId} ${errorId}-hint`);
            input.dataset.smsCredential = "true";

            hint.id = `${errorId}-hint`;
            hint.className = "section-description mt-2 mb-0";
            hint.textContent = field.help || (field.secret && field.has_value
                ? "A secret is already saved. Leave this blank to keep it."
                : field.secret ? "This value is encrypted before it is saved." : "");
            if (!hint.textContent) hint.hidden = true;

            error.id = errorId;
            error.dataset.errorFor = field.key;
            error.className = "form-error";
            error.hidden = true;

            input.addEventListener("input", () => {
                input.removeAttribute("aria-invalid");
                error.hidden = true;
                error.textContent = "";
            });

            wrapper.append(label, input, hint, error);
            credentialsContainer.append(wrapper);
        }
    }

    function selectProvider(id) {
        const provider = providerById.get(id);
        if (!provider) return;
        selectedProviderId = provider.id;
        providerInput.value = provider.id;
        defaultInput.checked = Boolean(provider.is_default);
        renderCredentials(provider);
    }

    function applyState(data, preferredProvider = "") {
        providers = data.providers || [];
        providerById = new Map(providers.map((provider) => [provider.id, provider]));
        const selected = preferredProvider || data.default_provider || providers[0]?.id || "";
        providerInput.replaceChildren();
        providers.forEach((provider) => {
            const option = document.createElement("option");
            option.value = provider.id;
            option.textContent = `${provider.label}${provider.configured ? " — configured" : ""}${provider.is_default ? " — default" : ""}`;
            providerInput.append(option);
        });
        if (selected) selectProvider(selected);
        const active = providers.find((provider) => provider.is_default);
        summary.textContent = active
            ? `Default gateway: ${active.label}. Other providers can be configured and selected here.`
            : "No default SMS gateway is configured. Save a provider and select it as the default to enable SMS verification.";
    }

    function validateForm() {
        let firstInvalid = null;
        const provider = providerById.get(providerInput.value);
        if (!provider) {
            setStatus("Choose a supported SMS gateway.");
            providerInput.focus();
            return false;
        }
        for (const field of provider.fields) {
            const input = form.elements.namedItem(field.key);
            input.setCustomValidity("");
            if (input.required && !input.value.trim()) input.setCustomValidity("This field is required.");
            if (field.key === "api_url" && input.value.trim() && !/^https:\/\//i.test(input.value.trim())) {
                input.setCustomValidity("Enter an HTTPS endpoint.");
            }
            if (!input.checkValidity()) {
                setFieldError(field.key, input.validationMessage);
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

    async function loadSettings() {
        if (busy) return;
        busy = true;
        retry.hidden = true;
        clearFeedback();
        summary.textContent = "Loading SMS gateway settings…";
        updateControls();
        try {
            const data = await getJSON(apiUrl);
            loaded = true;
            applyState(data);
        } catch (error) {
            loaded = false;
            retry.hidden = false;
            summary.textContent = "SMS gateway settings could not be loaded.";
            setStatus(error.message || "Could not load SMS gateway settings.");
        } finally {
            busy = false;
            updateControls();
        }
    }

    providerInput.addEventListener("change", () => {
        captureDraft(selectedProviderId);
        selectProvider(providerInput.value);
        clearFeedback();
    });
    retry.addEventListener("click", loadSettings);

    if (canChange) {
        form.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (!loaded || busy) return;
            clearFeedback();
            if (!validateForm()) return;

            const providerId = providerInput.value;
            captureDraft(providerId);
            const credentials = {};
            credentialsContainer.querySelectorAll("[data-sms-credential]").forEach((input) => {
                credentials[input.name] = input.value.trim();
            });
            const payload = {
                provider: providerId,
                is_default: defaultInput.checked,
                credentials,
            };

            busy = true;
            updateControls();
            try {
                const response = await postJSON(apiUrl, payload, csrfToken);
                applyState(response, providerId);
                drafts.delete(providerId);
                setStatus(response.message || "SMS gateway settings saved successfully.", "success");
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
