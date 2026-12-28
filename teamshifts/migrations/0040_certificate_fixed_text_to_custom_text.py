import json

from django.db import migrations
from django_scopes import scopes_disabled

NAVY = [27, 54, 93, 1]

# Certificate fields that only ever printed fixed wording, and the editable text that replaces each one.
FIXED_TEXT_FIELDS = {
    "certificate_title": "Certificate of Appreciation",
    "certificate_intro": "presents this",
    "certificate_body_line1": "For your dedication and outstanding contributions at",
    "certificate_body_line2": "the {event_name}, held from {event_date_from} to {event_date_to}, in {event_location}.",
    # The field used to include this label; {issued_date} is now the plain date.
    "issued_date": "Date Issued: {issued_date}",
}
CUSTOM_TEXT_TO_FIELD = {text: field for field, text in FIXED_TEXT_FIELDS.items()}

LEGACY_BODY_LAYOUT_FIELDS = {"certificate_intro", "certificate_title", "member_name", "certificate_body", "issued_date"}

WRITE_ATTEMPTS = 3


def _to_custom_text(obj):
    content = obj.get("content")
    if obj.get("type") != "textarea" or not isinstance(content, str) or content not in FIXED_TEXT_FIELDS:
        return obj
    converted = {**obj, "content": "other", "text": FIXED_TEXT_FIELDS[content]}
    if content == "certificate_title" and not obj.get("color"):
        # Keep the event color tint, which applies to the default NAVY title.
        converted["color"] = NAVY
    return converted


def _to_field(obj):
    text = obj.get("text")
    if obj.get("type") != "textarea" or obj.get("content") != "other" or not isinstance(text, str) or text not in CUSTOM_TEXT_TO_FIELD:
        return obj
    return {**obj, "content": CUSTOM_TEXT_TO_FIELD[text]}


def _is_legacy_body_layout(layout):
    objects = [obj for obj in layout if isinstance(obj, dict)]
    if {obj.get("type") for obj in objects} - {"textarea", "poweredby", "imagearea"}:
        return False
    contents = {obj.get("content") for obj in objects if obj.get("type") == "textarea" and isinstance(obj.get("content"), str)}
    if contents - {"other"} != LEGACY_BODY_LAYOUT_FIELDS:
        return False
    for field in ("certificate_title", "member_name"):
        obj = next((obj for obj in objects if obj.get("content") == field), None)
        if obj and obj.get("color") and obj.get("color") != NAVY:
            return False
    return True


def _converted_layout(layout_json, convert, skip_legacy_body_layout):
    try:
        layout = json.loads(layout_json)
    except json.JSONDecodeError:
        return None
    if not isinstance(layout, list) or (skip_legacy_body_layout and _is_legacy_body_layout(layout)):
        return None
    converted = [convert(obj) if isinstance(obj, dict) else obj for obj in layout]
    return json.dumps(converted) if converted != layout else None


def _convert_layouts(apps, convert, skip_legacy_body_layout=False):
    CertificateSettings = apps.get_model("teamshifts", "CertificateSettings")
    with scopes_disabled():
        for pk in CertificateSettings.objects.exclude(layout="").values_list("pk", flat=True):
            for _attempt in range(WRITE_ATTEMPTS):
                layout_json = CertificateSettings.objects.filter(pk=pk).values_list("layout", flat=True).first()
                converted = _converted_layout(layout_json or "", convert, skip_legacy_body_layout)
                # Write only if the layout is unchanged since it was read, so a save made meanwhile is never overwritten.
                if converted is None or CertificateSettings.objects.filter(pk=pk, layout=layout_json).update(layout=converted):
                    break


def fixed_text_to_custom_text(apps, schema_editor):
    _convert_layouts(apps, _to_custom_text, skip_legacy_body_layout=True)


def custom_text_to_fixed_text(apps, schema_editor):
    _convert_layouts(apps, _to_field)


class Migration(migrations.Migration):
    dependencies = [
        ("teamshifts", "0039_update_stock_email_templates_terminology"),
    ]

    operations = [
        migrations.RunPython(fixed_text_to_custom_text, custom_text_to_fixed_text),
    ]
