import re
import shutil
import subprocess
from pathlib import Path

import pytest
from django.urls import reverse
from django_scopes import scope
from eventyay.base.models import Team

from teamshifts.models import ShiftLocation

JS_TESTS = Path(__file__).resolve().parent / "js" / "drag_sort.test.mjs"
ENABLED_HANDLE = re.compile(r"<button[^>]*\bdata-teamshifts-drag-handle\b")
DISABLED_HANDLE = re.compile(r'class="teamshifts-drag-handle disabled"')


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
        return [ShiftLocation.objects.create(event=event, name=name, position=position) for position, name in enumerate(["Main Hall", "Foyer", "Garden"])]


def locations_page(client, event, query=""):
    url = reverse("plugins:teamshifts:locations", kwargs={"organizer": event.organizer.slug, "event": event.slug})
    response = client.get(f"{url}?{query}" if query else url)
    assert response.status_code == 200
    return response.content.decode()


def row_ids(content):
    return [int(pk) for pk in re.findall(r"<tr data-dnd-id='(\d+)'", content)]


@pytest.mark.django_db
def test_descending_position_order_is_shown_reversed_with_disabled_handles(orga_client, event, locations):
    content = locations_page(orga_client, event, "sort=-position")

    assert row_ids(content) == [location.pk for location in reversed(locations)]
    assert "data-teamshifts-sort-url" not in content
    assert not ENABLED_HANDLE.search(content)
    assert len(DISABLED_HANDLE.findall(content)) == len(locations)


@pytest.mark.django_db
def test_default_position_order_keeps_drag_sorting(orga_client, event, locations):
    content = locations_page(orga_client, event)

    assert row_ids(content) == [location.pk for location in locations]
    assert "data-teamshifts-sort-url" in content
    assert len(ENABLED_HANDLE.findall(content)) == len(locations)


@pytest.mark.django_db
def test_unknown_sort_value_falls_back_to_default_order_with_drag_sorting(orga_client, event, locations):
    content = locations_page(orga_client, event, "sort=unknown")

    assert row_ids(content) == [location.pk for location in locations]
    assert "data-teamshifts-sort-url" in content
    assert len(ENABLED_HANDLE.findall(content)) == len(locations)


def test_drag_sort_script_behaviour():
    """Runs the node:test suite for drag_sort.js: SortableJS setup, saving, keyboard sorting, failures."""
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is needed to run tests/js/drag_sort.test.mjs")

    result = subprocess.run([node, "--test", str(JS_TESTS)], capture_output=True, text=True, timeout=120)

    assert result.returncode == 0, result.stdout + result.stderr
