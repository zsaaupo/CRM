import { detailValue, initializeRecordDetail } from "../../js/record_detail.js";

function componentRow(item) {
    const row = document.createElement("tr");
    const materialCell = document.createElement("td");
    const title = document.createElement("span");
    title.textContent = item.raw_material_name || `Material #${item.raw_material}`;
    const sku = document.createElement("p");
    sku.textContent = item.raw_material_sku || "";
    sku.className = "mt-1 text-xs text-stone-400";
    materialCell.append(title, sku);

    const lineCell = document.createElement("td");
    lineCell.textContent = String(item.line_number);
    const unitCell = document.createElement("td");
    unitCell.textContent = item.unit_code || "";
    const qtyCell = document.createElement("td");
    qtyCell.textContent = detailValue(item.qty_per_base_output);
    const wastageCell = document.createElement("td");
    wastageCell.textContent = detailValue(item.wastage_percent, "percent");
    const basisCell = document.createElement("td");
    basisCell.textContent = item.quantity_basis === "gross" ? "Gross" : "Net";
    const multCell = document.createElement("td");
    multCell.textContent = detailValue(item.issue_multiple);
    const stockUnitCell = document.createElement("td");
    stockUnitCell.textContent = item.stock_unit_code || "";

    row.append(lineCell, materialCell, unitCell, qtyCell, wastageCell, basisCell, multCell, stockUnitCell);
    return row;
}

const panel = document.querySelector("[data-record-detail]");
if (panel) {
    initializeRecordDetail(panel, async (record) => {
        const section = panel.querySelector("[data-bom-items]");
        if (!section) return;
        const rows = section.querySelector("[data-items-rows]");
        const status = section.querySelector("[data-items-status]");
        const table = section.querySelector("[data-items-table]");
        const empty = section.querySelector("[data-items-empty]");
        const components = record.components || [];
        rows.replaceChildren(...components.map(componentRow));
        status.hidden = true;
        table.hidden = components.length === 0;
        empty.hidden = components.length !== 0;
    });
}
