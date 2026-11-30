import { getJSON } from "../../js/api.js";

const alerts = document.querySelector("[data-reorder-alerts]");

if (alerts) {
    const toggle = alerts.querySelector("[data-reorder-alerts-toggle]");
    const badge = alerts.querySelector("[data-reorder-alerts-count]");
    const tray = alerts.querySelector("[data-reorder-alerts-tray]");
    const list = alerts.querySelector("[data-reorder-alerts-list]");
    const status = alerts.querySelector("[data-reorder-alerts-status]");
    const more = alerts.querySelector("[data-reorder-alerts-more]");
    const url = alerts.dataset.alertsUrl;
    let nextPage = null;
    let requestId = 0;
    let retrying = false;

    function showCount(count) {
        badge.hidden = count === 0;
        badge.textContent = count ? String(count) : "";
        toggle.setAttribute("aria-label", count ? `Reorder alerts (${count})` : "Reorder alerts");
    }

    function showStatus(message) {
        status.textContent = message;
        status.hidden = !message;
    }

    function alertItem(alert) {
        const item = document.createElement("li");
        const link = document.createElement("a");
        const title = document.createElement("strong");
        const location = document.createElement("span");
        const amounts = document.createElement("span");
        const arrow = document.createElement("span");
        const quantity = (value) => String(value).replace(/(\.\d*?[1-9])0+$|\.0+$/, "$1");
        const unit = alert.unit_code;
        const kind = alert.item_type === "raw_material" ? "Raw material" : "Product";
        link.href = alert.detail_url;
        title.textContent = alert.name;
        location.textContent = `${kind} · ${alert.warehouse_name} · ${alert.sku}`;
        amounts.className = "reorder-alert-amounts";
        amounts.textContent = `${quantity(alert.quantity)} ${unit} on hand · Reorder at ${quantity(alert.reorder_level)} ${unit}`;
        if (Number(alert.quantity) === 0) link.classList.add("is-out-of-stock");
        arrow.className = "reorder-alert-arrow";
        arrow.setAttribute("aria-hidden", "true");
        arrow.textContent = "›";
        link.append(title, location, amounts, arrow);
        item.append(link);
        return item;
    }

    async function loadAlerts(target = url, append = false) {
        if (!target) {
            showStatus("No active reorder alerts.");
            return;
        }
        const id = ++requestId;
        const moveFocus = append && document.activeElement === more;
        more.disabled = true;
        tray.setAttribute("aria-busy", "true");
        if (!append) {
            nextPage = null;
            more.hidden = true;
            showStatus("Loading alerts…");
        }
        try {
            const data = await getJSON(target);
            if (id !== requestId) return;
            const rows = data.results.map(alertItem);
            if (append) list.append(...rows);
            else list.replaceChildren(...rows);
            showCount(data.count);
            showStatus(data.count ? "" : "No active reorder alerts.");
            nextPage = data.next;
            retrying = false;
            more.hidden = !nextPage;
            more.textContent = "Show more alerts";
            if (moveFocus && !tray.hidden) (rows[0]?.firstElementChild || toggle).focus();
        } catch (error) {
            if (id !== requestId) return;
            if (!append) {
                list.replaceChildren();
                showCount(0);
            }
            showStatus(error.message || "Could not load reorder alerts.");
            retrying = true;
            more.hidden = false;
            more.textContent = "Try again";
        } finally {
            if (id === requestId) {
                more.disabled = false;
                tray.setAttribute("aria-busy", "false");
            }
        }
    }

    function closeTray(returnFocus = false) {
        tray.hidden = true;
        toggle.setAttribute("aria-expanded", "false");
        if (returnFocus) toggle.focus();
    }

    toggle.addEventListener("click", () => {
        if (!tray.hidden) {
            closeTray();
            return;
        }
        tray.hidden = false;
        toggle.setAttribute("aria-expanded", "true");
        loadAlerts();
    });
    more.addEventListener("click", () => {
        if (retrying && !nextPage) loadAlerts();
        else if (nextPage) loadAlerts(nextPage, true);
    });
    document.addEventListener("click", (event) => {
        if (!tray.hidden && !alerts.contains(event.target)) closeTray();
    });
    document.addEventListener("focusin", (event) => {
        if (!tray.hidden && !alerts.contains(event.target)) closeTray();
    });
    alerts.addEventListener("keydown", (event) => {
        if (event.key === "Escape" && !tray.hidden) {
            event.stopPropagation();
            closeTray(true);
        }
    });
    document.addEventListener("reorder-level:changed", () => loadAlerts());
    if (url) loadAlerts();
}
