/*
 * Handle-only drag-and-drop sorting for TeamShifts tables, matching Video -> Rooms & Stages.
 *
 * Markup:
 *   <tbody data-teamshifts-sort-url="...">     list to sort and the URL that saves the new order
 *     <tr data-dnd-id="...">                     one sortable row
 *       <button data-teamshifts-drag-handle>     the only place a drag can start (teamshifts/_drag_handle.html)
 *
 * It reuses the SortableJS that pretixcontrol/base.html already loads and posts the same
 * {ids: [...]} JSON as before, so the reorder endpoints stay unchanged. The handle can also be moved
 * with the arrow keys. Lists where sorting is unavailable render no URL and disabled handles instead.
 */

const LIST_SELECTOR = "[data-teamshifts-sort-url]";
const ROW_SELECTOR = "[data-dnd-id]";
const HANDLE_SELECTOR = "[data-teamshifts-drag-handle]";
const ANIMATION_MS = 300; // vue-slicksort's default transition, as used by Rooms & Stages.

const listState = new WeakMap();
let statusRegion = null;

function gettext(msgid) {
    return typeof window.gettext === "function" ? window.gettext(msgid) : msgid;
}

function interpolate(fmt, values) {
    return typeof window.interpolate === "function"
        ? window.interpolate(fmt, values, true)
        : fmt.replace(/%\((\w+)\)s/g, (match, key) => values[key]);
}

function getRows(list) {
    return Array.from(list.children).filter((el) => el.matches(ROW_SELECTOR));
}

function getIds(list) {
    return getRows(list).map((row) => row.dataset.dndId);
}

function getCsrfToken() {
    const input = document.querySelector("input[name=csrfmiddlewaretoken]");
    return input ? input.value : "";
}

function announce(message) {
    if (!statusRegion) {
        statusRegion = document.createElement("div");
        statusRegion.className = "sr-only";
        statusRegion.setAttribute("role", "status");
        statusRegion.setAttribute("aria-live", "polite");
        document.body.appendChild(statusRegion);
    }
    statusRegion.textContent = message;
}

function restoreOrder(list, ids) {
    const rowsById = new Map(getRows(list).map((row) => [row.dataset.dndId, row]));
    ids.forEach((id) => {
        const row = rowsById.get(id);
        if (row) list.appendChild(row);
    });
}

function saveOrder(list) {
    const state = listState.get(list);
    const ids = getIds(list);
    // Saves run one after another, so quick successive moves reach the server in order.
    state.queue = state.queue.then(async () => {
        list.setAttribute("aria-busy", "true");
        try {
            const response = await fetch(list.dataset.teamshiftsSortUrl, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": getCsrfToken(),
                    "X-Requested-With": "XMLHttpRequest",
                },
                credentials: "same-origin",
                body: JSON.stringify({ ids }),
            });
            if (!response.ok || response.redirected) {
                throw new Error(`Saving the order failed with status ${response.status}`);
            }
            state.savedIds = ids;
        } catch (err) {
            console.error(err);
            restoreOrder(list, state.savedIds);
            window.alert(gettext("The new order could not be saved. Reload the page and try again."));
        } finally {
            list.removeAttribute("aria-busy");
        }
    });
    return state.queue;
}

// The floating copy of a dragged table row loses its column widths, so they are fixed while it is held.
function lockCellWidths(row) {
    Array.from(row.children).forEach((cell) => {
        cell.style.width = `${cell.getBoundingClientRect().width}px`;
    });
}

function unlockCellWidths(row) {
    Array.from(row.children).forEach((cell) => {
        cell.style.width = "";
    });
}

function moveWithKeyboard(event) {
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    if (!(event.target instanceof Element)) return;

    const handle = event.target.closest(HANDLE_SELECTOR);
    const row = handle?.closest(ROW_SELECTOR);
    const list = row?.parentElement;
    if (!list || !list.matches(LIST_SELECTOR) || !listState.has(list)) return;

    const sibling = event.key === "ArrowUp" ? row.previousElementSibling : row.nextElementSibling;
    if (!sibling || !sibling.matches(ROW_SELECTOR)) return;

    event.preventDefault();
    sibling.insertAdjacentElement(event.key === "ArrowUp" ? "beforebegin" : "afterend", row);
    handle.focus();

    const rows = getRows(list);
    announce(
        interpolate(gettext("Moved to position %(position)s of %(total)s."), {
            position: rows.indexOf(row) + 1,
            total: rows.length,
        }),
    );
    saveOrder(list);
}

export function initDragSort(root = document) {
    if (typeof window.Sortable === "undefined") return;

    const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

    root.querySelectorAll(LIST_SELECTOR).forEach((list) => {
        if (listState.has(list)) return;
        listState.set(list, { savedIds: getIds(list), queue: Promise.resolve() });

        window.Sortable.create(list, {
            handle: HANDLE_SELECTOR,
            draggable: ROW_SELECTOR,
            direction: "vertical",
            animation: reduceMotion ? 0 : ANIMATION_MS,
            // A floating, styled copy of the row follows the pointer, like Rooms & Stages' sorting helper.
            forceFallback: true,
            fallbackTolerance: 3,
            ghostClass: "teamshifts-sort-placeholder",
            fallbackClass: "teamshifts-sort-helper",
            onChoose: (evt) => lockCellWidths(evt.item),
            onUnchoose: (evt) => unlockCellWidths(evt.item),
            onStart: () => document.body.classList.add("teamshifts-sorting"),
            onEnd: (evt) => {
                document.body.classList.remove("teamshifts-sorting");
                if (evt.oldIndex !== evt.newIndex) saveOrder(list);
            },
        });
    });
}

document.addEventListener("keydown", moveWithKeyboard);
initDragSort();
