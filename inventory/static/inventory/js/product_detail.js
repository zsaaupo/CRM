import { initializeRecordDetail } from "../../js/record_detail.js";

const panel = document.querySelector("[data-record-detail]");
if (panel) initializeRecordDetail(panel, (record) => {
    panel.querySelector("[data-retired-variant]").hidden = !record.variant_retired;
    const comboSection = panel.querySelector("[data-product-combo-details]");
    const components = record.combo_components ?? [];
    comboSection.querySelector("[data-product-combo-list]").replaceChildren(...components.map(component => {
        const row = document.createElement("li");
        row.textContent = component.sku + " · " + component.name + " · " + component.quantity + " " + component.unit;
        return row;
    }));
    comboSection.hidden = !components.length;
    const variantSection = panel.querySelector("[data-product-variants-details]");
    const variants = variantSection.querySelector("[data-product-variants-list]");
    variants.replaceChildren(...(record.variants ?? []).map(variant => {
        const item = document.createElement("li");
        const link = document.createElement("a");
        link.href = variants.dataset.detailUrl.replace(/\/0\/?$/, `/${variant.id}/`);
        link.className = "user-table-identity font-semibold underline";
        if (variant.image) {
            const thumbnail = document.createElement("img");
            thumbnail.className = "user-avatar avatar-image inventory-product-thumb";
            thumbnail.src = variant.image;
            thumbnail.alt = "";
            thumbnail.loading = "lazy";
            thumbnail.addEventListener("error", () => thumbnail.remove(), { once: true });
            link.append(thumbnail);
        }
        link.append(`${variant.label} · ${variant.sku}`);
        item.append(link);
        return item;
    }));
    const stock = variantSection.querySelector("[data-product-variants-stock]");
    if ("variant_stock" in record) {
        const quantity = new Intl.NumberFormat(undefined, {
            minimumFractionDigits: 2, maximumFractionDigits: 2,
        }).format(record.variant_stock);
        stock.textContent = `Combined stock in your warehouses: ${quantity} ${record.unit_code}`;
        stock.hidden = false;
    }
    variantSection.hidden = !record.has_variants;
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
