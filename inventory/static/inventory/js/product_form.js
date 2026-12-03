import { postJSON } from "../../js/api.js";

const TINYMCE_URL = "https://cdn.jsdelivr.net/npm/tinymce@8.11.0/tinymce.min.js";

function loadTinyMCE() {
    if (window.tinymce) return Promise.resolve();
    return new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = TINYMCE_URL;
        script.addEventListener("load", resolve, { once: true });
        script.addEventListener("error", reject, { once: true });
        document.head.append(script);
    });
}

function connectDescriptionEditor(input) {
    const section = input.closest("details");
    const status = input.parentElement.querySelector("[data-description-editor-status]");
    const observer = new MutationObserver(start);
    observer.observe(input, { attributeFilter: ["disabled"] });
    section.addEventListener("toggle", start);
    start();

    async function start() {
        if (!section.open || input.disabled) return;
        observer.disconnect();
        section.removeEventListener("toggle", start);
        try {
            await loadTinyMCE();
            await window.tinymce.init({
                target: input,
                license_key: input.dataset.tinymceLicense,
                skin: document.documentElement.dataset.theme === "dark" ? "oxide-dark" : "oxide",
                content_css: document.documentElement.dataset.theme === "dark" ? "dark" : "default",
                height: 240,
                menubar: false,
                branding: false,
                promotion: false,
                plugins: "lists link",
                toolbar: "undo redo | blocks | bold italic | bullist numlist | link removeformat",
                block_formats: "Paragraph=p;Heading 2=h2;Heading 3=h3;Heading 4=h4;Quote=blockquote",
                valid_elements: "p,br,strong/b,em/i,ul,ol[start],li,h2,h3,h4,blockquote,a[href|title|rel]",
                disabled: input.disabled,
                setup(editor) {
                    editor.on("init", () => editor.options.set("disabled", input.disabled));
                    editor.on("input change undo redo", () => input.dispatchEvent(new Event("input", { bubbles: true })));
                },
            });
        } catch {
            status.textContent = "The editor could not load. You can still edit the HTML in this field.";
            status.hidden = false;
        }
    }
}

function connectQuickAdd(button) {
    const dialog = document.getElementById(button.dataset.productQuickAdd);
    const dialogForm = dialog.querySelector("[data-quick-add-form]");
    const resource = dialogForm.dataset.quickAddForm;
    const field = button.parentElement.querySelector("select");
    const message = dialogForm.querySelector("[data-quick-add-error]");
    const fieldErrors = [...dialogForm.querySelectorAll("[data-quick-field-error]")];
    const submit = dialogForm.querySelector('[type="submit"]');
    const cancel = dialogForm.querySelector("[data-quick-add-cancel]");
    const csrf = dialogForm.elements.namedItem("csrfmiddlewaretoken").value;

    function clearErrors() {
        message.hidden = true;
        for (const error of fieldErrors) {
            error.hidden = true;
            dialogForm.elements.namedItem(error.dataset.quickFieldError).removeAttribute("aria-invalid");
        }
    }

    button.addEventListener("click", () => {
        dialogForm.reset();
        clearErrors();
        dialog.showModal();
    });
    cancel.addEventListener("click", () => dialog.close());
    dialog.addEventListener("cancel", event => {
        if (submit.disabled) event.preventDefault();
    });
    dialogForm.addEventListener("input", clearErrors);
    dialogForm.addEventListener("submit", async event => {
        event.preventDefault();
        if (submit.disabled) return;
        clearErrors();
        const data = new FormData(dialogForm);
        data.delete("csrfmiddlewaretoken");
        submit.disabled = cancel.disabled = true;
        dialogForm.setAttribute("aria-busy", "true");
        try {
            const result = await postJSON(dialogForm.action, Object.fromEntries(data), csrf);
            const record = result[resource];
            const value = String(record.id);
            if (![...field.options].some(option => option.value === value)) {
                field.add(new Option(record.name, value));
            }
            field.value = value;
            field.dispatchEvent(new Event("input", { bubbles: true }));
            dialog.close();
            field.focus();
        } catch (error) {
            let firstInvalid;
            for (const box of fieldErrors) {
                const name = box.dataset.quickFieldError;
                const detail = error.errors?.[name];
                if (!detail) continue;
                box.textContent = Array.isArray(detail) ? detail.join(" ") : detail;
                box.hidden = false;
                const input = dialogForm.elements.namedItem(name);
                input.setAttribute("aria-invalid", "true");
                firstInvalid ??= input;
            }
            if (firstInvalid) {
                firstInvalid.focus();
            } else {
                message.textContent = error.message;
                message.hidden = false;
            }
        } finally {
            submit.disabled = cancel.disabled = false;
            dialogForm.removeAttribute("aria-busy");
        }
    });
}

function connectImagePicker(dropZone) {
    const input = dropZone.querySelector('input[type="file"]');
    const selection = dropZone.querySelector("[data-image-selection]");
    const preview = dropZone.querySelector("[data-image-preview]");
    const filename = dropZone.querySelector("[data-image-filename]");
    const message = dropZone.querySelector("[data-image-status]");
    const removeButton = dropZone.querySelector("[data-remove-image]");
    let previewUrl;

    input.addEventListener("change", () => {
        if (previewUrl) URL.revokeObjectURL(previewUrl);
        const file = input.files[0];
        previewUrl = file ? URL.createObjectURL(file) : null;
        preview.hidden = !file;
        if (previewUrl) preview.src = previewUrl;
        else preview.removeAttribute("src");
        filename.textContent = file?.name ?? "";
        selection.hidden = !file;
        message.textContent = "";
    });
    preview.addEventListener("error", () => {
        preview.hidden = true;
        if (input.files.length) message.textContent = "This image cannot be previewed.";
    });
    removeButton.addEventListener("click", () => {
        input.value = "";
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.dispatchEvent(new Event("change", { bubbles: true }));
        input.focus();
    });
    dropZone.addEventListener("dragover", event => {
        if (!event.dataTransfer.types.includes("Files")) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = input.disabled ? "none" : "copy";
        dropZone.classList.toggle("is-dragging", !input.disabled);
    });
    dropZone.addEventListener("dragleave", event => {
        if (!dropZone.contains(event.relatedTarget)) dropZone.classList.remove("is-dragging");
    });
    dropZone.addEventListener("drop", event => {
        event.preventDefault();
        dropZone.classList.remove("is-dragging");
        const files = event.dataTransfer.files;
        if (input.disabled || !files.length) return;
        if (files.length !== 1 || (files[0].type && !files[0].type.startsWith("image/"))) {
            message.textContent = "Choose one image file.";
            return;
        }
        input.files = files;
        input.dispatchEvent(new Event("input", { bubbles: true }));
        input.dispatchEvent(new Event("change", { bubbles: true }));
    });
}

document.querySelectorAll("[data-product-quick-add]").forEach(connectQuickAdd);
document.querySelectorAll("[data-product-image-drop]").forEach(connectImagePicker);
document.querySelectorAll("[data-product-description-editor]").forEach(connectDescriptionEditor);
