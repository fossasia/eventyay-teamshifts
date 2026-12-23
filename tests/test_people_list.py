"""The People list: applicants and team members in one list, narrowed down by status like Speakers."""

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import quote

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
    Shift,
    ShiftAssignment,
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
def coordinator(client, event):
    user = User.objects.create_user(email="orga@example.com", password="password")
    with scopes_disabled():
        team = Team.objects.create(organizer=event.organizer, name="Coordinators", all_events=True, teamshifts_role="coordinator")
        team.members.add(user)
    client.force_login(user)
    return client


def _person(event, name, status, minutes_ago, **fields):
    user = User.objects.create_user(email=f"{name.lower()}@example.com", password="password", fullname=name)
    with scopes_disabled():
        application = TeamMemberApplication.objects.create(event=event, user=user, status=status, **fields)
        # Each person a little older than the next, so newest-first order is predictable.
        TeamMemberApplication.objects.filter(pk=application.pk).update(created_at=now() - timedelta(minutes=minutes_ago))
    return application


@pytest.fixture
def people(event):
    """Created so that name order (Ana, Ben, Cleo, Dev, Eli) differs from newest-first order (Eli, Cleo, Ana, Dev, Ben)."""
    return {
        "ben": _person(event, "Ben", ApplicationStatus.ACCEPTED, 50),
        "dev": _person(event, "Dev", ApplicationStatus.REJECTED, 40),
        "ana": _person(event, "Ana", ApplicationStatus.ACCEPTED, 30, added_by_organizer=True),
        "cleo": _person(event, "Cleo", ApplicationStatus.PENDING, 20),
        "eli": _person(event, "Eli", ApplicationStatus.REMOVED, 10),
    }


def _url(name, event, **extra):
    return reverse(f"plugins:teamshifts:{name}", kwargs={"organizer": event.organizer.slug, "event": event.slug, **extra})


def _names(response):
    return [person.user.fullname for person in response.context["people"]]


@pytest.mark.django_db
def test_default_lists_everyone_newest_first(coordinator, event, people):
    response = coordinator.get(_url("people", event))

    assert response.status_code == 200
    assert response.context["current_status"] == ""
    assert _names(response) == ["Eli", "Cleo", "Ana", "Dev", "Ben"]
    assert response.context["current_ordering"] == "-created_at"
    options = {value: count for value, _label, count in response.context["status_filter_options"]}
    assert options == {"": 5, "pending": 1, "accepted": 2, "rejected": 1, "removed": 1}


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("pending", ["Cleo"]),
        ("rejected", ["Dev"]),
        ("removed", ["Eli"]),
        # Team members are listed by name, as on the former Members page.
        ("accepted", ["Ana", "Ben"]),
        ("bogus", ["Eli", "Cleo", "Ana", "Dev", "Ben"]),
    ],
)
def test_status_filter(coordinator, event, people, status, expected):
    response = coordinator.get(_url("people", event), {"status": status})

    assert _names(response) == expected
    assert response.context["current_ordering"] == ("name_sort" if status == "accepted" else "-created_at")


@pytest.mark.django_db
@pytest.mark.parametrize("params", [{"hours": "none"}, {"certificate": "not_generated"}])
def test_member_filters_only_list_team_members(coordinator, event, people, params):
    """Without this, "No hours scheduled" or "Certificate not generated" would also list every applicant."""
    response = coordinator.get(_url("people", event), params)

    assert sorted(_names(response)) == ["Ana", "Ben"]


@pytest.mark.django_db
def test_role_filter_also_lists_removed_people_with_shift_history(coordinator, event, people):
    start = now() - timedelta(days=1)
    with scopes_disabled():
        role = TeamRole.objects.create(event=event, name="Registration")
        shift = Shift.objects.create(event=event, name="Desk", start_time=start, end_time=start + timedelta(hours=2))
        for person in (people["ben"], people["eli"]):
            ShiftAssignment.objects.create(shift=shift, team_member=person.user, role=role, started_at=start, ended_at=start + timedelta(hours=2))

    response = coordinator.get(_url("people", event), {"role": role.pk})

    assert sorted(_names(response)) == ["Ben", "Eli"]


@pytest.mark.django_db
@pytest.mark.parametrize(("status", "shown"), [("", True), ("accepted", True), ("removed", True), ("pending", False), ("rejected", False)])
def test_member_columns_are_hidden_where_they_would_be_empty(coordinator, event, people, status, shown):
    response = coordinator.get(_url("people", event), {"status": status})
    headers = [th.get_text(strip=True) for th in BeautifulSoup(response.content, "html.parser").select("thead th")]

    assert ("Shifts assigned" in headers) is shown
    assert ("Arrived" in headers) is shown
    assert "Status" in headers
    assert "Applied" in headers


@pytest.mark.django_db
def test_only_team_members_get_an_arrived_toggle_and_member_figures(coordinator, event, people):
    soup = BeautifulSoup(coordinator.get(_url("people", event)).content, "html.parser")
    rows = {row.select("td")[1].get_text(strip=True): row for row in soup.select("tbody tr")}

    assert rows["Ana"].find("form", class_="toggle-arrived-form") is not None
    assert rows["Ben"].find("form", class_="toggle-arrived-form") is not None
    for name in ("Cleo", "Dev", "Eli"):
        assert rows[name].find("form", class_="toggle-arrived-form") is None, name

    checkboxes = {cb["data-name"]: cb["data-status"] for cb in soup.select("input.person-checkbox")}
    assert checkboxes == {"Ana": "accepted", "Ben": "accepted", "Cleo": "pending", "Dev": "rejected", "Eli": "removed"}
    assert "Added by organizer" in rows["Ana"].get_text()
    assert "Added by organizer" not in rows["Ben"].get_text()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("name", "query", "expected"),
    [
        ("applications", "", ""),
        ("applications", "?status=pending&q=cl", "?status=pending&q=cl"),
        ("members", "", "?status=accepted"),
        ("members", "?hours=none&sort=-hours_sort", "?hours=none&sort=-hours_sort&status=accepted"),
        # A status already chosen is kept.
        ("members", "?status=removed", "?status=removed"),
    ],
)
def test_former_pages_redirect_to_the_people_list(coordinator, event, name, query, expected):
    response = coordinator.get(_url(name, event) + query)

    assert response.status_code == 302
    assert response.url == _url("people", event) + expected


@pytest.mark.django_db
@patch("teamshifts.views.queue_lifecycle_email")
def test_bulk_status_change_returns_to_the_same_filtered_list(mock_queue, coordinator, event, people):
    with TestCase.captureOnCommitCallbacks(execute=True):
        response = coordinator.post(
            _url("application_bulk_action", event) + "?status=pending&q=cl&page=3",
            {"action": "accept", "application_ids": [people["cleo"].pk]},
        )

    # The page is left out: the list may have shrunk.
    assert response.url == _url("people", event) + "?q=cl&status=pending"


@pytest.mark.django_db
def test_status_dropdown_returns_to_the_same_filtered_list(coordinator, event, people):
    soup = BeautifulSoup(coordinator.get(_url("people", event), {"status": "pending", "page": "1"}).content, "html.parser")
    form = soup.find("form", id=f"status-form-{people['cleo'].pk}")

    assert form["action"].endswith("?next=" + quote(_url("people", event) + "?status=pending", safe="/"))


@pytest.mark.django_db
def test_download_lists_what_the_list_shows(coordinator, event, people):
    def exported(**params):
        body = coordinator.get(_url("people_download", event), {"_format": "default", **params}).content.decode("utf-8-sig")
        return sorted(name for name in ("Ana", "Ben", "Cleo", "Dev", "Eli") if f"{name.lower()}@example.com" in body)

    assert exported() == ["Ana", "Ben", "Cleo", "Dev", "Eli"]
    assert exported(status="pending") == ["Cleo"]
    assert exported(status="accepted") == ["Ana", "Ben"]


@pytest.mark.django_db
def test_dashboard_links_to_the_people_list(coordinator, event, people):
    soup = BeautifulSoup(coordinator.get(_url("dashboard", event)).content, "html.parser")
    links = {a["href"] for a in soup.find_all("a", href=True)}
    people_url = _url("people", event)

    assert {f"{people_url}?status=pending", f"{people_url}?status=accepted", people_url} <= links
    assert not {link for link in links if link.split("?")[0] in (_url("applications", event), _url("members", event))}


@pytest.mark.django_db
def test_lead_sees_the_list_without_bulk_actions(client, event, people):
    lead = User.objects.create_user(email="lead@example.com", password="password")
    with scopes_disabled():
        team = Team.objects.create(organizer=event.organizer, name="Leads", all_events=True, teamshifts_role="lead")
        team.members.add(lead)
    client.force_login(lead)

    response = client.get(_url("people", event))

    assert response.status_code == 200
    assert len(response.context["people"]) == 5
    soup = BeautifulSoup(response.content, "html.parser")
    assert soup.select("input.person-checkbox") == []
    assert soup.find(attrs={"data-bulk-status": True}) is None
    assert soup.find(id="bulk-status-form") is None
