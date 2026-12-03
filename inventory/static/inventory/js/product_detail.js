import { initializeRecordDetail } from "../../js/record_detail.js";

const panel = document.querySelector("[data-record-detail]");
if (panel) initializeRecordDetail(panel, (record) => {
    const comboSection = panel.querySelector("[data-product-combo-details]");
    const components = record.combo_components ?? [];
    comboSection.querySelector("[data-product-combo-list]").replaceChildren(...components.map(component => {
        const row = document.createElement("li");
        row.textContent = component.sku + " · " + component.name + " · " + component.quantity + " " + component.unit;
        return row;
    }));
    comboSection.hidden = !components.length;
    const section = panel.querySelector("[data-product-custom-details]");
    const list = section.querySelector("[data-product-custom-detail-list]");
    const entries = record.custom_field_details ?? [];
    list.replaceChildren(...entries.map(({ label, value }) => {
        const group = document.createElement("div");
        const name = document.createElement("dt");
        const description = document.createElement("dd");
        name.textContent = label;
        description.textContent = value;
        description.className = "whitespace-pre-wrap";
        group.append(name, description);
        return group;
    }));
    section.hidden = !entries.length;
});
