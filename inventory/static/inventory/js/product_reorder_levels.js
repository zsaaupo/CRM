import { getJSON, putJSON } from "../../js/api.js";

const form = document.querySelector("[data-product-reorder-form]");

if (form) {
    const warehouse = form.querySelector("[data-reorder-warehouse]");
    const level = form.querySelector("[data-reorder-level]");
    const save = form.querySelector("[data-reorder-save]");
    const status = form.querySelector("[data-reorder-status]");
    const retry = form.querySelector("[data-reorder-retry]");
    let loadId = 0;

    const levelURL = () => warehouse.selectedOptions[0].dataset.levelUrl;

    function showStatus(message, tone = "") {
        status.textContent = message;
        status.dataset.tone = tone;
        status.hidden = !message;
    }

    async function loadLevel() {
        const id = ++loadId;
        level.value = "";
        level.disabled = true;
        level.removeAttribute("aria-invalid");
        if (save) save.disabled = true;
        retry.hidden = true;
        showStatus("Loading reorder level…");
        form.setAttribute("aria-busy", "true");
        try {
            const data = await getJSON(levelURL());
            if (id !== loadId) return;
            level.value = data.reorder_level ?? "";
            level.disabled = false;
            if (save) save.disabled = false;
            showStatus("");
        } catch (error) {
            if (id !== loadId) return;
            showStatus(error.message || "Could not load the reorder level.", "error");
            retry.hidden = false;
        } finally {
            if (id === loadId) form.setAttribute("aria-busy", "false");
        }
    }

    form.addEventListener("submit", async (event) => {
        event.preventDefault();
        if (!save || save.disabled) return;
        const url = levelURL();
        const value = level.value || null;
        const csrf = form.elements.namedItem("csrfmiddlewaretoken").value;
        save.disabled = warehouse.disabled = level.disabled = true;
        form.setAttribute("aria-busy", "true");
        level.removeAttribute("aria-invalid");
        showStatus("Saving reorder level…");
        try {
            const data = await putJSON(url, { reorder_level: value }, csrf);
            level.value = data.reorder_level ?? "";
            showStatus(data.reorder_level === null ? "Reorder level cleared." : "Reorder level saved.", "success");
            document.dispatchEvent(new Event("reorder-level:changed"));
        } catch (error) {
            const fieldErrors = error.errors?.reorder_level;
            if (fieldErrors?.length) level.setAttribute("aria-invalid", "true");
            showStatus(fieldErrors?.join(" ") || error.message || "Could not save the reorder level.", "error");
        } finally {
            save.disabled = warehouse.disabled = level.disabled = false;
            form.setAttribute("aria-busy", "false");
        }
    });
    warehouse.addEventListener("change", loadLevel);
    retry.addEventListener("click", loadLevel);
    loadLevel();
}
