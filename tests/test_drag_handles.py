import re
from pathlib import Path

import pytest
from django.urls import reverse
from django_scopes import scope
from eventyay.base.models import Team

from teamshifts.models import CallForTeamMembers, ShiftLocation, TeamApplicationQuestion

DRAG_SORT_JS = Path(__file__).resolve().parent.parent / "teamshifts" / "static" / "teamshifts" / "drag_sort.js"
ENABLED_HANDLE = re.compile(r"<button[^>]*\bdata-teamshifts-drag-handle\b")
DISABLED_HANDLE = re.compile(r'class="teamshifts-drag-handle disabled"')
DISABLED_NOTICE = "Drag-and-drop reordering is unavailable while custom sorting or filtering is active."


@pytest.fixture
def orga_client(client, event, user, settings):
    settings.SITE_URL = "https://testserver"
    with scope(event=event):
        team = Team.objects.create(
            organizer=event.organizer,
            name="Orga Team",
            can_change_event_settings=True,
            all_events=True,
        )
        team.members.add(user)
    client.force_login(user)
    return client


@pytest.fixture
def locations(event):
    with scope(event=event):
        return [
            ShiftLocation.objects.create(event=event, name="Main Hall", position=0),
            ShiftLocation.objects.create(event=event, name="Foyer", position=1),
        ]


@pytest.fixture
def question(event):
    with scope(event=event):
        return TeamApplicationQuestion.objects.create(
            event=event,
            question="T-Shirt Size",
            variant="string",
            required=False,
            active=True,
        )


def event_url(name, event):
    return reverse(f"plugins:teamshifts:{name}", kwargs={"organizer": event.organizer.slug, "event": event.slug})


def sort_url_attribute(content):
    match = re.search(r"data-teamshifts-sort-url=['\"]([^'\"]+)['\"]", content)
    return match.group(1) if match else None


def assert_no_legacy_markup(content):
    # The old pretixcontrol script would add its arrow button to these cells.
    assert "data-dnd-url" not in content
    assert "dnd-container" not in content


@pytest.mark.django_db
def test_locations_default_order_renders_enabled_handles(orga_client, event, locations):
    response = orga_client.get(event_url("locations", event))

    assert response.status_code == 200
    content = response.content.decode()
    assert sort_url_attribute(content) == event_url("location_reorder", event)
    assert len(ENABLED_HANDLE.findall(content)) == len(locations)
    assert not DISABLED_HANDLE.search(content)
    assert DISABLED_NOTICE not in content
    assert 'aria-label="Move Main Hall"' in content
    for location in locations:
        assert f"data-dnd-id='{location.pk}'" in content
    assert_no_legacy_markup(content)
    assert "teamshifts/locations.js" in content


@pytest.mark.django_db
@pytest.mark.parametrize(
    "query",
    [
        "sort=name",
        "sort=-position",
        "sort=linked_room",
        "q=hall",
        "search=hall",
        "status=active",
        "filter=talks",
    ],
)
def test_locations_custom_order_or_filter_disables_handles(orga_client, event, locations, query):
    response = orga_client.get(f"{event_url('locations', event)}?{query}")

    assert response.status_code == 200
    content = response.content.decode()
    assert sort_url_attribute(content) is None
    assert not ENABLED_HANDLE.search(content)
    assert len(DISABLED_HANDLE.findall(content)) == len(locations)
    assert DISABLED_NOTICE in content
    assert "Reset to default order" in content
    assert_no_legacy_markup(content)


@pytest.mark.django_db
def test_application_form_renders_enabled_handles(orga_client, event, question):
    response = orga_client.get(event_url("cfm_application_form", event))

    assert response.status_code == 200
    content = response.content.decode()
    assert sort_url_attribute(content) == event_url("question_reorder", event)
    row_ids = re.findall(r'<tr data-dnd-id="([^"]+)"', content)
    assert "full_name" in row_ids
    assert str(question.pk) in row_ids
    assert len(ENABLED_HANDLE.findall(content)) == len(row_ids)
    assert not DISABLED_HANDLE.search(content)
    assert 'aria-label="Move T-Shirt Size"' in content
    assert "teamshifts/drag_sort.js" in content
    assert_no_legacy_markup(content)


@pytest.mark.django_db
def test_location_reorder_accepts_ids_as_sent_by_drag_sort(orga_client, event, locations):
    main_hall, foyer = locations

    # drag_sort.js reads the row IDs from data attributes, so they arrive as strings.
    response = orga_client.post(
        event_url("location_reorder", event),
        data={"ids": [str(foyer.pk), str(main_hall.pk)]},
        content_type="application/json",
    )

    assert response.status_code == 204
    with scope(event=event):
        assert list(ShiftLocation.objects.filter(event=event).order_by("position").values_list("pk", flat=True)) == [
            foyer.pk,
            main_hall.pk,
        ]


@pytest.mark.django_db
def test_question_reorder_accepts_ids_as_sent_by_drag_sort(orga_client, event, question):
    with scope(event=event):
        CallForTeamMembers.objects.get_or_create(event=event)

    response = orga_client.post(
        event_url("question_reorder", event),
        data={"ids": [str(question.pk), "email", "full_name", "phone", "availability"]},
        content_type="application/json",
    )

    assert response.status_code == 204
    with scope(event=event):
        cfm = CallForTeamMembers.objects.get(event=event)
        assert cfm.field_order == [question.pk, "email", "full_name", "phone", "availability"]


def test_drag_sort_script_keeps_reorder_payload_and_handle_only_dragging():
    source = DRAG_SORT_JS.read_text()

    assert "JSON.stringify({ ids })" in source
    assert '"Content-Type": "application/json"' in source
    assert "handle: HANDLE_SELECTOR" in source
    assert 'const HANDLE_SELECTOR = "[data-teamshifts-drag-handle]"' in source
