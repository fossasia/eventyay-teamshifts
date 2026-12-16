import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Count
from django.forms import inlineformset_factory
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape as html_escape, format_html
from django.utils.translation import gettext_lazy as _, ngettext
from django_countries import countries
from django_scopes import scope, scopes_disabled
from django_scopes.forms import SafeModelChoiceField
from eventyay.base.forms import I18nInlineFormSet
from eventyay.base.forms.questions import WrappedPhoneNumberPrefixWidget, guess_country
from eventyay.base.models import Event, User
from eventyay.common.forms.widgets import I18nEmailEditorWidget, RichTextWidget
from eventyay.control.forms import SplitDateTimeField, SplitDateTimePickerWidget
from eventyay.control.forms.widgets import Select2Multiple
from i18nfield.forms import I18nFormField, I18nModelForm, I18nTextInput
from phonenumber_field.formfields import PhoneNumberField
from phonenumber_field.phonenumber import to_python as to_phone_number
from phonenumbers.data import _COUNTRY_CODE_TO_REGION_CODE

from .models import (
    CFM_BUILTIN_FIELD_KEYS,
    ApplicationStatus,
    AskChoices,
    CallForTeamMembers,
    CertificateMatchMode,
    CertificateSettings,
    CertificateTrigger,
    EmailTemplateRoles,
    QuestionVariant,
    RecipientGroup,
    ShiftLocation,
    TeamApplicationQuestion,
    TeamApplicationQuestionOption,
    TeamRole,
    TeamShiftsEmailQueue,
    VolunteerVoucherSettings,
    normalize_field_order,
)


def get_tz_help(event):
    return _("Times are in the event timezone: %(tz)s.") % {"tz": event.timezone}


def get_event_local_now(event):
    return timezone.localtime(timezone.now(), ZoneInfo(event.timezone))


def format_datetime_local(dt):
    return f"{dt:%Y-%m-%dT%H:%M}"


EMAIL_PLACEHOLDERS = ["full_name", "event_name", "role_name", "event_dates", "event_location", "shift_schedule_url"]


def plain_text_to_html(text: str) -> str:
    if not text:
        return text
    if text.lstrip().startswith("<") or "data-variable=" in text:
        return text
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    paragraphs = re.split(r"\n{2,}", text)
    parts = []
    for para in paragraphs:
        stripped = para.strip()
        if stripped:
            inner = html_escape(stripped).replace("\n", "<br>")
            parts.append(f"<p>{inner}</p>")
    return "".join(parts) if parts else text


class _HtmlNormalizingEmailWidget(I18nEmailEditorWidget):
    def decompress(self, value):
        values = super().decompress(value)
        return [plain_text_to_html(v) if v else v for v in values]


class CallForTeamMembersSettingsForm(forms.ModelForm):
    class Meta:
        model = CallForTeamMembers
        fields = (
            "title",
            "active",
            "show_on_menu",
            "cfm_private",
            "deadline",
            "description",
        )
        field_classes = {
            "deadline": SplitDateTimeField,
        }
        widgets = {
            "deadline": SplitDateTimePickerWidget(),
            "title": forms.TextInput(attrs={"class": "form-control"}),
        }
        help_texts = {}

    def __init__(self, *args, locales=None, **kwargs):
        self._event = kwargs.pop("event", None)
        super().__init__(*args, **kwargs)
        if locales:
            field = self.fields["description"]
            field.widget = I18nEmailEditorWidget(
                locales=locales,
                field=field,
                attrs={"data-tiptap-profile": "richtext"},
            )
            field.widget.enabled_locales = locales
            fields_by_locale = {f.locale: f for f in field.fields}
            field.locales = list(locales)
            field.fields = [fields_by_locale[loc] for loc in locales if loc in fields_by_locale]
        if self._event:
            self.fields["deadline"].help_text = get_tz_help(self._event)
            if not self.initial.get("deadline"):
                self.initial["deadline"] = get_event_local_now(self._event)


class CallForTeamMembersApplicationSettingsForm(forms.ModelForm):
    class Meta:
        model = CallForTeamMembers
        fields = (
            "ask_full_name",
            "ask_phone",
            "ask_availability",
        )


class TeamRoleForm(forms.ModelForm):
    class Meta:
        model = TeamRole
        fields = ("name", "description", "is_restricted")
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "description": RichTextWidget(attrs={"class": "form-control", "rows": 3}),
        }

    def clean(self):
        cleaned_data = super().clean()
        name = cleaned_data.get("name")
        if name and self.instance and hasattr(self.instance, "event_id") and self.instance.event_id:
            qs = TeamRole.objects.filter(event_id=self.instance.event_id, name=name)
            if self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                self.add_error("name", _("A role with this name already exists for this event."))
        return cleaned_data


class TeamApplicationQuestionOptionForm(I18nModelForm):
    class Meta:
        model = TeamApplicationQuestionOption
        localized_fields = "__all__"
        fields = ["answer"]


class TeamApplicationQuestionOptionFormSet(I18nInlineFormSet):
    def __init__(self, *args, variant=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.variant = variant

    def clean(self):
        cleaned_data = super().clean()
        if self.variant not in (
            QuestionVariant.CHOICES,
            QuestionVariant.CHOICES_DROPDOWN,
            QuestionVariant.MULTIPLE,
        ):
            return cleaned_data

        option_count = sum(1 for form in self.forms if not self._should_delete_form(form) and form.cleaned_data.get("answer"))

        if option_count < 2:
            raise forms.ValidationError(_("Please provide at least 2 options."))

        return cleaned_data


TeamApplicationQuestionOptionFormSet = inlineformset_factory(
    TeamApplicationQuestion,
    TeamApplicationQuestionOption,
    form=TeamApplicationQuestionOptionForm,
    formset=TeamApplicationQuestionOptionFormSet,
    can_order=True,
    can_delete=True,
    extra=0,
)


class TeamApplicationQuestionForm(forms.ModelForm):
    class Meta:
        model = TeamApplicationQuestion
        fields = ("question", "help_text", "variant", "required", "active")
        widgets = {
            "variant": forms.Select(attrs={"class": "form-control"}),
        }

    def __init__(self, *args, event=None, locales=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._event = event
        if locales:
            for field_name in ("question", "help_text"):
                self.fields[field_name].widget.enabled_locales = locales

    def save(self, commit=True):
        instance = super().save(commit=False)
        if self._event is not None:
            instance.event = self._event
        if commit:
            instance.save()
        return instance


# WrappedPhoneNumberPrefixWidget submits "<prefix>.<number>", e.g. "+49.30 1234567" or ".030 1234567".
PREFIX_WIDGET_VALUE = re.compile(r"(\+\d+)?\.(.*)", re.DOTALL)


class ApplicationPhoneNumberField(PhoneNumberField):
    """PhoneNumberField that can display phone numbers saved before validation was added.

    Validation follows the ``phonenumbers`` rules for the selected country, not a fixed digit count.
    Older applications may hold free-text values such as ``555.123.4567``, which the prefix widget would
    otherwise split on every ``.`` and partially drop. Valid legacy numbers are split into prefix and number;
    anything else is shown unchanged in the number input so it can be corrected instead of silently lost.
    """

    def prepare_value(self, value):
        if not isinstance(value, str) or not value:
            return value
        if match := PREFIX_WIDGET_VALUE.fullmatch(value):
            return [match[1], match[2]]
        phone_number = to_phone_number(value)
        # The prefix widget has no extension input, so keep numbers with an extension as typed.
        if phone_number.is_valid() and not phone_number.extension:
            return phone_number
        return [None, value]


def build_phone_field(event, **kwargs) -> ApplicationPhoneNumberField:
    # Same country-prefix select + number input as ticket, talk and exhibition phone questions.
    initial = None
    if event is not None:
        country = str(guess_country(event) or "")
        for prefix, regions in _COUNTRY_CODE_TO_REGION_CODE.items():
            if country in regions:
                initial = f"+{prefix}."
                break
    return ApplicationPhoneNumberField(initial=initial, widget=WrappedPhoneNumberPrefixWidget(), **kwargs)


class TeamMemberApplicationForm(forms.Form):
    QUESTION_FIELD_PREFIX = "question_"

    def __init__(self, *args, event=None, user=None, cfm=None, organizer_mode=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._event = event
        self._questions: list[TeamApplicationQuestion] = []
        self._field_order_keys: list = []
        self._organizer_mode = organizer_mode

        if user is not None:
            self._user = user
        else:
            self._user = None

        if event is None:
            return

        with scopes_disabled():
            self._questions = list(TeamApplicationQuestion.objects.filter(event=event, active=True).prefetch_related("option_records").order_by("pk"))

        question_map: dict[int, TeamApplicationQuestion] = {q.pk: q for q in self._questions}

        if cfm is not None:
            raw_order = normalize_field_order(list(cfm.field_order))
        else:
            raw_order = list(CFM_BUILTIN_FIELD_KEYS)

        raw_order = [int(i) if isinstance(i, str) and i.isdigit() else i for i in raw_order]
        present_question_pks = {i for i in raw_order if isinstance(i, int)}
        for q in self._questions:
            if q.pk not in present_question_pks:
                raw_order.append(q.pk)

        # Organizers must always be able to enter email (and usually a name) when adding a member.
        if organizer_mode:
            if "email" not in raw_order:
                raw_order.insert(0, "email")
            if "full_name" not in {i for i in raw_order if isinstance(i, str)}:
                email_idx = raw_order.index("email") if "email" in raw_order else 0
                raw_order.insert(email_idx, "full_name")

        for item in raw_order:
            if isinstance(item, str):
                ask_state = cfm.get_ask_state(item) if cfm else AskChoices.OPTIONAL
                if item == "email" and organizer_mode:
                    ask_state = AskChoices.REQUIRED
                elif item == "full_name" and organizer_mode and ask_state == AskChoices.DO_NOT_ASK:
                    ask_state = AskChoices.OPTIONAL
                if ask_state == AskChoices.DO_NOT_ASK:
                    continue
                required = ask_state == AskChoices.REQUIRED
                self._field_order_keys.append(item)

                if item == "full_name":
                    field = forms.CharField(
                        label=_("Full name"),
                        required=required,
                        widget=forms.TextInput(attrs={"class": "form-control"}),
                    )
                    if user is not None:
                        field.initial = user.fullname or ""
                    self.fields["full_name"] = field
                elif item == "email":
                    if organizer_mode:
                        field = forms.EmailField(
                            label=_("Email address"),
                            required=True,
                            widget=forms.EmailInput(attrs={"class": "form-control"}),
                            help_text=_("If no account exists for this email, one will be created."),
                        )
                    else:
                        field = forms.EmailField(
                            label=_("Email address"),
                            required=True,
                            widget=forms.EmailInput(attrs={"class": "form-control", "readonly": True}),
                            help_text=_("To change your email address, visit your account settings."),
                        )
                    if user is not None:
                        field.initial = user.email
                    self.fields["email"] = field
                elif item == "phone":
                    field = build_phone_field(
                        event,
                        label=_("Phone / Mobile"),
                        required=required,
                        help_text=_("Optional. We may use this to contact you regarding your shift."),
                    )
                    self.fields["phone"] = field
                elif item == "availability":
                    field = forms.CharField(
                        label=_("Availability notes"),
                        required=required,
                        help_text=_("Which days/hours can you commit to?"),
                        widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}),
                    )
                    self.fields["availability_notes"] = field
            else:
                pk = int(item)
                question = question_map.get(pk)
                if question is None:
                    continue
                self._field_order_keys.append(item)
                field = self._build_field_for_question(question)
                field.widget.attrs["data-question-field"] = "1"
                field.widget.attrs["data_question_field"] = "1"
                self.fields[self._field_name_for(question)] = field

    @staticmethod
    def _field_name_for(question: TeamApplicationQuestion) -> str:
        return f"{TeamMemberApplicationForm.QUESTION_FIELD_PREFIX}{question.pk}"

    @staticmethod
    def _build_field_for_question(question: TeamApplicationQuestion) -> forms.Field:
        label = str(question.question)
        help_text = str(question.help_text) if question.help_text else ""
        required = bool(question.required)
        variant = question.variant
        common: dict = {"label": label, "help_text": help_text, "required": required}

        if variant == QuestionVariant.STRING:
            return forms.CharField(widget=forms.TextInput(attrs={"class": "form-control"}), **common)
        if variant == QuestionVariant.TEXT:
            return forms.CharField(widget=forms.Textarea(attrs={"class": "form-control", "rows": 4}), **common)
        if variant == QuestionVariant.NUMBER:
            return forms.DecimalField(widget=forms.NumberInput(attrs={"class": "form-control"}), **common)
        if variant == QuestionVariant.URL:
            return forms.URLField(widget=forms.URLInput(attrs={"class": "form-control"}), **common)
        if variant == QuestionVariant.DATE:
            return forms.DateField(widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}), **common)
        if variant == QuestionVariant.DATETIME:
            return forms.DateTimeField(widget=forms.DateTimeInput(attrs={"class": "form-control datetimepicker"}), **common)
        if variant == QuestionVariant.PHONE:
            return build_phone_field(question.event, **common)
        if variant == QuestionVariant.COUNTRY:
            return forms.ChoiceField(
                choices=[("", _("— Select country —"))] + list(countries),
                widget=forms.Select(attrs={"class": "form-control"}),
                **common,
            )
        if variant == QuestionVariant.BOOLEAN:
            if required:
                return forms.BooleanField(**common)
            return forms.TypedChoiceField(
                choices=[("", _("—")), ("true", _("Yes")), ("false", _("No"))],
                coerce=lambda v: True if v == "true" else (False if v == "false" else None),
                empty_value=None,
                widget=forms.Select(attrs={"class": "form-control"}),
                **common,
            )
        options = [(opt, opt) for opt in question.get_options()]
        if variant == QuestionVariant.CHOICES:
            return forms.ChoiceField(
                choices=([("", _("— Select —"))] if not required else []) + options,
                widget=forms.RadioSelect,
                **common,
            )
        if variant == QuestionVariant.CHOICES_DROPDOWN:
            return forms.ChoiceField(
                choices=([("", _("— Select —"))] if not required else []) + options,
                widget=forms.Select(attrs={"class": "form-control"}),
                **common,
            )
        if variant == QuestionVariant.MULTIPLE:
            return forms.MultipleChoiceField(choices=options, widget=forms.CheckboxSelectMultiple, **common)
        return forms.CharField(widget=forms.TextInput(attrs={"class": "form-control"}), **common)

    def visible_questions(self) -> list[tuple[TeamApplicationQuestion, forms.BoundField]]:
        return [(q, self[self._field_name_for(q)]) for q in self._questions]

    def render_items(self):
        """Yield {field, is_question, role_id} for the template so it can wrap
        role-scoped custom question fields without needing dashed-attr lookup."""
        for name in self.fields:
            if name.startswith(self.QUESTION_FIELD_PREFIX):
                try:
                    int(name[len(self.QUESTION_FIELD_PREFIX) :])
                except ValueError:
                    continue
                yield {"field": self[name], "is_question": True, "role_id": ""}
            else:
                yield {"field": self[name], "is_question": False, "role_id": ""}

    def clean(self):
        cleaned = super().clean()
        for question in self._questions:
            if not question.required:
                continue
            value = cleaned.get(self._field_name_for(question))
            if question.variant == QuestionVariant.BOOLEAN:
                if value is not True:
                    self.add_error(self._field_name_for(question), _("This field is required."))
            elif value in (None, "", [], (), {}):
                self.add_error(self._field_name_for(question), _("This field is required."))
        return cleaned

    def get_question_answers(self) -> list[tuple[TeamApplicationQuestion, str]]:
        return [(q, self._serialize_answer(q, self.cleaned_data.get(self._field_name_for(q)))) for q in self._questions]

    @staticmethod
    def _serialize_answer(question: TeamApplicationQuestion, value) -> str:
        if value is None or value == "":
            return ""
        variant = question.variant
        if variant == QuestionVariant.BOOLEAN:
            return "true" if value is True else ("false" if value is False else "")
        if variant == QuestionVariant.MULTIPLE:
            return "\n".join(value) if isinstance(value, (list, tuple)) else str(value)
        if variant == QuestionVariant.DATE:
            return f"{value:%Y-%m-%d}"
        if variant == QuestionVariant.DATETIME:
            return f"{value:%Y-%m-%d %H:%M}"
        return str(value)


def render_answer_for_review(question: TeamApplicationQuestion, answer_text: str) -> str:
    if not answer_text:
        return ""
    if question.variant == QuestionVariant.BOOLEAN:
        return _("Yes") if answer_text == "true" else _("No")
    if question.variant == QuestionVariant.MULTIPLE:
        return ", ".join(line for line in answer_text.splitlines() if line)
    return answer_text


class EmailTemplateForm(forms.ModelForm):
    class Meta:
        from .models import TeamShiftsEmailTemplate

        model = TeamShiftsEmailTemplate
        fields = ("subject", "body", "send_automatically")
        labels = {
            "subject": _("Subject"),
            "body": _("Body"),
            "send_automatically": _("Send this reminder automatically"),
        }
        help_texts = {
            "send_automatically": _("Sent to each team member about 24 hours before their first shift of the day."),
        }

    def __init__(self, *args, locales=None, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.role != EmailTemplateRoles.SHIFT_REMINDER:
            del self.fields["send_automatically"]
        self.fields["subject"].required = False
        self.fields["body"].required = False
        if locales:
            self.fields["subject"].widget = I18nTextInput(locales=locales, field=self.fields["subject"])
            self.fields["body"].widget = _HtmlNormalizingEmailWidget(
                locales=locales,
                field=self.fields["body"],
                placeholders=EMAIL_PLACEHOLDERS,
            )
            for field_name in ("subject", "body"):
                self.fields[field_name].widget.enabled_locales = locales


class CustomEmailTemplateForm(forms.ModelForm):
    class Meta:
        from .models import TeamShiftsCustomEmailTemplate

        model = TeamShiftsCustomEmailTemplate
        fields = ("name", "subject", "body")
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control"}),
        }

    def __init__(self, *args, locales=None, **kwargs):
        super().__init__(*args, **kwargs)
        if locales:
            self.fields["subject"].widget = I18nTextInput(locales=locales, field=self.fields["subject"])
            self.fields["body"].widget = _HtmlNormalizingEmailWidget(
                locales=locales,
                field=self.fields["body"],
                placeholders=EMAIL_PLACEHOLDERS,
            )
            for field_name in ("subject", "body"):
                self.fields[field_name].widget.enabled_locales = locales


def volunteer_choice_label(user, show_email):
    name = (user.fullname or "").strip()
    email = (user.email or "").strip()
    if show_email:
        return f"{name} ({email})" if name and email else name or email
    return name or _("Volunteer #%(pk)s") % {"pk": user.pk}


def valid_user_pk(value):
    """Return the value as a user pk, or None if it is not a number the database could hold."""
    pk_field = User._meta.pk
    try:
        pk = pk_field.to_python(value)
        pk_field.run_validators(pk)
    except ValidationError:
        return None
    return pk


class VolunteerChoiceField(forms.ModelMultipleChoiceField):
    def __init__(self, *args, show_email=False, **kwargs):
        self.show_email = show_email
        super().__init__(*args, **kwargs)

    def label_from_instance(self, obj):
        return volunteer_choice_label(obj, self.show_email)


class VolunteerSelect2Multiple(Select2Multiple):
    def options(self, name, value, attrs=None):
        return super().options(name, [pk for pk in map(valid_user_pk, value or ()) if pk is not None], attrs)


class EmailComposeForm(forms.Form):
    def __init__(self, *args, event=None, draft_save=False, show_emails=False, require_people=False, **kwargs):
        super().__init__(*args, **kwargs)
        self._event = event
        locales = list(event.settings.get("locales") or [event.settings.locale])

        self.fields["subject"] = I18nFormField(
            label=_("Subject"),
            widget=I18nTextInput,
            required=not draft_save,
            locales=locales,
        )
        self.fields["message"] = I18nFormField(
            label=_("Message"),
            widget=_HtmlNormalizingEmailWidget,
            required=not draft_save,
            locales=locales,
            widget_kwargs={
                "attrs": {"rows": 10},
                "placeholders": EMAIL_PLACEHOLDERS,
            },
        )

        with scope(event=event):
            vouchers_enabled = VolunteerVoucherSettings.objects.filter(event=event, enabled=True).exclude(voucher_tag="").exists()
            # A draft or copy keeps its voucher group even if vouchers were disabled since, instead of silently showing "Everyone".
            groups = [RecipientGroup.WITHOUT_SHIFTS]
            if vouchers_enabled or self.initial.get("status") == RecipientGroup.VOUCHER_NOT_USED:
                groups.append(RecipientGroup.VOUCHER_NOT_USED)
            group_labels = {
                RecipientGroup.WITHOUT_SHIFTS: _("Accepted – without shifts"),
                RecipientGroup.VOUCHER_NOT_USED: _("Accepted – voucher not used"),
            }
            group_choices = [(group, f"{group_labels[group]} ({group.applications(event).count()})") for group in groups]

        self.fields["status"] = forms.ChoiceField(
            choices=[
                ("", _("Everyone (all statuses)")),
                (ApplicationStatus.ACCEPTED, ApplicationStatus.ACCEPTED.label),
                *group_choices,
                (ApplicationStatus.PENDING, ApplicationStatus.PENDING.label),
                (ApplicationStatus.REJECTED, ApplicationStatus.REJECTED.label),
            ],
            required=False,
            initial=ApplicationStatus.ACCEPTED,
            label=_("Send to"),
            help_text=(
                _('The "without shifts" and "voucher not used" groups are checked again when a scheduled or outbox email is sent.')
                if RecipientGroup.VOUCHER_NOT_USED in groups
                else _('The "without shifts" group is checked again when a scheduled or outbox email is sent.')
            ),
            widget=forms.Select(attrs={"class": "form-control select2-static"}),
        )

        self.fields["individual_volunteers"] = VolunteerChoiceField(
            queryset=User.objects.filter(team_member_applications__event=event),
            required=require_people,
            show_email=show_emails,
            label=_("Send to specific people"),
            help_text=_("Optional. When people are selected here, only they receive the email and the selection above is ignored."),
            widget=VolunteerSelect2Multiple(
                attrs={
                    "data-model-select2": "generic",
                    "data-select2-url": reverse(
                        "plugins:teamshifts:compose_volunteers_select2",
                        kwargs={"organizer": event.organizer.slug, "event": event.slug},
                    ),
                    "data-placeholder": _("Search by name or email") if show_emails else _("Search by name"),
                    "data-compose-volunteers": "1",
                }
            ),
        )

        self.fields["send_after"] = forms.DateTimeField(
            required=False,
            label=_("Schedule for later"),
            help_text=_("Leave empty to send immediately. Otherwise the message stays in the outbox until the scheduled time.")
            + (f" {get_tz_help(self._event)}" if self._event else ""),
            widget=forms.DateTimeInput(
                attrs={
                    "class": "form-control",
                    "type": "datetime-local",
                    **({"data-schedule-datetime": "1", "data-event-timezone": self._event.timezone} if self._event else {}),
                },
                format="%Y-%m-%dT%H:%M",
            ),
            input_formats=["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"],
        )


class EmailQueueEditForm(forms.ModelForm):
    class Meta:
        model = TeamShiftsEmailQueue
        fields = ("subject", "message", "send_after")
        widgets = {
            "send_after": forms.DateTimeInput(
                attrs={"class": "form-control", "type": "datetime-local"},
                format="%Y-%m-%dT%H:%M",
            ),
        }
        help_texts = {}

    def __init__(self, *args, event=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._event = event
        if event is not None:
            locales = list(event.settings.get("locales") or [event.settings.locale])
            self.fields["message"].widget = _HtmlNormalizingEmailWidget(
                locales=locales,
                field=self.fields["message"],
                placeholders=EMAIL_PLACEHOLDERS,
            )
            for field_name in ("subject", "message"):
                self.fields[field_name].widget.enabled_locales = locales
            self.fields["send_after"].help_text = get_tz_help(event)
            self.fields["send_after"].widget.attrs.update(
                {
                    "data-schedule-datetime": "1",
                    "data-event-timezone": event.timezone,
                }
            )
        self.fields["send_after"].input_formats = [
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d %H:%M",
        ]


__all__ = [
    "CallForTeamMembersSettingsForm",
    "CallForTeamMembersApplicationSettingsForm",
    "TeamRoleForm",
    "TeamApplicationQuestionForm",
    "TeamMemberApplicationForm",
    "EmailTemplateForm",
    "EmailComposeForm",
    "EmailQueueEditForm",
    "render_answer_for_review",
    "ShiftLocationForm",
    "ShiftForm",
    "ShiftRoleAssignmentForm",
    "BaseShiftRoleFormSet",
    "CertificateSettingsForm",
]


class ShiftLocationForm(forms.ModelForm):
    class Meta:
        model = ShiftLocation
        fields = ("name", "description")
        widgets = {
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "description": RichTextWidget(attrs={"class": "form-control", "rows": 3}),
        }

    def clean(self):
        cleaned_data = super().clean()
        name = cleaned_data.get("name")
        if name and self.instance and hasattr(self.instance, "event_id") and self.instance.event_id:
            qs = ShiftLocation.objects.filter(event_id=self.instance.event_id, name=name)
            if self.instance.pk:
                qs = qs.exclude(pk=self.instance.pk)
            if qs.exists():
                self.add_error("name", _("A location with this name already exists for this event."))
        return cleaned_data


MAX_SHIFTS_PER_ACTION = 50
MIN_FINAL_SHIFT_MINUTES = 15


def overfilled_role_errors(shift, capacities):
    """Return {role_id: message} for roles whose capacity would drop below the team members assigned to them.

    ``capacities`` maps role IDs to the capacity they are about to get on ``shift``. A capacity that is not
    lowered is accepted, so a shift that is already overfilled can still be edited.
    """
    new_capacities = {}
    for role_id, capacity in capacities.items():
        try:
            new_capacities[int(role_id)] = int(capacity)
        except (TypeError, ValueError):
            continue
    if not shift.pk or not new_capacities:
        return {}
    saved_capacities = dict(shift.role_assignments.filter(role_id__in=new_capacities).values_list("role_id", "capacity"))
    assigned_counts = shift.assignments.filter(role_id__in=new_capacities).order_by().values("role_id", "role__name").annotate(assigned=Count("id"))
    errors = {}
    for row in assigned_counts:
        role_id = row["role_id"]
        capacity = new_capacities[role_id]
        saved_capacity = saved_capacities.get(role_id)
        if row["assigned"] > capacity and (saved_capacity is None or capacity < saved_capacity):
            errors[role_id] = ngettext(
                "%(count)d team member is assigned to %(role)s. Unassign team members before lowering its capacity to %(capacity)d.",
                "%(count)d team members are assigned to %(role)s. Unassign team members before lowering its capacity to %(capacity)d.",
                row["assigned"],
            ) % {"count": row["assigned"], "role": row["role__name"], "capacity": capacity}
    return errors


def merges_into_previous_shift(remainder):
    """Return True if the time left over after the last full shift should extend that shift.

    ``remainder`` is a timedelta shorter than one shift. A leftover under
    ``MIN_FINAL_SHIFT_MINUTES`` is too short to staff on its own, so it is
    added to the previous shift instead.
    """
    return remainder < timedelta(minutes=MIN_FINAL_SHIFT_MINUTES)


def split_shift_range(start_time, end_time, shift_length_minutes):
    """Split a time range into consecutive shifts of the given length.

    If time is left over after the last full-length shift, it becomes one final
    shorter shift that ends exactly at ``end_time``, unless
    ``merges_into_previous_shift()`` says it should extend the previous shift.
    """
    length = timedelta(minutes=shift_length_minutes)
    slots = []
    curr_start = start_time
    while curr_start < end_time:
        curr_end = min(curr_start + length, end_time)
        slots.append((curr_start, curr_end))
        curr_start = curr_end
    if len(slots) > 1:
        remainder = slots[-1][1] - slots[-1][0]
        if remainder < length and merges_into_previous_shift(remainder):
            slots.pop()
            slots[-1] = (slots[-1][0], end_time)
    return slots


def count_shifts(start_time, end_time, shift_length_minutes):
    """Return how many shifts ``split_shift_range()`` creates, without building them."""
    length = timedelta(minutes=shift_length_minutes)
    full_shifts, remainder = divmod(end_time - start_time, length)
    if remainder and (full_shifts == 0 or not merges_into_previous_shift(remainder)):
        full_shifts += 1
    return full_shifts


class ShiftForm(forms.ModelForm):
    mode = forms.ChoiceField(
        choices=[("single", _("Single shift")), ("repeating", _("Repeating shifts"))],
        initial="single",
        widget=forms.RadioSelect,
    )
    shift_length_minutes = forms.IntegerField(
        required=False,
        min_value=1,
        label=_("Length (minutes)"),
        widget=forms.NumberInput(attrs={"class": "form-control", "min": "1"}),
    )

    class Meta:
        from .models import Shift

        model = Shift
        fields = ("name", "location", "start_time", "end_time", "description")
        field_classes = {
            "location": SafeModelChoiceField,
        }
        widgets = {
            "start_time": forms.DateTimeInput(attrs={"type": "datetime-local", "class": "form-control"}, format="%Y-%m-%dT%H:%M"),
            "end_time": forms.DateTimeInput(attrs={"type": "datetime-local", "class": "form-control"}, format="%Y-%m-%dT%H:%M"),
            "name": forms.TextInput(attrs={"class": "form-control"}),
            "location": forms.Select(attrs={"class": "form-control"}),
            "description": RichTextWidget(attrs={"class": "form-control", "rows": 3}),
        }
        help_texts = {}

    def __init__(self, *args, event=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["location"].required = True
        self.fields["start_time"].input_formats = ["%Y-%m-%dT%H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"]
        self.fields["end_time"].input_formats = self.fields["start_time"].input_formats
        if event is not None:
            self.fields["start_time"].help_text = get_tz_help(event)
            self.fields["end_time"].help_text = get_tz_help(event)
            from django_scopes import scopes_disabled

            from .models import ShiftLocation

            if not self.instance.pk:
                now_local = format_datetime_local(get_event_local_now(event))
                if not self.initial.get("start_time"):
                    self.initial["start_time"] = now_local
                if not self.initial.get("end_time"):
                    self.initial["end_time"] = now_local

            with scopes_disabled():
                self.fields["location"].queryset = (
                    ShiftLocation.objects.filter(event=event)
                    .select_related("linked_room")
                    .exclude(linked_room__deleted=True)
                    .exclude(linked_room__is_unscheduled=True)
                )

    def clean(self):
        cleaned_data = super().clean()
        start_time = cleaned_data.get("start_time")
        end_time = cleaned_data.get("end_time")

        if start_time and end_time and end_time <= start_time:
            self.add_error("end_time", _("End time must be after the start time."))

        mode = cleaned_data.get("mode")
        if mode == "repeating":
            shift_length = cleaned_data.get("shift_length_minutes")

            if not shift_length:
                self.add_error("shift_length_minutes", _("Please provide a shift length."))
            elif start_time and end_time and end_time > start_time:
                duration_seconds = int((end_time - start_time).total_seconds())
                length_seconds = shift_length * 60
                if length_seconds > duration_seconds:
                    self.add_error("shift_length_minutes", _("The shift length is longer than the time between start and end."))
                elif count_shifts(start_time, end_time, shift_length) > MAX_SHIFTS_PER_ACTION:
                    self.add_error(
                        "shift_length_minutes",
                        _("The maximum allowed is %(max)s per action. Please adjust the interval or date range.") % {"max": MAX_SHIFTS_PER_ACTION},
                    )
        return cleaned_data


class BaseShiftRoleFormSet(forms.BaseInlineFormSet):
    def validate_unique(self):
        pass

    def _construct_form(self, i, **kwargs):
        form = super()._construct_form(i, **kwargs)

        if not self.is_bound or form.instance.pk:
            return form

        role_id = form.data.get(form.add_prefix("role"))
        if not role_id:
            return form

        total_forms = self.total_form_count()

        for index in range(min(total_forms, self.initial_form_count())):
            prefix = f"{self.prefix}-{index}"

            if not self.data.get(f"{prefix}-DELETE"):
                continue

            assignment_id = self.data.get(f"{prefix}-id")
            if not assignment_id:
                continue

            try:
                assignment = self.get_queryset().filter(pk=assignment_id).first()
            except (ValueError, TypeError):
                continue

            if assignment and str(assignment.role_id) == str(role_id):
                form._allow_deleted_role_readdition = True
                break

        return form

    def clean(self):
        super().clean()
        if any(self.errors):
            return

        roles = set()
        allowed = self.form_kwargs.get("allowed_role_ids")
        has_role = bool(self.instance.pk and allowed is not None and self.instance.role_assignments.exclude(role_id__in=allowed).exists())
        role_forms = {}
        for form in self.forms:
            if self.can_delete and self._should_delete_form(form):
                continue
            role = form.cleaned_data.get("role")
            if role:
                has_role = True
                if role in roles:
                    raise forms.ValidationError(_("The same role cannot be added twice on the same shift."))
                roles.add(role)
                role_forms[role.pk] = form

        if not has_role:
            raise forms.ValidationError(_("At least one role must be added to the shift."))

        capacities = {role_id: form.cleaned_data.get("capacity") for role_id, form in role_forms.items()}
        for role_id, error in overfilled_role_errors(self.instance, capacities).items():
            role_forms[role_id].add_error("capacity", error)


class ShiftRoleAssignmentForm(forms.ModelForm):
    capacity = forms.IntegerField(
        min_value=1,
        widget=forms.NumberInput(attrs={"class": "form-control", "min": "1"}),
        label=_("Capacity"),
    )

    class Meta:
        from .models import ShiftRoleAssignment

        model = ShiftRoleAssignment
        fields = ("role", "capacity")
        field_classes = {
            "role": SafeModelChoiceField,
        }
        widgets = {
            "role": forms.Select(attrs={"class": "form-control"}),
        }

    def __init__(self, *args, event=None, allowed_role_ids=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["capacity"].min_value = 1
        if event is not None:
            from django_scopes import scopes_disabled

            from .models import TeamRole

            with scopes_disabled():
                self.fields["role"].queryset = TeamRole.objects.filter(event=event)
                if allowed_role_ids is not None:
                    self.fields["role"].queryset = self.fields["role"].queryset.filter(pk__in=allowed_role_ids)
                    self.fields["role"].error_messages["invalid_choice"] = _("You do not have permission to manage this role.")

    def _get_validation_exclusions(self):
        exclude = super()._get_validation_exclusions()

        if getattr(self, "_allow_deleted_role_readdition", False):
            exclude.add("role")

        return exclude


class CertificateSettingsForm(forms.ModelForm):
    generate_automatically = forms.BooleanField(
        required=False,
        label=_("Generate automatically"),
    )

    class Meta:
        model = CertificateSettings
        fields = (
            "require_arrived",
            "require_min_shifts",
            "min_shifts",
            "match_mode",
            "require_after_event_end",
        )
        widgets = {
            "require_arrived": forms.CheckboxInput(),
            "require_min_shifts": forms.CheckboxInput(),
            "min_shifts": forms.NumberInput(attrs={"class": "form-control", "min": "1"}),
            "match_mode": forms.RadioSelect(choices=CertificateMatchMode.choices),
            "require_after_event_end": forms.CheckboxInput(),
        }
        help_texts = {
            "require_after_event_end": _(
                "No certificates are generated until the last day of the event has ended in the event timezone. "
                "With automatic generation, they are then generated and emailed to everyone who qualifies. "
                "Selected on its own, every accepted member qualifies once the event has ended."
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        after_event_end = self.fields["require_after_event_end"]
        after_event_end.label = format_html(
            '{} <span class="fa fa-info-circle text-muted" data-toggle="tooltip" title="{}"></span>',
            after_event_end.label,
            after_event_end.help_text,
        )
        after_event_end.help_text = ""
        self._issued_after_event_end = bool(self.instance and self.instance.pk and self.instance.issues_after_event_end)
        if self.instance and self.instance.pk:
            self.fields["generate_automatically"].initial = self.instance.trigger == CertificateTrigger.AUTO

    def clean(self):
        cleaned = super().clean()
        if not any(cleaned.get(field) for field in ("require_arrived", "require_after_event_end", "require_min_shifts")):
            raise forms.ValidationError(_("Select at least one qualification condition."))
        min_shifts = cleaned.get("min_shifts") or 1
        if cleaned.get("require_min_shifts") and min_shifts < 1:
            self.add_error("min_shifts", _("Enter at least 1 completed shift."))
        return cleaned

    def save(self, commit=True):
        instance = super().save(commit=False)
        instance.trigger = CertificateTrigger.AUTO if self.cleaned_data.get("generate_automatically") else CertificateTrigger.MANUAL
        if not instance.issues_after_event_end:
            instance.after_event_end_issuing_since = None
        elif not self._issued_after_event_end:
            instance.after_event_end_issuing_since = timezone.now()
        if commit:
            instance.save()
        return instance


class MyShiftsFilterForm(forms.Form):
    event = forms.ModelChoiceField(
        queryset=Event.objects.none(),
        required=False,
        label=_("Event"),
        widget=forms.Select(attrs={"class": "form-control"}),
        empty_label=_("Select an Event"),
    )
    search = forms.CharField(
        required=False,
        label=_("Search"),
        widget=forms.TextInput(attrs={"class": "form-control", "placeholder": _("Search shifts…")}),
    )

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        if user:
            with scopes_disabled():
                events = Event.objects.filter(
                    shifts__assignments__team_member=user,
                    plugins__contains="teamshifts",
                ).distinct()
            self.fields["event"].queryset = events


class VoucherSettingsForm(forms.Form):
    enabled = forms.BooleanField(
        required=False,
        label=_("Enable volunteer vouchers"),
        help_text=_("When enabled, organisers can send ticket vouchers to accepted team members from the Members page."),
    )
    voucher_tag = forms.ChoiceField(
        required=False,
        label=_("Voucher batch"),
        help_text=_("Select the voucher batch (tag) created in Tickets → Vouchers."),
        widget=forms.Select(attrs={"class": "form-control"}),
    )

    def __init__(self, *args, event=None, **kwargs):
        self.event = event
        super().__init__(*args, **kwargs)

        tag_choices = [("", _("— Select voucher batch —"))]
        if event is not None:
            from eventyay.base.models import Voucher

            tags = Voucher.objects.filter(event=event).exclude(tag="").values_list("tag", flat=True).distinct().order_by("tag")
            tag_choices += [(t, t) for t in tags]

        self.fields["voucher_tag"].choices = tag_choices

    def clean(self):
        cleaned = super().clean()
        if cleaned.get("enabled") and not cleaned.get("voucher_tag"):
            self.add_error("voucher_tag", _("Select a voucher batch when vouchers are enabled."))
        return cleaned


class SelfSignupCloseForm(forms.ModelForm):
    class Meta:
        model = CallForTeamMembers
        fields = ("self_signup_closes_at",)
        field_classes = {
            "self_signup_closes_at": SplitDateTimeField,
        }
        widgets = {
            "self_signup_closes_at": SplitDateTimePickerWidget(),
        }

    def __init__(self, *args, event=None, **kwargs):
        super().__init__(*args, **kwargs)
        if event is not None:
            self.fields["self_signup_closes_at"].help_text = get_tz_help(event)
