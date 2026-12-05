import {
    setupTeamShiftsDragSort,
    waitForPendingReorders,
} from "./dnd_sort.js";

setupTeamShiftsDragSort(document);

const form = document.querySelector("form");
if (form) {
    let waitingForReorder = false;
    let resubmitting = false;

    form.addEventListener("submit", async (event) => {
        if (resubmitting) return;

        event.preventDefault();

        if (waitingForReorder) return;
        waitingForReorder = true;

        const submitter = event.submitter;

        try {
            await waitForPendingReorders();

            if (!form.reportValidity()) return;

            resubmitting = true;
            if (submitter) {
                form.requestSubmit(submitter);
            } else {
                form.requestSubmit();
            }
        } finally {
            waitingForReorder = false;
        }
    });
}
