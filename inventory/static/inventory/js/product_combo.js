export function connectComboEditor(form) {
    const editor = form.querySelector("[data-combo-editor]");
    if (!editor) return null;

    const type = form.elements.namedItem("product_type");
    const search = editor.querySelector("[data-combo-search]");
    const results = editor.querySelector("[data-combo-results]");
    const list = editor.querySelector("[data-combo-rows]");
    const cost = editor.querySelector("[data-combo-cost]");
    const error = editor.querySelector("[data-error-for]");
    const reorder = form.querySelector("[data-reorder-level-group]");
    const currency = form.elements.namedItem("currency").dataset.default;
    const rows = new Map();
    let options = [];

    const active = () => type.selectedOptions[0]?.dataset.usesComponents === "true";
    const amount = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 4 });

    function refresh() {
        editor.hidden = !active();
        for (const name of ["variant_of", "is_in_house_production"]) {
            form.elements.namedItem(name).closest("div").hidden = active();
        }
        if (reorder) reorder.hidden = active();
    }

    function showCost() {
        let total = 0;
        for (const { product, quantity } of rows.values()) total += Number(product.cost) * Number(quantity.value);
        cost.hidden = rows.size === 0;
        cost.textContent = "Estimated component cost per combo · " + currency + " " + amount.format(total);
    }

    function renderResults() {
        const query = search.value.trim().toLowerCase();
        results.replaceChildren();
        if (!query) return;
        const matches = options.filter(product => !rows.has(String(product.value))
            && product.label.toLowerCase().includes(query)).slice(0, 10);
        for (const product of matches) {
            const button = document.createElement("button");
            button.type = "button";
            button.className = "secondary-button";
            button.textContent = product.label;
            button.addEventListener("click", () => {
                addRow(product, "1");
                search.value = "";
                renderResults();
                search.focus();
            });
            results.append(button);
        }
        if (!matches.length) results.textContent = "No matching components.";
    }

    function addRow(product, initialQuantity) {
        const row = document.createElement("div");
        row.className = "product-combo-row";
        const label = document.createElement("div");
        const name = document.createElement("strong");
        name.textContent = product.label;
        label.append(name);
        if (product.cost != null) {
            const unitCost = document.createElement("small");
            unitCost.className = "block";
            unitCost.textContent = "Unit cost · " + currency + " " + amount.format(Number(product.cost));
            label.append(unitCost);
        }
        const quantity = document.createElement("input");
        quantity.className = "form-input";
        quantity.type = "number";
        quantity.min = "0.000001";
        quantity.max = "999999999999.999999";
        quantity.step = "0.000001";
        quantity.required = true;
        quantity.value = initialQuantity;
        quantity.setAttribute("aria-label", "Quantity of " + product.label + " in " + product.unit);
        quantity.addEventListener("input", () => {
            error.hidden = true;
            showCost();
        });
        const unit = document.createElement("span");
        unit.textContent = product.unit;
        const remove = document.createElement("button");
        remove.type = "button";
        remove.className = "secondary-button";
        remove.textContent = "Remove";
        remove.setAttribute("aria-label", "Remove " + product.label);
        remove.addEventListener("click", () => {
            rows.delete(String(product.value));
            row.remove();
            renderResults();
            showCost();
            search.focus();
        });
        rows.set(String(product.value), { product, quantity });
        row.append(label, quantity, unit, remove);
        list.append(row);
        error.hidden = true;
        showCost();
    }

    type.addEventListener("change", refresh);
    search.addEventListener("input", renderResults);
    search.addEventListener("keydown", event => {
        if (event.key !== "Enter") return;
        event.preventDefault();
        results.querySelector("button")?.click();
    });
    return {
        active,
        load(choices, components = []) {
            options = choices;
            rows.clear();
            list.replaceChildren();
            for (const component of components) {
                addRow({ value: component.product, label: component.sku + " — " + component.name,
                    unit: component.unit, cost: component.cost }, component.quantity);
            }
            showCost();
            refresh();
        },
        setDisabled(disabled) {
            editor.disabled = disabled;
        },
        values() {
            return [...rows.values()].map(({ product, quantity }) => ({
                product: product.value, quantity: quantity.value,
            }));
        },
        invalid() {
            return [...rows.values()].find(({ quantity }) => !quantity.checkValidity())?.quantity;
        },
    };
}
