import pytest
from bs4 import BeautifulSoup
from django.template.loader import get_template, render_to_string
from django.urls import reverse
from django_scopes import scope
from eventyay.base.models import Team

from teamshifts.models import CallForTeamMembers, ShiftLocation, TeamApplicationQuestion

LIST_SELECTOR = "[data-dnd-url]"
ROW_SELECTOR = "[data-dnd-id]"
HANDLE_SELECTOR = "button.dragsort-handle"
SHARED_HANDLE_TEMPLATE = "common/includes/drag_handle.html"
DISABLED_HANDLE_SELECTOR = "span.dragsort-handle.disabled"
DISABLED_NOTICE = "Drag-and-drop reordering is unavailable while custom sorting or filtering is active."
REORDER_TITLE = "Drag to reorder, or use the arrow keys"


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


def sortable_lists(content):
    page = BeautifulSoup(content, "html.parser")
    lists = []
    for tbody in page.select(LIST_SELECTOR):
        rows = [row for row in tbody.find_all(recursive=False) if row.css.match(ROW_SELECTOR)]
        pairs = []
        for row in rows:
            handles = row.select(HANDLE_SELECTOR)
            assert len(handles) == 1, f"row {row.get('data-dnd-id')} has {len(handles)} drag handles"
            pairs.append((row, handles[0]))
        lists.append((tbody["data-dnd-url"], pairs))
    return lists


def shared_handle(**context):
    return BeautifulSoup(render_to_string(SHARED_HANDLE_TEMPLATE, context), "html.parser").select_one("button, span")


def assert_is_shared_handle(handle, **context):
    expected = shared_handle(**context)
    assert handle.name == expected.name
    assert handle.attrs == expected.attrs
    assert handle.svg.path["d"] == expected.svg.path["d"]


def disabled_handles(content):
    return BeautifulSoup(content, "html.parser").select(DISABLED_HANDLE_SELECTOR)


@pytest.mark.django_db
def test_locations_default_order_renders_enabled_handles(orga_client, event, locations):
    response = orga_client.get(event_url("locations", event))

    assert response.status_code == 200
    content = response.content.decode()
    [(url, rows)] = sortable_lists(content)
    assert url == event_url("location_reorder", event)
    assert [row["data-dnd-id"] for row, _handle in rows] == [str(location.pk) for location in locations]
    for (_row, handle), location in zip(rows, locations, strict=True):
        assert_is_shared_handle(handle, label=f"Move {location.name}", title=REORDER_TITLE)
    assert not disabled_handles(content)
    assert DISABLED_NOTICE not in content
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
    assert sortable_lists(content) == []
    assert not BeautifulSoup(content, "html.parser").select(HANDLE_SELECTOR)
    handles = disabled_handles(content)
    assert len(handles) == len(locations)
    for handle in handles:
        assert_is_shared_handle(handle, disabled=True, disabled_label=DISABLED_NOTICE)
    assert DISABLED_NOTICE in content
    assert "Reset to default order" in content


@pytest.mark.django_db
def test_application_form_renders_enabled_handles(orga_client, event, question):
    response = orga_client.get(event_url("cfm_application_form", event))

    assert response.status_code == 200
    content = response.content.decode()
    [(url, rows)] = sortable_lists(content)
    assert url == event_url("question_reorder", event)
    handles_by_id = {row["data-dnd-id"]: handle for row, handle in rows}
    assert "full_name" in handles_by_id
    assert_is_shared_handle(handles_by_id[str(question.pk)], label="Move T-Shirt Size", title=REORDER_TITLE)
    assert not disabled_handles(content)
    assert "teamshifts/drag_sort.js" not in content


@pytest.mark.django_db
def test_location_reorder_accepts_ids_as_sent_by_dragndroplist(orga_client, event, locations):
    main_hall, foyer = locations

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
def test_question_reorder_accepts_ids_as_sent_by_dragndroplist(orga_client, event, question):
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


@pytest.mark.django_db
@pytest.mark.parametrize("page", ["locations", "cfm_application_form"])
def test_sortable_pages_use_core_dragndroplist(orga_client, event, locations, question, page):
    response = orga_client.get(event_url(page, event))
    parsed = BeautifulSoup(response.content.decode(), "html.parser")

    assert "pretixcontrol/base.html" in [template.name for template in response.templates]
    base_source = get_template("pretixcontrol/base.html").template.source
    assert "sortable/Sortable.js" in base_source
    assert "common/css/_drag_handle.css" in base_source
    assert "pretixcontrol/js/ui/dragndroplist.js" in base_source
    assert not parsed.select_one('script[src$="orga/js/dragsort.js"]')
    assert not parsed.select_one('script[src$="teamshifts/drag_sort.js"]')
