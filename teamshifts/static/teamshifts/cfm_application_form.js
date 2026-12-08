import {
    recoverTeamShiftsDragSort,
    setupTeamShiftsDragSort,
    waitForPendingReorders,
} from "./dnd_sort.js";

setupTeamShiftsDragSort(document);

const form = document.getElementById("teamshifts-cfm-settings-form");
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
        } catch (error) {
            try {
                await recoverTeamShiftsDragSort();
                window.alert(
                    typeof window.gettext === "function"
                        ? window.gettext("The latest item order has been loaded. Your unsaved settings have been preserved. Review the form and save again.")
                        : "The latest item order has been loaded. Your unsaved settings have been preserved. Review the form and save again.",
                );
            } catch (recoveryError) {
                console.error("TeamShifts reorder recovery failed:", recoveryError);
                window.alert(
                    typeof window.gettext === "function"
                        ? window.gettext("The item order could not be confirmed, and the latest order could not be loaded. Your unsaved settings are still on this page. Do not reload until you have copied them.")
                        : "The item order could not be confirmed, and the latest order could not be loaded. Your unsaved settings are still on this page. Do not reload until you have copied them.",
                );
            }
        } finally {
            waitingForReorder = false;
        }
    });
}
