import { getJSON, patchJSON, postJSON } from "../../js/api.js";

const errorText = (value) => Array.isArray(value) ? value.map(errorText).join(" ")
    : value && typeof value === "object" ? Object.values(value).map(errorText).join(" ") : String(value ?? "");

function withComponentErrors(errors) {
    const fields = { ...errors };
    const components = Array.isArray(fields.components) ? [...fields.components] : [];
    for (const [key, messages] of Object.entries(fields)) {
        const match = /^components\.(\d+)\.(.+)$/.exec(key);
        if (!match) continue;
        const [, index, name] = match;
        components[index] = { ...components[index], [name]: messages };
        delete fields[key];
        fields.components = components;
    }
    return fields;
}

function computeIssuedPreview(qty, wastage, basis, multiple) {
    const q = Number(qty);
    const w = Number(wastage || 0);
    const m = Number(multiple || 0);
    if (!Number.isFinite(q) || q <= 0 || !Number.isFinite(w) || w < 0) return "—";
    if (basis === "gross" && w >= 100) return "Invalid wastage";
    let total = basis === "gross" ? q / (1 - w / 100) : q * (1 + w / 100);
    if (Number.isFinite(m) && m > 0) {
        total = Math.ceil(total / m) * m;
    }
    return total.toFixed(6).replace(/\.?0+$/, "");
}

export function initializeBOMForm(form) {
    const find = (name) => form.querySelector(`[data-bom-${name}]`);
    const field = (name) => form.elements.namedItem(name);
    const header = find("header");
    const lines = find("lines");
    const status = find("status");
    const retry = find("retry");
    const submit = find("submit");
    const addLineBtn = find("add-line");
    const label = form.querySelector("[data-submit-label]");
    const spinner = form.querySelector("[data-submit-spinner]");
    const template = document.getElementById("bom-line-template");
    const isEdit = form.dataset.method === "PATCH";
    const saveLabel = label.textContent;
    let options = null;
    let materialMap = new Map();
    let ready = false;
    let busy = false;
    let loading = false;

    function message(text, tone = "error") {
        status.textContent = text;
        status.dataset.tone = tone;
        status.hidden = !text;
    }

    function setControlsDisabled(disabled) {
        header.disabled = disabled;
        addLineBtn.disabled = disabled;
        submit.disabled = disabled;
        for (const row of lines.querySelectorAll("[data-bom-line]")) {
            row.disabled = disabled;
        }
        if (spinner) spinner.hidden = !busy;
        label.textContent = busy ? (isEdit ? "Saving..." : "Saving BOM...") : saveLabel;
    }

    function populateSelect(select, items, placeholder, selectedValue = "") {
        select.replaceChildren();
        if (placeholder) {
            const empty = document.createElement("option");
            empty.value = "";
            empty.textContent = placeholder;
            select.append(empty);
        }
        for (const item of items) {
            const option = document.createElement("option");
            option.value = String(item.value);
            option.textContent = item.label;
            select.append(option);
        }
        if (selectedValue !== "" && selectedValue != null) {
            select.value = String(selectedValue);
        }
    }

    function updateRowUnits(row, selectedUnitId = "") {
        const materialSelect = row.querySelector('[data-line-field="raw_material"]');
        const unitSelect = row.querySelector('[data-line-field="unit"]');
        const material = materialMap.get(String(materialSelect.value));
        const units = material?.compatible_units || [];
        const chosen = selectedUnitId || (units.some(u => String(u.value) === String(unitSelect.value)) ? unitSelect.value : material?.unit || "");
        populateSelect(unitSelect, units, units.length ? "" : "Select raw material first", chosen);
    }

    function updateRowPreview(row) {
        const material = materialMap.get(String(row.querySelector('[data-line-field="raw_material"]').value));
        const unitSelect = row.querySelector('[data-line-field="unit"]');
        const unit = material?.compatible_units?.find(u => String(u.value) === String(unitSelect.value));
        const qty = row.querySelector('[data-line-field="qty_per_base_output"]').value;
        const wastage = row.querySelector('[data-line-field="wastage_percent"]').value;
        const basis = row.querySelector('[data-line-field="quantity_basis"]').value;
        const multiple = row.querySelector('[data-line-field="issue_multiple"]').value;
        const issued = computeIssuedPreview(qty, wastage, basis, multiple);
        row.querySelector("[data-line-preview]").value = issued === "—" || issued === "Invalid wastage"
            ? issued
            : `${issued}${unit ? ` ${unit.code}` : ""}`;
    }

    function renumberLines() {
        const rows = [...lines.querySelectorAll("[data-bom-line]")];
        rows.forEach((row, idx) => {
            row.querySelector("[data-line-heading]").textContent = `Component ${idx + 1}`;
            const removeBtn = row.querySelector("[data-line-remove]");
            removeBtn.disabled = rows.length <= 1;
        });
    }

    function addLine(item = null) {
        const row = template.content.firstElementChild.cloneNode(true);
        if (item?.id) row.dataset.itemId = String(item.id);
        const materialSelect = row.querySelector('[data-line-field="raw_material"]');
        const basisSelect = row.querySelector('[data-line-field="quantity_basis"]');
        populateSelect(materialSelect, options.raw_material, "Select raw material", item?.raw_material ?? "");
        populateSelect(basisSelect, options.quantity_basis, "", item?.quantity_basis ?? "net");
        updateRowUnits(row, item?.unit ?? "");
        if (item) {
            row.querySelector('[data-line-field="qty_per_base_output"]').value = item.qty_per_base_output ?? "1";
            row.querySelector('[data-line-field="wastage_percent"]').value = item.wastage_percent ?? "0";
            row.querySelector('[data-line-field="issue_multiple"]').value = item.issue_multiple ?? "0";
        }
        materialSelect.addEventListener("change", () => {
            updateRowUnits(row);
            updateRowPreview(row);
        });
        for (const control of row.querySelectorAll("[data-line-field]")) {
            control.addEventListener("input", () => updateRowPreview(row));
            control.addEventListener("change", () => updateRowPreview(row));
        }
        row.querySelector("[data-line-remove]").addEventListener("click", () => {
            if (lines.querySelectorAll("[data-bom-line]").length <= 1) return;
            row.remove();
            renumberLines();
        });
        lines.append(row);
        updateRowPreview(row);
        renumberLines();
    }

    function clearErrors() {
        for (const box of form.querySelectorAll("[data-error-for], [data-line-error]")) box.hidden = true;
        for (const el of form.querySelectorAll('[aria-invalid="true"]')) el.removeAttribute("aria-invalid");
    }

    function showErrors(errors) {
        for (const [name, value] of Object.entries(withComponentErrors(errors))) {
            if (name === "components" && Array.isArray(value)) {
                const rows = [...lines.querySelectorAll("[data-bom-line]")];
                value.forEach((itemErrors, idx) => {
                    if (!rows[idx] || !itemErrors || typeof itemErrors !== "object") return;
                    for (const [key, detail] of Object.entries(itemErrors)) {
                        const box = rows[idx].querySelector(`[data-line-error="${key}"]`)
                            || rows[idx].querySelector('[data-line-error="non_field_errors"]');
                        box.textContent = errorText(detail);
                        box.hidden = false;
                        rows[idx].querySelector(`[data-line-field="${key}"]`)?.setAttribute("aria-invalid", "true");
                    }
                });
            } else {
                const box = [...form.querySelectorAll("[data-error-for]")].find((node) => node.dataset.errorFor === name);
                if (box) {
                    box.textContent = errorText(value);
                    box.hidden = false;
                    field(name)?.setAttribute("aria-invalid", "true");
                }
            }
        }
    }

    async function load() {
        if (loading || busy) return;
        loading = true;
        ready = false;
        retry.hidden = true;
        setControlsDisabled(true);
        message("Loading BOM choices...", "info");
        try {
            const [data, record] = await Promise.all([
                getJSON(form.dataset.optionsUrl),
                isEdit ? getJSON(form.dataset.detailUrl) : null,
            ]);
            options = data;
            materialMap = new Map((options.raw_material || []).map((item) => [String(item.value), item]));
            if (!options.finished_product?.length && !record) {
                throw new Error("No in-house finished products or variants are available. Enable In-house production on a product first.");
            }
            if (!options.raw_material?.length) {
                throw new Error("No raw materials are available. Add raw materials first.");
            }
            populateSelect(field("finished_product"), options.finished_product, "Select finished product");
            if (record) {
                if (record.finished_product && !options.finished_product.some((p) => String(p.value) === String(record.finished_product))) {
                    const existing = document.createElement("option");
                    existing.value = String(record.finished_product);
                    existing.textContent = `${record.finished_product_sku} — ${record.finished_product_name} (existing)`;
                    field("finished_product").append(existing);
                }
                field("bom_code").value = record.bom_code ?? "";
                field("name").value = record.name ?? "";
                field("finished_product").value = String(record.finished_product ?? "");
                field("base_output_qty").value = record.base_output_qty ?? "1";
                field("is_active").checked = record.is_active !== false;
                field("notes").value = record.notes ?? "";
            }
            lines.replaceChildren();
            const existingComponents = record?.components || [];
            if (existingComponents.length) {
                for (const item of existingComponents) addLine(item);
            } else {
                addLine();
            }
            ready = true;
            setControlsDisabled(false);
            message("");
        } catch (error) {
            message(error.status === 403
                ? "Your session or permissions have changed. Refresh this page and try again."
                : error.message || "Could not load BOM choices. Please try again.");
            retry.hidden = false;
        } finally {
            loading = false;
        }
    }

    retry.addEventListener("click", load);
    addLineBtn.addEventListener("click", () => addLine());
    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!ready || busy) return;
        clearErrors();
        if (!form.reportValidity()) return;
        const payload = {
            name: field("name").value.trim(),
            finished_product: Number(field("finished_product").value),
            base_output_qty: field("base_output_qty").value,
            is_active: field("is_active").checked,
            notes: field("notes").value,
            components: [...lines.querySelectorAll("[data-bom-line]")].map((row, idx) => ({
                ...(row.dataset.itemId ? { id: Number(row.dataset.itemId) } : {}),
                line_number: idx + 1,
                raw_material: Number(row.querySelector('[data-line-field="raw_material"]').value),
                unit: Number(row.querySelector('[data-line-field="unit"]').value),
                qty_per_base_output: row.querySelector('[data-line-field="qty_per_base_output"]').value,
                wastage_percent: row.querySelector('[data-line-field="wastage_percent"]').value || "0",
                quantity_basis: row.querySelector('[data-line-field="quantity_basis"]').value,
                issue_multiple: row.querySelector('[data-line-field="issue_multiple"]').value || "0",
            })),
        };
        const code = field("bom_code").value.trim();
        if (code) payload.bom_code = code;

        busy = true;
        setControlsDisabled(true);
        message("");
        try {
            const csrf = field("csrfmiddlewaretoken").value;
            const saved = isEdit
                ? await patchJSON(form.action, payload, csrf)
                : await postJSON(form.action, payload, csrf);
            const targetId = saved?.bom?.id || saved?.id;
            window.location.assign(targetId
                ? `${form.dataset.successUrl}${targetId}/`
                : form.dataset.successUrl);
        } catch (error) {
            showErrors(error.errors || {});
            const details = errorText(error.errors || {}).trim();
            message(details || error.message || "Could not save this BOM. Please try again.");
            status.focus();
        } finally {
            busy = false;
            setControlsDisabled(false);
        }
    });

    load();
}

const form = document.querySelector("[data-bom-form]");
if (form) initializeBOMForm(form);
