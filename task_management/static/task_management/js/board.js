import { deleteJSON, postJSON } from "../../js/api.js";

const board = document.querySelector("[data-task-board]");

if (board) {
    const content = board.querySelector("[data-board-content]");
    const notice = board.querySelector("[data-board-notice]");
    const feedback = board.querySelector("[data-board-error]");
    const dialog = board.querySelector("[data-board-dialog]");
    const dialogForm = board.querySelector("[data-board-dialog-form]");
    const dialogError = board.querySelector("[data-board-dialog-error]");
    const confirm = board.querySelector("[data-board-confirm]");
    const cancel = board.querySelector("[data-board-cancel]");
    const csrf = board.querySelector("[data-board-csrf]").elements.namedItem("csrfmiddlewaretoken").value;
    let pendingConfirmation;
    let busy = false;

    function showConfirmation(action, heading, message, buttonLabel) {
        pendingConfirmation = action;
        dialog.querySelector("#board-dialog-title").textContent = heading;
        dialog.querySelector("#board-dialog-text").textContent = message;
        dialogError.hidden = true;
        confirm.textContent = buttonLabel;
        confirm.classList.toggle("danger-button", action.kind === "delete");
        dialog.showModal();
        cancel.focus();
    }

    async function refreshBoard() {
        const response = await fetch(window.location.href, { cache: "no-store" });
        if (!response.ok) throw new Error("Could not refresh the task board.");
        const document = new DOMParser().parseFromString(await response.text(), "text/html");
        const refreshed = document.querySelector("[data-board-content]");
        if (!refreshed) throw new Error("The refreshed task board is unavailable.");
        const scrollLeft = content.querySelector(".task-board")?.scrollLeft;
        content.replaceChildren(...refreshed.childNodes);
        const lanes = content.querySelector(".task-board");
        if (lanes && scrollLeft !== undefined) lanes.scrollLeft = scrollLeft;
    }

    async function applyAction(action, confirmed = false) {
        if (busy) return;
        busy = true;
        content.setAttribute("aria-busy", "true");
        content.inert = true;
        confirm.disabled = cancel.disabled = true;
        notice.hidden = feedback.hidden = dialogError.hidden = true;
        let moved = false;
        try {
            let result;
            if (action.kind === "delete") {
                await deleteJSON(action.url, csrf);
            } else {
                result = await postJSON(action.url, {
                    status: action.status,
                    confirm_open_subtasks: confirmed,
                }, csrf);
            }
            if (dialog.open) dialog.close();
            try {
                await refreshBoard();
            } catch {
                window.location.reload();
                return;
            }
            moved = action.kind === "move";
            notice.textContent = moved ? `Moved ${action.title} to ${result.status_name}.` : `Archived ${action.title}.`;
            notice.hidden = false;
        } catch (error) {
            const confirmation = error.code === "confirmation_required" ? error.message : null;
            if (!confirmed && confirmation) {
                showConfirmation(action, "Complete task?", confirmation, "Mark complete");
            } else {
                const message = error.errors?.status?.[0] ?? error.message;
                const field = dialog.open ? dialogError : feedback;
                field.textContent = message;
                field.hidden = false;
            }
        } finally {
            busy = false;
            content.removeAttribute("aria-busy");
            content.inert = false;
            confirm.disabled = cancel.disabled = false;
            if (dialog.open) {
                cancel.focus();
            } else if (moved) {
                const select = content.querySelector(`[data-task-card="${action.id}"] [data-board-status]`);
                select?.focus({ preventScroll: true });
                select?.scrollIntoView({ block: "nearest", inline: "nearest" });
            } else if (!feedback.hidden) {
                feedback.focus();
            } else if (!notice.hidden) {
                notice.focus();
            }
        }
    }

    content.addEventListener("change", event => {
        const select = event.target.closest("[data-board-status]");
        if (!select || select.value === select.dataset.currentStatus) return;
        const card = select.closest("[data-task-card]");
        const status = Number(select.value);
        select.value = select.dataset.currentStatus;
        applyAction({
            kind: "move",
            id: card.dataset.taskCard,
            title: card.querySelector("[data-card-title]").textContent,
            url: select.dataset.statusUrl,
            status,
        });
    });

    content.addEventListener("click", event => {
        const trigger = event.target.closest("[data-board-delete]");
        if (!trigger || busy) return;
        const title = trigger.closest("[data-task-card]").querySelector("[data-card-title]").textContent;
        showConfirmation(
            { kind: "delete", title, url: trigger.dataset.boardDelete },
            "Delete task?",
            `Archive “${title}” and remove it from the board?`,
            "Archive task",
        );
    });

    cancel.addEventListener("click", () => dialog.close());
    dialog.addEventListener("cancel", event => {
        if (busy) event.preventDefault();
    });
    dialogForm.addEventListener("submit", event => {
        event.preventDefault();
        applyAction(pendingConfirmation, true);
    });
}
