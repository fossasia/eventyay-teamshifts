import { setupAjaxSorting } from "./list_sorting.js";

// The People list (and the status dropdown on a person's detail page). A sort replaces the list,
// so every handler is delegated from the document and looks elements up when it runs.

function gettext(msgid) {
    return typeof window.gettext === "function" ? window.gettext(msgid) : msgid;
}

function ngettext(singular, plural, count) {
    return typeof window.ngettext === "function" ? window.ngettext(singular, plural, count) : count === 1 ? singular : plural;
}

function withCount(template, count) {
    return template.replace("%(count)s", String(count));
}

const ACCEPTED = "accepted";

function selectedRows() {
    return Array.from(document.querySelectorAll(".person-checkbox:checked"));
}

function selectedMembers() {
    return selectedRows().filter((cb) => cb.dataset.status === ACCEPTED);
}

/** Bulk status changes apply to anyone selected; member actions only to the accepted team members among them. */
function refreshToolbar() {
    const rows = selectedRows();
    const members = rows.filter((cb) => cb.dataset.status === ACCEPTED);

    document.querySelectorAll("[data-bulk-status]").forEach((button) => {
        button.disabled = rows.length === 0;
    });
    document.querySelectorAll("[data-bulk-members], #bulk-remove-btn").forEach((button) => {
        button.disabled = members.length === 0;
    });

    const countLabel = document.getElementById("people-selected-count");
    if (countLabel) {
        let text = "";
        if (rows.length > 0) {
            text = withCount(ngettext("%(count)s selected", "%(count)s selected", rows.length), rows.length);
            if (members.length !== rows.length) {
                text += ` · ${withCount(ngettext("%(count)s team member", "%(count)s team members", members.length), members.length)}`;
            }
        }
        countLabel.textContent = text;
        countLabel.hidden = rows.length === 0;
    }

    const selectAll = document.getElementById("select-all");
    const all = document.querySelectorAll(".person-checkbox");
    if (selectAll) {
        selectAll.checked = all.length > 0 && rows.length === all.length;
    }
}

function fillSelection(form, name, checkboxes) {
    form.querySelectorAll("input[data-selection]").forEach((el) => el.remove());
    checkboxes.forEach((cb) => {
        const hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = name;
        hidden.value = cb.value;
        hidden.dataset.selection = "";
        form.appendChild(hidden);
    });
}

function bulkStatusConfirmMessage(action) {
    if (action === "accept") {
        return gettext("Are you sure you want to accept the selected applications? This may send emails to the applicants.");
    }
    return gettext("Are you sure you want to reject the selected applications? This may send emails to the applicants.");
}

function submitBulkStatus(button) {
    const form = document.getElementById("bulk-status-form");
    const rows = selectedRows();
    if (!form || rows.length === 0) return;

    window.showConfirmDialog({ message: bulkStatusConfirmMessage(button.dataset.bulkStatus) }).then((confirmed) => {
        if (!confirmed) return;
        form.querySelector('input[name="action"]').value = button.dataset.bulkStatus;
        fillSelection(form, "application_ids", rows);
        button.disabled = true;
        form.requestSubmit();
    });
}

function submitMemberAction(button) {
    const form = document.getElementById(button.dataset.bulkMembers);
    const members = selectedMembers();
    if (!form || members.length === 0) return;

    fillSelection(form, "member_ids", members);
    button.disabled = true;
    form.requestSubmit();
}

function openRemoveDialog() {
    const dialog = document.getElementById("remove-members-dialog");
    const form = document.getElementById("remove-members-form");
    const members = selectedMembers();
    if (!dialog || !form || members.length === 0) return;

    fillSelection(form, "member_ids", members);
    const list = document.getElementById("remove-members-list");
    list.replaceChildren();
    let freedSpots = 0;
    members.forEach((cb) => {
        const upcoming = Number.parseInt(cb.dataset.upcomingShifts, 10) || 0;
        freedSpots += upcoming;
        const item = document.createElement("li");
        const name = document.createElement("strong");
        name.textContent = cb.dataset.name;
        const shifts = withCount(ngettext("%(count)s upcoming shift", "%(count)s upcoming shifts", upcoming), upcoming);
        item.append(name, ` · ${shifts}`);
        list.appendChild(item);
    });

    const count = members.length;
    document.getElementById("remove-members-title").textContent = withCount(
        ngettext("Remove %(count)s member from the team?", "Remove %(count)s members from the team?", count),
        count,
    );
    const confirm = document.getElementById("remove-members-confirm");
    confirm.disabled = false;
    confirm.textContent = withCount(ngettext("Remove %(count)s member", "Remove %(count)s members", count), count);
    document.getElementById("remove-members-spots").textContent = withCount(
        ngettext(
            "%(count)s upcoming shift spot will be freed up. Shifts that have already started or ended stay in their history.",
            "%(count)s upcoming shift spots will be freed up. Shifts that have already started or ended stay in their history.",
            freedSpots,
        ),
        freedSpots,
    );
    dialog.showModal();
}

function statusConfirmMessage(newStatus, emailStatuses) {
    if (emailStatuses.includes(newStatus)) {
        return gettext("Are you sure you want to change the status? This may send an email to the applicant.");
    }
    return gettext("Are you sure you want to update the application status?");
}

function onStatusChange(select) {
    const currentStatus = select.dataset.currentStatus;
    const newStatus = select.value;
    if (newStatus === currentStatus) return;

    const emailStatuses = (select.dataset.emailStatuses || "").split(",").filter(Boolean);
    window.showConfirmDialog({ message: statusConfirmMessage(newStatus, emailStatuses) }).then((confirmed) => {
        if (confirmed) {
            select.form.requestSubmit();
        } else {
            select.value = currentStatus;
        }
    });
}

function setArrivedButton(button, arrived) {
    button.className = arrived ? "btn btn-sm btn-success" : "btn btn-sm btn-default";
    const icon = document.createElement("i");
    icon.className = arrived ? "fa fa-check" : "fa fa-times";
    button.replaceChildren(icon, document.createTextNode(` ${gettext(arrived ? "Arrived" : "Not arrived")}`));
}

async function toggleArrived(form) {
    const button = form.querySelector("button");
    const originalChildren = Array.from(button.childNodes).map((node) => node.cloneNode(true));
    button.disabled = true;
    const spinner = document.createElement("i");
    spinner.className = "fa fa-spinner fa-spin";
    button.replaceChildren(spinner);

    try {
        const response = await fetch(form.action, {
            method: "POST",
            body: new FormData(form),
            headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        if (!response.ok) {
            throw new Error(`Toggle arrived request failed with status ${response.status}`);
        }
        const data = await response.json();
        if (!data.success) throw new Error("Toggle arrived request was not successful");
        setArrivedButton(button, data.arrived);
    } catch (error) {
        console.error("Failed to toggle arrived status", error);
        button.replaceChildren(...originalChildren);
        alert(gettext("An error occurred."));
    } finally {
        button.disabled = false;
    }
}

function initializePeoplePage() {
    document.addEventListener("change", (event) => {
        const target = event.target;
        if (!(target instanceof Element)) return;
        if (target.id === "select-all") {
            document.querySelectorAll(".person-checkbox").forEach((cb) => {
                cb.checked = target.checked;
            });
            refreshToolbar();
        } else if (target.matches(".person-checkbox")) {
            refreshToolbar();
        } else if (target.matches(".teamshifts-status-dropdown")) {
            onStatusChange(target);
        }
    });

    document.addEventListener("click", (event) => {
        if (!(event.target instanceof Element)) return;
        const button = event.target.closest("button");
        if (!button || button.disabled) return;
        if (button.dataset.bulkStatus) {
            submitBulkStatus(button);
        } else if (button.dataset.bulkMembers) {
            submitMemberAction(button);
        } else if (button.id === "bulk-remove-btn") {
            openRemoveDialog();
        } else if (button.id === "remove-members-cancel") {
            document.getElementById("remove-members-dialog")?.close();
        }
    });

    document.addEventListener("submit", (event) => {
        const form = event.target;
        if (!(form instanceof HTMLFormElement)) return;
        if (form.matches(".toggle-arrived-form")) {
            event.preventDefault();
            toggleArrived(form);
        } else if (form.id === "remove-members-form") {
            document.getElementById("remove-members-confirm").disabled = true;
        }
    });

    // Coming back with the browser's back button restores the page as it was left, buttons disabled included.
    window.addEventListener("pageshow", (event) => {
        if (event.persisted) refreshToolbar();
    });

    if (document.querySelector("[data-teamshifts-list]")) {
        setupAjaxSorting(refreshToolbar);
    }
    refreshToolbar();
}

if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initializePeoplePage, { once: true });
} else {
    initializePeoplePage();
}
