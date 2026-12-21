from datetime import timedelta

import pytest
from django.urls import reverse
from django_scopes import scope
from eventyay.base.models import Event, Team

from teamshifts.models import Shift, ShiftRoleAssignment, TeamRole


@pytest.fixture
def grid(client, event, user, settings):
    settings.SITE_URL = "https://testserver"
    with scope(event=event):
        mic = TeamRole.objects.create(event=event, name="Mic", is_restricted=True)
        allowed = TeamRole.objects.create(event=event, name="Setup")
        team = Team.objects.create(
            organizer=event.organizer,
            name="Leads",
            teamshifts_role="lead",
            all_events=True,
            all_teamshifts_roles=False,
            limit_teamshifts_roles=[allowed.pk],
        )
        team.members.add(user)
        client.force_login(user)
        shift = Shift.objects.create(event=event, name="Original", start_time=event.date_from, end_time=event.date_from + timedelta(hours=1))
        yield client, shift, mic, allowed


def shift_url(shift, create=False):
    kwargs = {"organizer": shift.event.organizer.slug, "event": shift.event.slug}
    if create:
        return reverse("plugins:teamshifts:api_shifts", kwargs=kwargs)
    return reverse("plugins:teamshifts:api_shift_detail", kwargs={**kwargs, "pk": shift.pk})


def test_create_restricted_role(grid):
    client, shift, mic, allowed = grid
    payload = {"start": shift.start_time.isoformat(), "end": shift.end_time.isoformat(), "roles": [{"id": allowed.pk}, {"id": mic.pk}]}
    response = client.post(shift_url(shift, create=True), payload, content_type="application/json")
    assert response.status_code == 400
    assert response.json() == {"detail": "You cannot add this role."}
    assert Shift.objects.count() == 1


@pytest.mark.parametrize("bulk", [True, False])
@pytest.mark.parametrize(
    "before,after,message",
    [
        (None, 1, "You cannot add this role."),
        (1, 2, "You cannot change the capacity of this role."),
        (1, None, "You cannot remove this role."),
    ],
)
def test_restricted_role_edit(grid, bulk, before, after, message):
    client, shift, mic, allowed = grid
    if before:
        ShiftRoleAssignment.objects.create(shift=shift, role=mic, capacity=before)
    if bulk:
        payload = {"roles": [{"id": allowed.pk}]}
        if after:
            payload["roles"].append({"id": mic.pk, "capacity": after})
    else:
        payload = {"role": mic.pk if after else None, "capacity": after}
    response = client.patch(shift_url(shift), {**payload, "title": "Changed"}, content_type="application/json")
    assert response.status_code == 400
    assert response.json() == {"detail": message}
    shift.refresh_from_db()
    assert shift.name == "Original"
    assert dict(shift.role_assignments.values_list("role_id", "capacity")) == ({mic.pk: before} if before else {})


def test_unchanged_restricted_role_allows_other_edits(grid):
    client, shift, mic, allowed = grid
    ShiftRoleAssignment.objects.create(shift=shift, role=mic, capacity=2)
    payload = {"title": "Changed", "roles": [{"id": mic.pk, "capacity": 2}, {"id": allowed.pk, "capacity": 3}]}
    response = client.patch(shift_url(shift), payload, content_type="application/json")
    assert response.status_code == 200
    shift.refresh_from_db()
    assert shift.name == "Changed"
    assert dict(shift.role_assignments.values_list("role_id", "capacity")) == {mic.pk: 2, allowed.pk: 3}


@pytest.mark.parametrize("bulk", [True, False])
def test_invalid_grid_role_id(grid, bulk):
    client, shift, _, _allowed = grid
    payload = {"roles": [{"id": "bad"}]} if bulk else {"role": "bad", "capacity": 1}
    response = client.patch(shift_url(shift), payload, content_type="application/json")
    assert response.status_code == 400
    assert not shift.role_assignments.exists()


def test_coordinator_can_create_and_edit_restricted_role(grid):
    client, shift, mic, _allowed = grid
    Team.objects.filter(organizer=shift.event.organizer, name="Leads").update(teamshifts_role="coordinator")
    payload = {"start": shift.start_time.isoformat(), "end": shift.end_time.isoformat(), "roles": [{"id": mic.pk}]}
    response = client.post(shift_url(shift, create=True), payload, content_type="application/json")
    assert response.status_code == 200
    created = Shift.objects.get(pk=response.json()["id"])
    assert created.role_assignments.get().role_id == mic.pk
    response = client.patch(shift_url(created), {"role": mic.pk, "capacity": 4}, content_type="application/json")
    assert response.status_code == 200
    assert created.role_assignments.get().capacity == 4
    response = client.patch(shift_url(created), {"roles": []}, content_type="application/json")
    assert response.status_code == 200
    assert not created.role_assignments.exists()


@pytest.mark.parametrize("create", [True, False])
def test_foreign_grid_role_rejected(grid, create):
    client, shift, mic, _allowed = grid
    other_event = Event.objects.create(organizer=shift.event.organizer, name="Other", slug="other-event", date_from=shift.start_time)
    with scope(event=other_event):
        foreign_role = TeamRole.objects.create(event=other_event, name=mic.name)
    payload = {"start": shift.start_time.isoformat(), "end": shift.end_time.isoformat(), "roles": [{"id": foreign_role.pk}]}
    send = client.post if create else client.patch
    response = send(shift_url(shift, create=create), payload, content_type="application/json")
    assert response.status_code == 400
    assert b"belong to this event" in response.content
    assert Shift.objects.count() == 1
    assert not shift.role_assignments.exists()
