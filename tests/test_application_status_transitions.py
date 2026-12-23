"""Status changes on the People page must not take people off the team without the Remove from team flow,
and must not treat people an organizer added as applicants."""

from datetime import timedelta
from unittest.mock import patch

import pytest
from bs4 import BeautifulSoup
from django.test import TestCase
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scopes_disabled
from eventyay.base.models import Event, Organizer, Team, User

from teamshifts.models import (
    ApplicationStatus,
    CallForTeamMembers,
    EmailTemplateRoles,
    Shift,
    ShiftAssignment,
    ShiftLocation,
    ShiftRoleAssignment,
    TeamMemberApplication,
    TeamRole,
)


@pytest.fixture
def event(db):
    organizer = Organizer.objects.create(name="FOSSASIA", slug="fossasia")
    event = Event.objects.create(
        name="FOSSASIA Summit",
        slug="fossasia-summit",
        organizer=organizer,
        date_from=now(),
        date_to=now() + timedelta(days=5),
        live=True,
        plugins="teamshifts",
    )
    with scopes_disabled():
        CallForTeamMembers.objects.create(event=event, active=True, shift_schedule_published=True)
    return event


@pytest.fixture(autouse=True)
def https_site(settings):
    settings.SITE_URL = "https://testserver"


@pytest.fixture
def upcoming_shift(event):
    start = now() + timedelta(days=1)
    with scopes_disabled():
        shift = Shift.objects.create(
            event=event,
            name="Registration desk",
            location=ShiftLocation.objects.create(event=event, name="Main Hall"),
            start_time=start,
            end_time=start + timedelta(hours=2),
        )
        role = TeamRole.objects.create(event=event, name="Registration")
        ShiftRoleAssignment.objects.create(shift=shift, role=role, capacity=1)
    return shift


def _application(event, email, status, **fields):
    user = User.objects.create_user(email=email, password="password", fullname=email.split("@")[0].title())
    with scopes_disabled():
        return TeamMemberApplication.objects.create(event=event, user=user, status=status, **fields)


@pytest.fixture
def member(event, upcoming_shift):
    application = _application(event, "member@example.com", ApplicationStatus.ACCEPTED)
    with scopes_disabled():
        ShiftAssignment.objects.create(shift=upcoming_shift, team_member=application.user, role=upcoming_shift.role_assignments.get().role)
    return application


@pytest.fixture
def pending(event):
    return _application(event, "pending@example.com", ApplicationStatus.PENDING)


@pytest.fixture
def removed_organizer_added(event):
    return _application(event, "added@example.com", ApplicationStatus.REMOVED, added_by_organizer=True)


@pytest.fixture
def coordinator(client, event):
    user = User.objects.create_user(email="orga@example.com", password="password")
    with scopes_disabled():
        team = Team.objects.create(organizer=event.organizer, name="Coordinators", all_events=True, teamshifts_role="coordinator")
        team.members.add(user)
    client.force_login(user)
    return client


def _url(name, event, **extra):
    return reverse(f"plugins:teamshifts:{name}", kwargs={"organizer": event.organizer.slug, "event": event.slug, **extra})


def _set_status(client, event, application, status):
    with TestCase.captureOnCommitCallbacks(execute=True):
        return client.post(_url("application_status", event, pk=application.pk), {"status": status})


def _bulk(client, event, action, applications):
    with TestCase.captureOnCommitCallbacks(execute=True):
        return client.post(_url("application_bulk_action", event), {"action": action, "application_ids": [str(app.pk) for app in applications]})


def _status(application):
    with scopes_disabled():
        application.refresh_from_db()
    return application.status


@pytest.mark.django_db
@pytest.mark.parametrize("target", [ApplicationStatus.PENDING, ApplicationStatus.REJECTED])
@patch("teamshifts.views.queue_lifecycle_email")
def test_status_dropdown_cannot_demote_a_member_and_leave_their_shifts_behind(mock_queue, coordinator, event, member, upcoming_shift, target):
    response = _set_status(coordinator, event, member, target)

    assert response.status_code == 400
    assert _status(member) == ApplicationStatus.ACCEPTED
    with scopes_disabled():
        assert ShiftAssignment.objects.filter(shift=upcoming_shift, team_member=member.user).exists()
    mock_queue.assert_not_called()


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_removed_applicant_can_still_be_rejected_or_accepted_again(mock_queue, coordinator, event):
    removed = _application(event, "removed@example.com", ApplicationStatus.REMOVED)

    assert _set_status(coordinator, event, removed, ApplicationStatus.REJECTED).status_code == 302
    assert _status(removed) == ApplicationStatus.REJECTED
    assert _set_status(coordinator, event, removed, ApplicationStatus.ACCEPTED).status_code == 302
    assert _status(removed) == ApplicationStatus.ACCEPTED
    assert [call.args[1] for call in mock_queue.call_args_list] == [EmailTemplateRoles.APPLICATION_REJECTED, EmailTemplateRoles.APPLICATION_ACCEPTED]


@pytest.mark.django_db
@pytest.mark.parametrize("target", [ApplicationStatus.PENDING, ApplicationStatus.REJECTED])
@patch("teamshifts.views.queue_lifecycle_email")
def test_organizer_added_person_cannot_be_treated_as_an_applicant(mock_queue, coordinator, event, removed_organizer_added, target):
    response = _set_status(coordinator, event, removed_organizer_added, target)

    assert response.status_code == 400
    assert _status(removed_organizer_added) == ApplicationStatus.REMOVED
    mock_queue.assert_not_called()


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_accepting_an_organizer_added_person_again_sends_the_added_to_team_email(mock_queue, coordinator, event, removed_organizer_added):
    assert _set_status(coordinator, event, removed_organizer_added, ApplicationStatus.ACCEPTED).status_code == 302

    assert _status(removed_organizer_added) == ApplicationStatus.ACCEPTED
    mock_queue.assert_called_once()
    assert mock_queue.call_args.args[1] == EmailTemplateRoles.MEMBER_ADDED_BY_ORGANIZER


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_bulk_reject_skips_members_and_organizer_added_people(mock_queue, coordinator, event, member, pending, removed_organizer_added, upcoming_shift):
    response = _bulk(coordinator, event, "reject", [member, pending, removed_organizer_added])

    assert response.status_code == 302
    assert _status(pending) == ApplicationStatus.REJECTED
    assert _status(member) == ApplicationStatus.ACCEPTED
    assert _status(removed_organizer_added) == ApplicationStatus.REMOVED
    with scopes_disabled():
        assert ShiftAssignment.objects.filter(shift=upcoming_shift, team_member=member.user).exists()
    assert [call.args[0].pk for call in mock_queue.call_args_list] == [pending.pk]
    assert [str(message) for message in response.wsgi_request._messages] == [
        "1 applications rejected and emails queued.",
        "1 team member was skipped. Use Remove from team to take them off the team.",
        "1 person added by an organizer was skipped, as they did not apply.",
    ]


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_bulk_reject_of_only_members_changes_nothing_and_says_why(mock_queue, coordinator, event, member):
    response = _bulk(coordinator, event, "reject", [member])

    assert _status(member) == ApplicationStatus.ACCEPTED
    mock_queue.assert_not_called()
    assert [str(message) for message in response.wsgi_request._messages] == [
        "1 team member was skipped. Use Remove from team to take them off the team.",
    ]


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_bulk_accept_sends_each_person_the_right_email(mock_queue, coordinator, event, pending, removed_organizer_added):
    _bulk(coordinator, event, "accept", [pending, removed_organizer_added])

    assert _status(pending) == ApplicationStatus.ACCEPTED
    assert _status(removed_organizer_added) == ApplicationStatus.ACCEPTED
    emails = {call.args[0].pk: call.args[1] for call in mock_queue.call_args_list}
    assert emails == {
        pending.pk: EmailTemplateRoles.APPLICATION_ACCEPTED,
        removed_organizer_added.pk: EmailTemplateRoles.MEMBER_ADDED_BY_ORGANIZER,
    }


def _status_options(page, application):
    """The statuses the dropdown of this application offers, or None when it shows no dropdown."""
    form = BeautifulSoup(page, "html.parser").find("form", id=f"status-form-{application.pk}")
    return None if form is None else {option["value"] for option in form.find_all("option")}


@pytest.mark.django_db
def test_status_dropdowns_only_offer_allowed_changes(coordinator, event, member, pending, removed_organizer_added):
    page = coordinator.get(_url("people", event)).content.decode()

    # A member is listed with a badge instead of a dropdown; they leave through Remove from team.
    assert _status_options(page, member) is None
    assert _status_options(page, pending) == {"pending", "accepted", "rejected"}
    assert _status_options(page, removed_organizer_added) == {"removed", "accepted"}

    detail = coordinator.get(_url("application_detail", event, pk=member.pk)).content.decode()
    assert BeautifulSoup(detail, "html.parser").find("form", id="detail-status-form") is None
