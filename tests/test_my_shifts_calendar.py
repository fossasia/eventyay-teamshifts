import datetime as dt
import json
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

import pytest
from django.conf import settings
from django.urls import reverse
from django.utils.timezone import now, timedelta
from django_scopes import scopes_disabled
from eventyay.base.models import Event, Organizer, User

from teamshifts.models import (
    ApplicationStatus,
    CallForTeamMembers,
    MemberCertificate,
    Shift,
    ShiftAssignment,
    ShiftCalendarToken,
    TeamMemberApplication,
    TeamRole,
)


@pytest.fixture
def user():
    return User.objects.create_user(email="volunteer@example.com", password="password")


@pytest.fixture
def other_user():
    return User.objects.create_user(email="other@example.com", password="password")


@pytest.fixture
def organizer():
    return Organizer.objects.create(name="FOSSASIA", slug="fossasia")


def make_event(organizer, slug, name):
    return Event.objects.create(
        name=name,
        slug=slug,
        organizer=organizer,
        date_from=now(),
        date_to=now() + timedelta(days=2),
        plugins="teamshifts",
    )


@pytest.fixture
def event(organizer):
    return make_event(organizer, "summit", "FOSSASIA Summit")


@pytest.fixture
def second_event(organizer):
    return make_event(organizer, "india", "OpenTechSummit India")


def make_assignment(event, member, name="Setup", role_name="Logistics & Setup", location_text="Main Stage"):
    with scopes_disabled():
        role = TeamRole.objects.create(event=event, name=role_name)
        shift = Shift.objects.create(
            event=event,
            name=name,
            location_text=location_text,
            start_time=now() + timedelta(days=1),
            end_time=now() + timedelta(days=1, hours=2),
        )
        return ShiftAssignment.objects.create(shift=shift, team_member=member, role=role)


@pytest.fixture
def assignment(event, user):
    return make_assignment(event, user)


@pytest.fixture
def token(user):
    return ShiftCalendarToken.objects.create(user=user)


def feed_url(token_value):
    return reverse("plugins:teamshifts:my_shifts_calendar_feed", kwargs={"token": token_value})


@pytest.mark.django_db
def test_feed_works_without_login(client, assignment, token):
    response = client.get(feed_url(token.token))
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/calendar")
    body = response.content.decode().replace("\r\n ", "")
    assert "BEGIN:VEVENT" in body
    assert "SUMMARY:Setup – Logistics & Setup" in body
    assert "LOCATION:Main Stage" in body
    assert "FOSSASIA Summit" in body
    assert reverse("plugins:teamshifts:my_shifts_global") in body


@pytest.mark.django_db
def test_feed_unknown_token_is_404(client, assignment, token):
    assert client.get(feed_url("not-a-real-token")).status_code == 404


@pytest.mark.django_db
def test_feed_only_contains_own_shifts(client, event, assignment, token, other_user):
    make_assignment(event, other_user, name="Teardown", role_name="Cleanup")
    body = client.get(feed_url(token.token)).content.decode()
    assert "Setup" in body
    assert "Teardown" not in body


@pytest.mark.django_db
def test_feed_reflects_dropped_and_changed_shifts(client, assignment, token):
    with scopes_disabled():
        shift = assignment.shift
        shift.location_text = "Hall B"
        shift.save(update_fields=["location_text"])
    assert "LOCATION:Hall B" in client.get(feed_url(token.token)).content.decode()
    with scopes_disabled():
        assignment.delete()
    assert "BEGIN:VEVENT" not in client.get(feed_url(token.token)).content.decode()


@pytest.mark.django_db
def test_feed_event_filter(client, event, second_event, user, token):
    make_assignment(event, user, name="Summit Shift")
    make_assignment(second_event, user, name="India Shift")
    body = client.get(feed_url(token.token), {"event": second_event.pk}).content.decode()
    assert "India Shift" in body
    assert "Summit Shift" not in body


@pytest.mark.django_db
def test_download_returns_ics_attachment(client, user, assignment):
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_calendar_download"))
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/calendar")
    assert "attachment" in response["Content-Disposition"]
    assert "Setup" in response.content.decode()


@pytest.mark.django_db
def test_reset_invalidates_old_link(client, user, assignment, token):
    old_token = token.token
    client.force_login(user)
    response = client.post(reverse("plugins:teamshifts:my_shifts_calendar_reset"))
    assert response.status_code == 302
    token.refresh_from_db()
    assert token.token != old_token
    assert token.regenerated_at is not None
    assert client.get(feed_url(old_token)).status_code == 404
    assert client.get(feed_url(token.token)).status_code == 200


@pytest.mark.django_db
def test_my_shifts_page_shows_calendar_options(client, user, assignment):
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_global"))
    assert response.status_code == 200
    body = response.content.decode()
    assert "Add to calendar" in body
    google_link = reverse("plugins:teamshifts:my_shifts_calendar_google") + "?" + urlencode({"shift": assignment.shift_id})
    assert google_link in body
    assert "Download .ics file" in body
    assert "Reset link" in body
    token = ShiftCalendarToken.objects.get(user=user).token
    assert 'value="webcal://' in body
    assert token in body


@pytest.mark.django_db
@pytest.mark.parametrize("event_param", ["999999", "\u00b2"])
def test_feed_invalid_event_is_404(client, assignment, token, event_param):
    assert client.get(feed_url(token.token), {"event": event_param}).status_code == 404


@pytest.mark.django_db
def test_feed_is_stable_and_supports_conditional_get(client, assignment, token):
    first = client.get(feed_url(token.token))
    second = client.get(feed_url(token.token))
    assert first.content == second.content
    assert first["ETag"].startswith('"')
    not_modified = client.get(feed_url(token.token), HTTP_IF_NONE_MATCH=first["ETag"])
    assert not_modified.status_code == 304


@pytest.mark.django_db
def test_calendar_redirects_follow_core(client, user, event, assignment, token):
    client.force_login(user)
    google = client.get(reverse("plugins:teamshifts:my_shifts_calendar_google"), {"event": event.pk})
    assert google.status_code == 302
    google_target = parse_qs(urlparse(google["Location"]).query)["cid"][0]
    assert google["Location"].startswith("https://calendar.google.com/calendar/r?")
    assert google_target == urljoin(settings.SITE_URL, feed_url(token.token)) + f"?event={event.pk}"
    webcal = client.get(reverse("plugins:teamshifts:my_shifts_calendar_webcal"))
    assert webcal.status_code == 302
    assert webcal["Location"].startswith("webcal://")
    assert webcal["Location"].endswith(f"{token.token}.ics")


@pytest.mark.django_db
def test_shift_schedule_toolbar_offers_my_shifts_calendar(client, user, event, assignment):
    CallForTeamMembers.objects.create(event=event, title="Join", active=True, shift_schedule_published=True)
    TeamMemberApplication.objects.create(event=event, user=user, status=ApplicationStatus.ACCEPTED)
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:public_shift_schedule", kwargs={"organizer": event.organizer.slug, "event": event.slug}))
    assert response.status_code == 200
    exporters = json.loads(response.context["schedule_meta_json"])["exporters"]
    assert [exporter["identifier"] for exporter in exporters] == ["my-google-calendar", "my-webcal", "my-shifts.ics"]
    assert all(exporter["export_url"].endswith(f"?event={event.pk}") for exporter in exporters)
    assert all("<svg" in exporter["qrcode_svg"] for exporter in exporters)
    assert b'id="pretalx-schedule-meta"' in response.content


def google_template_params(response):
    assert response.status_code == 302
    location = urlparse(response["Location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == "https://calendar.google.com/calendar/render"
    return {key: values[0] for key, values in parse_qs(location.query).items()}


@pytest.mark.django_db
def test_google_calendar_prefills_requested_shift(client, user, event, assignment):
    make_assignment(event, user, name="Teardown", role_name="Teardown")
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_calendar_google"), {"shift": assignment.shift_id})
    params = google_template_params(response)
    shift = assignment.shift
    assert params["action"] == "TEMPLATE"
    assert params["text"] == "Setup – Logistics & Setup"
    assert params["location"] == "Main Stage"
    assert params["dates"] == f"{shift.start_time.astimezone(dt.UTC):%Y%m%dT%H%M%SZ}/{shift.end_time.astimezone(dt.UTC):%Y%m%dT%H%M%SZ}"
    assert str(event.name) in params["details"]


@pytest.mark.django_db
@pytest.mark.parametrize("scoped", [True, False])
def test_google_calendar_links_without_shift_subscribe(client, user, event, second_event, assignment, token, scoped):
    make_assignment(second_event, user, name="Teardown", role_name="Teardown")
    client.force_login(user)
    params = {"event": event.pk} if scoped else {}
    response = client.get(reverse("plugins:teamshifts:my_shifts_calendar_google"), params)
    assert response.status_code == 302
    assert response["Location"].startswith("https://calendar.google.com/calendar/r?")
    google_target = parse_qs(urlparse(response["Location"]).query)["cid"][0]
    expected_query = f"?event={event.pk}" if scoped else ""
    assert google_target == urljoin(settings.SITE_URL, feed_url(token.token)) + expected_query


@pytest.mark.django_db
def test_removed_member_in_progress_shift_has_no_calendar_menu(client, user, event, second_event, assignment):
    other = make_assignment(second_event, user, name="Teardown", role_name="Teardown")
    assignment.started_at = now() - timedelta(minutes=30)
    assignment.save(update_fields=["started_at"])
    TeamMemberApplication.objects.create(event=event, user=user, status=ApplicationStatus.REMOVED)
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_global"))
    assert response.status_code == 200
    body = response.content.decode()
    google_link = reverse("plugins:teamshifts:my_shifts_calendar_google") + "?" + urlencode({"shift": assignment.shift_id})
    other_google_link = reverse("plugins:teamshifts:my_shifts_calendar_google") + "?" + urlencode({"shift": other.shift_id})
    assert "Check out" in body
    assert f'href="{google_link}"' not in body
    assert f'href="{other_google_link}"' in body
    assert assignment.shift_id not in response.context["shift_calendar_links"]


@pytest.mark.django_db
@pytest.mark.parametrize("shift_param", ["999999", "\u00b2"])
def test_google_calendar_unknown_shift_is_404(client, user, assignment, shift_param):
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_calendar_google"), {"shift": shift_param})
    assert response.status_code == 404


@pytest.mark.django_db
def test_google_calendar_refuses_other_members_shift(client, event, assignment, other_user):
    client.force_login(other_user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_calendar_google"), {"shift": assignment.shift_id})
    assert response.status_code == 404


@pytest.mark.django_db
def test_download_single_shift(client, user, event, assignment):
    make_assignment(event, user, name="Teardown", role_name="Teardown")
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_calendar_download"), {"shift": assignment.shift_id})
    assert response.status_code == 200
    body = response.content.decode()
    assert body.count("BEGIN:VEVENT") == 1
    assert "Setup" in body
    assert "Teardown" not in body


@pytest.mark.django_db
def test_download_other_members_shift_is_404(client, event, assignment, other_user):
    client.force_login(other_user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_calendar_download"), {"shift": assignment.shift_id})
    assert response.status_code == 404


@pytest.mark.django_db
def test_calendar_panel_follows_event_filter(client, user, event, second_event, assignment):
    make_assignment(second_event, user, name="Teardown", role_name="Teardown")
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_global"), {"event": event.pk})
    assert response.status_code == 200
    links = response.context["calendar_links"]
    assert links["google"].endswith(f"?event={event.pk}")
    assert links["feed"].endswith(f"?event={event.pk}")
    assert response.context["calendar_event"] == event


@pytest.mark.django_db
def test_certificates_panel_lists_each_event_once(client, user, event, assignment):
    make_assignment(event, user, name="Teardown", role_name="Teardown")
    with scopes_disabled():
        application = TeamMemberApplication.objects.create(event=event, user=user, status=ApplicationStatus.ACCEPTED)
        MemberCertificate.objects.create(application=application, file="certificate.pdf", notified_at=now())
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_global"))
    assert response.status_code == 200
    assert response.context["certificate_events"] == [event]
    certificate_url = reverse("plugins:teamshifts:my_shifts_certificate_download", kwargs={"event_id": event.pk})
    assert response.content.decode().count(f'href="{certificate_url}"') == 1


@pytest.mark.django_db
def test_certificates_panel_covers_events_on_later_pages(client, user, event, second_event):
    for index in range(25):
        make_assignment(event, user, name=f"Shift {index}", role_name=f"Role {index}")
    make_assignment(second_event, user)
    with scopes_disabled():
        application = TeamMemberApplication.objects.create(event=second_event, user=user, status=ApplicationStatus.ACCEPTED)
        MemberCertificate.objects.create(application=application, file="certificate.pdf", notified_at=now())
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_global"))
    assert response.status_code == 200
    assert all(assignment.shift.event_id == event.pk for assignment in response.context["assignments"])
    assert response.context["certificate_events"] == [second_event]


@pytest.mark.django_db
@pytest.mark.parametrize("param", ["shift", "event"])
def test_calendar_oversized_id_is_404(client, user, assignment, param):
    client.force_login(user)
    response = client.get(reverse("plugins:teamshifts:my_shifts_calendar_download"), {param: "9" * 5000})
    assert response.status_code == 404
