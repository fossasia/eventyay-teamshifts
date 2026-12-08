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
let reorderVersion = 0;
let reorderFailure = null;
let failedReorder = null;
let navigationGuardsInstalled = false;
let navigationPending = false;

export function getReorderVersion() {
    return reorderVersion;
}

export async function waitForPendingReorders() {
    if (reorderFailure) throw reorderFailure;

    let timeoutId;
    const timeout = new Promise((_, reject) => {
        timeoutId = window.setTimeout(
            () => reject(new Error("Timed out waiting for pending reorder requests.")),
            35000,
        );
    });

    try {
        while (pendingReorders.size) {
            await Promise.race([
                Promise.all([...pendingReorders]),
                timeout,
            ]);

            if (reorderFailure) throw reorderFailure;
        }
    } finally {
        window.clearTimeout(timeoutId);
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
            (!pendingReorders.size && !reorderFailure)
        ) {
            return;
        }

        event.preventDefault();
        if (navigationPending) return;

        navigationPending = true;
        waitForPendingReorders()
            .then(() => window.location.assign(destination.href))
            .catch(async (error) => {
                console.error("Waiting for TeamShifts reordering failed:", error);

                try {
                    await recoverTeamShiftsDragSort();
                    window.location.assign(destination.href);
                } catch (recoveryError) {
                    console.error("TeamShifts reorder recovery failed:", recoveryError);
                    window.alert(
                        gettext("The item order could not be confirmed. Your changes are still on this page. Recover the order before navigating away."),
                    );
                }
            })
            .finally(() => {
                navigationPending = false;
            });
    });

    window.addEventListener("beforeunload", (event) => {
        if (!pendingReorders.size && !reorderFailure) return;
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
    if (reorderFailure) throw reorderFailure;

    const ids = getIds(tbody);
    if (
        ids.length === originalOrder.length &&
        ids.every((id, index) => id === originalOrder[index])
    ) {
        return;
    }

    failedReorder = {
        url: tbody.dataset.teamshiftsDndUrl,
        ids: [...ids],
        expectedOrder: [...originalOrder],
    };

    reorderVersion += 1;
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
                "X-Expected-Order": JSON.stringify(failedReorder.expectedOrder),
            },
            body: JSON.stringify({ ids: failedReorder.ids }),
        };

        const controller = new AbortController();
        const timeoutId = window.setTimeout(() => controller.abort(), 30000);

        let response;
        try {
            response = await fetch(tbody.dataset.teamshiftsDndUrl, {
                ...options,
                signal: controller.signal,
            });
        } catch (error) {
            if (error.name === "AbortError") {
                throw new Error("The reorder request timed out. Its outcome is unknown.");
            }
            throw error;
        } finally {
            window.clearTimeout(timeoutId);
        }

        // A stale snapshot or server error needs server reconciliation.
        if (!response.ok) {
            throw new Error("The server could not confirm the new item order.");
        }

        // The list may have been replaced while this request was in flight.
        if (!tbody.isConnected) {
            throw new Error("The list changed before the new item order was confirmed.");
        }

        failedReorder = null;
        reorderFailure = null;

        if (movedRow) {
            const position = getRows(tbody).indexOf(movedRow) + 1;
            announce(`${gettext("Item moved to position")} ${position}.`);
        }
    } catch (error) {
        console.error("TeamShifts reordering outcome is unknown:", error);
        // Do not assume the server rolled back: the POST may have committed.
        reorderFailure = error;
        announce(
            gettext("The item order could not be confirmed. Reload the page before continuing."),
        );
        throw error;
    } finally {
        delete tbody.dataset.saving;
        tbody.querySelectorAll(".teamshifts-dnd-handle").forEach((handle) => {
            handle.disabled = Boolean(reorderFailure);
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

export async function recoverTeamShiftsDragSort() {
    const currentTbody = document.querySelector("tbody[data-teamshifts-dnd-url]");

    if (!currentTbody) {
        throw new Error("The question list could not be found.");
    }

    if (pendingReorders.size) {
        throw new Error("A reorder request is still pending.");
    }

    if (failedReorder) {
        const controller = new AbortController();
        const timeoutId = window.setTimeout(() => controller.abort(), 30000);

        let response;
        try {
            response = await fetch(failedReorder.url, {
                method: "POST",
                credentials: "same-origin",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": document.querySelector("[name=csrfmiddlewaretoken]")?.value || "",
                    "X-Expected-Order": JSON.stringify(failedReorder.expectedOrder),
                },
                body: JSON.stringify({ ids: failedReorder.ids }),
                signal: controller.signal,
            });
        } catch (error) {
            if (error.name === "AbortError") {
                throw new Error("The reorder confirmation timed out. Its outcome is still unknown.");
            }
            throw error;
        } finally {
            window.clearTimeout(timeoutId);
        }

        if (response.ok) {
            const displayedIds = getIds(currentTbody);
            if (
                displayedIds.length !== failedReorder.ids.length ||
                displayedIds.some((id, index) => id !== failedReorder.ids[index])
            ) {
                throw new Error("The confirmed server order does not match the displayed order.");
            }

            failedReorder = null;
            reorderFailure = null;
            return;
        }

        if (response.status !== 400 && response.status !== 409) {
            throw new Error("The server could not confirm the previous reorder.");
        }
    }

    const controller = new AbortController();
    const timeoutId = window.setTimeout(() => controller.abort(), 30000);

    let html;
    try {
        const response = await fetch(window.location.href, {
            credentials: "same-origin",
            headers: { "X-Requested-With": "XMLHttpRequest" },
            signal: controller.signal,
        });

        if (!response.ok) {
            throw new Error("Unable to reload the current question order.");
        }

        html = await response.text();
    } catch (error) {
        if (error.name === "AbortError") {
            throw new Error("Reloading the current question order timed out.");
        }
        throw error;
    } finally {
        window.clearTimeout(timeoutId);
    }
    const parsed = new DOMParser().parseFromString(html, "text/html");
    const updatedTbody = parsed.querySelector("tbody[data-teamshifts-dnd-url]");

    if (!updatedTbody) {
        throw new Error("The updated question list could not be found.");
    }

    const existingRows = new Map(
        getRows(currentTbody).map((row) => [row.dataset.dndId, row]),
    );
    const orderedRows = Array.from(
        updatedTbody.querySelectorAll(":scope > tr[data-dnd-id]"),
        (updatedRow) => {
            const existingRow = existingRows.get(updatedRow.dataset.dndId);
            if (existingRow) return existingRow;

            const newRow = updatedRow.cloneNode(true);

            const binaryToggle = newRow.querySelector(
                ".toggle-switch[data-question-id] input",
            );
            if (binaryToggle) {
                binaryToggle.addEventListener("change", window.handleBinaryToggle);
            }

            const requiredDropdown = newRow.querySelector(
                ".required-status-dropdown[data-question-id]",
            );
            if (requiredDropdown) {
                requiredDropdown.addEventListener(
                    "change",
                    window.handleRequiredDropdownChange,
                );
            }

            return newRow;
        },
    );

    window.Sortable?.get(currentTbody)?.destroy();
    currentTbody.replaceChildren(...orderedRows);

    // The server determines the row set and order; surviving controls retain their listeners.
    failedReorder = null;
    reorderFailure = null;
    setupTeamShiftsDragSort(currentTbody.parentElement);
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
                saveOrder(tbody, originalOrder, event.item).catch(() => {});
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

            saveOrder(tbody, originalOrder, row)
                .then(() => {
                    // Do not steal focus if the user moved to another control.
                    if (
                        ownedFocus &&
                        (document.activeElement === document.body || document.activeElement === handle)
                    ) {
                        handle.focus();
                    }
                })
                .catch(() => {});
        });
    });
}
