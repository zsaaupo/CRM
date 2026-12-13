const inheritedFields = new Set([
    "product_type", "status", "category", "brand", "unit", "supplier", "currency", "product_tax",
    "promo_price", "promo_start_date", "promo_end_date", "minimum_sale_price", "Whole_sale_price",
    "is_returnable", "is_featured", "variant_of", "name", "sku", "attributes", "cost_price", "sale_price",
    "is_in_house_production",
]);

function element(tag, className, text = "") {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
}

function action(text, run, label = text, className = "secondary-button") {
    const button = element("button", className, text);
    button.type = "button";
    button.setAttribute("aria-label", label);
    button.addEventListener("click", run);
    return button;
}

function input(label, value, maxLength) {
    const field = element("input", "form-input");
    field.setAttribute("aria-label", label);
    field.value = value;
    if (maxLength) field.maxLength = maxLength;
    return field;
}

function labeledInput(label, field, className = "form-label") {
    const wrapper = document.createElement("label");
    wrapper.append(element("span", className, label), field);
    return wrapper;
}

function newId() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), value => value.toString(16).padStart(2, "0")).join("");
}

function pairs(values) {
    return Object.keys(values).sort().map(id => [id, values[id]]);
}

function automaticSku(label, parentSku, values) {
    const code = `${label}-${parentSku}`;
    if (code.length <= 64 && /^[ -~]+$/.test(code)) return code;
    const prefix = parentSku.replace(/[^A-Za-z0-9_-]/g, "").slice(0, 24) || "SKU";
    const suffix = pairs(values).map(([option, value]) => `${option.slice(-6)}_${value.slice(-6)}`).join("-");
    return `${prefix}-${suffix.slice(-39)}`;
}

export function connectVariantEditor(form) {
    const editor = form.querySelector("[data-variant-editor]");
    if (!editor) return null;

    const limit = Number(editor.dataset.variantLimit);
    const toggle = editor.querySelector("[data-variant-toggle]");
    const hint = editor.querySelector("[data-variant-hint]");
    const matrix = editor.querySelector("[data-variant-matrix]");
    const groupBox = editor.querySelector("[data-variant-options]");
    const rowBox = editor.querySelector("[data-variant-rows]");
    const table = editor.querySelector("[data-variant-table]");
    const count = editor.querySelector("[data-variant-count]");
    const error = editor.querySelector("[data-variant-error]");
    const type = form.elements.namedItem("product_type");
    const parentSku = form.elements.namedItem("sku");
    const base = form.elements.namedItem("variant_of");
    const inHouse = form.elements.namedItem("is_in_house_production");
    const reorder = form.querySelector("[data-reorder-level-group]");
    const pending = new Map();
    const drafts = new Map();
    let options = [];
    let combinations = [];
    let version;
    let managed = false;

    const active = () => toggle.checked && !managed;
    const availableType = option => option?.value === "goods" && !option.dataset.usesComponents;
    const eligible = () => !base.value && !inHouse.checked && availableType(type.selectedOptions[0]);
    const canSelectType = () => !type.value && !base.value && !inHouse.checked && [...type.options].some(availableType);
    const touched = draft => Boolean(draft.code || Number(draft.cost) || Number(draft.price));

    function showError(message, target = error) {
        error.textContent = Array.isArray(message) ? message.join(" ") : message;
        error.hidden = false;
        if (target !== error) {
            target.setAttribute("aria-invalid", "true");
            target.setAttribute("aria-errormessage", error.id);
        }
        return target;
    }

    function refreshVisibility() {
        const available = eligible();
        const canSelect = canSelectType();
        if (!available && version === undefined) toggle.checked = false;
        editor.hidden = false;
        editor.querySelector("[data-variant-toggle-label]").hidden = managed;
        toggle.disabled = version !== undefined || (!available && !canSelect) || managed;
        if (managed) hint.textContent = "Edit variant options, SKU and pricing on the base product.";
        else if (active()) hint.textContent = "Variants use the base product’s image until you upload one on the variant’s edit page. Use a stock adjustment to enter opening quantities.";
        else if (canSelect) hint.textContent = "Enabling variants selects Physical goods as the product type.";
        else if (available) hint.textContent = "Add options such as Color and Size to generate variant SKUs.";
        else hint.textContent = "Choose Physical goods and clear Base product and In-house production to enable variants.";
        matrix.hidden = !active();
        if (reorder) reorder.hidden = active() || Boolean(type.selectedOptions[0]?.dataset.usesComponents);
    }

    function combinationList() {
        if (!options.length || options.some(option =>
            !option.name.trim() || !option.values.length || option.values.some(value => !value.label.trim())
        )) return [];
        const size = options.reduce((total, option) => total * option.values.length, 1);
        if (size > limit) return null;
        return options.reduce((rows, option) => rows.flatMap(row => option.values.map(value => ({
            values: { ...row.values, [option.id]: value.id },
            labels: [...row.labels, value.label.trim()],
        }))), [{ values: {}, labels: [] }]);
    }

    function renderRows() {
        const rows = combinationList();
        combinations = rows ?? [];
        if (rows === null) count.textContent = `Use at most ${limit} combinations.`;
        else if (!rows.length) count.textContent = "Enter a name and values for each option.";
        else count.textContent = `${rows.length} ${rows.length === 1 ? "variant" : "variants"}`;
        table.hidden = !combinations.length;
        rowBox.replaceChildren(...combinations.map(({ values, labels }) => {
            const key = JSON.stringify(pairs(values));
            const draft = drafts.get(key) ?? { code: "", cost: "", price: "" };
            const label = labels.join("/");
            const row = document.createElement("tr");
            row.setAttribute("role", "row");
            const heading = element("th", "", label);
            heading.scope = "row";
            heading.setAttribute("role", "rowheader");
            row.append(heading);
            for (const [name, fieldLabel] of [["code", "SKU"], ["cost", "Additional cost"], ["price", "Additional price"]]) {
                const cell = row.insertCell();
                cell.setAttribute("role", "cell");
                const field = input(`${label} ${name === "code" ? fieldLabel : fieldLabel.toLowerCase()}`, draft[name], name === "code" ? 64 : 0);
                cell.append(labeledInput(fieldLabel, field, "form-label product-variant-cell-label"));
                if (name === "code") {
                    cell.className = "product-variant-sku";
                    const parentCode = parentSku.value.trim();
                    const generated = parentCode ? automaticSku(label, parentCode, values) : "";
                    const restoreSku = () => {
                        field.value = generated;
                        draft.code = "";
                        reset.hidden = true;
                    };
                    const reset = action("Use automatic SKU", () => {
                        restoreSku();
                        field.focus();
                    }, `Use automatic SKU for ${label}`, "product-variant-reset");
                    field.value = draft.code || generated;
                    field.placeholder = parentCode ? "Automatic SKU" : "Enter the product SKU";
                    field.autocomplete = "off";
                    reset.hidden = !draft.code;
                    field.addEventListener("input", () => {
                        draft.code = field.value;
                        reset.hidden = !draft.code.trim();
                        drafts.set(key, draft);
                    });
                    field.addEventListener("blur", () => {
                        if (!draft.code.trim()) restoreSku();
                    });
                    cell.append(reset);
                } else {
                    field.type = "number";
                    field.inputMode = "decimal";
                    field.step = "0.0001";
                    field.placeholder = "0";
                    field.addEventListener("input", () => {
                        draft[name] = field.value;
                        drafts.set(key, draft);
                    });
                }
            }
            return row;
        }));
    }

    function confirmDiscard(affects) {
        const edited = [...drafts].some(([key, draft]) => touched(draft) && affects(Object.fromEntries(JSON.parse(key))));
        return !edited || window.confirm("This change removes variants with custom codes or adjustments. Continue?");
    }

    function move(items, index, offset) {
        const next = index + offset;
        if (next < 0 || next >= items.length) return;
        [items[index], items[next]] = [items[next], items[index]];
        renderOptions();
    }

    function commit(option, field, all) {
        const pieces = field.value.split(",");
        const last = all ? "" : pieces.pop();
        const labels = pieces.map(value => value.trim()).filter(Boolean);
        const normalized = [...option.values.map(value => value.label), ...labels].map(value => value.trim().toLowerCase());
        if (labels.some(label => label.length > 100) || new Set(normalized).size !== normalized.length) {
            showError("Enter distinct option values of up to 100 characters.", field);
            return false;
        }
        for (const label of labels) option.values.push({ id: newId(), label });
        pending.set(option.id, last);
        field.value = last;
        if (labels.length) renderOptions(option.id);
        return true;
    }

    function renderOptions(focusId) {
        groupBox.replaceChildren(...options.map((option, index) => {
            const group = element("div", "product-variant-option");
            group.setAttribute("role", "group");
            group.setAttribute("aria-label", `Option ${index + 1}`);
            const header = element("div", "product-variant-option-heading");
            const actions = element("div", "product-variant-option-actions");
            const name = input(`Option ${index + 1} name`, option.name, 100);
            name.placeholder = "e.g. Color";
            name.addEventListener("input", () => {
                option.name = name.value;
                renderRows();
            });
            if (index > 0) actions.append(action("Move up", () => move(options, index, -1), `Move option ${index + 1} up`));
            actions.append(action("Remove", () => {
                if (!confirmDiscard(values => Object.hasOwn(values, option.id))) return;
                pending.delete(option.id);
                options.splice(index, 1);
                renderOptions();
            }, `Remove option ${index + 1}`));
            header.append(labeledInput("Option name", name), actions);
            const tags = element("div", "product-variant-values");
            option.values.forEach((value, valueIndex) => {
                const tag = element("div", "product-variant-tag");
                const label = input(`Option ${index + 1} value ${valueIndex + 1}`, value.label, 100);
                label.classList.add("product-variant-tag-input");
                function sizeTag() {
                    label.style.setProperty("--variant-value-width", `${label.value.length + 2}ch`);
                }
                sizeTag();
                label.addEventListener("input", () => {
                    value.label = label.value;
                    sizeTag();
                    renderRows();
                });
                tag.append(label);
                if (valueIndex > 0) tag.append(action("←", () => move(option.values, valueIndex, -1), `Move ${value.label} left`));
                tag.append(action("×", () => {
                    if (!confirmDiscard(values => values[option.id] === value.id)) return;
                    option.values.splice(valueIndex, 1);
                    renderOptions(option.id);
                }, `Remove ${value.label}`));
                tags.append(tag);
            });
            const value = input(`Add values for option ${index + 1}`, pending.get(option.id) ?? "");
            value.dataset.variantPending = option.id;
            value.placeholder = "Separate with commas";
            value.addEventListener("input", () => {
                pending.set(option.id, value.value);
                if (value.value.includes(",")) commit(option, value, false);
            });
            value.addEventListener("keydown", event => {
                if (event.key !== "Enter" || event.isComposing) return;
                event.preventDefault();
                commit(option, value, true);
            });
            const entry = element("div", "product-variant-entry");
            entry.append(labeledInput("Values", value), action("Add value", () => {
                if (!value.value.trim()) value.focus();
                else commit(option, value, true);
            }));
            group.append(header, entry, tags);
            return group;
        }));
        if (focusId) [...groupBox.querySelectorAll("[data-variant-pending]")]
            .find(field => field.dataset.variantPending === focusId)?.focus();
        renderRows();
    }

    function addOption() {
        const option = { id: newId(), name: "", values: [] };
        options.push(option);
        renderOptions();
        groupBox.lastElementChild.querySelector("input").focus();
    }

    editor.querySelector("[data-add-variant-option]").addEventListener("click", () => {
        if (!options.length || confirmDiscard(() => true)) addOption();
    });
    toggle.addEventListener("change", () => {
        if (toggle.checked && canSelectType()) {
            type.value = "goods";
            type.dispatchEvent(new Event("input", { bubbles: true }));
            type.dispatchEvent(new Event("change", { bubbles: true }));
        }
        refreshVisibility();
        if (active() && !options.length) addOption();
    });
    for (const field of [type, base, inHouse]) field.addEventListener("change", refreshVisibility);
    parentSku.addEventListener("input", renderRows);
    editor.addEventListener("input", () => {
        error.hidden = true;
        for (const field of editor.querySelectorAll('[aria-errormessage="product-variant-error"]')) {
            field.removeAttribute("aria-invalid");
            field.removeAttribute("aria-errormessage");
        }
    }, true);

    return {
        active,
        ownsField: name => managed && inheritedFields.has(name),
        setDisabled: disabled => { editor.disabled = disabled; },
        load(record) {
            options = record?.variant_options ?? [];
            version = record?.has_variants ? record.variant_version : undefined;
            managed = Boolean(record?.variant_managed);
            toggle.checked = version !== undefined;
            pending.clear();
            drafts.clear();
            for (const variant of record?.variants ?? []) {
                drafts.set(JSON.stringify(pairs(variant.values)), {
                    code: variant.code_mode === "manual" ? variant.sku : "",
                    cost: Number(variant.additional_cost) ? variant.additional_cost : "",
                    price: Number(variant.additional_price) ? variant.additional_price : "",
                });
            }
            refreshVisibility();
            renderOptions();
        },
        payload(data) {
            error.hidden = true;
            if (!active()) return null;
            if (!eligible()) return showError("Choose a standalone purchased Physical goods product for variants.");
            for (const option of options) {
                const field = [...groupBox.querySelectorAll("[data-variant-pending]")]
                    .find(entry => entry.dataset.variantPending === option.id);
                if (field.value.trim() && !commit(option, field, true)) return field;
            }
            const unique = labels => new Set(labels.map(label => label.trim().toLowerCase())).size === labels.length;
            if (!options.length || !unique(options.map(option => option.name)) || options.some(option =>
                !option.name.trim() || !option.values.length || option.values.some(value => !value.label.trim())
                || !unique(option.values.map(value => value.label)))) {
                return showError("Enter a unique name for each option and at least one distinct value per option.");
            }
            if (!combinations.length) return showError(`Use at most ${limit} combinations.`);
            const invalid = rowBox.querySelector("input:invalid");
            if (invalid) return showError(invalid.validationMessage, invalid);
            data.has_variants = true;
            data.variant_options = options;
            if (version !== undefined) data.variant_version = version;
            data.variant_overrides = combinations.map(({ values }) => {
                const draft = drafts.get(JSON.stringify(pairs(values)));
                return {
                    values, manual_item_code: draft?.code.trim() || null,
                    additional_cost: draft?.cost || null, additional_price: draft?.price || null,
                };
            });
            return null;
        },
        fieldError(name, message) {
            const row = /^variants\.(\d+)/.exec(name);
            const option = /^variant_options\.(\d+)/.exec(name);
            if (!row && !option && !/^(has_variants|variant_options|variant_overrides|variant_version)(\.|$)/.test(name)) return false;
            const target = row ? rowBox.children[Number(row[1])]?.querySelector("input")
                : option ? groupBox.children[Number(option[1])]?.querySelector("input") : error;
            showError(message, target ?? error);
            return true;
        },
    };
}
