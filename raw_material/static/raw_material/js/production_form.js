import { getJSON, patchJSON, postJSON } from "../../js/api.js";
import { initializePurchaseForm } from "../../purchase/js/purchase_form.js";

const errorText = (value) => Array.isArray(value) ? value.map(errorText).join(" ")
    : value && typeof value === "object" ? Object.values(value).map(errorText).join(" ") : String(value ?? "");

export function initializeProductionForm(form) {
    const find = (name) => form.querySelector(`[data-production-${name}]`);
    const field = (name) => form.elements.namedItem(name);
    const header = find("header");
    const status = find("status");
    const retry = find("retry");
    const submit = find("submit");
    const previewEmpty = find("preview-empty");
    const previewRetry = find("preview-retry");
    const previewTable = find("preview-table");
    const previewRows = find("preview-rows");
    const availabilityBadge = find("availability");
    const label = form.querySelector("[data-submit-label]");
    const spinner = form.querySelector("[data-submit-spinner]");
    const purchaseDialog = form.parentElement.querySelector("[data-production-purchase-dialog]");
    const previewHeading = form.querySelector("#production-preview-heading");
    const isEdit = form.dataset.method === "PATCH";
    const saveLabel = label.textContent;
    let options = null;
    let ready = false;
    let busy = false;
    let loading = false;
    let previewSeq = 0;
    let purchasePosting = false;
    let purchaseTrigger;
    const previewPrompt = previewEmpty.textContent;

    function message(text, tone = "error") {
        status.textContent = text;
        status.dataset.tone = tone;
        status.hidden = !text;
    }

    function setControlsDisabled(disabled) {
        header.disabled = disabled;
        submit.disabled = disabled;
        if (spinner) spinner.hidden = !busy;
        label.textContent = busy ? "Saving..." : saveLabel;
    }

    function populateSelect(select, items, placeholder, selected = "") {
        select.replaceChildren();
        const empty = document.createElement("option");
        empty.value = "";
        empty.textContent = placeholder;
        select.append(empty);
        for (const item of items) {
            const option = document.createElement("option");
            option.value = String(item.value);
            option.textContent = item.label;
            select.append(option);
        }
        if (selected !== "" && selected != null) select.value = String(selected);
    }

    function renderPreview(data, warehouse) {
        previewRetry.hidden = true;
        if (!data?.requirements?.length) {
            previewTable.hidden = true;
            previewEmpty.hidden = false;
            previewEmpty.textContent = previewPrompt;
            availabilityBadge.hidden = true;
            return;
        }
        previewRows.replaceChildren(...data.requirements.map((item) => {
            const row = document.createElement("tr");
            const line = document.createElement("td");
            line.textContent = String(item.line_number);
            const mat = document.createElement("td");
            mat.textContent = `${item.raw_material_sku} — ${item.raw_material_name}`;
            const req = document.createElement("td");
            req.textContent = `${item.planned_qty} ${item.unit_code}`;
            const stockReq = document.createElement("td");
            stockReq.textContent = `${item.required_stock_qty} ${item.stock_unit_code}`;
            const avail = document.createElement("td");
            avail.textContent = item.available_stock_qty != null ? `${item.available_stock_qty} ${item.stock_unit_code}` : "—";
            const state = document.createElement("td");
            state.textContent = item.is_sufficient == null ? "—"
                : item.is_sufficient ? "In stock" : `Short by ${item.shortage_qty} ${item.stock_unit_code}`;
            row.append(line, mat, req, stockReq, avail, state);
            if (purchaseDialog) {
                const action = document.createElement("td");
                if (warehouse && item.is_sufficient === false) {
                    const button = document.createElement("button");
                    button.type = "button";
                    button.className = "secondary-button";
                    button.textContent = "Purchase";
                    button.dataset.purchaseShortage = "";
                    button.setAttribute("aria-label", `Purchase ${item.raw_material_name}`);
                    button.setAttribute("aria-haspopup", "dialog");
                    button.setAttribute("aria-controls", purchaseDialog.id);
                    button.addEventListener("click", () => openPurchase(button, item, warehouse));
                    action.append(button);
                }
                row.append(action);
            }
            return row;
        }));
        previewEmpty.hidden = true;
        previewTable.hidden = false;
        if (data.all_sufficient != null) {
            availabilityBadge.textContent = data.all_sufficient ? "All materials available" : "Stock shortage";
            availabilityBadge.hidden = false;
        } else {
            availabilityBadge.hidden = true;
        }
    }

    async function refreshPreview() {
        const bom = field("bom").value;
        const qty = field("planned_qty").value;
        const warehouse = field("warehouse").value;
        const seq = ++previewSeq;
        previewRetry.hidden = true;
        if (!bom || !qty || Number(qty) <= 0) {
            renderPreview(null);
            return false;
        }
        for (const button of previewRows.querySelectorAll("[data-purchase-shortage]")) button.disabled = true;
        try {
            const url = new URL(form.dataset.previewUrl, window.location.origin);
            url.searchParams.set("bom", bom);
            url.searchParams.set("output_qty", qty);
            if (warehouse) url.searchParams.set("warehouse", warehouse);
            const data = await getJSON(url.href);
            if (seq === previewSeq) renderPreview(data, warehouse);
            return true;
        } catch {
            if (seq === previewSeq) {
                renderPreview(null);
                previewEmpty.textContent = "Could not refresh raw material availability.";
                previewRetry.hidden = false;
            }
            return false;
        }
    }

    function openPurchase(trigger, material, warehouse) {
        if (!ready || busy || purchaseDialog.open || warehouse !== field("warehouse").value) return;
        purchaseTrigger = trigger;
        const template = purchaseDialog.querySelector("[data-material-purchase-form]");
        const purchaseForm = template.content.firstElementChild.cloneNode(true);
        const cancel = purchaseForm.querySelector("[data-material-purchase-cancel]");
        cancel.addEventListener("click", () => purchaseDialog.close());
        purchaseDialog.querySelector("[data-material-purchase-summary]").textContent =
            `${material.raw_material_sku} · ${material.raw_material_name} · Short by ${material.shortage_qty} ${material.stock_unit_code}`;
        purchaseDialog.querySelector("[data-material-purchase-content]").replaceChildren(purchaseForm);
        initializePurchaseForm(purchaseForm, {
            initial: { product: material.raw_material, warehouse, quantity: material.suggested_purchase_qty },
            onBusyChange(posting) {
                purchasePosting = cancel.disabled = posting;
            },
            async onSaved(result) {
                purchaseDialog.close();
                const confirmation = `Purchase ${result.purchase_order.order_number} received.`;
                message(confirmation, "success");
                if (!await refreshPreview()) {
                    message(`${confirmation} Retry the stock check to see the updated availability.`, "success");
                }
                previewHeading.focus();
            },
        });
        purchaseDialog.showModal();
        purchaseDialog.querySelector("#production-purchase-heading").focus();
    }

    purchaseDialog?.addEventListener("cancel", event => {
        if (purchasePosting) event.preventDefault();
    });
    purchaseDialog?.addEventListener("close", () => {
        purchaseDialog.querySelector("[data-material-purchase-content]").replaceChildren();
        purchaseTrigger?.focus();
    });

    async function load() {
        if (loading || busy) return;
        loading = true;
        ready = false;
        retry.hidden = true;
        setControlsDisabled(true);
        message("Loading production choices...", "info");
        try {
            const [data, record] = await Promise.all([
                getJSON(form.dataset.optionsUrl),
                isEdit ? getJSON(form.dataset.detailUrl) : null,
            ]);
            if (record?.is_completed) {
                throw new Error("Completed production orders are read-only.");
            }
            options = data;
            if (!options.warehouse?.length && !record) {
                throw new Error("No active warehouses are available.");
            }
            if (!options.bom?.length && !record) {
                throw new Error("No active Bills of Materials are available. Create a BOM first.");
            }
            populateSelect(field("warehouse"), options.warehouse || [], "Select warehouse");
            if (options.warehouse_scope?.all_warehouses === false) {
                field("warehouse").value = String(options.warehouse_scope.warehouse);
                field("warehouse").disabled = true;
            }
            populateSelect(field("bom"), options.bom || [], "Select BOM");

            const preselectedBom = new URLSearchParams(window.location.search).get("bom");
            if (record) {
                field("warehouse").value = String(record.warehouse ?? "");
                field("bom").value = String(record.bom ?? "");
                field("planned_qty").value = record.planned_qty ?? "1";
                field("order_date").value = record.order_date ?? "";
                field("notes").value = record.notes ?? "";
            } else if (preselectedBom && options.bom?.some((b) => String(b.value) === preselectedBom)) {
                field("bom").value = preselectedBom;
            }
            ready = true;
            setControlsDisabled(false);
            if (options.warehouse_scope?.all_warehouses === false) {
                field("warehouse").disabled = true;
            }
            message("");
            await refreshPreview();
        } catch (error) {
            message(error.status === 403
                ? "Your session or permissions have changed. Refresh this page and try again."
                : error.message || "Could not load production order choices.");
            retry.hidden = false;
        } finally {
            loading = false;
        }
    }

    retry.addEventListener("click", load);
    previewRetry.addEventListener("click", refreshPreview);
    field("warehouse").addEventListener("change", refreshPreview);
    field("bom").addEventListener("change", refreshPreview);
    field("planned_qty").addEventListener("input", refreshPreview);

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!ready || busy) return;
        for (const box of form.querySelectorAll("[data-error-for]")) box.hidden = true;
        for (const el of form.querySelectorAll('[aria-invalid="true"]')) el.removeAttribute("aria-invalid");
        if (!form.reportValidity()) return;

        const payload = {
            warehouse: Number(field("warehouse").value),
            bom: Number(field("bom").value),
            planned_qty: field("planned_qty").value,
            order_date: field("order_date").value,
            notes: field("notes").value,
        };
        busy = true;
        setControlsDisabled(true);
        message("");
        try {
            const csrf = field("csrfmiddlewaretoken").value;
            const saved = isEdit
                ? await patchJSON(form.action, payload, csrf)
                : await postJSON(form.action, payload, csrf);
            const targetId = saved?.production_order?.id || saved?.id;
            window.location.assign(targetId
                ? `${form.dataset.successUrl}${targetId}/`
                : form.dataset.successUrl);
        } catch (error) {
            for (const [name, value] of Object.entries(error.errors || {})) {
                const box = [...form.querySelectorAll("[data-error-for]")].find((node) => node.dataset.errorFor === name);
                if (box) {
                    box.textContent = errorText(value);
                    box.hidden = false;
                    field(name)?.setAttribute("aria-invalid", "true");
                }
            }
            const details = errorText(error.errors || {}).trim();
            message(details || error.message || "Could not save this production order.");
            status.focus();
        } finally {
            busy = false;
            setControlsDisabled(false);
            if (options?.warehouse_scope?.all_warehouses === false) {
                field("warehouse").disabled = true;
            }
        }
    });

    load();
}

const form = document.querySelector("[data-production-form]");
if (form) initializeProductionForm(form);
