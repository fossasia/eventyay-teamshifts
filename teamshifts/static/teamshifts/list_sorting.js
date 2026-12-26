// `beforeReplace` receives the current list just before the updated one replaces it.
export function setupAjaxSorting(onUpdate, beforeReplace = () => {}) {
    let latestRequest = 0;

    async function updateList(url, pushHistory = false, fallback = () => window.location.reload()) {
        const requestId = ++latestRequest;
        const fetchStartedAt = performance.now();
        const currentList = document.querySelector("[data-teamshifts-list]");

        if (currentList) {
            currentList.setAttribute("aria-busy", "true");
            currentList.classList.add("opacity-50", "pe-none");
        }

        try {
            const response = await fetch(url, {
                headers: {
                    "X-Requested-With": "XMLHttpRequest",
                },
                credentials: "same-origin",
            });

            if (requestId !== latestRequest) return;
            if (!response.ok) throw new Error("Unable to update the list");

            const html = await response.text();
            if (requestId !== latestRequest) return;

            const parsed = new DOMParser().parseFromString(html, "text/html");
            const updatedList = parsed.querySelector("[data-teamshifts-list]");

            if (!updatedList || !currentList) {
                fallback();
                return;
            }

            const scrollContainer = currentList.querySelector(
                ".teamshifts-outbox-table, .teamshifts-sent-table",
            );
            const scrollLeft = scrollContainer?.scrollLeft ?? 0;

            const activeElement = document.activeElement;
            const restoreFocus =
                activeElement instanceof Element && currentList.contains(activeElement);
            const linkLabel = restoreFocus ? activeElement.getAttribute("aria-label") : null;
            const sortField =
                restoreFocus && activeElement.matches("a[data-ajax]")
                    ? new URL(activeElement.href).searchParams.get("sort")
                    : null;

            // Skip replacing if a drag reorder was saved after this fetch started.
            const getLastSavedAt = window.EventyayDragAndDrop?.getLastSavedAt;
            if (typeof getLastSavedAt === "function") {
                const stale = Array.from(currentList.querySelectorAll("[data-dnd-url]")).some(
                    (list) => fetchStartedAt < getLastSavedAt(list.dataset.dndUrl),
                );
                if (stale) return;
            }
            beforeReplace(currentList);
            currentList.replaceWith(updatedList);

            if (restoreFocus) {
                const replacementLink = Array.from(
                    updatedList.querySelectorAll("a[data-ajax]"),
                ).find((candidate) =>
                    sortField
                        ? new URL(candidate.href).searchParams.get("sort") === sortField
                        : linkLabel && candidate.getAttribute("aria-label") === linkLabel,
                );

                replacementLink?.focus();
            }

            const updatedScrollContainer = updatedList.querySelector(
                ".teamshifts-outbox-table, .teamshifts-sent-table",
            );
            if (updatedScrollContainer) {
                updatedScrollContainer.scrollLeft = scrollLeft;
            }

            if (pushHistory) {
                window.history.pushState({}, "", url);
            }

            onUpdate();
        } catch {
            if (requestId === latestRequest) fallback();
        } finally {
            if (requestId === latestRequest) {
                const list = document.querySelector("[data-teamshifts-list]");
                list?.removeAttribute("aria-busy");
                list?.classList.remove("opacity-50", "pe-none");
            }
        }
    }

    document.addEventListener("click", (event) => {
        if (!(event.target instanceof Element)) return;

        const link = event.target.closest("a[data-ajax]");
        if (!link || !link.closest("[data-teamshifts-list]")) return;

        if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;

        event.preventDefault();
        updateList(link.href, true, () => window.location.assign(link.href));
    });

    window.addEventListener("popstate", () => {
        updateList(window.location.href);
    });
}
