import { APIError, getJSON, postJSON, postFormData, patchJSON, patchFormData } from "../../js/api.js";

const form = document.querySelector("[data-catalog-form]");
if (form) {
    const status = form.querySelector("[data-catalog-form-status]");
    const submit = form.querySelector("[data-catalog-submit]");
    const label = form.querySelector("[data-submit-label]");
    const originalLabel = label.textContent;
    const spinner = form.querySelector("[data-submit-spinner]");
    const fields = [...form.querySelectorAll("input, select, textarea")]
        .filter((input) => input.name && input.name !== "csrfmiddlewaretoken" && input.dataset.customValueInput === undefined);
    const controls = fields.filter((input) => !input.disabled || input.dataset.locked === "true");
    const checkboxGroups = [...form.querySelectorAll("[data-number-checkbox-group]")];
    const reorderGroup = form.querySelector("[data-reorder-level-group]");
    const reorderInputs = reorderGroup ? [...reorderGroup.querySelectorAll("[data-reorder-warehouse-id]")] : [];
    const customFields = new Map([...form.querySelectorAll("[data-product-custom-field]")].map((element) => {
        const inputs = [...element.querySelectorAll("[data-custom-value-input]")];
        return [`custom_values.${element.dataset.productCustomField}`, {
            key: element.dataset.productCustomField, kind: element.dataset.kind, inputs,
        }];
    }));
    const customInputs = [...customFields.values()].flatMap((field) => field.inputs);
    const customDefaults = customFields.size ? form.querySelector("#product-custom-defaults") : null;
    const loadedTimes = new Map();
    const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
    const retry = form.querySelector("[data-catalog-load-retry]");
    let ready = !form.dataset.optionsUrl && !form.dataset.detailUrl;
    let loading = false;
    let readOnly = false;
    const paymentAccount = form.elements.namedItem("payment_account");
    const warehouse = form.elements.namedItem("warehouse");

    function filterPaymentAccounts() {
        if (!paymentAccount || !warehouse) return;
        for (const option of paymentAccount.options) {
            option.disabled = option.hidden = Boolean(option.dataset.warehouse && option.dataset.warehouse !== warehouse.value);
            if (option.disabled && option.selected) paymentAccount.value = "";
        }
    }

    if (paymentAccount && warehouse) warehouse.addEventListener("change", filterPaymentAccounts);

    function setDisabled(disabled) {
        for (const input of [...controls, ...checkboxGroups, ...reorderInputs, ...customInputs, submit]) {
            input.disabled = disabled || readOnly || input.dataset.locked === "true";
        }
    }

    function fillCustomFields(values) {
        for (const { key, kind, inputs } of customFields.values()) {
            const value = values && Object.hasOwn(values, key) ? values[key] ?? "" : "";
            if (kind === "radio") {
                for (const input of inputs) input.checked = input.value === String(value);
            } else if (kind === "multi_select") {
                for (const option of inputs[0].options) option.selected = Array.isArray(value) && value.includes(option.value);
            } else {
                inputs[0].value = String(value);
            }
        }
    }

    async function initialize() {
        if (loading) return;
        loading = true;
        ready = false;
        setDisabled(true);
        retry.hidden = true;
        status.dataset.tone = "info";
        status.textContent = "Loading details...";
        status.hidden = false;
        form.setAttribute("aria-busy", "true");
        try {
            const [options, record] = await Promise.all([
                form.dataset.optionsUrl ? getJSON(form.dataset.optionsUrl) : null,
                form.dataset.detailUrl ? getJSON(form.dataset.detailUrl) : null,
            ]);
            if (form.dataset.readonlyField && record?.[form.dataset.readonlyField] === true) {
                readOnly = true;
                throw new Error(form.dataset.readonlyMessage || 'This record is read-only. Return to the list.');
            }
            if (form.dataset.optionsUrl) {
                const selects = [...form.querySelectorAll("[data-options-field]")];
                for (const select of selects) {
                    if (!Array.isArray(options[select.name])) throw new Error("Could not load catalog choices. Please try again.");
                }
                const missing = [];
                for (const select of selects) {
                    const placeholder = document.createElement("option");
                    placeholder.value = "";
                    placeholder.textContent = select.required ? `Select ${select.dataset.label.toLowerCase()}` : "None";
                    select.replaceChildren(placeholder);
                    for (const record of options[select.name]) {
                        const option = document.createElement("option");
                        option.value = String(record.value);
                        option.textContent = record.label;
                        if (select === paymentAccount && record.warehouse != null) option.dataset.warehouse = String(record.warehouse);
                        select.append(option);
                    }
                    const value = select.dataset.default;
                    if (form.dataset.readonlyField && record?.[select.name] != null
                        && !options[select.name].some(item => String(item.value) === String(record[select.name]))) {
                        const existing = document.createElement('option');
                        existing.value = String(record[select.name]);
                        existing.textContent = `${record[`${select.name}_name`] || record[select.name]} (existing)`;
                        select.append(existing);
                    }
                    if (value && options[select.name].some((item) => String(item.value) === value)) select.value = value;
                    if (select.dataset.locked === "true" && !select.value) {
                        throw new Error(`The selected ${select.dataset.label.toLowerCase()} is unavailable. Return to the list and choose a valid entry.`);
                    }
                    if (select.required && select.children.length <= 1) missing.push(select.dataset.label.toLowerCase());
                }
                if (missing.length) throw new Error(`No ${missing.join(", ")} records are available. Add the missing records or ask your administrator, then try loading again.`);
            }
            if (form.dataset.detailUrl) {
                if (!record || typeof record !== "object" || !record.id) throw new Error("Could not load this record. Please try again.");
                for (const input of fields) {
                    if (!(input.name in record) || input.type === "file") continue;
                    if (input.type === "checkbox") input.checked = record[input.name];
                    else if (input.type === "datetime-local" || input.type === "time") {
                        const value = record[input.name] ?? "";
                        input.value = value.slice(0, input.type === "datetime-local" ? 19 : 8);
                        loadedTimes.set(input, input.value);
                    }
                    else if (input.getAttribute("type") === "month") input.value = (record[input.name] ?? "").slice(0, 7);
                    else input.value = input.dataset.jsonField ? JSON.stringify(record[input.name] ?? {}) : record[input.name] ?? "";
                }
                for (const group of checkboxGroups) {
                    const values = record[group.dataset.numberCheckboxGroup];
                    for (const input of group.querySelectorAll('input[type="checkbox"]')) {
                        input.checked = Array.isArray(values) && values.includes(Number(input.value));
                    }
                }
                const image = form.querySelector("[data-current-image-preview]");
                if (image && record.image) {
                    image.src = record.image;
                    form.querySelector("[data-current-image]").hidden = false;
                }
            }
            fillCustomFields(record?.custom_values ?? (customDefaults ? JSON.parse(customDefaults.textContent) : {}));
            filterPaymentAccounts();
            ready = true;
            status.hidden = true;
            setDisabled(false);
        } catch (error) {
            status.dataset.tone = "error";
            status.textContent = error.status === 404 ? "This record could not be found. Return to the list."
                : error.status === 403 ? "Your session or permissions have changed. Refresh this page and try again."
                : error.message || "Could not load details. Please try again.";
            retry.hidden = false;
        } finally {
            loading = false;
            form.setAttribute("aria-busy", "false");
        }
    }

    retry.addEventListener("click", initialize);
    if (!ready) initialize();

    function fieldError(name, message) {
        const input = customFields.get(name)?.inputs[0] || form.elements.namedItem(name)
            || checkboxGroups.find(group => group.dataset.numberCheckboxGroup === name)
            || (name === "reorder_levels" ? (reorderInputs[0] || reorderGroup)
                : name.startsWith("reorder_levels.")
                    ? reorderInputs.find(el => `reorder_levels.${el.dataset.reorderWarehouseId}` === name)
                    : null);
        const box = [...form.querySelectorAll("[data-error-for]")].find((element) => element.dataset.errorFor === name);
        if (!input || !box) return false;
        input.setAttribute("aria-invalid", "true");
        box.textContent = Array.isArray(message) ? message.join(input.type === "file" ? "\n" : " ") : String(message);
        box.hidden = false;
        return true;
    }

    form.addEventListener("input", (event) => {
        const custom = event.target.closest("[data-product-custom-field]");
        if (custom) {
            const key = `custom_values.${custom.dataset.productCustomField}`;
            customFields.get(key).inputs[0].removeAttribute("aria-invalid");
            custom.querySelector("[data-error-for]").hidden = true;
            return;
        }
        const group = event.target.closest("[data-number-checkbox-group]");
        (group || event.target).removeAttribute("aria-invalid");
        const name = group ? group.dataset.numberCheckboxGroup
            : event.target.dataset.reorderWarehouseId ? `reorder_levels.${event.target.dataset.reorderWarehouseId}`
            : event.target.name;
        const error = [...form.querySelectorAll("[data-error-for]")].find((box) => box.dataset.errorFor === name);
        if (error) error.hidden = true;
        if (event.target.dataset.reorderWarehouseId) {
            const groupError = form.querySelector('[data-error-for="reorder_levels"]');
            if (groupError) groupError.hidden = true;
        }
    });

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!ready || form.dataset.busy === "true" || submit.disabled) return;
        status.hidden = true;
        for (const box of form.querySelectorAll("[data-error-for]")) box.hidden = true;
        let invalid = null;
        const payload = {};
        for (const input of controls) {
            input.removeAttribute("aria-invalid");
            if (loadedTimes.get(input) === input.value) continue;
            if (!input.checkValidity()) {
                fieldError(input.name, input.validationMessage);
                invalid ??= input;
                continue;
            }
            if (input.type === "file") continue;
            if (input.dataset.jsonField) {
                try {
                    const value = JSON.parse(input.value.trim() || "{}");
                    if (value === null || Array.isArray(value) || typeof value !== "object") throw new Error();
                    payload[input.name] = value;
                } catch {
                    fieldError(input.name, 'Enter specifications as an object, e.g. {"color":"blue"}.');
                    invalid ??= input;
                }
            } else if (input.getAttribute("type") === "month") {
                payload[input.name] = input.value ? `${input.value}-01` : null;
            } else {
                payload[input.name] = input.type === "checkbox" ? input.checked
                    : input.value === "" && (input.dataset.nullableField || input.type === "number") ? null
                    : input.value;
            }
        }
        for (const group of checkboxGroups) {
            const name = group.dataset.numberCheckboxGroup;
            group.removeAttribute("aria-invalid");
            payload[name] = [...group.querySelectorAll('input[type="checkbox"]:checked')].map(input => Number(input.value));
            if (!payload[name].length) {
                fieldError(name, "Select at least one option.");
                invalid ??= group;
            }
        }
        if (customFields.size) {
            payload.custom_values = {};
            for (const [name, { key, kind, inputs }] of customFields) {
                const input = inputs[0];
                input.removeAttribute("aria-invalid");
                if (!input.checkValidity()) {
                    fieldError(name, input.validationMessage);
                    invalid ??= input;
                    continue;
                }
                let value = input.value || null;
                if (kind === "radio") value = inputs.find((item) => item.checked)?.value || null;
                else if (kind === "multi_select") value = [...input.selectedOptions].map((option) => option.value);
                else if (kind === "checkbox" && value !== null) value = value === "true";
                payload.custom_values[key] = value;
            }
        }
        if (reorderInputs.length) {
            const reorderLevels = [];
            for (const input of reorderInputs) {
                input.removeAttribute("aria-invalid");
                if (!input.checkValidity()) {
                    fieldError(`reorder_levels.${input.dataset.reorderWarehouseId}`, input.validationMessage);
                    invalid ??= input;
                    continue;
                }
                if (input.value !== "") {
                    reorderLevels.push({
                        warehouse: Number(input.dataset.reorderWarehouseId),
                        reorder_level: input.value,
                    });
                }
            }
            if (reorderLevels.length) payload.reorder_levels = reorderLevels;
        }
        if (invalid) {
            status.dataset.tone = "error";
            status.textContent = "Please check the highlighted fields.";
            status.hidden = false;
            invalid.focus();
            return;
        }
        const fileInputs = controls.filter((input) => input.type === "file");
        const isPatch = form.dataset.method === "PATCH";
        const multipart = fileInputs.some((input) => input.files[0]) || (!isPatch && fileInputs.length > 0);
        let data = payload;
        if (multipart) {
            data = new FormData();
            for (const [name, value] of Object.entries(payload)) {
                if (value === null) {
                    if (isPatch) data.append(name, "");
                } else data.append(name, typeof value === "object" ? JSON.stringify(value) : String(value));
            }
            for (const input of fileInputs) if (input.files[0]) data.append(input.name, input.files[0]);
        }
        form.dataset.busy = "true";
        form.setAttribute("aria-busy", "true");
        setDisabled(true);
        label.textContent = "Saving...";
        spinner.hidden = false;
        try {
            if (isPatch && multipart) await patchFormData(form.action, data, csrf);
            else if (isPatch) await patchJSON(form.action, payload, csrf);
            else if (multipart) await postFormData(form.action, data, csrf);
            else await postJSON(form.action, payload, csrf);
            status.dataset.tone = "success";
            status.textContent = "Saved. Opening the list...";
            status.hidden = false;
            window.location.assign(form.dataset.successUrl);
        } catch (error) {
            const general = [];
            if (form.dataset.readonlyField && error.status === 409) {
                try { readOnly = (await getJSON(form.dataset.detailUrl))?.[form.dataset.readonlyField] === true; }
                catch { /* Keep the original API error if access changed. */ }
                if (readOnly) ready = false;
            }
            if (error instanceof APIError) {
                for (const [name, value] of Object.entries(error.errors)) {
                    if (!fieldError(name, value)) general.push(Array.isArray(value) ? value.join(" ") : String(value));
                }
            }
            status.dataset.tone = "error";
            status.textContent = readOnly ? form.dataset.readonlyMessage || 'This record is read-only. Return to the list.' : error.status === 403
                ? "Your session or permissions have changed. Refresh this page and try again."
                : general.join(" ") || "Could not save. Check the highlighted fields and try again.";
            status.hidden = false;
            (form.querySelector('[aria-invalid="true"]') || status).focus();
        } finally {
            form.dataset.busy = "false";
            form.setAttribute("aria-busy", "false");
            setDisabled(false);
            label.textContent = originalLabel;
            spinner.hidden = true;
        }
    });
}
