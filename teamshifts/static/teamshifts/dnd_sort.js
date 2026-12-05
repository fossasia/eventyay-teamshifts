function getRows(tbody) {
    return Array.from(tbody.querySelectorAll(":scope > tr[data-dnd-id]"));
}

function getIds(tbody) {
    return getRows(tbody).map((row) => row.dataset.dndId);
}

function gettext(message) {
    return typeof window.gettext === "function" ? window.gettext(message) : message;
}

let liveRegion;
const pendingReorders = new Set();
let navigationGuardsInstalled = false;
let navigationPending = false;

export async function waitForPendingReorders() {
    while (pendingReorders.size) {
        await Promise.all([...pendingReorders]);
    }
}

function installNavigationGuards() {
    if (navigationGuardsInstalled) return;
    navigationGuardsInstalled = true;

    document.addEventListener("click", (event) => {
        if (
            event.defaultPrevented ||
            event.button !== 0 ||
            event.ctrlKey ||
            event.metaKey ||
            event.shiftKey ||
            event.altKey
        ) {
            return;
        }

        const link = event.target.closest("a[href]");
        if (
            !link ||
            link.hasAttribute("download") ||
            (link.target && link.target !== "_self")
        ) {
            return;
        }

        const destination = new URL(link.href, window.location.href);
        if (
            destination.href === window.location.href ||
            !pendingReorders.size
        ) {
            return;
        }

        event.preventDefault();
        if (navigationPending) return;

        navigationPending = true;
        waitForPendingReorders()
            .then(() => window.location.assign(destination.href))
            .catch((error) => {
                console.error("Waiting for TeamShifts reordering failed:", error);
            })
            .finally(() => {
                navigationPending = false;
            });
    });

    window.addEventListener("beforeunload", (event) => {
        if (!pendingReorders.size) return;
        event.preventDefault();
        event.returnValue = "";
    });
}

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

async function performSaveOrder(tbody, originalOrder, movedRow) {
    const ids = getIds(tbody);
    if (
        ids.length === originalOrder.length &&
        ids.every((id, index) => id === originalOrder[index])
    ) {
        return;
    }

    tbody.dataset.saving = "true";
    tbody.querySelectorAll(".teamshifts-dnd-handle").forEach((handle) => {
        handle.disabled = true;
    });

    try {
        const options = {
            method: "POST",
            credentials: "same-origin",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": document.querySelector("[name=csrfmiddlewaretoken]")?.value || "",
                "X-Expected-Order": JSON.stringify(originalOrder),
            },
            // Keep the existing reorder request body unchanged.
            body: JSON.stringify({ ids }),
        };

        let response;
        for (let attempt = 0; attempt < 2; attempt++) {
            try {
                response = await fetch(tbody.dataset.teamshiftsDndUrl, options);
                break;
            } catch (error) {
                if (attempt === 1) throw error;
                console.warn("TeamShifts reorder request failed; retrying once:", error);
            }
        }

        // A stale snapshot or server error needs server reconciliation.
        if (!response.ok) {
            window.location.reload();
            return;
        }

        // The list may have been replaced while this request was in flight.
        if (!tbody.isConnected) {
            window.location.reload();
            return;
        }

        if (movedRow) {
            const position = getRows(tbody).indexOf(movedRow) + 1;
            announce(`${gettext("Item moved to position")} ${position}.`);
        }
    } catch (error) {
        console.error("TeamShifts reordering outcome is unknown:", error);
        // The server may have committed the POST despite the lost response.
        window.location.reload();
    } finally {
        delete tbody.dataset.saving;
        tbody.querySelectorAll(".teamshifts-dnd-handle").forEach((handle) => {
            handle.disabled = false;
        });
    }
}

function saveOrder(tbody, originalOrder, movedRow = null) {
    const request = performSaveOrder(tbody, originalOrder, movedRow);
    pendingReorders.add(request);
    request.then(
        () => pendingReorders.delete(request),
        () => pendingReorders.delete(request),
    );
    return request;
}

export function setupTeamShiftsDragSort(root = document) {
    installNavigationGuards();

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

            onEnd(event) {
                const originalOrder = JSON.parse(tbody.dataset.originalOrder || "[]");
                delete tbody.dataset.originalOrder;
                saveOrder(tbody, originalOrder, event.item);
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
            const ownedFocus = document.activeElement === handle;

            if (event.key === "ArrowUp") {
                tbody.insertBefore(row, adjacent);
            } else {
                tbody.insertBefore(adjacent, row);
            }

            saveOrder(tbody, originalOrder, row).then(() => {
                // Do not steal focus if the user moved to another control.
                if (
                    ownedFocus &&
                    (document.activeElement === document.body || document.activeElement === handle)
                ) {
                    handle.focus();
                }
            });
        });
    });
}
