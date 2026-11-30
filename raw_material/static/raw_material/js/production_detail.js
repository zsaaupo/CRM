import { postJSON } from "../../js/api.js";
import { detailValue, initializeRecordDetail } from "../../js/record_detail.js";

function materialRow(line) {
    const row = document.createElement("tr");
    const lineCell = document.createElement("td");
    lineCell.textContent = String(line.line_number);
    const matCell = document.createElement("td");
    matCell.textContent = `${line.raw_material_sku} — ${line.raw_material_name}`;
    const unitCell = document.createElement("td");
    unitCell.textContent = line.unit_code || "";
    const plannedCell = document.createElement("td");
    plannedCell.textContent = detailValue(line.planned_qty);
    const actualCell = document.createElement("td");
    actualCell.textContent = line.actual_qty != null ? detailValue(line.actual_qty) : "—";
    const reqStockCell = document.createElement("td");
    reqStockCell.textContent = `${detailValue(line.required_stock_qty)} ${line.stock_unit_code}`;
    const availCell = document.createElement("td");
    availCell.textContent = `${detailValue(line.available_stock_qty)} ${line.stock_unit_code}`;
    const statusCell = document.createElement("td");
    statusCell.textContent = line.is_sufficient ? "In stock" : `Short by ${detailValue(line.shortage_qty)} ${line.stock_unit_code}`;
    row.append(lineCell, matCell, unitCell, plannedCell, actualCell, reqStockCell, availCell, statusCell);
    return row;
}

function renderCompletionInputs(container, lines) {
    container.replaceChildren();
    for (const line of lines) {
        const wrapper = document.createElement("div");
        wrapper.className = "rounded-xl border border-stone-200 p-4";
        const label = document.createElement("label");
        label.className = "form-label";
        label.htmlFor = `id_actual_mat_${line.id}`;
        label.textContent = `${line.raw_material_sku} — ${line.raw_material_name} (${line.unit_code})`;
        const input = document.createElement("input");
        input.id = `id_actual_mat_${line.id}`;
        input.type = "number";
        input.className = "form-input";
        input.min = "0";
        input.step = "0.000001";
        input.required = true;
        input.value = line.planned_qty;
        input.dataset.lineId = String(line.id);
        const hint = document.createElement("p");
        hint.className = "mt-1 text-xs text-stone-500";
        hint.textContent = `Planned: ${line.planned_qty} ${line.unit_code} · In stock: ${line.available_stock_qty} ${line.stock_unit_code}`;
        wrapper.append(label, input, hint);
        container.append(wrapper);
    }
}

const panel = document.querySelector("[data-record-detail]");
if (panel) {
    let loadedRecord = null;
    const render = async (record) => {
        loadedRecord = record;
        const edit = panel.querySelector("[data-production-edit]");
        if (edit) edit.hidden = record.is_completed !== false;
        const lines = record.material_availability?.lines || [];
        const rows = panel.querySelector("[data-production-line-rows]");
        if (rows) rows.replaceChildren(...lines.map(materialRow));

        const card = panel.querySelector("[data-production-complete-card]");
        if (card) {
            card.hidden = record.is_completed !== false;
            if (!card.hidden) {
                const goodInput = card.querySelector("#id_actual_good_qty");
                goodInput.value = record.planned_qty;
                renderCompletionInputs(card.querySelector("[data-complete-materials]"), lines);
            }
        }
    };

    initializeRecordDetail(panel, render);

    const completeForm = panel.querySelector("[data-production-complete-form]");
    if (completeForm) {
        const statusBox = panel.querySelector("[data-complete-status]");
        const submitBtn = panel.querySelector("[data-complete-submit]");
        const label = panel.querySelector("[data-complete-label]");
        const spinner = panel.querySelector("[data-complete-spinner]");
        let completing = false;

        completeForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            if (completing || !loadedRecord) return;
            statusBox.hidden = true;
            if (!completeForm.reportValidity()) return;

            const materials = [...completeForm.querySelectorAll("[data-line-id]")].map((input) => ({
                id: Number(input.dataset.lineId),
                actual_qty: input.value,
            }));
            const payload = {
                production_order_id: loadedRecord.id,
                is_completed: true,
                actual_good_qty: completeForm.elements.namedItem("actual_good_qty").value,
                materials,
            };
            completing = true;
            submitBtn.disabled = true;
            spinner.hidden = false;
            label.textContent = "Completing...";
            try {
                const csrf = completeForm.elements.namedItem("csrfmiddlewaretoken").value;
                await postJSON(completeForm.action, payload, csrf);
                window.location.reload();
            } catch (error) {
                const detail = Object.values(error.errors || {}).flat().join(" ");
                statusBox.dataset.tone = "error";
                statusBox.textContent = detail || error.message || "Could not complete production.";
                statusBox.hidden = false;
                statusBox.focus();
            } finally {
                completing = false;
                submitBtn.disabled = false;
                spinner.hidden = true;
                label.textContent = "Complete production & update stock";
            }
        });
    }
}
