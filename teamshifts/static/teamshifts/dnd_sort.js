function getRows(tbody) {
    return Array.from(tbody.querySelectorAll(":scope > tr[data-dnd-id]"));
}

function getIds(tbody) {
    return getRows(tbody).map((row) => row.dataset.dndId);
}

function restoreOrder(tbody, ids) {
    const rows = new Map(getRows(tbody).map((row) => [row.dataset.dndId, row]));
    ids.forEach((id) => {
        const row = rows.get(id);
        if (row) tbody.appendChild(row);
    });
}

function gettext(message) {
    return typeof window.gettext === "function" ? window.gettext(message) : message;
}

let liveRegion;

function announce(message) {
    if (!liveRegion) {
        liveRegion = document.createElement("div");
        liveRegion.className = "sr-only";
        liveRegion.setAttribute("role", "status");
        liveRegion.setAttribute("aria-live", "polite");
        document.body.appendChild(liveRegion);
    }
    liveRegion.textContent = message;
}

async function saveOrder(tbody, originalOrder, movedRow = null) {
    const ids = getIds(tbody);
    if (ids.length === originalOrder.length &&
        ids.every((id, index) => id === originalOrder[index])) {
        return;
    }

    tbody.dataset.saving = "true";
    tbody.querySelectorAll(".teamshifts-dnd-handle").forEach((handle) => {
        handle.disabled = true;
    });

    try {
        const response = await fetch(tbody.dataset.teamshiftsDndUrl, {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": document.querySelector("[name=csrfmiddlewaretoken]")?.value || "",
            },
            body: JSON.stringify({ ids }),
        });

        if (!response.ok) {
            throw new Error(`Reordering failed: ${response.status}`);
        }

        if (movedRow) {
            const position = getRows(tbody).indexOf(movedRow) + 1;
            announce(`${gettext("Item moved to position")} ${position}.`);
        }
    } catch (error) {
        console.error("TeamShifts reordering failed:", error);
        restoreOrder(tbody, originalOrder);
        announce(gettext("Unable to save the new order. Please try again."));
    } finally {
        delete tbody.dataset.saving;
        tbody.querySelectorAll(".teamshifts-dnd-handle").forEach((handle) => {
            handle.disabled = false;
        });
    }
}

export function setupTeamShiftsDragSort(root = document) {
    if (!window.Sortable) {
        console.error("SortableJS is not available.");
        return;
    }

    root.querySelectorAll("tbody[data-teamshifts-dnd-url]").forEach((tbody) => {
        if (window.Sortable.get(tbody)) return;

        window.Sortable.create(tbody, {
            draggable: "tr[data-dnd-id]",
            handle: ".teamshifts-dnd-handle",
            direction: "vertical",
            animation: 150,
            ghostClass: "teamshifts-sortable-ghost",
            chosenClass: "teamshifts-sortable-chosen",
            dragClass: "teamshifts-sortable-drag",
            fallbackOnBody: true,

            onStart() {
                tbody.dataset.originalOrder = JSON.stringify(getIds(tbody));
            },

            onEnd() {
                const originalOrder = JSON.parse(tbody.dataset.originalOrder || "[]");
                delete tbody.dataset.originalOrder;
                saveOrder(tbody, originalOrder);
            },
        });

        // Keyboard alternative: focus a handle and press ArrowUp or ArrowDown.
        tbody.addEventListener("keydown", (event) => {
            const handle = event.target.closest(".teamshifts-dnd-handle");
            if (!handle || !tbody.contains(handle) || tbody.dataset.saving) return;
            if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;

            const row = handle.closest("tr[data-dnd-id]");
            const rows = getRows(tbody);
            const index = rows.indexOf(row);
            const adjacent = event.key === "ArrowUp" ? rows[index - 1] : rows[index + 1];

            if (!adjacent) return;

            event.preventDefault();
            const originalOrder = getIds(tbody);

            if (event.key === "ArrowUp") {
                tbody.insertBefore(row, adjacent);
            } else {
                tbody.insertBefore(adjacent, row);
            }

            saveOrder(tbody, originalOrder, row).then(() => handle.focus());
        });
    });
}
