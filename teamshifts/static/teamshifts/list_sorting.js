import { getReorderVersion, waitForPendingReorders } from "./dnd_sort.js";

export function setupAjaxSorting(onUpdate) {
    let latestRequest = 0;

    async function waitForReorders(requestId) {
        try {
            await waitForPendingReorders();
            return true;
        } catch (error) {
            console.error("TeamShifts reorder could not be confirmed:", error);

            if (requestId === latestRequest) {
                window.alert(
                    typeof window.gettext === "function"
                        ? window.gettext("The item order could not be confirmed. Please recover the order before continuing.")
                        : "The item order could not be confirmed. Please recover the order before continuing.",
                );
            }

            return false;
        }
    }

    async function updateList(url, pushHistory = false, fallback = () => window.location.reload()) {
        const requestId = ++latestRequest;
        const currentList = document.querySelector("[data-teamshifts-list]");

        if (currentList) {
            currentList.setAttribute("aria-busy", "true");
            currentList.classList.add("opacity-50", "pe-none");
        }

        try {
            if (!(await waitForReorders(requestId))) return;
            if (requestId !== latestRequest) return;

            let html;

            while (true) {
                const reorderVersion = getReorderVersion();

                const response = await fetch(url, {
                    headers: {
                        "X-Requested-With": "XMLHttpRequest",
                    },
                    credentials: "same-origin",
                });

                if (requestId !== latestRequest) return;
                if (!response.ok) throw new Error("Unable to update the list");

                html = await response.text();
                if (requestId !== latestRequest) return;

                if (!(await waitForReorders(requestId))) return;
                if (requestId !== latestRequest) return;

                if (reorderVersion === getReorderVersion()) break;
            }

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
