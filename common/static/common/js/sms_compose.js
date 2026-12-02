import { getJSON } from "../../js/api.js";

const form = document.querySelector("[data-sms-compose]");
const template = form.querySelector("[data-sms-template]");
const search = form.querySelector("[data-sms-customer-search]");
const send = form.querySelector("[data-sms-send]");

if (template) {
    const templates = JSON.parse(document.getElementById("sms-template-data").textContent);
    const messages = new Map(templates.map(({ id, content }) => [String(id), content]));
    template.addEventListener("change", () => {
        if (messages.has(template.value)) form.elements.message.value = messages.get(template.value);
    });
}

if (search) {
    const status = form.querySelector("[data-sms-search-status]");
    const results = form.querySelector("[data-sms-search-results]");
    const recipients = form.elements.recipients;
    let debounce;
    let version = 0;

    async function findCustomers(query, requestVersion) {
        const url = new URL(search.dataset.smsCustomerSearch, window.location.href);
        url.searchParams.set("q", query);
        try {
            const { customers } = await getJSON(url);
            if (requestVersion !== version) return;
            status.textContent = customers.length ? "" : "No matching customers with a valid mobile number.";
            for (const { name, code, phone } of customers) {
                const item = document.createElement("li");
                const pick = document.createElement("button");
                pick.type = "button";
                pick.className = "secondary-button";
                pick.textContent = `${name} (${code}) · ${phone}`;
                pick.addEventListener("click", () => {
                    recipients.value = [recipients.value.trimEnd(), phone].filter(Boolean).join("\n");
                    results.replaceChildren();
                    search.value = "";
                    status.textContent = `Added ${name} to the mobile numbers.`;
                    search.focus();
                });
                item.append(pick);
                results.append(item);
            }
        } catch {
            if (requestVersion === version) status.textContent = "Customer search is unavailable. Try again.";
        }
    }

    search.addEventListener("input", () => {
        const query = search.value.trim();
        const requestVersion = ++version;
        window.clearTimeout(debounce);
        results.replaceChildren();
        status.textContent = "";
        if (query.length >= 2) {
            status.textContent = "Searching customers…";
            debounce = window.setTimeout(() => findCustomers(query, requestVersion), 250);
        }
    });
}

form.addEventListener("submit", () => { send.disabled = true; });
window.addEventListener("pageshow", () => { send.disabled = false; });
