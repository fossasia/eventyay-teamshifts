from unittest.mock import patch

import pytest
from django.test import TestCase
from django.urls import reverse
from django_scopes import scope
from eventyay.base.models import Team

from teamshifts.models import (
    ApplicationStatus,
    CallForTeamMembers,
    TeamMemberApplication,
    TeamRole,
)


@pytest.fixture
def call_for_team_members(event):
    with scope(event=event):
        return CallForTeamMembers.objects.create(
            event=event,
            active=True,
        )


@pytest.fixture
def team_role(event):
    with scope(event=event):
        return TeamRole.objects.create(event=event, name="Volunteer")


@pytest.fixture
def applicant(django_user_model):
    return django_user_model.objects.create_user(email="applicant@example.com", password="x")


@pytest.fixture
def orga_user(event, user):
    with scope(event=event):
        team = Team.objects.create(
            organizer=event.organizer,
            name="Test Team",
            can_change_event_settings=True,
            all_events=True,
        )
        team.members.add(user)
    return user


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_apply_view_queues_received_email(mock_queue, client, event, call_for_team_members, team_role, applicant, settings):
    settings.SITE_URL = "https://testserver"
    client.force_login(applicant)
    url = reverse("plugins:teamshifts:apply", kwargs={"organizer": event.organizer.slug, "event": event.slug})

    data = {
        "full_name": "Applicant Name",
        "email": applicant.email,
        "phone_0": "+1",
        "phone_1": "201 555 0123",
        "accept_terms": True,
    }
    tc = TestCase()
    with tc.captureOnCommitCallbacks(execute=False) as callbacks:
        response = client.post(url, data)
    assert response.status_code in (200, 302)

    with scope(event=event):
        assert TeamMemberApplication.objects.filter(user=applicant).exists()

        found = False
        for cb in callbacks:
            if "queue_lifecycle_email" in cb.__code__.co_names:
                cb()
                found = True
        assert found, "queue_lifecycle_email callback not registered"
        mock_queue.assert_called_once()


@pytest.mark.django_db
@patch("teamshifts.views.queue_email")
@patch("teamshifts.views.queue_lifecycle_email")
def test_apply_view_queues_organizer_notification(
    mock_lifecycle,
    mock_queue_email,
    client,
    event,
    call_for_team_members,
    team_role,
    applicant,
    orga_user,
    settings,
):
    settings.SITE_URL = "https://testserver"
    client.force_login(applicant)

    url = reverse(
        "plugins:teamshifts:apply",
        kwargs={"organizer": event.organizer.slug, "event": event.slug},
    )
    data = {
        "full_name": "Applicant Name",
        "email": applicant.email,
        "phone_0": "+1",
        "phone_1": "201 555 0123",
        "accept_terms": True,
    }

    tc = TestCase()
    with tc.captureOnCommitCallbacks(execute=False) as callbacks:
        response = client.post(url, data)

    with scope(event=event):
        for cb in callbacks:
            if "_notify_organizers_new_application" in cb.__code__.co_names:
                cb()
                break

    assert response.status_code in (200, 302)
    mock_queue_email.assert_called_once()

    call = mock_queue_email.call_args
    assert orga_user in call.kwargs["recipients"]
    assert call.kwargs["user"] == applicant
    assert "{applicant_name}" in str(call.kwargs["message"])
    assert "{submitted_at}" in str(call.kwargs["message"])
    assert "{pending_count}" in str(call.kwargs["message"])
    assert "{application_url}" in str(call.kwargs["message"])
    assert applicant.email not in str(call.kwargs["message"])


@pytest.fixture
def pending_application(event, team_role, applicant):
    with scope(event=event):
        return TeamMemberApplication.objects.create(
            event=event,
            user=applicant,
            status=ApplicationStatus.PENDING,
        )


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_application_status_view_queues_accepted_email(mock_queue, client, event, team_role, pending_application, orga_user, settings):
    settings.SITE_URL = "https://testserver"
    client.force_login(orga_user)

    url = reverse(
        "plugins:teamshifts:application_status",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, "pk": pending_application.pk},
    )
    tc = TestCase()
    with tc.captureOnCommitCallbacks(execute=True):
        response = client.post(url, {"status": ApplicationStatus.ACCEPTED})

    expected_url = reverse("plugins:teamshifts:applications", kwargs={"organizer": event.organizer.slug, "event": event.slug})
    assert response.status_code == 302
    assert response.url == expected_url, f"Expected redirect to {expected_url}, but got {response.url}"

    with scope(event=event):
        pending_application.refresh_from_db()
        assert pending_application.status == ApplicationStatus.ACCEPTED
        mock_queue.assert_called_once()


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_application_status_view_queues_rejected_email(mock_queue, client, event, team_role, pending_application, orga_user, settings):
    settings.SITE_URL = "https://testserver"
    client.force_login(orga_user)

    url = reverse(
        "plugins:teamshifts:application_status",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, "pk": pending_application.pk},
    )
    tc = TestCase()
    with tc.captureOnCommitCallbacks(execute=True):
        response = client.post(url, {"status": ApplicationStatus.REJECTED})

    expected_url = reverse("plugins:teamshifts:applications", kwargs={"organizer": event.organizer.slug, "event": event.slug})
    assert response.status_code == 302
    assert response.url == expected_url, f"Expected redirect to {expected_url}, but got {response.url}"

    with scope(event=event):
        pending_application.refresh_from_db()
        assert pending_application.status == ApplicationStatus.REJECTED
        mock_queue.assert_called_once()


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_application_status_view_no_op_on_same_status(mock_queue, client, event, team_role, pending_application, orga_user, settings):
    settings.SITE_URL = "https://testserver"
    client.force_login(orga_user)

    url = reverse(
        "plugins:teamshifts:application_status",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, "pk": pending_application.pk},
    )
    tc = TestCase()
    with tc.captureOnCommitCallbacks(execute=True):
        response = client.post(url, {"status": ApplicationStatus.PENDING})

    assert response.status_code == 302
    with scope(event=event):
        pending_application.refresh_from_db()
        assert pending_application.status == ApplicationStatus.PENDING
        mock_queue.assert_not_called()


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_application_status_view_no_email_for_pending_reset(mock_queue, client, event, team_role, pending_application, orga_user, settings):
    settings.SITE_URL = "https://testserver"
    client.force_login(orga_user)

    # Accepted members can't be reset (they leave through Remove from team), so reset a rejected application.
    with scope(event=event):
        pending_application.status = ApplicationStatus.REJECTED
        pending_application.save()

    url = reverse(
        "plugins:teamshifts:application_status",
        kwargs={"organizer": event.organizer.slug, "event": event.slug, "pk": pending_application.pk},
    )
    tc = TestCase()
    with tc.captureOnCommitCallbacks(execute=True):
        response = client.post(url, {"status": ApplicationStatus.PENDING})

    assert response.status_code == 302
    with scope(event=event):
        pending_application.refresh_from_db()
        assert pending_application.status == ApplicationStatus.PENDING
        mock_queue.assert_not_called()
