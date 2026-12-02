import { APIError, postJSON, postFormData } from "../../js/api.js";

const emailStorageKey = "emanager.pendingEmail";
const otpChannelStorageKey = "emanager.pendingOtpChannel";

function rememberEmail(email) {
    try { sessionStorage.setItem(emailStorageKey, email); } catch { /* Manual entry still works. */ }
}

function rememberOtpChannel(channel) {
    try { sessionStorage.setItem(otpChannelStorageKey, channel); } catch { /* The verification screen remains usable. */ }
}

function clearFeedback(form) {
    form.querySelectorAll("[data-error-for]").forEach((element) => {
        element.hidden = true;
        element.textContent = "";
    });
    form.querySelectorAll("[aria-invalid]").forEach((input) => input.removeAttribute("aria-invalid"));
    const status = form.querySelector("[data-form-status]");
    status.hidden = true;
    status.textContent = "";
}

function setStatus(form, message, success = false) {
    const element = form.querySelector("[data-form-status]");
    element.dataset.tone = success ? "success" : "error";
    element.textContent = message;
    element.hidden = false;
}

function setFieldError(form, name, message) {
    const input = form.elements.namedItem(name);
    const error = [...form.querySelectorAll("[data-error-for]")].find((element) => element.dataset.errorFor === name);
    if (!input || !error) return false;
    input.setAttribute("aria-invalid", "true");
    error.textContent = message;
    error.hidden = false;
    return true;
}

function validateInputs(form, names) {
    let firstInvalid = null;
    for (const name of names) {
        const input = form.elements.namedItem(name);
        input.setCustomValidity("");
        if (input.required && !["password", "password_confirm"].includes(name) && !input.value.trim()) {
            input.setCustomValidity("This field is required.");
        }
        if (!input.checkValidity()) {
            setFieldError(form, name, input.validity.patternMismatch
                ? "Enter the six-character verification code."
                : input.validationMessage);
            firstInvalid ??= input;
        }
    }
    if (firstInvalid) {
        setStatus(form, "Please check the highlighted fields.");
        firstInvalid.focus();
    }
    return !firstInvalid;
}

function showRequestError(form, error) {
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
                const inputName = fieldName.startsWith("credentials.") ? fieldName.slice("credentials.".length) : fieldName;
                const message = Array.isArray(value) ? value.join(" ") : String(value);
                if (setFieldError(form, inputName, message)) hasFieldErrors = true;
                else general.push(message);
            }
        };
        addErrors(error.errors);
    }
    setStatus(form, general.join(" ") || (hasFieldErrors
        ? "Please check the highlighted fields."
        : error.message || "Something went wrong. Please try again."));
    const target = form.querySelector('[aria-invalid="true"]') || form.querySelector("[data-form-status]");
    target.focus();
}

function setBusy(form, activeButton, busy) {
    form.dataset.busy = String(busy);
    form.setAttribute("aria-busy", String(busy));
    form.querySelectorAll("button").forEach((button) => { button.disabled = busy; });
    const label = activeButton.querySelector("[data-button-label]");
    if (label) {
        if (busy) {
            activeButton.dataset.originalLabel = label.textContent;
            label.textContent = activeButton.dataset.loadingLabel;
        } else {
            label.textContent = activeButton.dataset.originalLabel;
        }
    }
    const spinner = activeButton.querySelector("[data-button-spinner]");
    const arrow = activeButton.querySelector("[data-button-arrow]");
    if (spinner) spinner.hidden = !busy;
    if (arrow) arrow.hidden = busy;
}

document.querySelectorAll("[data-password-toggle]").forEach((button) => {
    button.addEventListener("click", () => {
        const input = document.getElementById(button.dataset.passwordToggle);
        const showing = input.type === "password";
        input.type = showing ? "text" : "password";
        button.textContent = showing ? "Hide" : "Show";
        button.setAttribute("aria-pressed", String(showing));
        button.setAttribute("aria-label", `${showing ? "Hide" : "Show"} ${input.name === "password_confirm" ? "password confirmation" : "password"}`);
    });
});

document.querySelectorAll("[data-auth-form]").forEach((form) => {
    const emailInput = form.elements.namedItem("email");
    const csrfToken = form.elements.namedItem("csrfmiddlewaretoken").value;
    const isSignup = form.dataset.authForm === "signup";
    const isLogin = form.dataset.authForm === "login";
    const isVerify = form.dataset.authForm === "verify";
    const isAddUser = form.dataset.authForm === "add-user";
    const isAddRole = form.dataset.authForm === "add-role";

    if (isSignup) {
        const channelInput = form.elements.namedItem("otp_channel");
        const phoneInput = form.elements.namedItem("phone_number");
        const phoneOptional = form.querySelector("[data-phone-optional]");
        const channelHint = form.querySelector("[data-otp-channel-hint]");
        const syncDeliveryFields = () => {
            const usesSms = channelInput.value === "sms";
            phoneInput.required = usesSms;
            if (phoneOptional) phoneOptional.hidden = usesSms;
            if (channelHint) {
                channelHint.textContent = usesSms
                    ? "Enter a phone number with a country code, such as +8801700000000."
                    : "Choose whether to receive the code by email or text message.";
            }
        };
        channelInput.addEventListener("change", syncDeliveryFields);
        syncDeliveryFields();
    }

    if (isVerify) {
        try { if (!emailInput.value) emailInput.value = sessionStorage.getItem(emailStorageKey) || ""; } catch { /* Email remains editable. */ }
        try {
            const channel = sessionStorage.getItem(otpChannelStorageKey) || "email";
            const hint = form.querySelector("[data-otp-delivery-hint]");
            if (hint) hint.textContent = channel === "sms"
                ? "Enter the account email you used at signup and the code sent to your phone."
                : "Enter the account email you used at signup and the code sent to your inbox.";
        } catch { /* The static hint remains usable. */ }
        form.elements.namedItem("otp").addEventListener("input", (event) => {
            event.target.value = event.target.value.toUpperCase();
        });
    }

    form.addEventListener("input", (event) => {
        if (!event.target.matches("input, select, textarea")) return;
        event.target.setCustomValidity("");
        event.target.removeAttribute("aria-invalid");
        const error = [...form.querySelectorAll("[data-error-for]")].find((element) => element.dataset.errorFor === event.target.name);
        if (error) error.hidden = true;
    });

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (form.dataset.busy === "true") return;
        clearFeedback(form);
        const names = isAddRole ? ["name"] : isAddUser
            ? ["full_name", "email", "phone_number", "designation", "date_of_birth", "gender", "address", "city", "state", "postal_code", "country", "password", "password_confirm"]
            : isSignup
            ? ["full_name", "email", "otp_channel", "phone_number", "password", "password_confirm"]
            : isLogin ? ["email", "password"] : ["email", "otp"];
        if (!validateInputs(form, names)) return;
        if ((isSignup || isAddUser) && form.elements.password.value !== form.elements.password_confirm.value) {
            setFieldError(form, "password_confirm", "Passwords do not match.");
            setStatus(form, "Please check the highlighted fields.");
            form.elements.password_confirm.focus();
            return;
        }

        const payload = Object.fromEntries(names.map((name) => [name, form.elements.namedItem(name).value]));
        if (emailInput) payload.email = payload.email.trim();
        if (isAddRole) payload.name = payload.name.trim();
        if (isAddUser && !payload.date_of_birth) payload.date_of_birth = null;
        const button = form.querySelector('button[type="submit"]');
        setBusy(form, button, true);
        try {
            let result;
            if (isAddUser) {
                const data = new FormData();
                for (const [name, value] of Object.entries(payload)) {
                    if (value !== null) data.append(name, value);
                }
                const image = form.elements.namedItem("image")?.files[0];
                if (image) data.append("image", image);
                result = await postFormData(form.action, data, csrfToken);
            } else {
                result = await postJSON(form.action, payload, csrfToken);
            }
            if (isAddRole) {
                form.reset();
                setStatus(form, "Role created. Opening the role list...", true);
                window.location.assign(form.dataset.successUrl);
            } else if (isAddUser) {
                form.reset();
                setStatus(form, "User created. Opening the user list...", true);
                window.location.assign(form.dataset.successUrl);
            } else if (isSignup) {
                rememberEmail(result.account?.email || payload.email.toLowerCase());
                rememberOtpChannel(result.otp_channel || payload.otp_channel || "email");
                form.reset();
                form.querySelectorAll("[data-password-toggle]").forEach((toggle) => {
                    document.getElementById(toggle.dataset.passwordToggle).type = "password";
                });
                setStatus(form, "Account created. Taking you to verification…", true);
                window.location.assign(form.dataset.successUrl);
            } else if (isLogin) {
                form.reset();
                setStatus(form, "Signed in. Taking you to your dashboard…", true);
                window.location.assign(form.dataset.successUrl);
            } else if (isVerify) {
                form.reset();
                form.hidden = true;
                try {
                    sessionStorage.removeItem(emailStorageKey);
                    sessionStorage.removeItem(otpChannelStorageKey);
                } catch { /* No stored data to clear. */ }
                const success = document.querySelector("[data-verification-success]");
                success.hidden = false;
                success.focus();
            }
        } catch (error) {
            showRequestError(form, error);
        } finally {
            setBusy(form, button, false);
        }
    });

    const resend = form.querySelector("[data-resend-otp]");
    resend?.addEventListener("click", async () => {
        if (form.dataset.busy === "true") return;
        clearFeedback(form);
        if (!validateInputs(form, ["email"])) return;
        setBusy(form, resend, true);
        try {
            const response = await postJSON(form.dataset.resendUrl, { email: emailInput.value.trim() }, csrfToken);
            rememberEmail(emailInput.value.trim().toLowerCase());
            if (response.otp_channel) rememberOtpChannel(response.otp_channel);
            form.elements.namedItem("otp").value = "";
            const delivery = response.otp_channel === "sms" ? "phone" : "inbox";
            setStatus(form, `A new code is on its way to your ${delivery}. Use the latest code.`, true);
            form.elements.namedItem("otp").focus();
        } catch (error) {
            showRequestError(form, error);
        } finally {
            setBusy(form, resend, false);
        }
    });
});
