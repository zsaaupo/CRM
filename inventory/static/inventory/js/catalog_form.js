import { APIError, getJSON, postJSON, postFormData, patchJSON, patchFormData } from "../../js/api.js";
import { connectComboEditor } from "./product_combo.js";
import { connectVariantEditor } from "./product_variants.js";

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
    const generateCode = form.querySelector("[data-generate-code]");
    const productActions = [...form.querySelectorAll("[data-product-form-action]")];
    const savedProduct = document.querySelector("[data-product-saved]");
    const descriptionInput = form.querySelector("[data-product-description-editor]");
    const productImageInput = form.querySelector("[data-product-image-drop] input[type=file]");
    const currentImage = form.querySelector("[data-current-image]");
    const useBaseImage = form.querySelector("[data-use-base-image]");
    const comboEditor = connectComboEditor(form);
    const variantEditor = connectVariantEditor(form);
    let ready = !form.dataset.optionsUrl && !form.dataset.detailUrl;
    let loading = false;
    let readOnly = false;
    let generatingCode = false;
    let loadedDescription;
    let imageRecord;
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

    function showCurrentImage() {
        if (!currentImage || !imageRecord) return;
        const { image, base_image, display_image, variant_of } = imageRecord;
        const imageUrl = useBaseImage.checked ? base_image : display_image ?? image;
        const fromBase = variant_of && (useBaseImage.checked || !image);
        currentImage.hidden = !imageUrl;
        currentImage.querySelector("[data-current-image-label]").textContent = fromBase ? "Base product image" : "Current image";
        const preview = currentImage.querySelector("[data-current-image-preview]");
        if (imageUrl) preview.src = imageUrl;
        else preview.removeAttribute("src");
        useBaseImage.closest("[data-base-image-reset]").hidden = !variant_of || !image;
    }

    useBaseImage?.addEventListener("change", () => {
        if (useBaseImage.checked && productImageInput.files.length) {
            productImageInput.value = "";
            productImageInput.dispatchEvent(new Event("change", { bubbles: true }));
        }
        showCurrentImage();
    });
    if (useBaseImage) productImageInput.addEventListener("change", () => {
        if (productImageInput.files.length) useBaseImage.checked = false;
        showCurrentImage();
    });

    function descriptionEditor() {
        const editor = descriptionInput && window.tinymce?.get(descriptionInput.id);
        return editor?.initialized ? editor : null;
    }

    function setDisabled(disabled) {
        for (const input of [...controls, ...checkboxGroups, ...reorderInputs, ...customInputs, ...productActions, submit]) {
            input.disabled = disabled || readOnly || input.dataset.locked === "true" || Boolean(variantEditor?.ownsField(input.name));
        }
        if (generateCode) generateCode.disabled = disabled || generatingCode;
        descriptionEditor()?.options.set("disabled", disabled || readOnly);
        comboEditor?.setDisabled(disabled || readOnly);
        variantEditor?.setDisabled(disabled || readOnly);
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
                        if (record.uses_components) option.dataset.usesComponents = "true";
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
                loadedDescription = descriptionInput?.value;
                for (const group of checkboxGroups) {
                    const values = record[group.dataset.numberCheckboxGroup];
                    for (const input of group.querySelectorAll('input[type="checkbox"]')) {
                        input.checked = Array.isArray(values) && values.includes(Number(input.value));
                    }
                }
                if (useBaseImage) {
                    imageRecord = record;
                    useBaseImage.checked = false;
                    showCurrentImage();
                }
            }
            comboEditor?.load(options.combo_components, record?.combo_components);
            variantEditor?.load(record);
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
        if (variantEditor?.fieldError(name, message)) return true;
        if (name.startsWith("combo_components.")) name = "combo_components";
        const input = customFields.get(name)?.inputs[0] || form.elements.namedItem(name)
            || (name === "combo_components" ? form.querySelector("[data-combo-search]") : null)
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
        for (let section = box.closest("details"); section; section = section.parentElement.closest("details")) {
            section.open = true;
        }
        return true;
    }

    generateCode?.addEventListener("click", async () => {
        const input = document.getElementById(generateCode.getAttribute("aria-controls"));
        const previous = input.value;
        generatingCode = generateCode.disabled = true;
        generateCode.textContent = "Generating…";
        try {
            const result = await postJSON(generateCode.dataset.generatorUrl, { purpose: generateCode.dataset.generateCode }, csrf);
            if (input.value === previous && !input.disabled) {
                input.value = result.code;
                input.dispatchEvent(new Event("input", { bubbles: true }));
            }
        } catch (error) {
            if (input.value === previous && !input.disabled) {
                fieldError(input.name, error.message || "Could not generate a code. Try again.");
                input.focus();
            }
        } finally {
            generatingCode = false;
            generateCode.disabled = input.disabled;
            generateCode.textContent = "Generate";
        }
    });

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
        const editor = descriptionEditor();
        const isPatch = form.dataset.method === "PATCH";
        const descriptionChanged = editor ? editor.isDirty() : descriptionInput?.value !== loadedDescription;
        if (editor && (!isPatch || descriptionChanged)) descriptionInput.value = editor.getContent();
        status.hidden = true;
        for (const box of form.querySelectorAll("[data-error-for]")) box.hidden = true;
        let invalid = null;
        const payload = {};
        const isCombo = comboEditor?.active();
        for (const input of controls) {
            input.removeAttribute("aria-invalid");
            if (variantEditor?.ownsField(input.name)) continue;
            if (isCombo && ["variant_of", "is_in_house_production"].includes(input.name)) continue;
            if (input === descriptionInput && isPatch && !descriptionChanged) continue;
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
        if (isCombo) {
            payload.combo_components = comboEditor.values();
            const invalidComponent = comboEditor.invalid();
            if (!payload.combo_components.length || invalidComponent) {
                fieldError("combo_components", invalidComponent?.validationMessage || "Add at least one component.");
                invalid ??= invalidComponent || form.querySelector("[data-combo-search]");
            }
        }
        const invalidVariant = variantEditor?.payload(payload);
        invalid ??= invalidVariant;
        if (reorderInputs.length && !isCombo && !variantEditor?.active()) {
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
        if (useBaseImage?.checked) payload.image = null;
        const fileInputs = controls.filter((input) => input.type === "file");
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
        let errorFocus;
        try {
            let result;
            if (isPatch && multipart) await patchFormData(form.action, data, csrf);
            else if (isPatch) await patchJSON(form.action, payload, csrf);
            else if (multipart) result = await postFormData(form.action, data, csrf);
            else result = await postJSON(form.action, payload, csrf);
            ready = false;
            if (savedProduct && result?.product && !isCombo) {
                const { name, sku } = result.product;
                savedProduct.querySelector("[data-saved-product]").textContent = `${name} · ${sku}`;
                form.hidden = true;
                savedProduct.hidden = false;
                savedProduct.querySelector("[data-product-saved-heading]").focus();
                return;
            }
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
            errorFocus = form.querySelector('[aria-invalid="true"]') || status;
        } finally {
            form.dataset.busy = "false";
            form.setAttribute("aria-busy", "false");
            setDisabled(!ready);
            label.textContent = originalLabel;
            spinner.hidden = true;
            if (errorFocus) (errorFocus.disabled ? status : errorFocus).focus();
        }
    });
}
