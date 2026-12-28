import json
from datetime import timedelta

import pytest
from django.urls import reverse
from django.utils.timezone import now
from django_scopes import scope, scopes_disabled
from eventyay.base.models import Team, User

from teamshifts.forms import CertificateSettingsForm
from teamshifts.models import (
    ApplicationStatus,
    CertificateMatchMode,
    CertificateSettings,
    Shift,
    ShiftAssignment,
    ShiftLocation,
    TeamMemberApplication,
)
from teamshifts.services.certificates import completed_shift_count, get_certificate_settings, member_qualifies


@pytest.fixture(autouse=True)
def site_url(settings):
    settings.SITE_URL = "https://testserver"


@pytest.fixture
def member(db):
    return User.objects.create_user(email="member@example.com", password="secret", fullname="Jane Member")


@pytest.fixture
def application(event, member):
    with scope(event=event):
        return TeamMemberApplication.objects.create(
            event=event,
            user=member,
            status=ApplicationStatus.ACCEPTED,
        )


@pytest.fixture
def settings_obj(event):
    with scope(event=event):
        return CertificateSettings.objects.create(event=event, require_arrived=True, require_min_shifts=False)


def _assign_shift(event, member, *, ended=False, name="Door"):
    location, _created = ShiftLocation.objects.get_or_create(event=event, name="Hall")
    shift = Shift.objects.create(
        event=event,
        name=name,
        location=location,
        start_time=now(),
        end_time=now() + timedelta(hours=2),
    )
    assignment = ShiftAssignment.objects.create(shift=shift, team_member=member)
    if ended:
        assignment.ended_at = now()
        assignment.save(update_fields=["ended_at"])
    return assignment


@pytest.mark.django_db
def test_arrived_only_qualifies(event, application, settings_obj):
    with scope(event=event):
        assert member_qualifies(application, settings_obj) is False
        application.arrived = True
        application.save(update_fields=["arrived"])
        assert member_qualifies(application, settings_obj) is True


@pytest.mark.django_db
def test_completed_shifts_require_ended_at(event, application, member, settings_obj):
    with scope(event=event):
        settings_obj.require_arrived = False
        settings_obj.require_min_shifts = True
        settings_obj.min_shifts = 1
        settings_obj.save()

        _assign_shift(event, member, ended=False, name="Door 1")
        assert completed_shift_count(application) == 0
        assert member_qualifies(application, settings_obj) is False

        _assign_shift(event, member, ended=True, name="Door 2")
        assert completed_shift_count(application) == 1
        assert member_qualifies(application, settings_obj) is True


@pytest.mark.django_db
def test_match_mode_any(event, application, member, settings_obj):
    with scope(event=event):
        settings_obj.require_arrived = True
        settings_obj.require_min_shifts = True
        settings_obj.min_shifts = 1
        settings_obj.match_mode = CertificateMatchMode.ANY
        settings_obj.save()

        application.arrived = True
        application.save(update_fields=["arrived"])
        assert member_qualifies(application, settings_obj) is True

        application.arrived = False
        application.save(update_fields=["arrived"])
        _assign_shift(event, member, ended=True)
        assert member_qualifies(application, settings_obj) is True


@pytest.mark.django_db
def test_match_mode_all_requires_both(event, application, member, settings_obj):
    with scope(event=event):
        settings_obj.require_arrived = True
        settings_obj.require_min_shifts = True
        settings_obj.min_shifts = 1
        settings_obj.match_mode = CertificateMatchMode.ALL
        settings_obj.save()

        application.arrived = True
        application.save(update_fields=["arrived"])
        assert member_qualifies(application, settings_obj) is False

        _assign_shift(event, member, ended=True)
        assert member_qualifies(application, settings_obj) is True


@pytest.mark.django_db
def test_form_requires_at_least_one_condition(event, settings_obj):
    with scope(event=event):
        form = CertificateSettingsForm(
            data={
                "min_shifts": "1",
                "match_mode": "all",
                "trigger": "auto",
            },
            instance=settings_obj,
        )
        assert form.is_valid() is False


def test_hex_to_rgba():
    from teamshifts.pdf import hex_to_rgba

    assert hex_to_rgba("#c0392b") == [192, 57, 43, 1]
    assert hex_to_rgba("#1B365D") == [27, 54, 93, 1]
    assert hex_to_rgba("#fff") == [255, 255, 255, 1]
    assert hex_to_rgba("00ff00") == [0, 255, 0, 1]
    assert hex_to_rgba("#fffzzz") is None
    assert hex_to_rgba("") is None
    assert hex_to_rgba(None) is None
    assert hex_to_rgba("invalid") is None


@pytest.mark.django_db
def test_preview_context_event_color(event):
    from teamshifts.pdf import preview_context

    with scope(event=event):
        event.primary_color = "#3498db"
        event.save(update_fields=["primary_color"])
        ctx = preview_context(event)
        assert ctx["_event_color"] == event.visible_primary_color

        event.primary_color = None
        event.save(update_fields=["primary_color"])
        ctx = preview_context(event)
        assert ctx["_event_color"] == event.visible_primary_color


@pytest.mark.django_db
def test_application_context_event_color(event, application):
    from teamshifts.services.certificates import application_context

    with scope(event=event):
        ctx = application_context(application)
        assert "_event_color" in ctx
        assert ctx["_event_color"] == event.visible_primary_color


def _by_text(objects, text):
    return next(o for o in objects if o.get("text") == text)


def _draw_textareas(renderer):
    from unittest.mock import MagicMock

    drawn_objects = []
    renderer._draw_textarea = MagicMock(side_effect=lambda c, op, order, o: drawn_objects.append(o))
    renderer._draw_imagearea = MagicMock()
    renderer._draw_poweredby = MagicMock()
    renderer.draw_page(MagicMock(), show_page=False)
    return drawn_objects


@pytest.mark.django_db
def test_certificate_renderer_applies_event_color_to_default_layout(event):
    from teamshifts.pdf import CertificateRenderer, default_layout, hex_to_rgba

    with scope(event=event, organizer=event.organizer):
        event_color = "#c0392b"
        renderer = CertificateRenderer(event, default_layout(), None, {"_event_color": event_color})
        drawn_objects = _draw_textareas(renderer)

        expected_color = hex_to_rgba(event_color)
        assert _by_text(drawn_objects, "Certificate of Appreciation")["color"] == expected_color
        assert _by_text(drawn_objects, "{member_name}")["color"] == expected_color
        # Non-title/member object retains its original color
        assert _by_text(drawn_objects, "presents this")["color"] == [107, 107, 107, 1]


@pytest.mark.django_db
def test_certificate_renderer_applies_event_color_to_member_name_field_without_color(event):
    from teamshifts.pdf import CertificateRenderer, hex_to_rgba

    with scope(event=event, organizer=event.organizer):
        layout = [
            {"type": "textarea", "content": "member_name"},
            {"type": "textarea", "content": "event_name"},
        ]
        renderer = CertificateRenderer(event, layout, None, {"_event_color": "#c0392b"})
        drawn_objects = _draw_textareas(renderer)

        assert drawn_objects[0]["color"] == hex_to_rgba("#c0392b")
        assert "color" not in drawn_objects[1]


@pytest.mark.django_db
def test_certificate_renderer_preserves_custom_color_and_does_not_mutate(event):
    from teamshifts.pdf import CertificateRenderer, default_layout, hex_to_rgba

    with scope(event=event, organizer=event.organizer):
        event_color = "#c0392b"
        layout = default_layout()

        custom_green = [0, 255, 0, 1]
        _by_text(layout, "Certificate of Appreciation")["color"] = list(custom_green)
        original_member_color = list(_by_text(layout, "{member_name}")["color"])

        renderer = CertificateRenderer(event, layout, None, {"_event_color": event_color})
        drawn_objects = _draw_textareas(renderer)

        # Custom title color is preserved; the default NAVY member name receives the event color
        assert _by_text(drawn_objects, "Certificate of Appreciation")["color"] == custom_green
        assert _by_text(drawn_objects, "{member_name}")["color"] == hex_to_rgba(event_color)
        assert _by_text(drawn_objects, "presents this")["color"] == [107, 107, 107, 1]

        # Input layout dicts must NOT have been mutated in place
        assert _by_text(layout, "Certificate of Appreciation")["color"] == custom_green
        assert _by_text(layout, "{member_name}")["color"] == original_member_color


@pytest.mark.django_db
def test_certificate_renderer_fills_placeholders_in_custom_text(event):
    from teamshifts.pdf import CertificateRenderer

    with scope(event=event, organizer=event.organizer):
        renderer = CertificateRenderer(event, [], None, {"member_name": "Jane Member", "event_name": "FOSSASIA Summit", "_event_color": "#c0392b"})

        def text(value):
            return renderer._get_text_content(None, None, {"type": "textarea", "content": "other", "text": value})

        assert text("Thank you, { member_name }, for helping at {event_name}!") == "Thank you, Jane Member, for helping at FOSSASIA Summit!"
        assert text("Plain text") == "Plain text"
        # Unknown and internal keys render empty, like ticket layouts
        assert text("[{unknown}][{_event_color}]") == "[][]"
        # Selected fields keep working for existing layouts
        assert renderer._get_text_content(None, None, {"type": "textarea", "content": "member_name"}) == "Jane Member"


@pytest.mark.django_db
def test_default_layout_renders_member_data(event, application):
    from teamshifts.pdf import CertificateRenderer, default_layout
    from teamshifts.services.certificates import application_context

    with scope(event=event, organizer=event.organizer):
        context = application_context(application)
        renderer = CertificateRenderer(event, default_layout(), None, context)
        texts = [renderer._get_text_content(None, None, o) for o in default_layout() if o["type"] == "textarea"]

        assert context["member_name"] in texts
        assert f"Date Issued: {context['issued_date']}" in texts
        assert not any("{" in t for t in texts)


@pytest.mark.django_db
def test_get_certificate_settings_keeps_edited_default_layout(event):
    from teamshifts.pdf import default_layout, layout_is_initial_overlay

    with scope(event=event):
        layout = default_layout()
        title = _by_text(layout, "Certificate of Appreciation")
        title["text"] = "Certificate of Excellence"
        title["bottom"] = "120.00"
        _by_text(layout, "{member_name}")["text"] = "Dear {member_name}"
        layout_json = json.dumps(layout)

        assert layout_is_initial_overlay(layout_json) is False

        settings = get_certificate_settings(event)
        settings.layout = layout_json
        settings.save(update_fields=["layout"])

        # Subsequent retrieval must NOT overwrite the organizer's edits with default_layout
        assert json.loads(get_certificate_settings(event).layout) == layout


@pytest.mark.django_db
def test_get_certificate_settings_upgrades_legacy_default_layout(event):
    from teamshifts.pdf import default_layout

    with scope(event=event):
        settings = get_certificate_settings(event)
        settings.layout = json.dumps(
            [
                {"type": "textarea", "content": "certificate_intro"},
                {"type": "textarea", "content": "certificate_title"},
                {"type": "textarea", "content": "other", "text": "to"},
                {"type": "textarea", "content": "member_name"},
                {"type": "textarea", "content": "certificate_body_line1"},
                {"type": "textarea", "content": "certificate_body_line2"},
                {"type": "textarea", "content": "issued_date"},
            ]
        )
        settings.save(update_fields=["layout"])

        assert json.loads(get_certificate_settings(event).layout) == default_layout()


def test_layout_is_initial_overlay_detects_legacy_body_lines():
    from teamshifts.pdf import layout_is_initial_overlay

    legacy_layout = json.dumps(
        [
            {"type": "textarea", "content": "certificate_intro"},
            {"type": "textarea", "content": "certificate_title"},
            {"type": "textarea", "content": "member_name"},
            {"type": "textarea", "content": "certificate_body_line1"},
            {"type": "textarea", "content": "certificate_body_line2"},
            {"type": "textarea", "content": "issued_date"},
        ]
    )
    assert layout_is_initial_overlay(legacy_layout) is True


def test_layout_is_initial_overlay_preserves_custom_member_name_color():
    from teamshifts.pdf import layout_is_initial_overlay

    legacy_layout = json.dumps(
        [
            {"type": "textarea", "content": "certificate_intro"},
            {"type": "textarea", "content": "certificate_title"},
            {"type": "textarea", "content": "member_name", "color": [255, 0, 0, 1]},
            {"type": "textarea", "content": "certificate_body_line1"},
            {"type": "textarea", "content": "certificate_body_line2"},
            {"type": "textarea", "content": "issued_date"},
        ]
    )
    assert layout_is_initial_overlay(legacy_layout) is False


def test_layout_is_initial_overlay_preserves_legacy_variant_with_custom_color():
    from teamshifts.pdf import layout_is_initial_overlay

    legacy_layout = json.dumps(
        [
            {"type": "textarea", "content": "certificate_intro"},
            {"type": "textarea", "content": "certificate_title", "color": [0, 128, 0, 1]},
            {"type": "textarea", "content": "member_name"},
            {"type": "textarea", "content": "certificate_body"},
            {"type": "textarea", "content": "issued_date"},
        ]
    )
    assert layout_is_initial_overlay(legacy_layout) is False


def test_default_layout():
    from teamshifts.pdf import NAVY, default_layout

    layout = default_layout()
    texts = [o for o in layout if o["type"] == "textarea"]
    # Every default text is editable custom text, so organizers can change it in place
    assert all(o["content"] == "other" and isinstance(o["text"], str) for o in texts)
    assert _by_text(layout, "Certificate of Appreciation")["color"] == NAVY
    assert _by_text(layout, "{member_name}")["color"] == NAVY


def test_editor_offers_only_data_fields():
    from teamshifts.pdf import editor_variables

    fields = editor_variables()
    assert "member_name" in fields and "issued_date" in fields
    for fixed_text_field in ("certificate_title", "certificate_intro", "certificate_body_line1", "certificate_body_line2"):
        assert fixed_text_field not in fields


def _fixed_text_migration():
    import importlib

    return importlib.import_module("teamshifts.migrations.0040_certificate_fixed_text_to_custom_text")


@pytest.mark.django_db
def test_migration_converts_fixed_text_fields_to_custom_text(event):
    from django.apps import apps

    from teamshifts.pdf import NAVY

    migration = _fixed_text_migration()
    styled_intro = {"type": "textarea", "content": "certificate_intro", "left": "12.00", "fontsize": "14.0", "color": [1, 2, 3, 1]}
    layout = [
        {"type": "imagearea", "content": "event_logo"},
        styled_intro,
        {"type": "textarea", "content": "certificate_title"},
        {"type": "textarea", "content": "member_name"},
        {"type": "textarea", "content": "certificate_body_line1"},
        {"type": "textarea", "content": "certificate_body_line2"},
        {"type": "textarea", "content": "issued_date"},
        {"type": "textarea", "content": "other", "text": "Thanks {member_name}"},
    ]
    with scopes_disabled():
        settings = CertificateSettings.objects.create(event=event, layout=json.dumps(layout))

    migration.fixed_text_to_custom_text(apps, None)
    settings.refresh_from_db()
    converted = json.loads(settings.layout)

    assert converted[0] == layout[0]
    # Position and styling are kept; only the content becomes editable text
    assert converted[1] == {**styled_intro, "content": "other", "text": "presents this"}
    assert converted[2] == {"type": "textarea", "content": "other", "text": "Certificate of Appreciation", "color": NAVY}
    assert converted[3] == layout[3]
    assert converted[4]["text"] == "For your dedication and outstanding contributions at"
    assert converted[5]["text"] == "the {event_name}, held from {event_date_from} to {event_date_to}, in {event_location}."
    assert converted[6] == {"type": "textarea", "content": "other", "text": "Date Issued: {issued_date}"}
    assert converted[7] == layout[7]

    migration.custom_text_to_fixed_text(apps, None)
    settings.refresh_from_db()
    reverted = json.loads(settings.layout)
    assert [o.get("content") for o in reverted] == [o.get("content") for o in layout]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "layout",
    [
        "not json",
        json.dumps({"type": "textarea"}),
        # Malformed objects must not stop the migration for every other event.
        json.dumps([{"type": "textarea", "content": ["certificate_title"], "text": ["presents this"]}, "not an object"]),
    ],
)
def test_migration_leaves_malformed_layouts_unchanged(event, layout):
    from django.apps import apps

    migration = _fixed_text_migration()
    with scopes_disabled():
        settings = CertificateSettings.objects.create(event=event, layout=layout)

    migration.fixed_text_to_custom_text(apps, None)
    migration.custom_text_to_fixed_text(apps, None)
    settings.refresh_from_db()
    assert settings.layout == layout


@pytest.mark.django_db
def test_migration_converts_a_layout_saved_while_it_runs(event, monkeypatch):
    from types import SimpleNamespace

    from django.apps import apps

    migration = _fixed_text_migration()
    with scopes_disabled():
        settings = CertificateSettings.objects.create(event=event, layout=json.dumps([{"type": "textarea", "content": "certificate_intro"}]))
    saved_meanwhile = [{"type": "textarea", "content": "certificate_intro", "color": [1, 2, 3, 1]}]
    saves = []

    def loads_with_one_concurrent_save(value):
        if not saves:
            with scopes_disabled():
                CertificateSettings.objects.filter(pk=settings.pk).update(layout=json.dumps(saved_meanwhile))
            saves.append(value)
        return json.loads(value)

    monkeypatch.setattr(migration, "json", SimpleNamespace(loads=loads_with_one_concurrent_save, dumps=json.dumps, JSONDecodeError=json.JSONDecodeError))
    migration.fixed_text_to_custom_text(apps, None)
    settings.refresh_from_db()
    assert json.loads(settings.layout) == [{"type": "textarea", "content": "other", "text": "presents this", "color": [1, 2, 3, 1]}]


def _legacy_body_layout(title_color=None):
    title = {"type": "textarea", "content": "certificate_title"}
    if title_color:
        title["color"] = title_color
    return [
        {"type": "imagearea", "content": "event_logo"},
        {"type": "textarea", "content": "certificate_intro"},
        title,
        {"type": "textarea", "content": "member_name"},
        {"type": "textarea", "content": "certificate_body"},
        {"type": "textarea", "content": "issued_date"},
    ]


@pytest.mark.django_db
def test_migration_leaves_the_legacy_body_layout_for_the_loader_to_replace(event):
    from django.apps import apps

    from teamshifts.pdf import default_layout

    with scopes_disabled():
        settings = CertificateSettings.objects.create(event=event, layout=json.dumps(_legacy_body_layout()))

    _fixed_text_migration().fixed_text_to_custom_text(apps, None)
    settings.refresh_from_db()
    assert json.loads(settings.layout) == _legacy_body_layout()

    with scope(event=event):
        assert json.loads(get_certificate_settings(event).layout) == default_layout()


@pytest.mark.django_db
def test_migration_converts_a_recolored_legacy_body_layout(event):
    from django.apps import apps

    green = [0, 128, 0, 1]
    with scopes_disabled():
        settings = CertificateSettings.objects.create(event=event, layout=json.dumps(_legacy_body_layout(title_color=green)))

    _fixed_text_migration().fixed_text_to_custom_text(apps, None)
    settings.refresh_from_db()
    contents = [obj.get("content") for obj in json.loads(settings.layout)]
    assert contents == ["event_logo", "other", "other", "member_name", "certificate_body", "other"]


@pytest.mark.django_db
def test_certificate_editor_view_get_current_layout(event, rf):
    from teamshifts.certificate_views import CertificateEditorView
    from teamshifts.pdf import NAVY

    with scope(event=event, organizer=event.organizer):
        event.settings.set("primary_color", "#e67e22")

        view = CertificateEditorView()
        request = rf.get("/")
        request.event = event
        request.organizer = event.organizer
        view.request = request

        # Unconfigured layout should return raw default layout (NAVY), not injected event color
        layout = view.get_current_layout()
        assert _by_text(layout, "Certificate of Appreciation")["color"] == NAVY
        assert _by_text(layout, "{member_name}")["color"] == NAVY

        # Custom configured layout should be respected
        custom_color = [100, 200, 50, 1]
        settings = view.certificate_settings
        import json

        settings.layout = json.dumps(
            [
                {
                    "type": "textarea",
                    "content": "certificate_title",
                    "color": custom_color,
                }
            ]
        )
        settings.save(update_fields=["layout"])

        custom_layout = view.get_current_layout()
        custom_title = next(o for o in custom_layout if o.get("content") == "certificate_title")
        assert custom_title["color"] == custom_color


def _editor_url(event):
    return reverse(
        "plugins:teamshifts:certificate_editor",
        kwargs={"organizer": event.organizer.slug, "event": event.slug},
    )


@pytest.mark.django_db
def test_certificate_editor_permission_coordinator_allowed(client, event):
    user = User.objects.create_user(email="coord@example.com", password="password")
    with scopes_disabled():
        team = Team.objects.create(
            organizer=event.organizer,
            name="Coordinators",
            all_events=True,
            teamshifts_role="coordinator",
            can_change_event_settings=False,
        )
        team.members.add(user)

    client.force_login(user)
    editor_url = _editor_url(event)

    response = client.get(editor_url)
    assert response.status_code == 200

    layout_data = json.dumps([{"type": "textarea", "content": "member_name"}])
    post_response = client.post(editor_url, {"data": layout_data})
    assert post_response.status_code == 200
    assert post_response.json()["status"] == "ok"

    cert_settings = get_certificate_settings(event)
    cert_settings.refresh_from_db()
    assert json.loads(cert_settings.layout) == [{"type": "textarea", "content": "member_name"}]


@pytest.mark.django_db
def test_certificate_editor_permission_lead_denied_even_with_event_settings(client, event):
    user = User.objects.create_user(email="lead@example.com", password="password")
    with scopes_disabled():
        team = Team.objects.create(
            organizer=event.organizer,
            name="Leads",
            all_events=True,
            teamshifts_role="lead",
            can_change_event_settings=True,
        )
        team.members.add(user)

    client.force_login(user)
    editor_url = _editor_url(event)

    response = client.get(editor_url)
    assert response.status_code == 403

    layout_data = json.dumps([{"type": "textarea", "content": "member_name"}])
    post_response = client.post(editor_url, {"data": layout_data})
    assert post_response.status_code == 403


@pytest.mark.django_db
def test_certificate_editor_permission_organizer_fallback_allowed(client, event):
    user = User.objects.create_user(email="orga@example.com", password="password")
    with scopes_disabled():
        team = Team.objects.create(
            organizer=event.organizer,
            name="Organizers",
            all_events=True,
            can_change_event_settings=True,
        )
        team.members.add(user)

    client.force_login(user)
    response = client.get(_editor_url(event))
    assert response.status_code == 200


@pytest.mark.django_db
def test_certificate_editor_permission_unauthenticated_or_unauthorized_denied(client, event):
    editor_url = _editor_url(event)

    # Anonymous user is redirected to login or denied
    response = client.get(editor_url)
    assert response.status_code in (302, 403)

    # Logged in user with no team permissions
    unauthorized = User.objects.create_user(email="unauth@example.com", password="password")
    client.force_login(unauthorized)
    response = client.get(editor_url)
    assert response.status_code in (403, 404)


@pytest.mark.django_db
def test_certificate_editor_stored_script_escaped(client, event):
    user = User.objects.create_user(email="coord_xss@example.com", password="password")
    with scopes_disabled():
        team = Team.objects.create(
            organizer=event.organizer,
            name="Coordinators",
            all_events=True,
            teamshifts_role="coordinator",
            can_change_event_settings=False,
        )
        team.members.add(user)
    client.force_login(user)
    editor_url = _editor_url(event)

    # Post layout with </script> payload
    xss_payload = json.dumps([{"type": "textarea", "content": "other", "text": "</script><script>alert(1)</script>"}])
    post_resp = client.post(editor_url, {"data": xss_payload})
    assert post_resp.status_code == 200

    # GET response must have < and > escaped in JSON
    get_resp = client.get(editor_url)
    content = get_resp.content.decode("utf-8")
    assert "</script><script>alert(1)</script>" not in content
    assert "\\u003c/script\\u003e" in content
