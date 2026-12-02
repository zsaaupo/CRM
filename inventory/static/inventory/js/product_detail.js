import { initializeRecordDetail } from "../../js/record_detail.js";

const panel = document.querySelector("[data-record-detail]");
if (panel) initializeRecordDetail(panel, (record) => {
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
