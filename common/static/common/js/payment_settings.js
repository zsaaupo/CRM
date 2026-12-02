import {getJSON, patchJSON, postJSON, putJSON} from "../../js/api.js";

const root = document.getElementById("payment-settings");
const content = document.getElementById("payment-settings-content");
const notice = document.getElementById("payment-settings-status");
const csrf = root.querySelector("[name=csrfmiddlewaretoken]").value;
const {page, url} = root.dataset;
const canChange = root.dataset.change === "yes";

function element(tag, text = "", className = "") {
    const node = document.createElement(tag);
    node.textContent = text;
    node.className = className;
    return node;
}

function labelled(text, control) {
    const label = element("label", text, "form-label block mb-3");
    label.append(control);
    return label;
}

function input(type, value = "") {
    const field = element("input", "", "form-input");
    field.type = type;
    field.value = value;
    return field;
}

function select(options, selected = "") {
    const field = element("select", "", "form-input");
    for (const [value, label] of options) field.add(new Option(label, value, false, String(value) === String(selected)));
    return field;
}

function button(text, primary = false) {
    return element("button", text, primary ? "primary-button compact-primary" : "secondary-button");
}

function show(text, success = false) {
    notice.textContent = text;
    notice.dataset.tone = success ? "success" : "error";
    notice.hidden = !text;
}

function errorMessage(error) {
    const messages = Object.entries(error.errors || {}).map(([key, value]) => {
        const details = typeof value === "object" ? Object.values(value).flat(Infinity).join(" ") : value;
        return key + " · " + details;
    });
    return messages.join(" ") || error.message;
}

async function run(control, action) {
    control.disabled = true;
    show("");
    try {
        await action();
    } catch (error) {
        show(errorMessage(error));
    } finally {
        control.disabled = false;
    }
}

function configureGateways(data) {
    const form = element("form", "", "user-form-card");
    const read = [];
    for (const gateway of data.gateways) {
        const group = element("fieldset", "", "mb-5");
        group.disabled = !canChange;
        group.append(element("legend", gateway.name, "section-title mb-2"));
        if (!gateway.implemented) group.append(element("p", "Configuration only", "section-description mb-2"));
        const scopes = select([], "");
        scopes.multiple = true;
        for (const scope of data.scopes) {
            const selected = gateway.scopes.includes(scope.code);
            if (scope.is_active || selected) {
                scopes.add(new Option(scope.name + (scope.is_active ? "" : " (disabled)"), scope.code, false, selected));
            }
        }
        group.append(labelled("Payment scopes", scopes));
        const mode = select([["sandbox", "Sandbox"], ["live", "Live"]], gateway.mode);
        if (gateway.has_mode) group.append(labelled("Mode", mode));
        const accounts = select([["", "Choose an account"], ...data.clearing_accounts.map(a => [a.id, a.name])],
            gateway.clearing_account);
        if (gateway.implemented) group.append(labelled("Clearing account", accounts));
        const fields = new Map();
        for (const field of gateway.fields) {
            const secret = input("password");
            secret.autocomplete = "new-password";
            fields.set(field.key, secret);
            group.append(labelled(field.label, secret));
        }
        function updatePlaceholders() {
            for (const field of gateway.fields) {
                const secret = fields.get(field.key);
                secret.value = "";
                secret.placeholder = field.configured_modes.includes(mode.value) ? "Configured" : "";
            }
        }
        mode.onchange = updatePlaceholders;
        updatePlaceholders();
        form.append(group);
        read.push(() => ({
            provider: gateway.provider, mode: mode.value, scopes: [...scopes.selectedOptions].map(option => option.value),
            clearing_account: accounts.value || null,
            credentials: Object.fromEntries([...fields].filter(([, field]) => field.value).map(([key, field]) => [key, field.value]))
        }));
    }
    if (canChange) {
        const save = button("Save gateways", true);
        form.append(save);
        form.onsubmit = event => {
            event.preventDefault();
            run(save, async () => {
                configureGateways(await putJSON(url, {gateways: read.map(values => values())}, csrf));
                show("Payment gateways saved.", true);
            });
        };
    }
    content.replaceChildren(form);
}

function configureScopes(data) {
    const card = element("section", "", "user-form-card");
    if (root.dataset.add === "yes") {
        const form = element("form", "", "mb-5");
        const name = input("text");
        name.required = true;
        name.maxLength = 100;
        const code = input("text");
        code.required = true;
        code.maxLength = 32;
        code.pattern = "[a-z0-9]+(?:-[a-z0-9]+)*";
        code.setAttribute("autocapitalize", "none");
        code.spellcheck = false;
        code.setAttribute("aria-describedby", "payment-scope-code-hint");
        const hint = element("p", "Use lowercase letters, digits, and hyphens. The code stays fixed after creation.",
            "section-description mb-3");
        hint.id = "payment-scope-code-hint";
        const save = button("Add scope", true);
        form.append(element("h2", "Add a payment scope", "section-title mb-3"),
            labelled("Display name", name), labelled("Scope code", code), hint, save);
        const unconfigured = Object.entries(data.supported).filter(([id]) => !data.scopes.some(scope => scope.code === id));
        for (const [id, flow] of unconfigured) {
            form.insertBefore(element("p", "Use " + id + " to connect this scope to " + flow + ".",
                "section-description mb-2"), save);
        }
        form.onsubmit = event => {
            event.preventDefault();
            run(save, async () => {
                configureScopes(await postJSON(url, {code: code.value, name: name.value}, csrf));
                show("Payment scope added.", true);
            });
        };
        card.append(form);
    }
    if (!data.scopes.length) card.append(element("p", "No payment scopes configured.", "section-description"));
    for (const scope of data.scopes) {
        const form = element("form", "", "mb-4");
        const name = input("text", scope.name);
        name.required = true;
        name.maxLength = 100;
        const enabled = input("checkbox");
        enabled.className = "ml-2";
        enabled.checked = scope.is_active;
        name.disabled = enabled.disabled = !canChange;
        const connection = Object.hasOwn(data.supported, scope.code)
            ? "Connected to " + data.supported[scope.code]
            : "Awaiting checkout integration";
        form.append(element("p", scope.code + " · " + connection, "section-description"),
            labelled("Display name", name), labelled("Enabled", enabled));
        if (canChange) {
            const save = button("Save scope");
            form.append(save);
            form.onsubmit = event => {
                event.preventDefault();
                run(save, async () => {
                    configureScopes(await patchJSON(url + scope.code + "/", {name: name.value, is_active: enabled.checked}, csrf));
                    show("Payment scope saved.", true);
                });
            };
        }
        card.append(form);
    }
    content.replaceChildren(card);
}

function paymentReview() {
    const card = element("section", "", "user-form-card");
    const canMatchPayout = root.dataset.payout === "yes";
    const selected = new Set();
    const state = select([["review", "Needs review"], ["", "All payments"], ["pending", "Pending"],
        ["starting", "Starting"], ["completed", "Completed"], ["refunded", "Refunded"]], "review");
    const results = element("div");
    const pagination = element("div", "", "user-form-actions");
    const payoutForm = element("form", "", "mt-4");
    payoutForm.hidden = true;
    const payoutReference = input("text");
    payoutReference.required = true;
    const transfer = input("number");
    transfer.required = true;
    transfer.min = 1;
    const fee = input("number");
    fee.min = 1;
    const match = button("Match payout", true);
    const selection = element("p", "", "section-description");
    payoutForm.append(element("h2", "Match completed payments", "section-title"), selection,
        labelled("Provider payout reference", payoutReference), labelled("Posted fund transfer ID", transfer),
        labelled("Gateway fee ledger transaction ID", fee), match);
    card.append(labelled("Status", state), results, pagination, payoutForm);
    content.replaceChildren(card);

    function updateSelection() {
        payoutForm.hidden = !canMatchPayout || state.value !== "completed";
        selection.textContent = String(selected.size) + " payments selected.";
        match.disabled = !selected.size;
    }

    async function load(number = 1) {
        const data = await getJSON(url + "?" + new URLSearchParams({status: state.value, page: number}));
        results.replaceChildren();
        pagination.replaceChildren();
        updateSelection();
        if (!data.results.length) results.append(element("p", "No matching payments.", "section-description"));
        const navigation = [["Previous", data.previous, number - 1], ["Next", data.next, number + 1]];
        for (const [label, link, target] of navigation) {
            if (!link) continue;
            const control = button(label);
            control.onclick = () => run(control, () => load(target));
            pagination.append(control);
        }
        for (const payment of data.results) {
            const section = element("section", "", "mb-5");
            section.append(
                element("h2", payment.provider + " · " + payment.currency + " " + payment.amount, "section-title"),
                element("p", [payment.status, payment.mode, payment.merchant_reference, payment.provider_reference]
                    .filter(Boolean).join(" · "), "section-description"),
                element("p", "Warehouse " + payment.warehouse + (payment.sale ? " · Sale " + payment.sale : "")),
            );
            if (payment.provider_method) section.append(element("p", "Method " + payment.provider_method));
            if (payment.provider_net_amount !== null) {
                section.append(element("p", "Provider net amount " + payment.currency + " " + payment.provider_net_amount));
            }
            if (payment.payout) section.append(element("p", "Matched payout " + payment.payout));
            if (canMatchPayout && state.value === "completed" && !payment.payout && payment.provider_net_amount !== null) {
                const choose = input("checkbox");
                choose.className = "ml-2";
                choose.checked = selected.has(payment.id);
                choose.onchange = () => {
                    if (choose.checked) selected.add(payment.id);
                    else selected.delete(payment.id);
                    updateSelection();
                };
                section.append(labelled("Include in payout · Clearing account " + payment.clearing_account, choose));
            }
            if (payment.status === "review" && payment.provider_gross_amount !== null) {
                section.append(element("p", "Provider charged " + payment.currency + " " + payment.provider_gross_amount));
            }
            if (payment.review_reason) section.append(element("p", payment.review_reason));
            if (canChange) {
                const endpoint = url + payment.id + "/";
                if (["starting", "pending", "review", "failed", "cancelled"].includes(payment.status)) {
                    const refresh = button("Verify status");
                    refresh.onclick = () => run(refresh, async () => {
                        const response = await postJSON(endpoint + "refresh/", {}, csrf);
                        await load(number);
                        show("Provider check complete · " + response.status, true);
                    });
                    section.append(refresh);
                }
                if (payment.provider_reference && ["completed", "review"].includes(payment.status)) {
                    const form = element("form", "", "mt-3");
                    const reference = input("text");
                    reference.required = true;
                    const saleReturn = input("number");
                    saleReturn.min = 1;
                    const amount = input("number");
                    amount.min = "0.01";
                    amount.step = "0.01";
                    amount.required = true;
                    const save = button("Verify refund");
                    form.append(labelled("Provider refund reference", reference), labelled("Amount on provider statement", amount));
                    if (payment.status === "completed") {
                        saleReturn.required = true;
                        form.append(labelled("Draft sales return ID", saleReturn));
                    }
                    form.append(save);
                    form.onsubmit = event => {
                        event.preventDefault();
                        run(save, async () => {
                            await postJSON(endpoint + "refund/", {
                                reference: reference.value, statement_amount: amount.value, sales_return: saleReturn.value || null
                            }, csrf);
                            await load(number);
                            show("Provider refund verified.", true);
                        });
                    };
                    section.append(form);
                }
            }
            results.append(section);
        }
    }
    payoutForm.onsubmit = event => {
        event.preventDefault();
        run(match, async () => {
            await postJSON(url + "payouts/", {attempts: [...selected], reference: payoutReference.value,
                transfer: transfer.value, fee_transaction: fee.value || null}, csrf);
            selected.clear();
            payoutForm.reset();
            await load();
            show("Payout matched.", true);
        }).finally(updateSelection);
    };
    state.onchange = () => run(state, () => {
        selected.clear();
        return load();
    });
    return load();
}

async function initialize() {
    if (page === "payment-review") await paymentReview();
    else {
        const data = await getJSON(url);
        if (page === "payment-scopes") configureScopes(data);
        else configureGateways(data);
    }
}

initialize().catch(error => show(errorMessage(error)));
