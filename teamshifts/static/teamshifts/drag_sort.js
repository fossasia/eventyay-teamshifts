/*
 * Handle-only drag-and-drop sorting for TeamShifts tables, matching Video -> Rooms & Stages.
 *
 * Markup:
 *   <tbody data-teamshifts-sort-url="...">     list to sort and the URL that saves the new order
 *     <tr data-dnd-id="...">                     one sortable row
 *       <button class="dragsort-handle">        the only place a drag can start: the shared
 *                                                common/includes/drag_handle.html partial
 *
 * It reuses the SortableJS that pretixcontrol/base.html already loads and posts the same
 * {ids: [...]} JSON as before, so the reorder endpoints stay unchanged. The handle can also be moved
 * with the arrow keys, which works even when SortableJS is unavailable. Lists where sorting is
 * unavailable render no URL and the shared partial's disabled handle (a <span>) instead.
 */

const LIST_SELECTOR = "[data-teamshifts-sort-url]";
const ROW_SELECTOR = "[data-dnd-id]";
// The enabled shared handle is a <button>; its disabled variant is a <span> and never starts a drag.
const HANDLE_SELECTOR = "button.dragsort-handle";
const ANIMATION_MS = 300; // vue-slicksort's default transition, as used by Rooms & Stages.
const REQUEST_TIMEOUT_MS = 15000;

/*
 * Save state per reorder URL rather than per <tbody>: an AJAX list update replaces the <tbody>, and the
 * replacement must wait for, and build on, the saves the old one started. Each request sends the order
 * shown when it starts, so a request never posts an order the page no longer shows.
 */
const saveStates = new Map();
const initializedLists = new WeakSet();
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

function haveSameRows(ids, otherIds) {
    if (!ids || !otherIds || ids.length !== otherIds.length) return false;
    const other = new Set(otherIds);
    return ids.every((id) => other.has(id));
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

// Aborts the request, including reading its response with `read`, when it takes too long.
async function fetchWithTimeout(url, options, read = (response) => response) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), REQUEST_TIMEOUT_MS);
    try {
        return await read(await fetch(url, { ...options, signal: controller.signal }));
    } finally {
        clearTimeout(timer);
    }
}

// Returns "saved", "rejected" when the server answered that it did not save the order, or "unknown"
// when the answer was lost (network error, timeout, gateway error) and the order may have been saved.
async function postOrder(url, ids) {
    let response;
    try {
        response = await fetchWithTimeout(url, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": getCsrfToken(),
                "X-Requested-With": "XMLHttpRequest",
            },
            credentials: "same-origin",
            body: JSON.stringify({ ids }),
        });
    } catch (err) {
        console.error("Saving the order failed", err);
        return "unknown";
    }
    if (response.ok && !response.redirected) return "saved";
    console.error(`Saving the order failed with status ${response.status}`);
    return response.status >= 500 ? "unknown" : "rejected";
}

// Shows the order the server has saved, read from a fresh copy of the page.
async function showServerOrder(state) {
    const url = state.list.dataset.teamshiftsSortUrl;
    try {
        const html = await fetchWithTimeout(
            window.location.href,
            { headers: { "X-Requested-With": "XMLHttpRequest" }, credentials: "same-origin" },
            (response) => {
                if (!response.ok) throw new Error(`Loading the saved order failed with status ${response.status}`);
                return response.text();
            },
        );
        const page = new DOMParser().parseFromString(html, "text/html");
        const serverList = Array.from(page.querySelectorAll(LIST_SELECTOR)).find(
            (el) => el.dataset.teamshiftsSortUrl === url,
        );
        const serverIds = serverList ? getIds(serverList) : null;
        if (!haveSameRows(serverIds, getIds(state.list))) throw new Error("The list on the server has changed");
        restoreOrder(state.list, serverIds);
        state.savedIds = serverIds;
        window.alert(gettext("The new order could not be confirmed. The list now shows the saved order."));
    } catch (err) {
        console.error(err);
        state.savedIds = null;
        window.alert(gettext("The new order could not be confirmed. Reload the page to see the saved order."));
    }
}

async function runSaves(state) {
    try {
        while (state.dirty) {
            state.dirty = false;
            const list = state.list;
            const ids = getIds(list);
            state.sendingIds = ids;
            list.setAttribute("aria-busy", "true");
            const result = await postOrder(list.dataset.teamshiftsSortUrl, ids);
            state.lastSaveSettledAt = performance.now();
            list.removeAttribute("aria-busy");
            state.sendingIds = null;

            if (result === "saved") {
                state.savedIds = ids;
                continue;
            }
            // Moves made meanwhile were based on the order that failed, so they are dropped and the page
            // shows the saved order again.
            state.dirty = false;
            if (result === "rejected" && state.savedIds) {
                restoreOrder(state.list, state.savedIds);
                window.alert(gettext("The new order could not be saved. Reload the page and try again."));
            } else if (result === "rejected") {
                window.alert(gettext("The new order could not be saved. Reload the page to see the saved order."));
            } else {
                await showServerOrder(state);
            }
            state.dirty = false;
        }
    } finally {
        state.list.removeAttribute("aria-busy");
        state.sendingIds = null;
        state.running = null;
    }
}

function saveOrder(list) {
    const state = adoptList(list);
    state.dirty = true;
    if (!state.running) state.running = runSaves(state);
    return state.running;
}

// Whether `list`, a replacement loaded by list_sorting.js, may have been read from the server before the
// last save finished, so that it can show the order from before that save. list_sorting.js records when
// it started loading the list; a list without that record is treated as possibly outdated.
function mayPredateLastSave(list, state) {
    if (state.lastSaveSettledAt === null) return false;
    const fetchStartedAt = Number(list.dataset.fetchStartedAt);
    return !(fetchStartedAt > state.lastSaveSettledAt);
}

// Makes `list` the list that the saves for its URL read from. A list that replaces one with saves still
// pending is shown in the order those saves are sending.
function adoptList(list) {
    const url = list.dataset.teamshiftsSortUrl;
    const state = saveStates.get(url);
    if (!state) {
        const created = {
            list,
            savedIds: getIds(list),
            sendingIds: null,
            dirty: false,
            running: null,
            lastSaveSettledAt: null,
        };
        saveStates.set(url, created);
        return created;
    }
    if (state.list !== list) {
        const pendingIds = state.dirty ? getIds(state.list) : state.sendingIds;
        state.list = list;
        if (pendingIds && haveSameRows(pendingIds, getIds(list))) {
            restoreOrder(list, pendingIds);
        } else if (!state.running) {
            if (!mayPredateLastSave(list, state)) {
                state.savedIds = getIds(list);
            } else if (state.savedIds && haveSameRows(state.savedIds, getIds(list))) {
                // An outdated response must not become the saved order: show the order the last save stored.
                restoreOrder(list, state.savedIds);
            } else {
                // The rows changed as well, so the saved order is unknown until the page is reloaded.
                state.savedIds = null;
            }
        }
    }
    return state;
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
    if (!list || !list.matches(LIST_SELECTOR) || !initializedLists.has(list)) return;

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

function createPointerSorting(list) {
    const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;

    window.Sortable.create(list, {
        handle: HANDLE_SELECTOR,
        // The shared handle is draggable="true" for orga/js/dragsort.js. A native drag would stop the
        // pointer events that fallback dragging needs, so SortableJS turns it off when a drag begins.
        ignore: `a, img, ${HANDLE_SELECTOR}`,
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
}

export function initDragSort(root = document) {
    root.querySelectorAll(LIST_SELECTOR).forEach((list) => {
        if (initializedLists.has(list)) return;
        initializedLists.add(list);
        adoptList(list);
        list.querySelectorAll(HANDLE_SELECTOR).forEach((handle) => {
            handle.setAttribute("aria-keyshortcuts", "ArrowUp ArrowDown");
        });
        // Keyboard sorting needs only the list state above; dragging with the pointer needs SortableJS.
        if (typeof window.Sortable !== "undefined") createPointerSorting(list);
    });
}

// Detaches SortableJS from the lists inside `root` before list_sorting.js replaces them; SortableJS keeps
// every list it sorts in a global registry, so replaced lists would otherwise stay in memory. The save state
// stays, as it is kept per URL. A drag still in progress ends here and saves from the outgoing list, and
// adoptList then shows that order in the replacement.
export function destroyDragSort(root) {
    if (typeof window.Sortable === "undefined") return;
    root.querySelectorAll(LIST_SELECTOR).forEach((list) => window.Sortable.get(list)?.destroy());
}

document.addEventListener("keydown", moveWithKeyboard);
initDragSort();
