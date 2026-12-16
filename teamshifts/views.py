import hashlib
import html as html_mod
import json
import logging
import re
import secrets
import zoneinfo
from collections import defaultdict
from datetime import datetime, time, timedelta
from urllib.parse import urlencode, urljoin, urlparse, urlunparse

import dateutil.parser
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import (
    Case,
    CharField,
    Count,
    DecimalField,
    DurationField,
    ExpressionWrapper,
    F,
    Func,
    IntegerField,
    JSONField,
    Max,
    Min,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
    TextField,
    Value,
    When,
)
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Coalesce, Length, Lower, NullIf, Replace
from django.db.models.lookups import LessThanOrEqual
from django.forms import inlineformset_factory
from django.forms.models import model_to_dict
from django.http import FileResponse, Http404, HttpResponse, HttpResponseBadRequest, HttpResponseRedirect, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.cache import get_conditional_response, quote_etag
from django.utils.decorators import method_decorator
from django.utils.formats import date_format
from django.utils.functional import cached_property
from django.utils.html import escape, format_html, strip_tags
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.timezone import now
from django.utils.translation import get_language, get_language_info, gettext_lazy as _, ngettext
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.generic import DeleteView, FormView, ListView, RedirectView, TemplateView, View
from django_scopes import scope, scopes_disabled
from eventyay.base.i18n import LazyI18nString, language
from eventyay.base.models import Event, User
from eventyay.base.templatetags.rich_text import compile_email_body, rich_text
from eventyay.base.views.tasks import AsyncAction
from eventyay.common.text.path import safe_filename
from eventyay.common.text.phrases import phrases
from eventyay.common.views.mixins import Sortable
from eventyay.control.forms.orders import ExporterForm
from eventyay.control.views import PaginationMixin
from eventyay.multidomain.urlreverse import build_absolute_uri

from .exporters import EXPORT_FORMAT_CSV, EXPORT_FORMAT_XLSX, MembersExporter, MyShiftsICalExporter, build_shift_schedule_exporters
from .forms import (
    MAX_SHIFTS_PER_ACTION,
    MIN_FINAL_SHIFT_MINUTES,
    BaseShiftRoleFormSet,
    CallForTeamMembersApplicationSettingsForm,
    CallForTeamMembersSettingsForm,
    CustomEmailTemplateForm,
    EmailComposeForm,
    EmailQueueEditForm,
    EmailTemplateForm,
    MyShiftsFilterForm,
    SelfSignupCloseForm,
    ShiftForm,
    ShiftLocationForm,
    ShiftRoleAssignmentForm,
    TeamApplicationQuestionForm,
    TeamApplicationQuestionOptionFormSet,
    TeamMemberApplicationForm,
    TeamRoleForm,
    VoucherSettingsForm,
    overfilled_role_errors,
    render_answer_for_review,
    split_shift_range,
    valid_user_pk,
    volunteer_choice_label,
)
from .models import (
    CFM_BUILTIN_FIELD_KEYS,
    CFM_LOCKED_FIELDS,
    ApplicationStatus,
    CallForTeamMembers,
    CertificateStatus,
    EmailTemplateRoles,
    MemberCertificate,
    MemberVoucher,
    QuestionVariant,
    Shift,
    ShiftAssignment,
    ShiftLocation,
    ShiftRoleAssignment,
    TeamApplicationAnswer,
    TeamApplicationQuestion,
    TeamApplicationQuestionOption,
    TeamMemberApplication,
    TeamRole,
    TeamShiftsCustomEmailTemplate,
    TeamShiftsEmailQueue,
    TeamShiftsEmailQueueRecipient,
    VolunteerVoucherSettings,
    VoucherStatus,
    normalize_field_order,
)
from .permissions import (
    TeamShiftsPermissionRequiredMixin,
    can_act_on_role,
    can_view_email_addresses,
    get_allowed_role_ids,
    has_any_teamshifts_permission,
    has_teamshifts_permission,
)
from .services.calendar import get_calendar_token_user, get_member_assignments, get_or_create_calendar_token
from .services.certificates import maybe_auto_issue_certificate, send_selected_certificates_task
from .services.checkin import evaluate_shift_certificate, stamp_shift_end
from .services.email import (
    DraftNoLongerEditable,
    get_recipients,
    queue_email,
    queue_lifecycle_email,
    queue_shift_notification_email,
    queue_shift_summary_email,
    split_send_to,
    update_queued_email,
)
from .services.members import (
    AlreadyMemberError,
    accept_manager_as_member,
    add_member_from_organizer,
    hidden_after_removal_filter,
    remove_members_from_team,
    upcoming_assignment_filter,
)
from .services.reminders import my_shifts_url
from .services.shift_summary import build_shift_summary_sample
from .tasks import send_queued_email

logger = logging.getLogger(__name__)

_TEMPLATE_PLACEHOLDERS = [
    ("{full_name}", _("The volunteer's full name")),
    ("{event_name}", _("The event's name")),
    ("{event_dates}", _("The event's date range")),
    ("{event_location}", _("The event's location")),
    ("{shift_schedule_url}", _("Link to the shift schedule")),
    ("{shift_summary}", _("The volunteer's current shifts (daily shift summary only)")),
    ("{shift_name}", _("The shift name (shift emails only)")),
    ("{shift_time}", _("The shift date and time range (shift emails only)")),
    ("{role_name}", _("The assigned role name (shift emails only)")),
    ("{my_shifts_url}", _("Link to the volunteer's My Shifts page")),
    ("{shift_list}", _("The volunteer's shifts for the day (shift reminder emails only)")),
    ("{voucher_code}", _("The volunteer's voucher code (voucher emails only)")),
    ("{ticket_claim_url}", _("Link to claim the ticket (voucher emails only)")),
]


def build_shift_role_formset(extra=1):
    return inlineformset_factory(Shift, ShiftRoleAssignment, form=ShiftRoleAssignmentForm, formset=BaseShiftRoleFormSet, extra=extra, can_delete=True)


ShiftRoleFormSet = build_shift_role_formset()


class PluginActiveMixin:
    def dispatch(self, request, *args, **kwargs):
        if "teamshifts" not in request.event.get_plugins():
            raise Http404
        return super().dispatch(request, *args, **kwargs)


class TeamShiftsDashboard(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, TemplateView):
    permission = None
    template_name = "teamshifts/dashboard.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.request.event
        with scope(event=event):
            ctx["role_count"] = TeamRole.objects.filter(event=event).count()
            ctx["pending_count"] = TeamMemberApplication.objects.filter(event=event, status=ApplicationStatus.PENDING).count()
            ctx["accepted_count"] = TeamMemberApplication.objects.filter(event=event, status=ApplicationStatus.ACCEPTED).count()
            ctx["shift_count"] = Shift.objects.filter(event=event).count()
            ctx["recent_applications"] = list(
                TeamMemberApplication.objects.filter(event=event, added_by_organizer=False).select_related("user").order_by("-created_at")[:5]
            )
            ctx["accepted_members"] = list(
                TeamMemberApplication.objects.filter(event=event, status=ApplicationStatus.ACCEPTED).select_related("user").order_by("-updated_at")[:8]
            )
            try:
                ctx["cfm"] = event.call_for_team_members
            except CallForTeamMembers.DoesNotExist:
                ctx["cfm"] = None
        return ctx


class CFMSettingsView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"
    template_name = "teamshifts/cfm_settings.html"

    def _get_cfm(self):
        with scope(event=self.request.event):
            obj, _created = CallForTeamMembers.objects.get_or_create(event=self.request.event)
        return obj

    def get(self, request, *args, **kwargs):
        cfm = self._get_cfm()
        form = CallForTeamMembersSettingsForm(instance=cfm, locales=request.event.settings.locales, event=request.event)

        description = cfm.description.data if cfm.description else {}
        if not isinstance(description, dict):
            description = dict.fromkeys(self.request.event.settings.locales, description or "")

        description_previews = [(code, rich_text(description.get(code, ""))) for code in request.event.settings.locales]

        return render(request, self.template_name, {"form": form, "cfm": cfm, "description_previews": description_previews})

    def post(self, request, *args, **kwargs):
        cfm = self._get_cfm()

        if request.POST.get("action") == "regenerate_secret":
            with scope(event=request.event):
                cfm.regenerate_secret()
            messages.success(request, _("A new secret link has been generated. The old link no longer works."))
            return redirect("plugins:teamshifts:cfm_settings", organizer=request.organizer.slug, event=request.event.slug)

        form = CallForTeamMembersSettingsForm(request.POST, instance=cfm, locales=request.event.settings.locales, event=request.event)
        if form.is_valid():
            with scope(event=request.event):
                form.save()
            messages.success(request, _("Settings saved."))
            return redirect("plugins:teamshifts:cfm_settings", organizer=request.organizer.slug, event=request.event.slug)

        description = cfm.description.data if cfm.description else {}
        if not isinstance(description, dict):
            description = dict.fromkeys(request.event.settings.locales, description or "")

        description_previews = [(code, rich_text(description.get(code, ""))) for code in request.event.settings.locales]
        return render(request, self.template_name, {"form": form, "cfm": cfm, "description_previews": description_previews})


class CFMApplicationFormView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"
    template_name = "teamshifts/cfm_application_form.html"

    def _get_cfm(self):
        with scope(event=self.request.event):
            obj, _created = CallForTeamMembers.objects.get_or_create(event=self.request.event)
        return obj

    def _questions(self):
        with scope(event=self.request.event):
            return list(TeamApplicationQuestion.objects.filter(event=self.request.event).order_by("pk"))

    def _unified_rows(self, cfm, questions):
        question_map = {q.pk: q for q in questions}
        order = normalize_field_order(list(cfm.field_order))

        present_pks = {int(item) for item in order if not isinstance(item, str)}
        for q in questions:
            if q.pk not in present_pks:
                order.append(q.pk)

        # (Legacy 'role' removal from order has been moved to a database migration)

        label_map = {
            "full_name": _("Full name"),
            "email": _("Email address"),
            "phone": _("Phone / Mobile"),
            "availability": _("Availability notes"),
        }

        rows = []
        for item in order:
            if isinstance(item, str):
                rows.append(
                    {
                        "kind": "builtin",
                        "key": item,
                        "label": label_map.get(item, item),
                        "ask_state": cfm.get_ask_state(item),
                        "locked": item in CFM_LOCKED_FIELDS,
                        "question": None,
                    }
                )
            else:
                q = question_map.get(int(item))
                if q is None:
                    continue
                rows.append(
                    {
                        "kind": "custom",
                        "key": q.pk,
                        "label": str(q.question),
                        "ask_state": None,
                        "locked": False,
                        "question": q,
                    }
                )
        return rows

    def _ctx(self, cfm, form, questions):
        return {
            "form": form,
            "cfm": cfm,
            "questions": questions,
            "unified_rows": self._unified_rows(cfm, questions),
        }

    def get(self, request, *args, **kwargs):
        cfm = self._get_cfm()
        questions = self._questions()
        form = CallForTeamMembersApplicationSettingsForm(instance=cfm)
        return render(request, self.template_name, self._ctx(cfm, form, questions))

    def post(self, request, *args, **kwargs):
        cfm = self._get_cfm()
        questions = self._questions()
        form = CallForTeamMembersApplicationSettingsForm(request.POST, instance=cfm)
        if form.is_valid():
            with scope(event=request.event):
                form.save()
            messages.success(request, _("Settings saved."))
            return redirect("plugins:teamshifts:cfm_application_form", organizer=request.organizer.slug, event=request.event.slug)
        return render(request, self.template_name, self._ctx(cfm, form, questions))


class CFMDescriptionPreviewView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    """Render draft description text with the same Markdown conversion as the public call page."""

    permission = "can_teamshifts_manage_applicants"

    def post(self, request, *args, **kwargs):
        event_locales = list(request.event.settings.locales)
        widget = CallForTeamMembersSettingsForm(locales=event_locales).fields["description"].widget
        raw_values = widget.value_from_datadict(request.POST, request.FILES, "description")
        if not isinstance(raw_values, (list, tuple)):
            raw_values = [raw_values]

        msgs = {}
        for i, code in enumerate(event_locales):
            if i < len(raw_values):
                text = raw_values[i]
                msgs[code] = str(rich_text(text)) if text else ""

        return JsonResponse({"msgs": msgs})


class RichTextPreviewView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = None

    def post(self, request, *args, **kwargs):
        html = request.POST.get("content", "")
        return JsonResponse({"html": str(rich_text(html)) if html else ""})


class TeamRoleListView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, Sortable, View):
    permission = None
    template_name = "teamshifts/roles.html"
    default_sort_field = "name"
    sortable_fields = ("name", "is_restricted")
    secondary_sort = {"is_restricted": ["name", "pk"]}

    def get(self, request, *args, **kwargs):
        with scope(event=request.event):
            roles = list(self.sort_queryset(TeamRole.objects.filter(event=request.event)))
            ordering = request.GET.get("sort", "")
            sort_field = ordering[1:] if ordering.startswith("-") else ordering
            ordering = ordering if sort_field in self.sortable_fields else self.default_sort_field
        allowed = get_allowed_role_ids(request.user, request.organizer, request.event, request=request)
        can_create = has_teamshifts_permission(request.user, request.organizer, request.event, "can_teamshifts_create_roles", request=request)
        return render(
            request,
            self.template_name,
            {
                "roles": roles,
                "form": TeamRoleForm() if can_create else None,
                "allowed_role_ids": allowed,
                "can_create_roles": can_create,
                "current_ordering": ordering,
            },
        )

    def post(self, request, *args, **kwargs):
        if not has_teamshifts_permission(request.user, request.organizer, request.event, "can_teamshifts_create_roles", request=request):
            raise PermissionDenied(_("You do not have permission to create roles."))
        with scope(event=request.event):
            form = TeamRoleForm(request.POST)
            form.instance.event = request.event
            if form.is_valid():
                role = form.save(commit=False)
                role.event = request.event
                try:
                    with transaction.atomic():
                        role.save()
                except IntegrityError:
                    if TeamRole.objects.filter(event=request.event, name=role.name).exists():
                        form.add_error("name", _("A role with this name already exists for this event."))
                    else:
                        raise
                else:
                    messages.success(request, _("Role '%s' created.") % role.name)
                    return redirect("plugins:teamshifts:roles", organizer=request.organizer.slug, event=request.event.slug)
        with scope(event=request.event):
            ordering = request.GET.get("sort", "")
            sort_field = ordering[1:] if ordering.startswith("-") else ordering
            ordering = ordering if sort_field in self.sortable_fields else self.default_sort_field
            roles = list(self.sort_queryset(TeamRole.objects.filter(event=request.event)))
        allowed = get_allowed_role_ids(request.user, request.organizer, request.event, request=request)
        return render(
            request,
            self.template_name,
            {
                "roles": roles,
                "form": form,
                "allowed_role_ids": allowed,
                "can_create_roles": True,
                "current_ordering": ordering,
            },
        )


class TeamRoleDeleteView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = None

    def post(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event):
            role = get_object_or_404(TeamRole, pk=kwargs["pk"], event=event)
            if not can_act_on_role(request.user, request.organizer, event, role.pk, request=request):
                raise PermissionDenied(_("You do not have permission to manage this role."))
            if role.shift_assignments.exists():
                messages.error(request, _("Cannot delete '%s': it is used by existing shifts.") % role.name)
            else:
                name = role.name
                role.delete()
                messages.success(request, _("Role '%s' deleted.") % name)
        return redirect("plugins:teamshifts:roles", organizer=request.organizer.slug, event=event.slug)


class TeamRoleEditView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = None
    template_name = "teamshifts/role_edit.html"

    def get(self, request, *args, **kwargs):
        with scope(event=request.event):
            role = get_object_or_404(TeamRole, pk=kwargs["pk"], event=request.event)
            if not can_act_on_role(request.user, request.organizer, request.event, role.pk, request=request):
                raise PermissionDenied(_("You do not have permission to manage this role."))
            form = TeamRoleForm(instance=role)
        return render(request, self.template_name, {"form": form, "role": role})

    def post(self, request, *args, **kwargs):
        with scope(event=request.event):
            role = get_object_or_404(TeamRole, pk=kwargs["pk"], event=request.event)
            if not can_act_on_role(request.user, request.organizer, request.event, role.pk, request=request):
                raise PermissionDenied(_("You do not have permission to manage this role."))
            form = TeamRoleForm(request.POST, instance=role)
            if form.is_valid():
                form.save()
                messages.success(request, _("Role '%s' updated.") % role.name)
                return redirect("plugins:teamshifts:roles", organizer=request.organizer.slug, event=request.event.slug)
            role.refresh_from_db()
        return render(request, self.template_name, {"form": form, "role": role})


class EmailTemplateListView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/email_templates.html"

    def _get_panels(self, request, post_data=None):
        event = request.event
        locales = event.settings.locales
        with scope(event=event):
            cfm, _created = CallForTeamMembers.objects.get_or_create(event=event)

        panels = []
        for role in EmailTemplateRoles.values:
            with scope(event=event):
                template = cfm.get_mail_template(role)
            form = EmailTemplateForm(
                post_data,
                instance=template,
                prefix=role,
                locales=locales,
            )
            is_customised = False
            if template.pk:
                default_subject, default_body = cfm.default_mail_texts(role)
                # Check every event language, so an edit in a secondary language still counts.
                is_customised = any(
                    _normalised(stored, locale) != _normalised(default, locale)
                    for locale in event.locales
                    for stored, default in ((template.subject, default_subject), (template.body, default_body))
                )
            panels.append(
                {
                    "role": role,
                    "role_slug": role.replace(".", "_"),
                    "label": EmailTemplateRoles(role).label,
                    "form": form,
                    "is_customised": is_customised,
                }
            )
        return panels

    def _get_custom_panels(self, request, post_data=None):
        locales = request.event.settings.locales
        with scope(event=request.event):
            templates = list(TeamShiftsCustomEmailTemplate.objects.filter(event=request.event))
        panels = []
        for template in templates:
            form = CustomEmailTemplateForm(
                post_data,
                instance=template,
                prefix=f"custom_{template.pk}",
                locales=locales,
            )
            panels.append(
                {
                    "pk": template.pk,
                    "label": template.name,
                    "role_slug": f"custom_{template.pk}",
                    "form": form,
                    "is_custom": True,
                }
            )
        return panels

    def get(self, request, *args, **kwargs):
        panels = self._get_panels(request)
        custom_panels = self._get_custom_panels(request)
        return render(
            request,
            self.template_name,
            {
                "panels": panels,
                "custom_panels": custom_panels,
                "locales": request.event.settings.locales,
                "email_placeholders": _TEMPLATE_PLACEHOLDERS,
            },
        )

    def post(self, request, *args, **kwargs):
        panels = self._get_panels(request, post_data=request.POST)
        custom_panels = self._get_custom_panels(request, post_data=request.POST)

        builtin_valid = all(p["form"].is_valid() for p in panels)
        custom_valid = all(p["form"].is_valid() for p in custom_panels)

        if builtin_valid and custom_valid:
            with scope(event=request.event):
                for panel in panels:
                    form = panel["form"]
                    template = form.save(commit=False)
                    template.event = request.event
                    template.role = panel["role"]
                    template.save()
                for panel in custom_panels:
                    panel["form"].save()
            messages.success(request, _("Email templates have been saved."))
            return redirect(
                "plugins:teamshifts:email_templates",
                organizer=request.organizer.slug,
                event=request.event.slug,
            )
        return render(
            request,
            self.template_name,
            {
                "panels": panels,
                "custom_panels": custom_panels,
                "locales": request.event.settings.locales,
                "email_placeholders": _TEMPLATE_PLACEHOLDERS,
            },
        )


class EmailTemplatePreviewView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_send_emails"

    def post(self, request, *args, **kwargs):
        event = request.event
        event_locales = list(event.settings.locales)
        region = event.settings.region

        sample_values = defaultdict(
            str,
            {
                "full_name": "Jane Doe",
                "event_name": str(event.name),
                "role_name": "Volunteer",
                "event_dates": event.get_date_range_display(),
                "event_location": str(event.location) if event.location else "",
                "shift_schedule_url": build_absolute_uri(event, "plugins:teamshifts:public_shift_schedule"),
                "shift_name": "Morning Shift (2026-01-15 09:00 – 12:00)",
                "shift_time": "2026-01-15 09:00 – 12:00",
                "my_shifts_url": my_shifts_url(),
                "shift_summary": build_shift_summary_sample(event),
                "shift_list": "- Sat, Oct 10, 2026, 8 a.m.–12 p.m.: Registration desk (Role: Greeter, Location: Main hall)",
                "voucher_code": "ABCD-1234-EFGH",
                "ticket_claim_url": build_absolute_uri(event, "presale:event.redeem") + "?voucher=ABCD-1234-EFGH",
            },
        )

        def render_with_placeholders(text):
            highlighted = re.sub(
                r"\{(\w+)\}",
                lambda m: f'<span class="placeholder">{escape(sample_values.get(m.group(1), m.group(0)))}</span>',
                text,
            )
            return compile_email_body(highlighted)

        body_values = request.POST.getlist("body")
        previews = {}
        for i, locale in enumerate(event_locales):
            text = request.POST.get(f"body_{locale}") or (body_values[i] if i < len(body_values) else "")
            with language(locale, region):
                previews[locale] = render_with_placeholders(text)

        return JsonResponse({"previews": previews})


class EmailTemplateEditView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/email_template_edit.html"

    def _get_or_seed(self, request, role):
        if role not in EmailTemplateRoles.values:
            raise Http404
        with scope(event=request.event):
            try:
                cfm = request.event.call_for_team_members
            except CallForTeamMembers.DoesNotExist:
                raise Http404 from None
            template = cfm.get_mail_template(role)
        return template

    def get(self, request, *args, **kwargs):
        template = self._get_or_seed(request, kwargs["role"])
        form = EmailTemplateForm(instance=template, locales=request.event.settings.locales)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "template": template,
                "role_label": EmailTemplateRoles(template.role).label,
                "email_placeholders": _TEMPLATE_PLACEHOLDERS,
            },
        )

    def post(self, request, *args, **kwargs):
        template = self._get_or_seed(request, kwargs["role"])
        form = EmailTemplateForm(request.POST, instance=template, locales=request.event.settings.locales)
        if form.is_valid():
            with scope(event=request.event):
                form.save()
            messages.success(request, _("Template saved."))
            return redirect(
                "plugins:teamshifts:email_templates",
                organizer=request.organizer.slug,
                event=request.event.slug,
            )
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "template": template,
                "role_label": EmailTemplateRoles(template.role).label,
                "email_placeholders": _TEMPLATE_PLACEHOLDERS,
            },
        )


def _normalised(text, locale):
    value = text.localize(locale) if hasattr(text, "localize") else text
    return str(value or "").replace("\r\n", "\n").strip()


class EmailTemplateResetView(EmailTemplateEditView):
    template_name = "teamshifts/email_template_reset.html"

    def get(self, request, *args, **kwargs):
        template = self._get_or_seed(request, kwargs["role"])
        return render(request, self.template_name, {"role_label": EmailTemplateRoles(template.role).label})

    def post(self, request, *args, **kwargs):
        template = self._get_or_seed(request, kwargs["role"])
        with scope(event=request.event):
            request.event.call_for_team_members.reset_mail_template(template.role)
        messages.success(request, _("Template reset to the default text."))
        return redirect(
            "plugins:teamshifts:email_templates",
            organizer=request.organizer.slug,
            event=request.event.slug,
        )


class QuestionEditView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"
    template_name = "teamshifts/question_edit.html"

    def _get_instance(self, request, pk):
        if pk is None:
            return None
        with scope(event=request.event):
            return get_object_or_404(TeamApplicationQuestion, pk=pk, event=request.event)

    def get(self, request, *args, **kwargs):
        instance = self._get_instance(request, kwargs.get("pk"))
        form = TeamApplicationQuestionForm(
            instance=instance,
            event=request.event,
            locales=request.event.settings.locales,
        )
        option_formset = TeamApplicationQuestionOptionFormSet(
            instance=instance,
            event=request.event,
        )
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "option_formset": option_formset,
                "question": instance,
            },
        )

    def post(self, request, *args, **kwargs):
        instance = self._get_instance(request, kwargs.get("pk"))
        form = TeamApplicationQuestionForm(
            request.POST,
            instance=instance,
            event=request.event,
            locales=request.event.settings.locales,
        )
        option_formset = TeamApplicationQuestionOptionFormSet(
            request.POST,
            instance=instance,
            event=request.event,
            variant=request.POST.get("variant"),
        )
        if form.is_valid() and (
            option_formset.variant
            not in (
                "choices",
                "choices_dropdown",
                "multiple_choice",
            )
            or option_formset.is_valid()
        ):
            with transaction.atomic():
                with scope(event=request.event):
                    saved = form.save()

                    if saved.variant not in ("choices", "choices_dropdown", "multiple_choice"):
                        TeamApplicationQuestionOption.objects.filter(question=saved).delete()

                    if saved.variant in ("choices", "choices_dropdown", "multiple_choice"):
                        option_formset.instance = saved
                        options = option_formset.save(commit=False)

                        for option in options:
                            option.question = saved

                        deleted_options = option_formset.deleted_objects
                        for option in deleted_options:
                            option.delete()

                        ordered_forms = option_formset.ordered_forms
                        for position, option_form in enumerate(ordered_forms):
                            option = option_form.instance
                            option.question = saved
                            option.position = position
                            option.save()

            if instance is None:
                with scope(event=request.event):
                    try:
                        cfm = request.event.call_for_team_members
                        order = normalize_field_order(list(cfm.field_order))
                        if saved.pk not in order:
                            order.append(saved.pk)
                        cfm.field_order = order
                        cfm.save(update_fields=["field_order"])
                    except CallForTeamMembers.DoesNotExist:
                        pass
                messages.success(request, _("Question '%s' added.") % saved.question)
            else:
                messages.success(request, _("Question saved."))

            return redirect(
                "plugins:teamshifts:cfm_application_form",
                organizer=request.organizer.slug,
                event=request.event.slug,
            )

        return render(
            request,
            self.template_name,
            {
                "form": form,
                "option_formset": option_formset,
                "question": instance,
            },
        )


class QuestionDeleteView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"
    template_name = "teamshifts/question_delete.html"

    def get_generic_title(self, question):
        return _("Custom field %(open)s%(question)s%(close)s") % {
            "open": phrases.base.quotation_open,
            "question": question.question,
            "close": phrases.base.quotation_close,
        }

    def get_back_url(self, request):
        return reverse(
            "plugins:teamshifts:cfm_application_form",
            kwargs={
                "organizer": request.organizer.slug,
                "event": request.event.slug,
            },
        )

    def get(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event):
            question = get_object_or_404(TeamApplicationQuestion, pk=kwargs["pk"], event=event)
        return render(
            request,
            self.template_name,
            {
                "question": question,
                "generic_title": self.get_generic_title(question),
                "back_url": self.get_back_url(request),
            },
        )

    def post(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event):
            question = get_object_or_404(TeamApplicationQuestion, pk=kwargs["pk"], event=event)
            label = str(question.question)
            pk = question.pk
            question.delete()
            try:
                cfm = event.call_for_team_members
                cfm.field_order = [item for item in cfm.field_order if item != pk]
                cfm.save(update_fields=["field_order"])
            except CallForTeamMembers.DoesNotExist:
                pass
        messages.success(request, _("Question '%s' deleted.") % label)
        return redirect("plugins:teamshifts:cfm_application_form", organizer=request.organizer.slug, event=event.slug)


class QuestionReorderView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"

    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body.decode("utf-8"))
            raw_ids = data.get("ids", [])
        except (json.JSONDecodeError, ValueError, AttributeError):
            return HttpResponse(status=400)

        normalised = []
        for item in raw_ids:
            if isinstance(item, str) and item in CFM_BUILTIN_FIELD_KEYS:
                normalised.append(item)
            elif isinstance(item, int) or (isinstance(item, str) and item.isdigit()):
                normalised.append(int(item))
            else:
                return HttpResponse(status=400)

        if len(set(str(i) for i in normalised)) != len(normalised):
            return HttpResponse(status=400)

        event = request.event
        with scope(event=event):
            try:
                cfm = event.call_for_team_members
                cfm.field_order = normalised
                cfm.save(update_fields=["field_order"])
            except CallForTeamMembers.DoesNotExist:
                pass

        return HttpResponse(status=204)


class QuestionToggleView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"

    def post(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event):
            question = get_object_or_404(TeamApplicationQuestion, pk=kwargs["pk"], event=event)
            try:
                data = json.loads(request.body.decode())
            except (json.JSONDecodeError, ValueError):
                return JsonResponse({"error": "Invalid JSON"}, status=400)
            field = data.get("field")
            value = data.get("value")
            if field is None or value is None:
                return JsonResponse({"error": "Missing field or value"}, status=400)
            if field == "active":
                if not isinstance(value, bool):
                    return JsonResponse({"error": "Value must be boolean"}, status=400)
                question.active = value
                question.save(update_fields=["active"])
            elif field == "question_required":
                if value not in ("optional", "required"):
                    return JsonResponse({"error": "Invalid value"}, status=400)
                question.required = value == "required"
                question.save(update_fields=["required"])
            else:
                return JsonResponse({"error": f"Invalid field: {field}"}, status=400)
        return JsonResponse({"success": True, "field": field, "value": value})


class CastToNumeric(Func):
    """Cast to PostgreSQL's unconstrained ``numeric``, which keeps every digit of a decimal (unlike float)."""

    template = "CAST(%(expressions)s AS numeric)"
    output_field = DecimalField()


class ApplicationListView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, PaginationMixin, Sortable, ListView):
    permission = None
    template_name = "teamshifts/applications.html"
    context_object_name = "applications"
    default_sort_field = "-created_at"
    secondary_sort = {
        # An unknown sort key (e.g. a column that is no longer shown) falls back to the default order.
        "": ["-created_at", "-pk"],
        "user__fullname": ["pk"],
        "status": ["pk"],
        "created_at": ["pk"],
    }
    # How many application fields are shown as columns, in the order set on the form.
    MAX_FIELD_COLUMNS = 4
    # Sort key of each built-in field column. Custom question columns use QUESTION_SORT_PREFIX + question pk.
    BUILTIN_COLUMN_SORT_KEYS = {
        "full_name": "user__fullname",
        "email": "user__email",
        "phone": "phone",
        "availability": "availability_notes",
    }
    QUESTION_SORT_PREFIX = "question_"
    # Number answers are stored as str(Decimal), e.g. "12", "-0.5", "1E+3" or "1E-7".
    NUMBER_ANSWER_REGEX = r"^-?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][-+]?[0-9]{1,4})?$"
    # With the exponent capped at 4 digits, this keeps every cast within PostgreSQL's numeric range.
    MAX_NUMBER_ANSWER_LENGTH = 1000

    @cached_property
    def field_columns(self):
        """The application field columns shown in the table, each with the key used to sort by it."""
        event = self.request.event
        with scope(event=event):
            try:
                cfm = event.call_for_team_members
                field_order = normalize_field_order(list(cfm.field_order))
            except CallForTeamMembers.DoesNotExist:
                cfm = None
                field_order = list(CFM_BUILTIN_FIELD_KEYS)

            can_view_email = can_view_email_addresses(self.request.user, self.request.organizer, event, request=self.request)
            custom_questions = {str(q.pk): q for q in TeamApplicationQuestion.objects.filter(event=event, active=True)}

            active_keys = []
            for k in field_order:
                if k == "role":
                    continue
                if k == "email" and not can_view_email:
                    continue
                if k in CFM_BUILTIN_FIELD_KEYS:
                    if cfm and getattr(cfm, f"ask_{k}", "optional") == "do_not_ask":
                        continue
                    active_keys.append(k)
                elif str(k) in custom_questions:
                    active_keys.append(k)

            builtin_labels = {
                "full_name": _("Name"),
                "email": _("Email"),
                "phone": _("Phone"),
                "availability": _("Availability"),
            }
            columns = []
            for raw_key in active_keys[: self.MAX_FIELD_COLUMNS]:
                key = str(raw_key)
                if key in self.BUILTIN_COLUMN_SORT_KEYS:
                    columns.append({"key": key, "label": builtin_labels[key], "sort_key": self.BUILTIN_COLUMN_SORT_KEYS[key]})
                elif key in custom_questions:
                    question = custom_questions[key]
                    columns.append(
                        {
                            "key": key,
                            "label": question.question,
                            "sort_key": f"{self.QUESTION_SORT_PREFIX}{question.pk}",
                            "question": question,
                        }
                    )
            return columns

    @property
    def sortable_fields(self):
        # Only the columns shown are sortable, so email is sortable only for users who may see it.
        return [col["sort_key"] for col in self.field_columns] + ["status", "created_at"]

    @classmethod
    def _answer_sort_value(cls, question):
        """Expression that sorts a question's answers the way they are shown in the table.

        Empty answers become NULL so they can be kept last in both directions.
        """
        answer = NullIf("answer", Value(""), output_field=TextField())
        variant = question.variant
        if variant == QuestionVariant.NUMBER:
            # Cast only answers that are valid numbers; anything else sorts with the empty answers.
            is_number = Q(answer__regex=cls.NUMBER_ANSWER_REGEX) & Q(LessThanOrEqual(Length("answer"), cls.MAX_NUMBER_ANSWER_LENGTH))
            return Case(When(is_number, then=CastToNumeric("answer")), default=None, output_field=DecimalField())
        if variant == QuestionVariant.BOOLEAN:
            # Sort "No" before "Yes" in every language rather than by the translated words.
            return Case(When(answer="false", then=Value(0)), When(answer="true", then=Value(1)), default=None, output_field=IntegerField())
        if variant in (QuestionVariant.DATE, QuestionVariant.DATETIME):
            # Stored as "YYYY-MM-DD[ HH:MM]", so text order is chronological order.
            return answer
        if variant == QuestionVariant.MULTIPLE:
            # Selected options are stored one per line and shown comma-separated.
            return Lower(Replace(answer, Value("\n"), Value(", "), output_field=TextField()))
        # Text, URLs, phone numbers, countries and choice answers (stored as the displayed option text).
        return Lower(answer)

    def _field_column_sort_expression(self, sort_key):
        for col in self.field_columns:
            if col["sort_key"] != sort_key:
                continue
            if sort_key == "user__fullname":
                # Name keeps the base Sortable handling.
                return None
            if sort_key == "user__email":
                return Lower("user__email")
            if sort_key in ("phone", "availability_notes"):
                return Lower(NullIf(sort_key, Value(""), output_field=TextField()))
            question = col["question"]
            answers = TeamApplicationAnswer.objects.filter(application=OuterRef("pk"), question=question)
            return Subquery(answers.annotate(sort_value=self._answer_sort_value(question)).values("sort_value")[:1])
        return None

    def sort_queryset(self, qs):
        sort = self.request.GET.get("sort") or ""
        descending = sort.startswith("-")
        expression = self._field_column_sort_expression(sort[1:] if descending else sort)
        if expression is None:
            return super().sort_queryset(qs)
        qs = qs.alias(column_sort=expression)
        ordering = F("column_sort").desc(nulls_last=True) if descending else F("column_sort").asc(nulls_last=True)
        # Applications with the same answer are listed by name.
        return qs.order_by(ordering, Lower("user__fullname"), "pk")

    def get_queryset(self):
        event = self.request.event
        with scope(event=event):
            qs = (
                TeamMemberApplication.objects.filter(
                    Q(added_by_organizer=False) | Q(status=ApplicationStatus.REMOVED),
                    event=event,
                )
                .select_related("user")
                .prefetch_related("answers__question")
                .order_by("-created_at")
            )
            status_filter = self.request.GET.get("status")

            search = self.request.GET.get("q", "").strip()

            if status_filter in ApplicationStatus.values:
                qs = qs.filter(status=status_filter)

            if search:
                can_view_email = can_view_email_addresses(self.request.user, self.request.organizer, event, request=self.request)
                if can_view_email:
                    qs = qs.filter(Q(user__email__icontains=search) | Q(user__fullname__icontains=search))
                else:
                    qs = qs.filter(Q(user__fullname__icontains=search))

            return self.sort_queryset(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.request.event
        with scope(event=event):
            status_filter = self.request.GET.get("status")
            search = self.request.GET.get("q", "").strip()
            columns = self.field_columns

            applications = list(ctx["applications"])
            for app in applications:
                app_dynamic_values = []
                answers_dict = {str(a.question_id): render_answer_for_review(a.question, a.answer) for a in app.answers.all()}

                for col in columns:
                    key = col["key"]
                    if key == "full_name":
                        app_dynamic_values.append(app.user.fullname)
                    elif key == "email":
                        app_dynamic_values.append(app.user.email)
                    elif key == "phone":
                        app_dynamic_values.append(app.phone)
                    elif key == "availability":
                        app_dynamic_values.append(app.availability_notes)
                    else:
                        app_dynamic_values.append(answers_dict.get(key, ""))
                app.dynamic_values = app_dynamic_values

            ctx["columns"] = columns
            ctx["status_choices"] = ApplicationStatus.choices
            ctx["current_status"] = status_filter
            ctx["can_manage_applicants"] = has_teamshifts_permission(
                self.request.user, self.request.organizer, event, "can_teamshifts_manage_applicants", request=self.request
            )
            ctx["search"] = search
            sort = self.request.GET.get("sort", "")
            sort_field = sort[1:] if sort.startswith("-") else sort
            ctx["current_ordering"] = sort if sort_field in self.sortable_fields else self.default_sort_field
        return ctx


class ApplicationStatusView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"

    def post(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event), transaction.atomic():
            # Locked so a concurrent "Remove from team" can't be overwritten with a stale status.
            application = get_object_or_404(
                TeamMemberApplication.objects.select_for_update(of=("self",)).select_related("user"),
                pk=kwargs["pk"],
                event=event,
            )
            new_status = request.POST.get("status")
            if new_status not in ApplicationStatus.values:
                return HttpResponseBadRequest("Invalid status")
            old_status = application.status
            if new_status == ApplicationStatus.REMOVED and old_status != ApplicationStatus.REMOVED:
                return HttpResponseBadRequest("Use Remove from team on the Members page")
            if new_status != old_status:
                application.status = new_status
                application.save(update_fields=["status", "updated_at"])
                if new_status == ApplicationStatus.ACCEPTED:
                    messages.success(request, _("Application by %s accepted.") % application.user.email)
                    transaction.on_commit(lambda app=application: queue_lifecycle_email(app, EmailTemplateRoles.APPLICATION_ACCEPTED))
                elif new_status == ApplicationStatus.REJECTED:
                    messages.warning(request, _("Application by %s rejected.") % application.user.email)
                    transaction.on_commit(lambda app=application: queue_lifecycle_email(app, EmailTemplateRoles.APPLICATION_REJECTED))
                else:
                    messages.success(request, _("Application status updated to %s.") % application.get_status_display())

            next_url = request.GET.get("next") or request.POST.get("next")
            if next_url and url_has_allowed_host_and_scheme(url=next_url, allowed_hosts={request.get_host()}):
                return redirect(next_url)

        return redirect(reverse("plugins:teamshifts:applications", kwargs={"organizer": event.organizer.slug, "event": event.slug}))


class BulkApplicationStatusView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"

    def post(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event), transaction.atomic():
            action = request.POST.get("action")
            if action not in ("accept", "reject"):
                return HttpResponseBadRequest("Invalid action")

            app_ids = request.POST.getlist("application_ids")
            if not app_ids:
                messages.warning(request, _("No applications selected."))
                return redirect(reverse("plugins:teamshifts:applications", kwargs={"organizer": event.organizer.slug, "event": event.slug}))

            new_status = ApplicationStatus.ACCEPTED if action == "accept" else ApplicationStatus.REJECTED

            apps = list(
                TeamMemberApplication.objects.select_for_update(of=("self",))
                .filter(
                    event=event,
                    pk__in=app_ids,
                )
                .exclude(status=new_status)
                .select_related("user")
            )

            if not apps:
                messages.warning(request, _("The selected applications already have this status."))
                return redirect(reverse("plugins:teamshifts:applications", kwargs={"organizer": event.organizer.slug, "event": event.slug}))

            TeamMemberApplication.objects.filter(
                event=event,
                pk__in=[a.pk for a in apps],
            ).update(status=new_status, updated_at=now())

            for app in apps:
                app.status = new_status

            if action == "accept":
                messages.success(request, _("%(count)d applications accepted and emails queued.") % {"count": len(apps)})
                for app in apps:
                    transaction.on_commit(lambda app=app: queue_lifecycle_email(app, EmailTemplateRoles.APPLICATION_ACCEPTED))
            else:
                messages.warning(request, _("%(count)d applications rejected and emails queued.") % {"count": len(apps)})
                for app in apps:
                    transaction.on_commit(lambda app=app: queue_lifecycle_email(app, EmailTemplateRoles.APPLICATION_REJECTED))

        return redirect(reverse("plugins:teamshifts:applications", kwargs={"organizer": event.organizer.slug, "event": event.slug}))


class ApplicationDetailView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, TemplateView):
    permission = None
    template_name = "teamshifts/application_detail.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.request.event
        with scope(event=event):
            app = get_object_or_404(
                TeamMemberApplication.objects.select_related("user").prefetch_related(
                    "answers__question",
                    Prefetch(
                        "user__shift_assignments",
                        queryset=ShiftAssignment.objects.filter(shift__event=event)
                        .select_related("role", "shift", "shift__location")
                        .order_by("shift__start_time"),
                        to_attr="event_assignments",
                    ),
                ),
                pk=kwargs["pk"],
                event=event,
            )
            app.rendered_answers = [{"question": a.question, "value": render_answer_for_review(a.question, a.answer)} for a in app.answers.all()]
            ctx["application"] = app
            ctx["status_choices"] = ApplicationStatus.choices
            ctx["can_view_email"] = can_view_email_addresses(self.request.user, self.request.organizer, event, request=self.request)
            ctx["can_manage_applicants"] = has_teamshifts_permission(
                self.request.user, self.request.organizer, event, "can_teamshifts_manage_applicants", request=self.request
            )
        return ctx


class PublicApplyView(FormView):
    template_name = "teamshifts/apply.html"

    def dispatch(self, request, *args, **kwargs):
        if "teamshifts" not in request.event.get_plugins():
            raise Http404
        self.event = request.event
        self.organizer = request.organizer
        with scope(event=self.event):
            try:
                self.cfm = self.event.call_for_team_members
            except CallForTeamMembers.DoesNotExist:
                self.cfm = None
        if self.cfm and self.cfm.cfm_private:
            if not getattr(request, "_cfm_secret_verified", False):
                if not request.user.is_authenticated:
                    raise Http404
                with scope(event=self.event):
                    has_application = TeamMemberApplication.objects.filter(event=self.event, user=request.user).exists()
                if not has_application:
                    raise Http404
        return super().dispatch(request, *args, **kwargs)

    @property
    def cfm_accepting_applications(self):
        if self.cfm is None:
            return False
        # A valid secret link bypasses the deadline, so organizers can share it to accept late applications.
        if getattr(self.request, "_cfm_secret_verified", False):
            return self.cfm.active
        return self.cfm.is_open

    def get_form(self, form_class=None):
        kwargs = self.get_form_kwargs()
        kwargs["event"] = self.event
        kwargs["user"] = self.request.user if self.request.user.is_authenticated else None
        kwargs["cfm"] = self.cfm
        return TeamMemberApplicationForm(**kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["event"] = self.event
        ctx["cfm"] = self.cfm
        ctx["cfm_open"] = self.cfm_accepting_applications
        ctx["cfm_deadline_passed"] = self.cfm is not None and self.cfm.active and self.cfm.deadline is not None and not self.cfm_accepting_applications
        if self.request.user.is_authenticated:
            with scope(event=self.event):
                ctx["existing_application"] = TeamMemberApplication.objects.filter(event=self.event, user=self.request.user).first()
        else:
            ctx["existing_application"] = None
        return ctx

    def form_valid(self, form):
        if not self.request.user.is_authenticated:
            login_url = reverse(
                "cfp:event.login",
                kwargs={"organizer": self.organizer.slug, "event": self.event.slug},
            )
            return redirect(f"{login_url}?{urlencode({'next': self.request.get_full_path()})}")
        event = self.event
        if not self.cfm_accepting_applications:
            messages.error(self.request, _("Applications are not currently open for this event."))
            return self.form_invalid(form)
        full_name = form.cleaned_data.get("full_name", "").strip()
        with scope(event=event):
            if TeamMemberApplication.objects.filter(event=event, user=self.request.user).exists():
                messages.error(self.request, _("You have already submitted an application for this event."))
                return self.form_invalid(form)

            application = TeamMemberApplication.objects.create(
                event=event,
                user=self.request.user,
                availability_notes=form.cleaned_data.get("availability_notes", ""),
                phone=form.cleaned_data.get("phone", ""),
            )

            for question, answer_text in form.get_question_answers():
                TeamApplicationAnswer.objects.create(application=application, question=question, answer=answer_text)
        if full_name and full_name != self.request.user.fullname:
            self.request.user.fullname = full_name
            self.request.user.save(update_fields=["fullname"])
        transaction.on_commit(
            lambda app=application: queue_lifecycle_email(app, EmailTemplateRoles.APPLICATION_RECEIVED),
            robust=True,
        )
        transaction.on_commit(
            lambda app=application: _notify_organizers_new_application(event, app),
            robust=True,
        )
        messages.success(self.request, _("Your application has been submitted."))
        return redirect(
            reverse(
                "plugins:teamshifts:apply_thanks",
                kwargs={"organizer": self.organizer.slug, "event": event.slug},
            )
        )


class PublicApplyThanksView(TemplateView):
    template_name = "teamshifts/apply_thanks.html"

    def dispatch(self, request, *args, **kwargs):
        if "teamshifts" not in request.event.get_plugins():
            raise Http404
        self.event = request.event
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["event"] = self.event
        return ctx


class PublicApplySecretView(PublicApplyView):
    def dispatch(self, request, *args, **kwargs):
        if "teamshifts" not in request.event.get_plugins():
            raise Http404
        event = request.event
        with scope(event=event):
            try:
                cfm = event.call_for_team_members
            except CallForTeamMembers.DoesNotExist:
                raise Http404 from None
        secret = kwargs.get("secret", "")
        if not cfm.active or not cfm.cfm_private or not secret or not secrets.compare_digest(secret, cfm.cfm_secret or ""):
            raise Http404
        request._cfm_secret_verified = True
        return super().dispatch(request, *args, **kwargs)


class EmailComposeView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, FormView):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/emails/compose.html"
    form_class = EmailComposeForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        kwargs["show_emails"] = can_view_email_addresses(self.request.user, self.request.organizer, self.request.event, request=self.request)
        kwargs["draft_save"] = self.request.POST.get("action") == "draft"
        kwargs["require_people"] = getattr(self, "_require_people", False)
        return kwargs

    def get_draft(self):
        if not hasattr(self, "_draft"):
            self._draft = None
            draft_pk = self.request.POST.get("draft_id") or self.request.GET.get("draft") or ""
            if draft_pk.isdigit():
                with scope(event=self.request.event):
                    self._draft = TeamShiftsEmailQueue.objects.filter(
                        pk=int(draft_pk),
                        event=self.request.event,
                        is_draft=True,
                        sent_at__isnull=True,
                    ).first()
        return self._draft

    def _stale_draft_response(self):
        messages.error(self.request, _("This draft no longer exists or has already been sent."))
        return redirect("plugins:teamshifts:email_drafts", organizer=self.request.organizer.slug, event=self.request.event.slug)

    def get(self, request, *args, **kwargs):
        if request.GET.get("draft") and self.get_draft() is None:
            return self._stale_draft_response()
        return super().get(request, *args, **kwargs)

    def get_initial(self):
        initial = super().get_initial()
        draft = self.get_draft()
        if draft is not None:
            initial["subject"] = draft.subject
            initial["message"] = draft.message
            self._restore_draft_recipients(draft, initial)
            initial["send_after"] = draft.send_after
            return initial
        copy_pk = self.request.GET.get("copy")
        if copy_pk and copy_pk.isdigit():
            with scope(event=self.request.event):
                try:
                    source = TeamShiftsEmailQueue.objects.get(pk=int(copy_pk), event=self.request.event, mail_type="")
                except TeamShiftsEmailQueue.DoesNotExist:
                    return initial
            initial["subject"] = source.subject
            initial["message"] = source.message
            # A copy starts from the "Send to" dropdown; only reopening a draft restores hand-picked people.
            initial["status"] = ApplicationStatus.ACCEPTED if source.individual_recipients else source.recipient_group or source.status_filter or ""
        return initial

    def _restore_draft_recipients(self, draft, initial):
        if not draft.individual_recipients:
            initial["status"] = draft.recipient_group or draft.status_filter or ""
            return
        initial["status"] = ApplicationStatus.ACCEPTED
        with scope(event=self.request.event):
            initial["individual_volunteers"] = list(
                draft.recipients.filter(user__team_member_applications__event=self.request.event).values_list("user_id", flat=True)
            )
        # A specific-people draft never falls back to the dropdown: with nobody left to restore, a new selection is required.
        self._require_people = not initial["individual_volunteers"]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["preview_recipients"] = getattr(self, "_preview_recipients", None)
        ctx["can_view_email"] = can_view_email_addresses(self.request.user, self.request.organizer, self.request.event, request=self.request)
        ctx["draft"] = self.get_draft()
        with scope(event=self.request.event):
            ctx["custom_templates"] = list(TeamShiftsCustomEmailTemplate.objects.filter(event=self.request.event))

        ctx["custom_templates_data"] = [
            {
                "id": template.pk,
                "subject": template.subject.data,
                "body": template.body.data,
            }
            for template in ctx["custom_templates"]
        ]
        return ctx

    def form_invalid(self, form):
        messages.error(self.request, _("Please correct the errors below."))
        return super().form_invalid(form)

    def post(self, request, *args, **kwargs):
        if request.POST.get("action") == "preview":
            event = request.event
            status = request.POST.get("status") or ""
            posted_volunteers = request.POST.getlist("individual_volunteers")
            volunteer_ids = [pk for pk in map(valid_user_pk, posted_volunteers) if pk is not None]
            if status not in dict(EmailComposeForm(event=event, initial=self.get_initial()).fields["status"].choices):
                status = ApplicationStatus.ACCEPTED
            status_filter, recipient_group = split_send_to(status)
            # An unusable explicit selection must never fall back to the (broader) "Send to" choice.
            if volunteer_ids or not posted_volunteers:
                recipients = get_recipients(event, status=status_filter, group=recipient_group, user_ids=volunteer_ids)
            else:
                recipients = []
            self._preview_recipients = recipients
            locales = list(event.settings.get("locales") or [event.settings.locale])
            subject_i18n = LazyI18nString({locales[i]: request.POST.get(f"subject_{i}", "") for i in range(len(locales))})
            message_i18n = LazyI18nString({locales[i]: request.POST.get(f"message_{i}", "") for i in range(len(locales))})
            form = EmailComposeForm(
                event=event,
                show_emails=can_view_email_addresses(request.user, request.organizer, event, request=request),
                initial={
                    "status": status,
                    "individual_volunteers": volunteer_ids,
                    "subject": subject_i18n,
                    "message": message_i18n,
                    "send_after": request.POST.get("send_after", ""),
                },
            )
            return self.render_to_response(self.get_context_data(form=form))
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        event = self.request.event
        people = list(form.cleaned_data.get("individual_volunteers") or [])
        status, recipient_group = ("", "") if people else split_send_to(form.cleaned_data.get("status") or "")
        send_after = form.cleaned_data.get("send_after")

        recipients = people or get_recipients(event, status=status, group=recipient_group)

        action = self.request.POST.get("action")
        if action == "preview":
            self._preview_recipients = recipients
            return self.render_to_response(self.get_context_data(form=form))

        draft = self.get_draft()
        if self.request.POST.get("draft_id") and draft is None:
            return self._stale_draft_response()

        is_draft = action == "draft"
        if not recipients and not is_draft:
            messages.error(self.request, _("No recipients match the selected filters."))
            return self.render_to_response(self.get_context_data(form=form))

        fields = {
            "subject": form.cleaned_data.get("subject") or LazyI18nString(""),
            "message": form.cleaned_data.get("message") or LazyI18nString(""),
            "recipients": recipients,
            "status_filter": status,
            "individual_recipients": bool(people),
            "recipient_group": recipient_group,
            "send_after": send_after,
            "is_draft": is_draft,
            "dispatch": action not in ("draft", "outbox"),
        }
        if draft is not None:
            try:
                update_queued_email(draft, **fields)
            except DraftNoLongerEditable:
                return self._stale_draft_response()
        else:
            queue_email(event=event, user=self.request.user, **fields)

        if is_draft:
            messages.success(self.request, _("Draft saved. It will not be sent until you move it to the outbox."))
            return redirect(
                "plugins:teamshifts:email_drafts",
                organizer=self.request.organizer.slug,
                event=event.slug,
            )
        if send_after:
            messages.success(
                self.request,
                ngettext(
                    "Email scheduled for %(count)d recipient. It stays in the outbox until %(when)s.",
                    "Email scheduled for %(count)d recipients. It stays in the outbox until %(when)s.",
                    len(recipients),
                )
                % {
                    "count": len(recipients),
                    "when": date_format(send_after, "SHORT_DATETIME_FORMAT"),
                },
            )
        elif action == "outbox":
            messages.success(
                self.request,
                ngettext(
                    "Email saved to outbox for %(count)d recipient.",
                    "Email saved to outbox for %(count)d recipients.",
                    len(recipients),
                )
                % {"count": len(recipients)},
            )
        else:
            messages.success(
                self.request,
                ngettext(
                    "Email sent to %(count)d recipient.",
                    "Email sent to %(count)d recipients.",
                    len(recipients),
                )
                % {"count": len(recipients)},
            )
        if action == "send" and not send_after:
            return redirect(
                "plugins:teamshifts:email_sent",
                organizer=self.request.organizer.slug,
                event=event.slug,
            )
        return redirect(
            "plugins:teamshifts:email_outbox",
            organizer=self.request.organizer.slug,
            event=event.slug,
        )


class ComposeVolunteersSelect2View(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_send_emails"
    page_size = 20

    def get(self, request, *args, **kwargs):
        event = request.event
        show_email = can_view_email_addresses(request.user, request.organizer, event, request=request)
        query = request.GET.get("query", "").strip()
        try:
            page = max(int(request.GET.get("page", "1")), 1)
        except ValueError:
            page = 1

        with scope(event=event):
            applications = TeamMemberApplication.objects.filter(event=event).select_related("user")
            if query:
                match = Q(user__fullname__icontains=query)
                if show_email:
                    match |= Q(user__email__icontains=query)
                applications = applications.filter(match)
            applications = applications.order_by("user__fullname", "pk")

            total = applications.count()
            offset = (page - 1) * self.page_size
            results = []
            if offset < total:
                results = [
                    {"id": application.user_id, "text": volunteer_choice_label(application.user, show_email)}
                    for application in applications[offset : offset + self.page_size]
                ]
        return JsonResponse({"results": results, "pagination": {"more": total > offset + self.page_size}})


class EmailOutboxView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, Sortable, TemplateView):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/emails/outbox_list.html"
    default_sort_field = "-created"
    sortable_fields = ("subject", "recipient_count", "send_after", "created")
    secondary_sort = {"recipient_count": ["-created", "pk"]}

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.request.event
        with scope(event=event):
            queues = list(
                self.sort_queryset(
                    TeamShiftsEmailQueue.objects.filter(event=event, sent_at__isnull=True, is_draft=False, user__isnull=False)
                    .select_related("role_filter", "user")
                    .annotate(recipient_count=Count("recipients"))
                )
            )
        ctx["mails"] = queues
        sort = self.request.GET.get("sort", "")
        sort_field = sort[1:] if sort.startswith("-") else sort
        ctx["current_ordering"] = sort if sort_field in self.sortable_fields else self.default_sort_field
        ctx["can_view_email"] = can_view_email_addresses(self.request.user, self.request.organizer, event, request=self.request)
        return ctx


class EmailDraftsView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, Sortable, TemplateView):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/emails/drafts_list.html"
    default_sort_field = "-updated"
    sortable_fields = ("subject", "recipient_count", "updated")
    secondary_sort = {"recipient_count": ["-created", "pk"]}

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.request.event
        with scope(event=event):
            ctx["mails"] = list(
                self.sort_queryset(
                    TeamShiftsEmailQueue.objects.filter(event=event, sent_at__isnull=True, is_draft=True, user__isnull=False)
                    .select_related("user")
                    .annotate(recipient_count=Count("recipients"))
                )
            )
        sort = self.request.GET.get("sort", "")
        sort_field = sort[1:] if sort.startswith("-") else sort
        ctx["current_ordering"] = sort if sort_field in self.sortable_fields else self.default_sort_field
        ctx["can_view_email"] = can_view_email_addresses(
            self.request.user,
            self.request.organizer,
            event,
            request=self.request,
        )
        return ctx


class EmailSentView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, PaginationMixin, Sortable, ListView):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/emails/sent_list.html"
    context_object_name = "mails"
    default_sort_field = "-sent_at"
    sortable_fields = ("subject", "sent_at")

    def sort_queryset(self, qs):
        sort = self.request.GET.get("sort", "")
        if sort in ("subject", "-subject"):
            queue_subject = Cast(
                NullIf("queue__subject", Value("")),
                JSONField(),
            )
            first_translation = Func(
                Func(
                    queue_subject,
                    Value("$.*"),
                    function="jsonb_path_query_first",
                    output_field=JSONField(),
                ),
                template="(%(expressions)s) #>> '{}'",
                output_field=CharField(),
            )
            qs = qs.annotate(
                sort_subject=Coalesce(
                    NullIf("subject", Value("")),
                    KeyTextTransform(get_language(), queue_subject),
                    KeyTextTransform("en", queue_subject),
                    NullIf(first_translation, Value("")),
                    output_field=CharField(),
                )
            )
            qs = qs.annotate(sort_subject_lower=Lower("sort_subject"))
            qs = qs.order_by(
                ("-" if sort.startswith("-") else "") + "sort_subject_lower",
                "-pk" if sort.startswith("-") else "pk",
            )
            return qs
        return super().sort_queryset(qs)

    def get_queryset(self):
        event = self.request.event
        with scope(event=event):
            qs = (
                TeamShiftsEmailQueueRecipient.objects.filter(queue__event=event, sent_at__isnull=False)
                .filter(Q(queue__user__isnull=False) | ~Q(queue__mail_type=""))
                .select_related("queue", "user")
            )

            search = self.request.GET.get("q", "").strip()
            if search:
                condition = Q(subject__icontains=search) | Q(subject="", queue__subject__icontains=search) | Q(user__fullname__icontains=search)
                if can_view_email_addresses(
                    self.request.user,
                    self.request.organizer,
                    event,
                    request=self.request,
                ):
                    condition |= Q(email__icontains=search)
                qs = qs.filter(condition)
        return self.sort_queryset(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["search"] = self.request.GET.get("q", "").strip()
        ctx["can_view_email"] = can_view_email_addresses(
            self.request.user,
            self.request.organizer,
            self.request.event,
            request=self.request,
        )
        sort = self.request.GET.get("sort", "")
        sort_field = sort[1:] if sort.startswith("-") else sort
        ctx["current_ordering"] = sort if sort_field in self.sortable_fields else self.default_sort_field
        return ctx


class EmailQueueEditView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/emails/outbox_form.html"

    def _get_queue(self):
        with scope(event=self.request.event):
            queue = get_object_or_404(
                TeamShiftsEmailQueue.objects.select_related("role_filter"),
                pk=self.kwargs["pk"],
                event=self.request.event,
            )
        return queue

    def _compose_draft_url(self, queue):
        url = reverse(
            "plugins:teamshifts:email_compose",
            kwargs={"organizer": self.request.organizer.slug, "event": self.request.event.slug},
        )
        return f"{url}?{urlencode({'draft': queue.pk})}"

    def get(self, request, *args, **kwargs):
        queue = self._get_queue()
        if queue.is_draft:
            return redirect(self._compose_draft_url(queue))
        form = EmailQueueEditForm(instance=queue, event=request.event)
        return render(
            request,
            self.template_name,
            {"form": form, "queue": queue, "can_view_email": can_view_email_addresses(request.user, request.organizer, request.event, request=request)},
        )

    def post(self, request, *args, **kwargs):
        queue = self._get_queue()
        if queue.is_draft:
            return redirect(self._compose_draft_url(queue))
        if queue.sent_at:
            messages.error(request, _("This email has already been sent and cannot be edited."))
            return redirect(
                "plugins:teamshifts:email_sent",
                organizer=request.organizer.slug,
                event=request.event.slug,
            )
        form = EmailQueueEditForm(request.POST, instance=queue, event=request.event)
        if form.is_valid():
            with scope(event=request.event):
                queue = form.save()

            if "send_after" in form.changed_data and not queue.send_after:
                from .services.email import _dispatch

                _dispatch(request.event.pk, queue.pk, eta=None)
                messages.success(request, _("Email queued for immediate sending."))
            else:
                messages.success(request, _("Email saved."))

            return redirect(
                "plugins:teamshifts:email_outbox",
                organizer=request.organizer.slug,
                event=request.event.slug,
            )
        return render(
            request,
            self.template_name,
            {"form": form, "queue": queue, "can_view_email": can_view_email_addresses(request.user, request.organizer, request.event, request=request)},
        )


class EmailQueueDeleteView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/emails/delete_confirmation.html"

    def _get_queue(self):
        with scope(event=self.request.event):
            return get_object_or_404(
                TeamShiftsEmailQueue,
                pk=self.kwargs["pk"],
                event=self.request.event,
            )

    def get(self, request, *args, **kwargs):
        queue = self._get_queue()
        return render(request, self.template_name, {"queue": queue})

    def post(self, request, *args, **kwargs):
        queue = self._get_queue()
        if queue.sent_at:
            messages.error(request, _("This email has already been sent and cannot be deleted."))
        else:
            with scope(event=request.event):
                queue.delete()
            messages.success(request, _("Email deleted."))
        if queue.sent_at:
            target = "plugins:teamshifts:email_sent"
        elif queue.is_draft:
            target = "plugins:teamshifts:email_drafts"
        else:
            target = "plugins:teamshifts:email_outbox"
        return redirect(
            target,
            organizer=request.organizer.slug,
            event=request.event.slug,
        )


class EmailQueueSendNowView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_send_emails"

    def post(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event):
            queue = get_object_or_404(TeamShiftsEmailQueue, pk=kwargs["pk"], event=event)
            if queue.sent_at:
                messages.warning(request, _("This email has already been sent."))
            elif queue.is_draft:
                messages.warning(request, _("This email is a draft. Open it and send it from the compose page."))
                return redirect(
                    "plugins:teamshifts:email_drafts",
                    organizer=request.organizer.slug,
                    event=event.slug,
                )
            else:
                queue.send_after = None
                queue.save(update_fields=["send_after", "updated"])
                transaction.on_commit(lambda: send_queued_email.delay(event.pk, queue.pk))
                messages.success(request, _("Email queued for sending."))
        return redirect(
            "plugins:teamshifts:email_outbox",
            organizer=request.organizer.slug,
            event=event.slug,
        )


class ShiftLocationListView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, Sortable, View):
    permission = "can_teamshifts_create_shifts"
    template_name = "teamshifts/locations.html"
    default_sort_field = "position"
    sortable_fields = ("name", "linked_room", "position")
    secondary_sort = {"position": ["name"]}

    def get(self, request, *args, **kwargs):
        ordering = request.GET.get("sort") or self.default_sort_field

        with scope(event=request.event):
            qs = ShiftLocation.objects.filter(event=request.event).select_related("linked_room")

            if ordering in ("name", "-name"):
                qs = qs.order_by(
                    Coalesce("linked_room__name", "name").desc() if ordering == "-name" else Coalesce("linked_room__name", "name").asc(),
                    "-pk" if ordering.startswith("-") else "pk",
                )
            elif ordering in ("linked_room", "-linked_room"):
                desc = ordering.startswith("-")
                qs = qs.order_by(
                    F("linked_room_id").desc(nulls_last=True) if desc else F("linked_room_id").asc(nulls_first=True),
                    "name",
                    "-pk" if desc else "pk",
                )
            else:
                ordering = self.default_sort_field
                qs = self.sort_queryset(qs)

            locations = list(qs)
            already_linked_room_ids = {loc.linked_room_id for loc in locations if loc.linked_room_id is not None}
            importable_rooms = list(
                request.event.rooms.filter(deleted=False, is_unscheduled=False).exclude(pk__in=already_linked_room_ids).order_by("position", "pk")
            )

        return render(
            request,
            self.template_name,
            {
                "locations": locations,
                "importable_rooms": importable_rooms,
                "current_ordering": ordering,
            },
        )


class ShiftLocationReorderView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body.decode("utf-8"))
            raw_ids = data.get("ids", [])
        except (json.JSONDecodeError, ValueError, AttributeError):
            return HttpResponseBadRequest("Invalid reorder request.")

        if not isinstance(raw_ids, list):
            return HttpResponseBadRequest("Invalid location IDs.")

        try:
            location_ids = []
            for pk in raw_ids:
                if isinstance(pk, bool):
                    raise ValueError
                if isinstance(pk, int):
                    location_ids.append(pk)
                elif isinstance(pk, str) and pk.isascii() and pk.isdigit():
                    location_ids.append(int(pk))
                else:
                    raise ValueError
        except ValueError:
            return HttpResponseBadRequest("Invalid location ID.")

        with scope(event=request.event):
            with transaction.atomic():
                event = Event.objects.select_for_update().get(pk=request.event.pk)

                locations = {
                    location.pk: location
                    for location in ShiftLocation.objects.filter(
                        event=event,
                    )
                }

                if len(location_ids) != len(set(location_ids)) or set(location_ids) != set(locations):
                    return HttpResponseBadRequest("Invalid location order.")

                reordered_locations = []

                for position, pk in enumerate(location_ids):
                    location = locations[pk]
                    location.position = position
                    reordered_locations.append(location)

                if reordered_locations:
                    ShiftLocation.objects.bulk_update(
                        reordered_locations,
                        ["position"],
                    )

            return HttpResponse(status=204)


class ShiftLocationCreateView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"
    template_name = "teamshifts/location_edit.html"

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, {"form": ShiftLocationForm()})

    def post(self, request, *args, **kwargs):
        form = ShiftLocationForm(request.POST)
        form.instance.event = request.event
        with scope(event=request.event):
            is_valid = form.is_valid()
            if is_valid:
                with transaction.atomic():
                    event = Event.objects.select_for_update().get(pk=request.event.pk)
                    form.instance.event = event
                    max_position = ShiftLocation.objects.filter(event=event).aggregate(
                        max_position=Max("position"),
                    )["max_position"]

                    form.instance.position = (max_position if max_position is not None else -1) + 1

                    location = form.save()
        if is_valid:
            messages.success(request, _("Location '%s' created.") % location.name)
            return redirect("plugins:teamshifts:locations", organizer=request.organizer.slug, event=request.event.slug)
        return render(request, self.template_name, {"form": form})


class ShiftLocationUpdateView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"
    template_name = "teamshifts/location_edit.html"

    def get(self, request, *args, **kwargs):
        with scope(event=request.event):
            location = get_object_or_404(ShiftLocation, pk=kwargs["pk"], event=request.event)
        if location.is_from_talks:
            messages.warning(
                request,
                _("This location is linked to a Talks room and cannot be edited from TeamShifts."),
            )
            return redirect("plugins:teamshifts:locations", organizer=request.organizer.slug, event=request.event.slug)
        form = ShiftLocationForm(instance=location)
        return render(request, self.template_name, {"form": form, "location": location})

    def post(self, request, *args, **kwargs):
        with scope(event=request.event):
            location = get_object_or_404(ShiftLocation, pk=kwargs["pk"], event=request.event)
        if location.is_from_talks:
            messages.warning(
                request,
                _("This location is linked to a Talks room and cannot be edited from TeamShifts."),
            )
            return redirect("plugins:teamshifts:locations", organizer=request.organizer.slug, event=request.event.slug)
        form = ShiftLocationForm(request.POST, instance=location)
        with scope(event=request.event):
            is_valid = form.is_valid()
            if is_valid:
                form.save()
        if is_valid:
            messages.success(request, _("Location '%s' updated.") % location.name)
            return redirect("plugins:teamshifts:locations", organizer=request.organizer.slug, event=request.event.slug)
        return render(request, self.template_name, {"form": form, "location": location})


class ShiftLocationDeleteView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"
    template_name = "teamshifts/location_delete.html"

    def get(self, request, *args, **kwargs):
        with scope(event=request.event):
            location = get_object_or_404(ShiftLocation, pk=kwargs["pk"], event=request.event)
        if location.is_from_talks:
            messages.error(
                request,
                _("'%s' is managed in the Talks schedule settings and cannot be deleted from TeamShifts.") % location.name,
            )
            return redirect("plugins:teamshifts:locations", organizer=request.organizer.slug, event=request.event.slug)
        return render(request, self.template_name, {"location": location})

    def post(self, request, *args, **kwargs):
        with scope(event=request.event):
            with transaction.atomic():
                event = Event.objects.select_for_update().get(pk=request.event.pk)

                location = get_object_or_404(
                    ShiftLocation,
                    pk=kwargs["pk"],
                    event=event,
                )

                if location.is_from_talks:
                    messages.error(
                        request,
                        _("'%s' is managed in the Talks schedule settings and cannot be deleted from TeamShifts.") % location.name,
                    )
                elif location.shifts.exists():
                    messages.error(
                        request,
                        _("Cannot delete '%s': it is used by existing shifts.") % location.name,
                    )
                else:
                    name = location.name
                    location.delete()

                    remaining_locations = list(
                        ShiftLocation.objects.filter(event=event).order_by(
                            "position",
                            "pk",
                        )
                    )

                    for position, remaining_location in enumerate(remaining_locations):
                        remaining_location.position = position

                    ShiftLocation.objects.bulk_update(
                        remaining_locations,
                        ["position"],
                    )

                    messages.success(
                        request,
                        _("Location '%s' deleted.") % name,
                    )

        return redirect(
            "plugins:teamshifts:locations",
            organizer=request.organizer.slug,
            event=request.event.slug,
        )


class ImportTalksRoomsView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body.decode("utf-8"))
            raw_ids = data.get("room_ids", [])
            if not isinstance(raw_ids, list):
                return HttpResponseBadRequest("'room_ids' must be an array.")
        except (json.JSONDecodeError, ValueError, AttributeError):
            raw_ids = request.POST.getlist("room_ids")

        room_ids = []
        for pk in raw_ids:
            try:
                room_ids.append(int(pk))
            except (TypeError, ValueError):
                continue

        if not room_ids:
            messages.warning(request, _("No rooms selected for import."))
            return redirect("plugins:teamshifts:locations", organizer=request.organizer.slug, event=request.event.slug)

        with scope(event=request.event):
            with transaction.atomic():
                event = Event.objects.select_for_update().get(pk=request.event.pk)

                already_linked_room_ids = set(ShiftLocation.objects.filter(event=event, linked_room__isnull=False).values_list("linked_room_id", flat=True))

                rooms = event.rooms.filter(deleted=False, is_unscheduled=False, pk__in=room_ids).exclude(pk__in=already_linked_room_ids)

                max_position = ShiftLocation.objects.filter(event=event).aggregate(
                    max_position=Max("position"),
                )["max_position"]
                next_position = (max_position if max_position is not None else -1) + 1

                imported_count = 0
                for room in rooms:
                    room_name = str(room.name)
                    existing_name = ShiftLocation.objects.filter(event=event, name__iexact=room_name).first()
                    if existing_name and existing_name.linked_room_id is None:
                        existing_name.linked_room = room
                        existing_name.save(update_fields=["linked_room"])
                        imported_count += 1
                    elif not existing_name:
                        ShiftLocation.objects.create(
                            event=event,
                            name=room_name,
                            description="",
                            position=next_position,
                            linked_room=room,
                        )
                        next_position += 1
                        imported_count += 1

        if imported_count:
            messages.success(
                request,
                ngettext(
                    "%d room imported from Talks.",
                    "%d rooms imported from Talks.",
                    imported_count,
                )
                % imported_count,
            )
        else:
            messages.info(request, _("No new rooms to import."))

        return redirect("plugins:teamshifts:locations", organizer=request.organizer.slug, event=request.event.slug)


def _shift_role_form_kwargs(request):
    return {"event": request.event, "allowed_role_ids": get_allowed_role_ids(request.user, request.organizer, request.event, request=request)}


def _normalize_shift_role_number(value):
    # Django accepts integer strings, but IDs must not be truncated from floats.
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            pass
    return value


def _check_shift_role_changes(request, roles, shift=None):
    allowed = get_allowed_role_ids(request.user, request.organizer, request.event, request=request)
    if allowed is not None:
        allowed = {_normalize_shift_role_number(role_id) for role_id in allowed}
        existing = dict(shift.role_assignments.values_list("role_id", "capacity")) if shift else {}
        for role in roles:
            role_id = _normalize_shift_role_number(role.get("id"))
            if role_id and role_id not in allowed and (role_id not in existing or existing[role_id] != _normalize_shift_role_number(role.get("capacity", 1))):
                raise PermissionDenied(_("You do not have permission to manage this role."))
    return allowed


def _check_shift_delete_permission(request, shift_ids):
    allowed = get_allowed_role_ids(request.user, request.organizer, request.event, request=request)
    if allowed is not None and ShiftRoleAssignment.objects.filter(shift_id__in=shift_ids).exclude(role_id__in=allowed).exists():
        raise PermissionDenied(_("You cannot delete a shift containing roles you do not have permission to manage."))


class ShiftListView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, PaginationMixin, Sortable, ListView):
    permission = "can_teamshifts_create_shifts"
    template_name = "teamshifts/shifts.html"
    context_object_name = "shifts"
    DEFAULT_PAGINATION = 50
    default_sort_field = "start_time"
    sortable_fields = ("name", "location__name", "start_time", "end_time")
    secondary_sort = {
        "name": ["pk"],
        "location__name": ["start_time", "pk"],
        "start_time": ["end_time", "name", "pk"],
        "end_time": ["pk"],
    }

    def _get_event_tz(self, event):
        return getattr(event, "timezone_object", None) or zoneinfo.ZoneInfo(event.timezone)

    def _get_filter_days(self, event, tz):
        shift_start_times = Shift.objects.filter(event=event).values_list("start_time", flat=True)
        day_counts = defaultdict(int)
        for st in shift_start_times:
            local_dt = st.astimezone(tz)
            day_counts[local_dt.date()] += 1

        available_days = []
        for d in sorted(day_counts.keys()):
            count = day_counts[d]
            shift_label = ngettext("%(count)d shift", "%(count)d shifts", count) % {"count": count}
            formatted_date = f"{d.strftime('%a')}, {d.day} {d.strftime('%b')}"
            available_days.append(
                {
                    "value": d.isoformat(),
                    "label": f"{formatted_date} ({shift_label})",
                    "date_label": formatted_date,
                }
            )
        return available_days

    def get_queryset(self):
        event = self.request.event

        with scope(event=event):
            qs = Shift.objects.filter(event=event).select_related("location").prefetch_related("role_assignments__role")

            q = self.request.GET.get("q", "").strip()
            if q:
                qs = qs.filter(name__icontains=q)

            day_val = self.request.GET.get("day", "").strip()
            if day_val:
                try:
                    selected_date = datetime.strptime(day_val, "%Y-%m-%d").date()
                    tz = self._get_event_tz(event)
                    day_start = datetime.combine(selected_date, time.min, tzinfo=tz)
                    day_end = datetime.combine(selected_date, time.max, tzinfo=tz)
                    qs = qs.filter(start_time__gte=day_start, start_time__lte=day_end)
                except ValueError:
                    pass

            loc_val = self.request.GET.get("location", "").strip()
            if loc_val:
                try:
                    qs = qs.filter(location_id=int(loc_val))
                except ValueError:
                    pass

            role_val = self.request.GET.get("role", "").strip()
            if role_val:
                try:
                    qs = qs.filter(role_assignments__role_id=int(role_val)).distinct()
                except ValueError:
                    pass

            staffing_val = self.request.GET.get("staffing", "").strip()
            if staffing_val in ("open", "full"):
                assignment_count_subquery = (
                    ShiftAssignment.objects.filter(
                        shift=OuterRef("shift"),
                        role=OuterRef("role"),
                    )
                    .values("shift", "role")
                    .annotate(cnt=Count("id"))
                    .values("cnt")
                )
                open_roles_qs = (
                    ShiftRoleAssignment.objects.filter(shift__event=event)
                    .annotate(assigned=Coalesce(Subquery(assignment_count_subquery, output_field=IntegerField()), 0))
                    .filter(assigned__lt=F("capacity"))
                )

                if staffing_val == "open":
                    qs = qs.filter(role_assignments__in=open_roles_qs).distinct()
                elif staffing_val == "full":
                    qs = qs.filter(role_assignments__isnull=False).exclude(role_assignments__in=open_roles_qs).distinct()
            return self.sort_queryset(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.request.event
        tz = self._get_event_tz(event)

        with scope(event=event):
            available_days = self._get_filter_days(event, tz)
            day_dict = {d["value"]: d for d in available_days}

            locations = list(ShiftLocation.objects.filter(event=event, shifts__isnull=False).distinct().order_by("position", "name"))
            loc_dict = {str(loc.pk): loc for loc in locations}

            roles = list(TeamRole.objects.filter(event=event).order_by("name"))
            role_dict = {str(r.pk): r for r in roles}

            total_shifts_count = Shift.objects.filter(event=event).count()

        q = self.request.GET.get("q", "").strip()
        day_val = self.request.GET.get("day", "").strip()
        loc_val = self.request.GET.get("location", "").strip()
        role_val = self.request.GET.get("role", "").strip()
        staffing_val = self.request.GET.get("staffing", "").strip()

        active_filter_chips = []
        if q:
            active_filter_chips.append(
                {
                    "label": _('Search: "%(query)s"') % {"query": q},
                    "remove_param": "q",
                }
            )
        if day_val:
            date_label = None
            if day_val in day_dict:
                date_label = day_dict[day_val]["date_label"]
            else:
                try:
                    d = datetime.strptime(day_val, "%Y-%m-%d").date()
                    date_label = f"{d.strftime('%a')}, {d.day} {d.strftime('%b')}"
                except ValueError:
                    pass
            if date_label:
                active_filter_chips.append(
                    {
                        "label": _("Day: %(day)s") % {"day": date_label},
                        "remove_param": "day",
                    }
                )
        if loc_val:
            loc_obj = loc_dict.get(loc_val)
            if not loc_obj:
                try:
                    with scope(event=event):
                        loc_obj = ShiftLocation.objects.filter(event=event, pk=int(loc_val)).first()
                except (ValueError, TypeError):
                    pass
            active_filter_chips.append(
                {
                    "label": _("Location: %(loc)s") % {"loc": loc_obj.name if loc_obj else loc_val},
                    "remove_param": "location",
                }
            )
        if role_val:
            role_obj = role_dict.get(role_val)
            if not role_obj:
                try:
                    with scope(event=event):
                        role_obj = TeamRole.objects.filter(event=event, pk=int(role_val)).first()
                except (ValueError, TypeError):
                    pass
            active_filter_chips.append(
                {
                    "label": _("Role: %(role)s") % {"role": role_obj.name if role_obj else role_val},
                    "remove_param": "role",
                }
            )
        if staffing_val == "open":
            active_filter_chips.append(
                {
                    "label": _("Staffing: Has open spots"),
                    "remove_param": "staffing",
                }
            )
        elif staffing_val == "full":
            active_filter_chips.append(
                {
                    "label": _("Staffing: Fully staffed"),
                    "remove_param": "staffing",
                }
            )

        is_filtered = bool(active_filter_chips)

        ctx["days"] = available_days
        ctx["locations"] = locations
        ctx["roles"] = roles
        ctx["active_filter_chips"] = active_filter_chips
        ctx["is_filtered"] = is_filtered
        ctx["total_shifts_count"] = total_shifts_count
        ctx["matching_shifts_count"] = getattr(self, "object_list", Shift.objects.none()).count()

        sort = self.request.GET.get("sort", "")
        sort_field = sort[1:] if sort.startswith("-") else sort
        ctx["current_ordering"] = sort if sort_field in self.sortable_fields else self.default_sort_field

        ctx["can_manage_shifts"] = has_teamshifts_permission(
            self.request.user, self.request.organizer, event, "can_teamshifts_create_shifts", request=self.request
        )
        return ctx


def _shifts_list_url(event, get_params=None, omit_page=False):
    url = reverse(
        "plugins:teamshifts:shifts",
        kwargs={"organizer": event.organizer.slug, "event": event.slug},
    )
    if get_params:
        params = get_params.copy()
        if omit_page:
            params.pop("page", None)
        query = params.urlencode()
        if query:
            url = f"{url}?{query}"
    return url


class BulkShiftDeleteView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def post(self, request, *args, **kwargs):
        event = request.event
        redirect_url = _shifts_list_url(event, request.GET, omit_page=True)

        with scope(event=event):
            shift_ids = [int(v) for v in request.POST.getlist("shift_ids") if str(v).strip().isdigit()]
            if not shift_ids:
                messages.warning(request, _("No shifts selected."))
                return redirect(redirect_url)

            with transaction.atomic():
                # Lock the selected shifts in a consistent order with other bulk deletes.
                locked_ids = list(Shift.objects.filter(event=event, pk__in=shift_ids).order_by("pk").select_for_update().values_list("pk", flat=True))
                count = len(locked_ids)
                if count == 0:
                    messages.warning(request, _("No shifts selected."))
                    return redirect(redirect_url)
                _check_shift_delete_permission(request, locked_ids)
                Shift.objects.filter(event=event, pk__in=locked_ids).delete()

            messages.success(
                request,
                ngettext(
                    "%(count)d shift deleted.",
                    "%(count)d shifts deleted.",
                    count,
                )
                % {"count": count},
            )
            return redirect(redirect_url)


class ShiftCreateView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, TemplateView):
    permission = "can_teamshifts_create_shifts"
    template_name = "teamshifts/shift_create.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        with scope(event=self.request.event):
            ctx["has_locations"] = kwargs.get("has_locations", ShiftLocation.objects.filter(event=self.request.event).exists())

        ctx["form"] = kwargs.get("form") or (
            ShiftForm(self.request.POST, event=self.request.event) if self.request.method == "POST" else ShiftForm(event=self.request.event)
        )
        ctx["formset"] = kwargs.get("formset") or (
            ShiftRoleFormSet(self.request.POST, prefix="roles", form_kwargs=_shift_role_form_kwargs(self.request))
            if self.request.method == "POST"
            else ShiftRoleFormSet(prefix="roles", form_kwargs=_shift_role_form_kwargs(self.request))
        )
        ctx["max_shifts_per_action"] = MAX_SHIFTS_PER_ACTION
        ctx["min_final_shift_minutes"] = MIN_FINAL_SHIFT_MINUTES
        return ctx

    def post(self, request, *args, **kwargs):
        with scope(event=self.request.event):
            has_locations = ShiftLocation.objects.filter(event=self.request.event).exists()

        if not has_locations:
            messages.error(request, _("No locations defined yet, add locations first."))
            return redirect("plugins:teamshifts:location_create", organizer=request.event.organizer.slug, event=request.event.slug)

        form = ShiftForm(self.request.POST, event=self.request.event)
        formset = ShiftRoleFormSet(self.request.POST, prefix="roles", form_kwargs=_shift_role_form_kwargs(self.request))

        if form.is_valid() and formset.is_valid():
            with scope(event=request.event), transaction.atomic():
                mode = form.cleaned_data.get("mode")
                shifts_to_create = []

                if mode == "repeating":
                    slots = split_shift_range(
                        form.cleaned_data["start_time"],
                        form.cleaned_data["end_time"],
                        form.cleaned_data["shift_length_minutes"],
                    )
                    for curr_start, curr_end in slots:
                        shift = Shift(
                            event=self.request.event,
                            name=form.cleaned_data.get("name", ""),
                            location=form.cleaned_data["location"],
                            start_time=curr_start,
                            end_time=curr_end,
                            description=form.cleaned_data.get("description", ""),
                        )
                        shift.save()
                        shifts_to_create.append(shift)

                else:
                    shift = form.save(commit=False)
                    shift.event = self.request.event
                    shift.save()
                    shifts_to_create.append(shift)

                assignments_to_create = []
                for shift in shifts_to_create:
                    for role_form in formset:
                        if role_form.cleaned_data and not role_form.cleaned_data.get("DELETE", False):
                            role = role_form.cleaned_data.get("role")
                            capacity = role_form.cleaned_data.get("capacity", 1)
                            if role:
                                assignments_to_create.append(ShiftRoleAssignment(shift=shift, role=role, capacity=capacity))
                if assignments_to_create:
                    ShiftRoleAssignment.objects.bulk_create(assignments_to_create)
            if mode == "repeating":
                messages.success(request, _("%(count)d shifts created successfully.") % {"count": len(shifts_to_create)})
            else:
                messages.success(request, _("Shift created successfully."))
            return redirect(_shifts_list_url(request.event, request.GET))

        ctx = self.get_context_data(form=form, formset=formset, has_locations=has_locations)
        messages.error(request, _("We could not save your changes. See below for details."))
        return self.render_to_response(ctx)


class ShiftDuplicateView(ShiftCreateView):
    def get_source_shift(self):
        return get_object_or_404(Shift.objects.prefetch_related("role_assignments"), pk=self.kwargs.get("pk"), event=self.request.event)

    def post(self, request, *args, **kwargs):
        if not Shift.objects.filter(pk=self.kwargs.get("pk"), event=request.event).exists():
            raise Http404
        return super().post(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        if self.request.method == "GET":
            source = self.get_source_shift()
            allowed = get_allowed_role_ids(self.request.user, self.request.organizer, self.request.event, request=self.request)
            role_initial = [
                {"role": assignment.role_id, "capacity": assignment.capacity}
                for assignment in source.role_assignments.all()
                if allowed is None or assignment.role_id in allowed
            ]
            formset_class = build_shift_role_formset(extra=max(len(role_initial), 1))
            kwargs["form"] = ShiftForm(event=self.request.event, initial=model_to_dict(source, fields=ShiftForm._meta.fields))
            kwargs["formset"] = formset_class(prefix="roles", initial=role_initial, form_kwargs=_shift_role_form_kwargs(self.request))
        ctx = super().get_context_data(**kwargs)
        ctx["is_duplicate"] = True
        return ctx


class ShiftUpdateView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, TemplateView):
    permission = "can_teamshifts_create_shifts"
    template_name = "teamshifts/shift_edit.html"

    def _role_formset_kwargs(self):
        allowed = get_allowed_role_ids(self.request.user, self.request.organizer, self.request.event, request=self.request)
        queryset = self.shift.role_assignments.all()
        if allowed is not None:
            if self.request.method == "POST":
                posted_ids = [value for key, value in self.request.POST.items() if key.startswith("roles-") and key.endswith("-id") and value.isdigit()]
                if queryset.filter(pk__in=posted_ids).exclude(role_id__in=allowed).exists():
                    raise PermissionDenied(_("You do not have permission to manage this role."))
            queryset = queryset.filter(role_id__in=allowed)
        return {"instance": self.shift, "queryset": queryset, "form_kwargs": {"event": self.request.event, "allowed_role_ids": allowed}}

    def dispatch(self, request, *args, **kwargs):
        self.shift = get_object_or_404(Shift, pk=kwargs.get("pk"), event=request.event)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        with scope(event=self.request.event):
            ctx["has_locations"] = kwargs.get("has_locations", ShiftLocation.objects.filter(event=self.request.event).exists())

        ctx["form"] = kwargs.get("form") or (
            ShiftForm(self.request.POST, event=self.request.event, instance=self.shift)
            if self.request.method == "POST"
            else ShiftForm(event=self.request.event, instance=self.shift)
        )
        ctx["formset"] = kwargs.get("formset") or (
            ShiftRoleFormSet(self.request.POST, prefix="roles", **self._role_formset_kwargs())
            if self.request.method == "POST"
            else ShiftRoleFormSet(prefix="roles", **self._role_formset_kwargs())
        )
        return ctx

    def post(self, request, *args, **kwargs):
        with scope(event=self.request.event):
            has_locations = ShiftLocation.objects.filter(event=self.request.event).exists()

        if not has_locations:
            messages.error(request, _("No locations defined yet, add locations first."))
            return redirect("plugins:teamshifts:location_create", organizer=request.event.organizer.slug, event=request.event.slug)

        form = ShiftForm(self.request.POST, event=self.request.event, instance=self.shift)
        formset = ShiftRoleFormSet(self.request.POST, prefix="roles", **self._role_formset_kwargs())

        try:
            with scope(event=request.event), transaction.atomic():
                try:
                    self.shift = Shift.objects.select_for_update().get(pk=self.shift.pk)
                except Shift.DoesNotExist:
                    messages.error(request, _("This shift no longer exists."))
                    return redirect(
                        "plugins:teamshifts:shifts",
                        organizer=request.event.organizer.slug,
                        event=request.event.slug,
                    )
                form.instance = self.shift
                formset.instance = self.shift

                form_valid = form.is_valid()
                formset_valid = formset.is_valid()

                if form_valid and formset_valid:
                    form.save()
                    formset.save()
                    messages.success(request, _("Shift updated successfully."))
                    redirect_url = reverse(
                        "plugins:teamshifts:shift_edit",
                        kwargs={
                            "organizer": request.event.organizer.slug,
                            "event": request.event.slug,
                            "pk": self.shift.pk,
                        },
                    )
                    query_string = request.GET.urlencode()
                    if query_string:
                        redirect_url = f"{redirect_url}?{query_string}"
                    return redirect(redirect_url)
                else:
                    messages.error(request, _("We could not save your changes. See below for details."))
                    ctx = self.get_context_data(form=form, formset=formset, has_locations=has_locations)
                    return self.render_to_response(ctx)
        except IntegrityError:
            messages.error(request, _("We could not save your changes. Please try again."))
            return redirect(
                "plugins:teamshifts:shift_edit",
                organizer=request.event.organizer.slug,
                event=request.event.slug,
                pk=self.shift.pk,
            )


class ShiftDeleteView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, DeleteView):
    model = Shift
    permission = "can_teamshifts_create_shifts"
    template_name = "teamshifts/shift_delete.html"
    context_object_name = "shift"

    def get_object(self, queryset=None):
        shifts = Shift.objects.filter(event=self.request.event)
        if self.request.method in {"POST", "DELETE"}:
            shifts = shifts.select_for_update()
        shift = get_object_or_404(shifts, pk=self.kwargs.get("pk"))
        _check_shift_delete_permission(self.request, [shift.pk])
        return shift

    def get_success_url(self):
        return _shifts_list_url(self.request.event, self.request.GET, omit_page=True)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        return super().post(request, *args, **kwargs)

    @transaction.atomic
    def delete(self, request, *args, **kwargs):
        messages.success(request, _("The shift has been deleted."))
        return super().delete(request, *args, **kwargs)


MAX_DB_INTEGER = 2147483647


class MembersQuerysetMixin(Sortable):
    HOURS_FILTER_CHOICES = (("none", _("No hours scheduled")), ("some", _("Has hours scheduled")))

    default_sort_field = "name_sort"
    secondary_sort = {
        # An unknown sort key falls back to the default name order instead of creation order.
        "": ["name_sort", "user__email", "pk"],
        "name_sort": ["user__email", "pk"],
        "user__email": ["name_sort", "pk"],
        "role_sort": ["name_sort", "user__email", "pk"],
        "shifts_assigned": ["name_sort", "user__email", "pk"],
        "shifts_checked_in": ["shifts_assigned", "name_sort", "user__email", "pk"],
        "hours_sort": ["name_sort", "user__email", "pk"],
        "voucher_sort": ["name_sort", "user__email", "pk"],
        "certificate_sort": ["name_sort", "user__email", "pk"],
        "arrived": ["name_sort", "user__email", "pk"],
    }

    @cached_property
    def _can_view_email(self):
        return can_view_email_addresses(self.request.user, self.request.organizer, self.request.event, request=self.request)

    @cached_property
    def _vouchers_on(self):
        return self._vouchers_enabled(self._get_voucher_settings())

    @property
    def sortable_fields(self):
        # Email and voucher columns are only shown to some users, so they are only sortable for them.
        fields = ["name_sort", "role_sort", "shifts_assigned", "shifts_checked_in", "hours_sort", "certificate_sort", "arrived"]
        if self._can_view_email:
            fields.append("user__email")
        if self._vouchers_on:
            fields.append("voucher_sort")
        return fields

    def get_queryset(self):
        event = self.request.event
        with scope(event=event):
            qs = TeamMemberApplication.objects.filter(event=event, status=ApplicationStatus.ACCEPTED).select_related("user", "certificate")

            search = self.request.GET.get("q", "").strip()
            if search:
                can_view_email = can_view_email_addresses(self.request.user, self.request.organizer, event, request=self.request)
                if can_view_email:
                    qs = qs.filter(Q(user__email__icontains=search) | Q(user__fullname__icontains=search))
                else:
                    qs = qs.filter(Q(user__fullname__icontains=search))

            role_id = self._parse_role_id(self.request.GET.get("role", ""))
            if role_id is not None:
                qs = qs.filter(user_id__in=ShiftAssignment.objects.filter(shift__event=event, role_id=role_id).values("team_member_id"))

            # The voucher filter is only shown while vouchers are enabled, so only apply it then.
            voucher_status = self.request.GET.get("voucher", "")
            if voucher_status in VoucherStatus.values and self._vouchers_enabled(self._get_voucher_settings()):
                qs = qs.filter(self._voucher_status_filter(voucher_status))

            certificate_status = self.request.GET.get("certificate", "")
            if certificate_status in CertificateStatus.values:
                qs = qs.filter(self._certificate_status_filter(certificate_status))

            qs = qs.annotate(
                shifts_assigned=Count("user__shift_assignments", filter=Q(user__shift_assignments__shift__event=event)),
                shifts_checked_in=Count(
                    "user__shift_assignments",
                    filter=Q(user__shift_assignments__shift__event=event, user__shift_assignments__started_at__isnull=False),
                ),
                shifts_completed=Count(
                    "user__shift_assignments",
                    filter=Q(user__shift_assignments__shift__event=event, user__shift_assignments__ended_at__isnull=False),
                ),
                hours_scheduled=Sum(
                    ExpressionWrapper(
                        F("user__shift_assignments__shift__end_time") - F("user__shift_assignments__shift__start_time"),
                        output_field=DurationField(),
                    ),
                    filter=Q(user__shift_assignments__shift__event=event),
                ),
            ).prefetch_related(
                Prefetch(
                    "user__shift_assignments",
                    queryset=ShiftAssignment.objects.filter(shift__event=event).select_related("role"),
                    to_attr="event_assignments",
                ),
                Prefetch(
                    "voucher_assignment",
                    queryset=MemberVoucher.objects.select_related("voucher"),
                ),
            )

            # hours_scheduled is an aggregate, so this has to come after the annotation.
            hours = self.request.GET.get("hours", "")
            if hours == "some":
                qs = qs.filter(hours_scheduled__gt=timedelta(0))
            elif hours == "none":
                qs = qs.filter(Q(hours_scheduled__isnull=True) | Q(hours_scheduled=timedelta(0)))

            qs = qs.annotate(
                # The table shows the email when there is no full name, so sort by what is shown.
                name_sort=Lower(Coalesce(NullIf("user__fullname", Value("")), "user__email", output_field=CharField())),
                # Nulls would sort first when descending, so members without roles or hours count as empty.
                role_sort=Coalesce(Min(Lower("user__shift_assignments__role__name"), filter=Q(user__shift_assignments__shift__event=event)), Value("")),
                hours_sort=Coalesce(F("hours_scheduled"), Value(timedelta(0)), output_field=DurationField()),
                # Same order as the certificate status badge: not generated, generated, sent, downloaded.
                certificate_sort=Case(
                    When(self._certificate_status_filter(CertificateStatus.DOWNLOADED), then=Value(3)),
                    When(self._certificate_status_filter(CertificateStatus.SENT), then=Value(2)),
                    When(self._certificate_status_filter(CertificateStatus.GENERATED), then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
                voucher_sort=Case(
                    When(self._voucher_status_filter(VoucherStatus.CLAIMED), then=Value(2)),
                    When(voucher_assignment__status=VoucherStatus.SENT, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
            )
            qs = self.sort_queryset(qs)

        return qs

    @staticmethod
    def _parse_role_id(raw):
        raw = raw.strip()
        # The length check keeps int() away from strings past Python's digit limit, which raise.
        if not (raw.isascii() and raw.isdigit()) or len(raw) > len(str(MAX_DB_INTEGER)):
            return None
        value = int(raw)
        return value if value <= MAX_DB_INTEGER else None

    @staticmethod
    def _voucher_status_filter(voucher_status):
        # A redeemed voucher counts as claimed even before its status has been synced.
        claimed = Q(voucher_assignment__status=VoucherStatus.CLAIMED) | Q(voucher_assignment__voucher__redeemed__gt=0)
        if voucher_status == VoucherStatus.CLAIMED:
            return claimed
        if voucher_status == VoucherStatus.SENT:
            return Q(voucher_assignment__status=VoucherStatus.SENT) & ~claimed
        return (Q(voucher_assignment__isnull=True) | Q(voucher_assignment__status=VoucherStatus.NOT_SENT)) & ~claimed

    @staticmethod
    def _certificate_status_filter(certificate_status):
        downloaded = Q(certificate__downloaded_at__isnull=False)
        sent = Q(certificate__notified_at__isnull=False) & ~downloaded
        generated = (
            Q(certificate__file__isnull=False) & ~Q(certificate__file="") & Q(certificate__notified_at__isnull=True, certificate__downloaded_at__isnull=True)
        )
        if certificate_status == CertificateStatus.DOWNLOADED:
            return downloaded
        if certificate_status == CertificateStatus.SENT:
            return sent
        if certificate_status == CertificateStatus.GENERATED:
            return generated
        return ~downloaded & ~sent & ~generated

    def _get_voucher_settings(self):
        try:
            return self.request.event.volunteer_voucher_settings
        except VolunteerVoucherSettings.DoesNotExist:
            return None

    @staticmethod
    def _vouchers_enabled(voucher_settings):
        return bool(voucher_settings and voucher_settings.enabled and voucher_settings.voucher_tag)


class MembersListView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, MembersQuerysetMixin, PaginationMixin, ListView):
    permission = None
    template_name = "teamshifts/members.html"
    context_object_name = "members"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.request.event
        sort = self.request.GET.get("sort", "")
        sort_field = sort[1:] if sort.startswith("-") else sort
        ctx["current_ordering"] = sort if sort_field in self.sortable_fields else self.default_sort_field
        ctx["hours_filter_choices"] = self.HOURS_FILTER_CHOICES
        with scope(event=event):
            ctx["roles"] = list(TeamRole.objects.filter(event=event))
        ctx["voucher_status_choices"] = VoucherStatus.choices
        ctx["certificate_status_choices"] = CertificateStatus.choices

        ctx["can_view_email"] = can_view_email_addresses(self.request.user, self.request.organizer, self.request.event, request=self.request)
        ctx["can_add_member"] = has_teamshifts_permission(
            self.request.user,
            self.request.organizer,
            self.request.event,
            "can_teamshifts_manage_applicants",
            request=self.request,
        )
        ctx["can_download_members"] = ctx["can_add_member"]
        ctx["can_remove_members"] = ctx["can_add_member"]
        if ctx["can_remove_members"]:
            members_on_page = list(ctx.get("members", []))
            with scope(event=event):
                upcoming_counts = dict(
                    ShiftAssignment.objects.filter(
                        upcoming_assignment_filter(),
                        shift__event=event,
                        team_member_id__in=[member.user_id for member in members_on_page],
                    )
                    .values_list("team_member_id")
                    .annotate(count=Count("pk"))
                )
            for member in members_on_page:
                member.upcoming_shifts = upcoming_counts.get(member.user_id, 0)
        if ctx["can_download_members"]:
            download_url = reverse(
                "plugins:teamshifts:members_download",
                kwargs={"organizer": self.request.organizer.slug, "event": self.request.event.slug},
            )
            filters = {
                key: self.request.GET[key].strip() for key in ("q", "role", "voucher", "certificate", "hours", "sort") if self.request.GET.get(key, "").strip()
            }
            ctx["download_xlsx_url"] = f"{download_url}?{urlencode({**filters, '_format': EXPORT_FORMAT_XLSX})}"
            ctx["download_csv_url"] = f"{download_url}?{urlencode({**filters, '_format': EXPORT_FORMAT_CSV})}"

        voucher_settings = self._get_voucher_settings()
        ctx["vouchers_enabled"] = self._vouchers_enabled(voucher_settings)
        ctx["vouchers_not_configured"] = bool(voucher_settings and voucher_settings.enabled and not voucher_settings.voucher_tag)
        if ctx["vouchers_enabled"]:
            with scope(event=event):
                ctx["voucher_batch_empty"] = voucher_settings.batch_remaining_count() == 0
                members_list = list(ctx.get("members", []))
                newly_claimed_ids = []
                for member in members_list:
                    va = getattr(member, "voucher_assignment", None)
                    if va and va.status != VoucherStatus.CLAIMED and va.voucher.redeemed > 0:
                        va.status = VoucherStatus.CLAIMED
                        newly_claimed_ids.append(va.pk)
                if newly_claimed_ids:
                    MemberVoucher.objects.filter(pk__in=newly_claimed_ids).update(status=VoucherStatus.CLAIMED)
        else:
            ctx["voucher_batch_empty"] = False

        return ctx


class MembersExportView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, MembersQuerysetMixin, View):
    permission = "can_teamshifts_manage_applicants"

    def get(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event):
            exporter = MembersExporter(event, list(self.get_queryset()))
        form = ExporterForm(data={"_format": request.GET.get("_format", EXPORT_FORMAT_XLSX)})
        form.fields = exporter.export_form_fields
        if not form.is_valid():
            return HttpResponseBadRequest("Unsupported export format.")
        filename, content_type, payload = exporter.render(form.cleaned_data)
        response = HttpResponse(payload, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "no-store"
        return response


class MemberCreateView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, FormView):
    permission = "can_teamshifts_manage_applicants"
    template_name = "teamshifts/member_add.html"
    form_class = TeamMemberApplicationForm

    def _get_cfm(self):
        with scope(event=self.request.event):
            cfm, _created = CallForTeamMembers.objects.get_or_create(event=self.request.event)
        return cfm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["event"] = self.request.event
        kwargs["cfm"] = self._get_cfm()
        kwargs["organizer_mode"] = True
        return kwargs

    def form_valid(self, form):
        try:
            application = add_member_from_organizer(event=self.request.event, form=form)
        except AlreadyMemberError:
            form.add_error("email", _("This person is already an accepted team member for this event."))
            return self.form_invalid(form)

        transaction.on_commit(lambda app=application: queue_lifecycle_email(app, EmailTemplateRoles.MEMBER_ADDED_BY_ORGANIZER))
        messages.success(self.request, _("Team member added."))
        return redirect(
            "plugins:teamshifts:members",
            organizer=self.request.organizer.slug,
            event=self.request.event.slug,
        )


class MemberArrivedToggleView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def post(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event):
            application = get_object_or_404(TeamMemberApplication, pk=kwargs["pk"], event=event, status=ApplicationStatus.ACCEPTED)
            application.arrived = not application.arrived
            application.save(update_fields=["arrived"])
            maybe_auto_issue_certificate(application)
            return JsonResponse({"success": True, "arrived": application.arrived})


class BulkRemoveMembersView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"

    def post(self, request, *args, **kwargs):
        event = request.event
        members_url = reverse("plugins:teamshifts:members", kwargs={"organizer": request.organizer.slug, "event": event.slug})
        parsed_ids = (MembersQuerysetMixin._parse_role_id(raw) for raw in request.POST.getlist("member_ids"))
        member_ids = [pk for pk in parsed_ids if pk is not None]
        if not member_ids:
            messages.warning(request, _("No members selected."))
            return redirect(members_url)

        result = remove_members_from_team(
            event=event,
            application_ids=member_ids,
            user=request.user,
            notify=request.POST.get("notify") == "on",
            cancel_vouchers=request.POST.get("cancel_vouchers") == "on",
        )
        if not result["removed"]:
            messages.warning(request, _("None of the selected people are team members any more."))
            return redirect(members_url)

        parts = [
            ngettext(
                "%(count)d member removed from the team.",
                "%(count)d members removed from the team.",
                result["removed"],
            )
            % {"count": result["removed"]},
            ngettext(
                "%(count)d shift spot freed up.",
                "%(count)d shift spots freed up.",
                result["freed_spots"],
            )
            % {"count": result["freed_spots"]},
        ]
        if result["emails_queued"]:
            parts.append(
                ngettext(
                    "%(count)d notification email sent.",
                    "%(count)d notification emails sent.",
                    result["emails_queued"],
                )
                % {"count": result["emails_queued"]}
            )
        if result["vouchers_cancelled"]:
            parts.append(
                ngettext(
                    "%(count)d unused voucher cancelled.",
                    "%(count)d unused vouchers cancelled.",
                    result["vouchers_cancelled"],
                )
                % {"count": result["vouchers_cancelled"]}
            )
        messages.success(request, " ".join(str(part) for part in parts))
        return redirect(members_url)


class CustomEmailTemplateCreateView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/custom_email_template_form.html"

    def get(self, request, *args, **kwargs):
        form = CustomEmailTemplateForm(locales=request.event.settings.locales)
        return render(request, self.template_name, {"form": form})

    def post(self, request, *args, **kwargs):
        form = CustomEmailTemplateForm(request.POST, locales=request.event.settings.locales)
        if form.is_valid():
            template = form.save(commit=False)
            template.event = request.event
            with scope(event=request.event):
                template.save()
            messages.success(request, _("Template created."))
            return redirect(
                "plugins:teamshifts:email_templates",
                organizer=request.organizer.slug,
                event=request.event.slug,
            )
        return render(request, self.template_name, {"form": form})


class CustomEmailTemplateDeleteView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_send_emails"
    template_name = "teamshifts/custom_email_template_delete.html"

    def _get_template(self, request, pk):
        with scope(event=request.event):
            return get_object_or_404(TeamShiftsCustomEmailTemplate, pk=pk, event=request.event)

    def get(self, request, *args, **kwargs):
        template = self._get_template(request, kwargs["pk"])
        return render(request, self.template_name, {"object": template})

    def post(self, request, *args, **kwargs):
        template = self._get_template(request, kwargs["pk"])
        with scope(event=request.event):
            template.delete()
        messages.success(request, _("Template deleted."))
        return redirect(
            "plugins:teamshifts:email_templates",
            organizer=request.organizer.slug,
            event=request.event.slug,
        )


class ShiftScheduleTalksAPIView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def get(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event):
            data = {
                "version": None,
                "event_start": event.date_from.isoformat() if event.date_from else "",
                "event_end": event.date_to.isoformat() if event.date_to else "",
                "timezone": event.timezone,
                "locales": ["en"],
                "rooms": [],
                "tracks": [],
                "speakers": [],
                "talks": [],
                "warnings": {},
                "roles": [],
            }

            roles = event.team_roles.all()
            allowed = get_allowed_role_ids(request.user, request.organizer, event, request=request)
            if allowed is not None:
                roles = roles.filter(pk__in=allowed)
            for role in roles:
                data["roles"].append({"id": role.id, "name": {"en": role.name}, "is_restricted": role.is_restricted})

            locations = event.shift_locations.select_related("linked_room").all()
            for loc in locations:
                if _location_is_available(loc):
                    data["rooms"].append(_serialize_location_room(loc))

            shifts = event.shifts.all().prefetch_related(
                "role_assignments__role",
                "assignments__team_member",
                "assignments__role",
            )
            for shift in shifts:
                roles_data = []
                for role_assignment in shift.role_assignments.all():
                    assignments = []
                    for assignment in shift.assignments.all():
                        if assignment.team_member_id and assignment.role_id == role_assignment.role_id:
                            name = assignment.team_member.get_full_name() or assignment.team_member.email
                            assignments.append(
                                {
                                    "id": assignment.team_member.id,
                                    "name": name,
                                    "started_at": assignment.started_at.isoformat() if assignment.started_at else None,
                                    "ended_at": assignment.ended_at.isoformat() if assignment.ended_at else None,
                                }
                            )
                    roles_data.append(
                        {
                            "id": role_assignment.role.id,
                            "name": {"en": role_assignment.role.name},
                            "capacity": role_assignment.capacity,
                            "assigned": assignments,
                            "is_restricted": role_assignment.role.is_restricted,
                        }
                    )
                data["talks"].append(
                    {
                        "id": shift.id,
                        "code": str(shift.id),
                        "title": {"en": shift.name or "Shift"},
                        "abstract": "",
                        "description": shift.description,
                        "room": shift.location_id,
                        "start": shift.start_time.isoformat() if shift.start_time else "",
                        "end": shift.end_time.isoformat() if shift.end_time else "",
                        "duration": int((shift.end_time - shift.start_time).total_seconds() / 60) if shift.end_time and shift.start_time else 0,
                        "roles": roles_data,
                        "state": "confirmed",
                    }
                )
            return JsonResponse(data)

    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            return HttpResponseBadRequest("Invalid JSON body.")
        event = request.event
        with scope(event=event), transaction.atomic():
            if not data.get("start") or not data.get("end"):
                return HttpResponseBadRequest("Both 'start' and 'end' are required.")
            try:
                start = dateutil.parser.parse(data["start"])
                end = dateutil.parser.parse(data["end"])
            except (ValueError, OverflowError):
                return HttpResponseBadRequest("Invalid date format.")
            if end <= start:
                return HttpResponseBadRequest("'end' must be after 'start'.")
            room_id = data.get("room")
            if isinstance(room_id, dict):
                room_id = room_id.get("id")

            location = ShiftLocation.objects.filter(id=room_id, event=event).first() if room_id else None

            title_val = data.get("title", {})
            if isinstance(title_val, dict):
                shift_name = title_val.get("en", "Shift")
            elif isinstance(title_val, str):
                shift_name = title_val
            else:
                shift_name = "Shift"

            _check_shift_role_changes(request, data.get("roles", []))
            roles = []
            for role_data in data.get("roles", []):
                role_id = _normalize_shift_role_number(role_data.get("id"))
                if role_id:
                    role = TeamRole.objects.filter(pk=role_id, event=event).first()
                    if not role:
                        return HttpResponseBadRequest("Role ID does not belong to this event.")
                    roles.append((role, role_data.get("capacity", 1)))

            shift = Shift.objects.create(
                event=event,
                name=shift_name,
                description=data.get("description", ""),
                location=location,
                start_time=start,
                end_time=end,
            )

            for role, capacity in roles:
                ShiftRoleAssignment.objects.create(shift=shift, role=role, capacity=capacity)

            return JsonResponse({"id": shift.id})


class ShiftScheduleTalkAPIView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def patch(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            return HttpResponseBadRequest("Invalid JSON body.")
        event = request.event
        # Lock the shift like the assignment and claim views, so no team member is assigned between the capacity check and the role update.
        with scope(event=event), transaction.atomic():
            shift = get_object_or_404(Shift.objects.select_for_update(), pk=kwargs["pk"], event=event)
            if "roles" in data:
                allowed = _check_shift_role_changes(request, data["roles"], shift)
                incoming_role_ids = set()
                for role_data in data["roles"]:
                    role_id = _normalize_shift_role_number(role_data.get("id"))
                    if role_id:
                        incoming_role_ids.add(role_id)
                valid_roles = TeamRole.objects.filter(pk__in=incoming_role_ids, event=event)
                valid_role_ids = set(valid_roles.values_list("pk", flat=True))
                invalid_ids = incoming_role_ids - valid_role_ids
                if invalid_ids:
                    return HttpResponseBadRequest("One or more role IDs do not belong to this event.")
            elif "role" in data and "capacity" in data:
                allowed = _check_shift_role_changes(request, [{"id": data["role"], "capacity": data["capacity"]}], shift)
                role_id = _normalize_shift_role_number(data["role"])
                if role_id:
                    if not TeamRole.objects.filter(pk=role_id, event=event).exists():
                        return HttpResponseBadRequest("Role ID does not belong to this event.")
            else:
                allowed = None

            if data.get("start"):
                try:
                    shift.start_time = dateutil.parser.parse(data["start"])
                    if data.get("end"):
                        shift.end_time = dateutil.parser.parse(data["end"])
                    elif shift.start_time and shift.end_time:
                        duration = (shift.end_time - shift.start_time).total_seconds() / 60
                        shift.end_time = shift.start_time + timedelta(minutes=duration)
                    else:
                        shift.end_time = shift.start_time + timedelta(minutes=data.get("duration", 60) or 60)
                except (TypeError, ValueError, OverflowError):
                    return HttpResponseBadRequest("Invalid date format for 'start'/'end'.")

                if shift.start_time and shift.end_time and shift.end_time <= shift.start_time:
                    return HttpResponseBadRequest("'end' must be after 'start'.")

            if "room" in data:
                room_id = data["room"]
                if isinstance(room_id, dict):
                    room_id = room_id.get("id")
                shift.location = ShiftLocation.objects.filter(id=room_id, event=event).first() if room_id else None

            if "title" in data:
                title_val = data["title"]
                if isinstance(title_val, dict):
                    shift.name = title_val.get("en", shift.name)
                elif isinstance(title_val, str):
                    shift.name = title_val
            if "description" in data:
                shift.description = data["description"]

            if "roles" in data:
                capacities = {role_data.get("id"): role_data.get("capacity", 1) for role_data in data["roles"] if role_data.get("id")}
            elif data.get("role") and "capacity" in data:
                capacities = {data["role"]: data["capacity"]}
            else:
                capacities = {}
            capacity_errors = overfilled_role_errors(shift, capacities)
            if capacity_errors:
                return JsonResponse({"detail": next(iter(capacity_errors.values()))}, status=400)

            shift.save()

            if "roles" in data:
                assignments = shift.assignments.exclude(role_id__in=incoming_role_ids)
                role_assignments = shift.role_assignments.all()
                if allowed is not None:
                    assignments = assignments.filter(role_id__in=allowed)
                    role_assignments = role_assignments.filter(role_id__in=allowed)
                assignments.delete()
                role_assignments.delete()
                for role_data in data["roles"]:
                    role_id = _normalize_shift_role_number(role_data.get("id"))
                    capacity = role_data.get("capacity", 1)
                    if role_id and (allowed is None or role_id in allowed):
                        ShiftRoleAssignment.objects.create(shift=shift, role_id=role_id, capacity=capacity)
            elif "role" in data and "capacity" in data:
                assignments = shift.assignments.exclude(role_id=role_id) if role_id else shift.assignments.all()
                role_assignments = shift.role_assignments.all()
                if allowed is not None:
                    assignments = assignments.filter(role_id__in=allowed)
                    role_assignments = role_assignments.filter(role_id__in=allowed)
                assignments.delete()
                role_assignments.delete()
                if role_id and (allowed is None or role_id in allowed):
                    ShiftRoleAssignment.objects.create(shift=shift, role_id=role_id, capacity=data.get("capacity", 1))

            shift = Shift.objects.prefetch_related(
                "role_assignments__role",
                "assignments__team_member",
                "assignments__role",
                "assignments__assigned_by",
            ).get(pk=shift.pk)
            return JsonResponse({"status": "ok", "talk": _shift_talk_payload(shift)})

    def delete(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event), transaction.atomic():
            shift = get_object_or_404(Shift.objects.select_for_update(), pk=kwargs["pk"], event=event)
            _check_shift_delete_permission(request, [shift.pk])
            shift.delete()
            return JsonResponse({"status": "ok"})


class ShiftScheduleMembersAPIView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def get(self, request, *args, **kwargs):
        event = request.event
        show_email = can_view_email_addresses(request.user, request.organizer, event, request=request)
        with scope(event=event):
            apps = TeamMemberApplication.objects.filter(event=event, status=ApplicationStatus.ACCEPTED).select_related("user")
            members = []
            for app in apps:
                if app.user:
                    name = app.user.get_full_name() or app.user.email
                    member = {"id": app.user.id, "name": name}
                    if show_email:
                        member["email"] = app.user.email
                    members.append(member)
            return JsonResponse({"members": members})


def _lock_member_for_overlap_check(user):
    User.objects.select_for_update().get(pk=user.pk)


def _queue_lifecycle_email_safely(application, template_role):
    try:
        queue_lifecycle_email(application, template_role)
    except Exception:
        logger.exception(
            "[TeamShifts] Failed to queue %s email for application %s",
            template_role,
            application.pk,
        )


def _queue_shift_summary_safely(event, user):
    try:
        queue_shift_summary_email(event=event, user=user)
    except Exception:
        logger.exception("[TeamShifts] Failed to queue shift summary for user %s", user.pk)


def _notify_shift_change_safely(event, user, shift, role, template_role):
    try:
        # Savepoint, so a failed queue write inside the caller's transaction doesn't roll back the shift change.
        with transaction.atomic():
            queue_shift_notification_email(
                event=event,
                user=user,
                shift=shift,
                role=role,
                template_role=template_role,
            )
    except Exception:
        logger.exception(
            "[TeamShifts] Failed to queue %s notification for user %s, shift %s",
            template_role,
            user.pk,
            shift.pk,
        )


class ShiftScheduleAssignmentsAPIView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def post(self, request, *args, **kwargs):
        try:
            data = json.loads(request.body.decode())
        except (UnicodeDecodeError, json.JSONDecodeError):
            return JsonResponse(
                {"detail": "The request could not be processed. Please try again."},
                status=400,
            )
        event = request.event
        with scope(event=event):
            shift_id = data.get("shift_id")
            user_id = data.get("user_id")
            role_id_provided = "role_id" in data
            role_id = data.get("role_id")

            if role_id_provided:
                if isinstance(role_id, bool):
                    return JsonResponse(
                        {"detail": "Invalid role_id."},
                        status=400,
                    )
                if isinstance(role_id, str):
                    if not role_id.isascii() or not role_id.isdigit():
                        return JsonResponse(
                            {"detail": "Invalid role_id."},
                            status=400,
                        )
                    role_id = int(role_id)
                elif not isinstance(role_id, int):
                    return JsonResponse(
                        {"detail": "Invalid role_id."},
                        status=400,
                    )

            shift = get_object_or_404(Shift, pk=shift_id, event=event)

            if role_id_provided and not can_act_on_role(
                request.user,
                request.organizer,
                event,
                role_id,
                request=request,
            ):
                return JsonResponse(
                    {"detail": "You cannot assign members to this role."},
                    status=400,
                )

            if not TeamMemberApplication.objects.filter(event=event, status=ApplicationStatus.ACCEPTED, user_id=user_id).exists():
                return JsonResponse(
                    {"detail": "User is not an accepted team member for this event."},
                    status=400,
                )
            user = get_object_or_404(User, pk=user_id)

            if role_id_provided and not shift.role_assignments.filter(role_id=role_id).exists():
                return JsonResponse(
                    {"detail": "Role is not configured for this shift."},
                    status=400,
                )

            with transaction.atomic():
                Shift.objects.select_for_update().get(pk=shift.pk, event=event)
                if role_id_provided:
                    role_assignment = shift.role_assignments.select_for_update().filter(role_id=role_id).first()
                    if role_assignment:
                        current_count = ShiftAssignment.objects.filter(shift=shift, role_id=role_id).exclude(team_member=user).count()
                        if current_count >= role_assignment.capacity:
                            return JsonResponse(
                                {"detail": "Role capacity has been reached for this shift."},
                                status=400,
                            )

                _lock_member_for_overlap_check(user)
                # Recheck under the lock "Remove from team" also takes, so a removal can't slip in between.
                if not TeamMemberApplication.objects.filter(event=event, status=ApplicationStatus.ACCEPTED, user_id=user.pk).exists():
                    return JsonResponse(
                        {"detail": "User is not an accepted team member for this event."},
                        status=400,
                    )
                if shift.start_time and shift.end_time:
                    conflicting = (
                        ShiftAssignment.objects.filter(
                            team_member=user,
                            shift__event=event,
                            shift__start_time__lt=shift.end_time,
                            shift__end_time__gt=shift.start_time,
                        )
                        .exclude(shift=shift)
                        .select_related("shift")
                        .first()
                    )
                    if conflicting:
                        return JsonResponse(
                            {"detail": "Member is already assigned to another shift during this time."},
                            status=400,
                        )

                previous_role_id = ShiftAssignment.objects.filter(shift=shift, team_member=user).values_list("role_id", flat=True).first()
                assignment, created = ShiftAssignment.objects.update_or_create(
                    shift=shift,
                    team_member=user,
                    defaults={"role_id": role_id, "assigned_by": request.user},
                )
                if created or previous_role_id != role_id:
                    shift_role_assignment = shift.role_assignments.select_related("role").filter(role_id=role_id).first() if role_id else None
                    role = shift_role_assignment.role if shift_role_assignment else None
                    # Queued inside the transaction so the email commits with the change, in commit order.
                    _notify_shift_change_safely(event, user, shift, role, EmailTemplateRoles.SHIFT_ASSIGNED_BY_ORGANIZER)
                    transaction.on_commit(lambda event=event, user=user: _queue_shift_summary_safely(event, user))
            shift = Shift.objects.prefetch_related(
                "role_assignments__role",
                "assignments__team_member",
                "assignments__role",
                "assignments__assigned_by",
            ).get(pk=shift.pk)
            return JsonResponse({"status": "ok", "roles": _shift_roles_payload(shift)})

    def delete(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event):
            shift_id = request.GET.get("shift_id")
            user_id = request.GET.get("user_id")
            role_id = request.GET.get("role_id")
            role_id_provided = role_id is not None

            if role_id_provided:
                try:
                    role_id = int(role_id)
                except (TypeError, ValueError):
                    return JsonResponse(
                        {"detail": "Invalid role_id."},
                        status=400,
                    )

            shift = get_object_or_404(Shift, pk=shift_id, event=event)
            if role_id_provided and not can_act_on_role(
                request.user,
                request.organizer,
                event,
                role_id,
                request=request,
            ):
                return JsonResponse(
                    {"detail": "You cannot unassign members from this role."},
                    status=400,
                )
            with transaction.atomic():
                # Lock the row so a repeated request waits, then finds nothing and sends no second email.
                assignment = (
                    ShiftAssignment.objects.select_for_update(of=("self",))
                    .select_related("team_member", "role")
                    .filter(shift=shift, team_member_id=user_id, role_id=role_id)
                    .first()
                )
                if assignment:
                    user, role = assignment.team_member, assignment.role
                    assignment.delete()
                    _notify_shift_change_safely(event, user, shift, role, EmailTemplateRoles.SHIFT_UNASSIGNED_BY_ORGANIZER)
                    transaction.on_commit(lambda event=event, user=user: _queue_shift_summary_safely(event, user))
            shift = Shift.objects.prefetch_related(
                "role_assignments__role",
                "assignments__team_member",
                "assignments__role",
                "assignments__assigned_by",
            ).get(pk=shift.pk)
            return JsonResponse({"status": "ok", "roles": _shift_roles_payload(shift)})


class ShiftScheduleAvailabilitiesAPIView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def get(self, request, *args, **kwargs):
        return JsonResponse({"rooms": {}, "talks": {}})


class ShiftScheduleWarningsAPIView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def get(self, request, *args, **kwargs):
        return JsonResponse({})


@method_decorator(ensure_csrf_cookie, name="dispatch")
class ShiftScheduleGridEditorView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, TemplateView):
    permission = "can_teamshifts_create_shifts"
    template_name = "teamshifts/schedule_grid.html"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)

        language_information = get_language_info(get_language())
        path = language_information.get("path", language_information.get("code", "en"))
        ctx["gettext_language"] = path.replace("-", "_")

        with scope(event=self.request.event):
            cfm = getattr(self.request.event, "call_for_team_members", None)
            ctx["shift_schedule_published"] = cfm.shift_schedule_published if cfm else False
            ctx["self_signup_closes_at"] = cfm.self_signup_closes_at if cfm else None
            ctx["self_signup_open"] = cfm.self_signup_open if cfm else True
            ctx["self_signup_form"] = SelfSignupCloseForm(instance=cfm, event=self.request.event)
        return ctx


class ShiftScheduleTogglePublishView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def post(self, request, *args, **kwargs):
        event = request.event
        action = request.POST.get("action")
        with scope(event=event), transaction.atomic():
            cfm, _created = CallForTeamMembers.objects.select_for_update().get_or_create(event=event)
            if action == "publish":
                cfm.shift_schedule_published = True
            elif action == "unpublish":
                cfm.shift_schedule_published = False
            else:
                cfm.shift_schedule_published = not cfm.shift_schedule_published
            cfm.save(update_fields=["shift_schedule_published"])
            if cfm.shift_schedule_published:
                messages.success(request, _("Shift schedule has been published. Team members can now view it."))
            else:
                messages.success(request, _("Shift schedule has been unpublished. Team members can no longer view it."))
        return redirect(
            reverse(
                "plugins:teamshifts:schedule_grid",
                kwargs={"organizer": request.organizer.slug, "event": event.slug},
            )
        )


class ShiftScheduleSelfSignupView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_create_shifts"

    def post(self, request, *args, **kwargs):
        event = request.event
        with scope(event=event), transaction.atomic():
            cfm, _created = CallForTeamMembers.objects.select_for_update().get_or_create(event=event)
            if request.POST.get("action") == "clear":
                cfm.self_signup_closes_at = None
                cfm.save(update_fields=["self_signup_closes_at"])
                messages.success(request, _("Settings saved."))
            else:
                form = SelfSignupCloseForm(data=request.POST, instance=cfm, event=event)
                if form.is_valid():
                    form.save()
                    messages.success(request, _("Settings saved."))
                else:
                    for error in form.errors.get("self_signup_closes_at", []):
                        messages.error(request, error)
        return redirect(
            reverse(
                "plugins:teamshifts:schedule_grid",
                kwargs={"organizer": request.organizer.slug, "event": event.slug},
            )
        )


def _get_accepted_application(request, event):
    with scope(event=event):
        return TeamMemberApplication.objects.filter(event=event, user=request.user, status=ApplicationStatus.ACCEPTED).first()


def _public_person_label(user, fallback):
    if not user:
        return fallback
    name = (user.get_full_name() or "").strip()
    return name or fallback


def _shift_roles_payload(shift):
    grouped = {}
    for assignment in shift.assignments.all():
        if not assignment.team_member_id or not assignment.role_id:
            continue
        assigned_by = assignment.assigned_by
        grouped.setdefault(assignment.role_id, []).append(
            {
                "id": assignment.team_member_id,
                "name": _public_person_label(assignment.team_member, str(_("Team member"))),
                "self_assigned": assignment.assigned_by_id is None,
                "assigned_by_name": _public_person_label(assigned_by, str(_("Organizer"))) if assigned_by else None,
            }
        )
    roles_data = []
    for sra in shift.role_assignments.all():
        roles_data.append(
            {
                "id": sra.role_id,
                "name": {"en": sra.role.name},
                "capacity": sra.capacity,
                "assigned": grouped.get(sra.role_id, []),
                "is_restricted": sra.role.is_restricted,
            }
        )
    return roles_data


_BLOCK_TAG_RE = re.compile(
    r"</?(?:address|article|aside|blockquote|dd|details|div|dl|dt|figcaption"
    r"|figure|footer|h[1-6]|header|li|main|nav|ol|p|pre|section|summary"
    r"|table|tbody|td|tfoot|th|thead|tr|ul)\b[^>]*>|<br\b[^>]*>",
    re.IGNORECASE,
)


def _html_to_plain(value: str) -> str:
    """Convert rich-text HTML to plain text for schedule tooltips."""
    if not value:
        return ""
    text = _BLOCK_TAG_RE.sub("\n", value)
    text = strip_tags(text)
    text = html_mod.unescape(text)
    return "\n".join(line.strip() for line in text.splitlines() if line.strip())


def _location_name_dict(loc: "ShiftLocation") -> dict[str, str]:
    """Build a localized name dict for a ShiftLocation.

    If the location is linked to a talks Room, the I18nCharField from the Room
    is used so that multi-language names are passed to the frontend.  Otherwise,
    the plain CharField is wrapped in ``{"en": name}``.
    """
    if loc.linked_room_id is not None and loc.linked_room is not None:
        room_name = loc.linked_room.name
        if hasattr(room_name, "data") and isinstance(room_name.data, dict):
            return {k: v for k, v in room_name.data.items() if v}
        return {"en": str(room_name)}
    return {"en": loc.name}


def _serialize_location_room(loc: "ShiftLocation") -> dict:
    """Serialize a ShiftLocation as a schedule-editor room entry."""
    return {
        "id": loc.id,
        "name": _location_name_dict(loc),
        "description": {"en": _html_to_plain(loc.description)},
    }


def _location_is_available(loc: "ShiftLocation") -> bool:
    """Return False if the location's linked talks Room is deleted or unscheduled."""
    if loc.linked_room_id is None:
        return True
    room = loc.linked_room
    if room is None:
        return True
    return not room.deleted and not room.is_unscheduled


def _shift_talk_payload(shift):
    duration = int((shift.end_time - shift.start_time).total_seconds() / 60) if shift.end_time and shift.start_time else 0
    return {
        "id": shift.id,
        "code": str(shift.id),
        "title": {"en": shift.name or "Shift"},
        "abstract": "",
        "description": shift.description or "",
        "speakers": [],
        "track": None,
        "room": shift.location_id,
        "start": shift.start_time.isoformat() if shift.start_time else "",
        "end": shift.end_time.isoformat() if shift.end_time else "",
        "duration": duration,
        "roles": _shift_roles_payload(shift),
        "state": "confirmed",
        "do_not_record": False,
    }


def _public_shifts_queryset(event):
    return event.shifts.filter(
        location__isnull=False,
    ).prefetch_related(
        "role_assignments__role",
        "assignments__team_member",
        "assignments__role",
        "assignments__assigned_by",
    )


def _request_role_id(request):
    role_id = request.POST.get("role_id")
    if role_id is None and request.body:
        try:
            body = json.loads(request.body.decode())
            role_id = body.get("role_id")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            role_id = None
    try:
        return int(role_id)
    except (TypeError, ValueError):
        return None


def _request_send_email(request):
    """Return the "Email me" choice from the claim/drop dialog, or None if the request has none."""
    value = request.POST.get("send_email")
    if value is None and request.content_type == "application/json" and request.body:
        try:
            body = json.loads(request.body.decode())
            value = body.get("send_email")
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError):
            value = None
    if value is None or isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("", "0", "false", "off", "no")


def _saved_shift_action_emails(application):
    """The saved choice, or the default (on) for a TeamShifts manager who is not a member yet."""
    return application.shift_action_emails if application is not None else True


def _resolve_shift_action_emails(application, requested):
    """Save the volunteer's choice when the request carries one, and return whether to email them."""
    if requested is None:
        return _saved_shift_action_emails(application)
    if application is None:
        return requested
    if requested != application.shift_action_emails:
        TeamMemberApplication.objects.filter(pk=application.pk).update(shift_action_emails=requested)
        application.shift_action_emails = requested
    return requested


def _wants_json(request):
    accept = request.headers.get("Accept", "")
    return request.headers.get("X-Requested-With") == "XMLHttpRequest" or "application/json" in accept


class PublicShiftScheduleMixin:
    redirect_unpublished_to_schedule = True
    allow_teamshifts_managers = False

    def _can_access_schedule(self, request):
        if self.member_application is not None:
            return True
        return self.allow_teamshifts_managers and has_any_teamshifts_permission(request.user, self.organizer, self.event, request=request)

    def _email_choice_application(self):
        """The user's application for this event, whatever its status. It holds their claim/drop email choice."""
        if self.member_application is not None:
            return self.member_application
        with scope(event=self.event):
            return TeamMemberApplication.objects.filter(event=self.event, user=self.request.user).first()

    def dispatch(self, request, *args, **kwargs):
        if "teamshifts" not in request.event.get_plugins():
            raise Http404
        if not request.user.is_authenticated:
            login_url = reverse(
                "cfp:event.login",
                kwargs={"organizer": request.organizer.slug, "event": request.event.slug},
            )
            return redirect(f"{login_url}?next={request.get_full_path()}")
        self.event = request.event
        self.organizer = request.organizer
        self.member_application = _get_accepted_application(request, self.event)
        if not self._can_access_schedule(request):
            if _wants_json(request):
                return JsonResponse(
                    {"status": "error", "error": str(_("You need to be an accepted team member to view the shift schedule."))},
                    status=403,
                )
            messages.error(
                request,
                _("You need to be an accepted team member to view the shift schedule."),
            )
            return redirect(
                reverse(
                    "plugins:teamshifts:apply",
                    kwargs={"organizer": self.organizer.slug, "event": self.event.slug},
                )
            )
        with scope(event=self.event):
            cfm = getattr(self.event, "call_for_team_members", None)
            self.shift_schedule_published = bool(cfm and cfm.shift_schedule_published)
            self.self_signup_closes_at = cfm.self_signup_closes_at if cfm else None
            self.self_signup_open = cfm.self_signup_open if cfm else True
        if not self.shift_schedule_published and self.redirect_unpublished_to_schedule:
            messages.info(
                request,
                _("The shift schedule has not been published yet. Please check back later."),
            )
            return redirect(
                reverse(
                    "plugins:teamshifts:public_shift_schedule",
                    kwargs={"organizer": self.organizer.slug, "event": self.event.slug},
                )
            )
        return super().dispatch(request, *args, **kwargs)


class PublicShiftScheduleAPIView(PublicShiftScheduleMixin, View):
    allow_teamshifts_managers = True

    def get(self, request, *args, **kwargs):
        event = self.event
        is_teamshifts_manager = has_any_teamshifts_permission(request.user, request.organizer, event, request=request)

        with scope(event=event):
            data = {
                "version": None,
                "mode": "shifts",
                "current_user_id": request.user.pk,
                "current_user_name": request.user.get_full_name() or request.user.email,
                "can_manage_shifts": has_teamshifts_permission(request.user, request.organizer, event, "can_teamshifts_create_shifts", request=request),
                "shift_action_emails": _saved_shift_action_emails(self._email_choice_application()),
                "can_self_signup": self.self_signup_open or is_teamshifts_manager,
                "self_signup_closes_at": self.self_signup_closes_at.isoformat() if self.self_signup_closes_at and not is_teamshifts_manager else None,
                "event_start": event.date_from.isoformat() if event.date_from else "",
                "event_end": event.date_to.isoformat() if event.date_to else "",
                "timezone": str(event.timezone),
                "locales": list(event.settings.locales or ["en"]),
                "rooms": [],
                "tracks": [],
                "speakers": [],
                "talks": [],
                "warnings": {},
                "roles": [],
            }

            roles = event.team_roles.all()
            allowed = get_allowed_role_ids(request.user, request.organizer, event, request=request) if data["can_manage_shifts"] else None
            if allowed is not None:
                roles = roles.filter(pk__in=allowed)
            for role in roles:
                data["roles"].append({"id": role.id, "name": {"en": role.name}, "is_restricted": role.is_restricted})

            for loc in event.shift_locations.select_related("linked_room").all():
                if _location_is_available(loc):
                    data["rooms"].append(_serialize_location_room(loc))

            for shift in _public_shifts_queryset(event):
                data["talks"].append(_shift_talk_payload(shift))

        return JsonResponse(data)


def _schedule_json(data):
    return json.dumps(data, default=str).translate({ord(">"): "\\u003E", ord("<"): "\\u003C", ord("&"): "\\u0026"})


@method_decorator(ensure_csrf_cookie, name="dispatch")
class PublicShiftScheduleView(PublicShiftScheduleMixin, TemplateView):
    template_name = "teamshifts/shift_schedule.html"
    redirect_unpublished_to_schedule = False
    allow_teamshifts_managers = True

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.event

        if not self.shift_schedule_published:
            ctx.update({"event": event, "shift_schedule_published": False})
            return ctx

        with scope(event=event):
            locations = list(event.shift_locations.select_related("linked_room").all())
            shifts = list(_public_shifts_queryset(event))
            roles_queryset = event.team_roles.all()
            can_manage_shifts = has_teamshifts_permission(self.request.user, self.organizer, event, "can_teamshifts_create_shifts", request=self.request)
            allowed = get_allowed_role_ids(self.request.user, self.organizer, event, request=self.request) if can_manage_shifts else None
            if allowed is not None:
                roles_queryset = roles_queryset.filter(pk__in=allowed)
            roles = [{"id": role.id, "name": {"en": role.name}, "is_restricted": role.is_restricted} for role in roles_queryset]
            is_teamshifts_manager = has_any_teamshifts_permission(self.request.user, self.organizer, event, request=self.request)

        rooms = [_serialize_location_room(loc) for loc in locations if _location_is_available(loc)]

        schedule_data = {
            "mode": "shifts",
            "current_user_id": self.request.user.pk,
            "current_user_name": self.request.user.get_full_name() or self.request.user.email,
            "can_manage_shifts": can_manage_shifts,
            "shift_action_emails": _saved_shift_action_emails(self._email_choice_application()),
            "can_self_signup": self.self_signup_open or is_teamshifts_manager,
            "self_signup_closes_at": self.self_signup_closes_at.isoformat() if self.self_signup_closes_at and not is_teamshifts_manager else None,
            "talks": [_shift_talk_payload(shift) for shift in shifts],
            "rooms": rooms,
            "roles": roles,
            "tracks": [],
            "speakers": [],
            "version": None,
            "timezone": str(event.timezone),
            "event_start": event.date_from.isoformat() if event.date_from else "",
            "event_end": event.date_to.isoformat() if event.date_to else "",
            "content_locales": list(event.settings.locales or ["en"]),
            "feature_flags": {},
        }

        ctx.update(
            {
                "event": event,
                "event_tz": str(event.timezone),
                "schedule_data_json": _schedule_json(schedule_data),
                "schedule_meta_json": _schedule_json({"exporters": build_shift_schedule_exporters(event)}),
                "shift_schedule_published": True,
                "self_signup_open": self.self_signup_open,
                "self_signup_closes_at": self.self_signup_closes_at,
                "show_self_signup_notice": not is_teamshifts_manager,
            }
        )
        return ctx


class ShiftClaimView(PublicShiftScheduleMixin, View):
    allow_teamshifts_managers = True

    def post(self, request, *args, **kwargs):
        event = self.event
        shift_pk = kwargs["pk"]
        role_id = _request_role_id(request)
        requested_send_email = _request_send_email(request)
        schedule_url = reverse(
            "plugins:teamshifts:public_shift_schedule",
            kwargs={"organizer": self.organizer.slug, "event": event.slug},
        )

        def fail(message, status=400):
            if _wants_json(request):
                return JsonResponse({"status": "error", "error": str(message)}, status=status)
            messages.error(request, message)
            return redirect(schedule_url)

        if role_id is None:
            return fail(_("Select a role to sign up for."))

        shift_started_message = _("This shift has already started.")
        signup_closed_message = _("Sign-up for shifts has closed. Please contact the organizers if you'd like to help.")
        is_teamshifts_manager = has_any_teamshifts_permission(request.user, self.organizer, event, request=request)

        with scope(event=event):
            shift = get_object_or_404(Shift, pk=shift_pk, event=event)
            if shift.start_time <= now():
                return fail(shift_started_message)
            if not self.self_signup_open and not is_teamshifts_manager:
                return fail(signup_closed_message)
            sra = shift.role_assignments.select_related("role").filter(role_id=role_id).first()
            if sra is None:
                return fail(_("This role is not configured for the shift."))
            if sra.role.is_restricted:
                return fail(_("This role requires organizer assignment — you cannot sign up directly."))

            with transaction.atomic():
                locked_shift = Shift.objects.select_for_update().get(pk=shift.pk, event=event)
                sra_locked = ShiftRoleAssignment.objects.select_for_update().get(pk=sra.pk)
                existing = ShiftAssignment.objects.select_for_update().filter(shift=shift, team_member=request.user).first()
                if existing and existing.role_id and existing.role_id != sra.role_id:
                    return fail(_("You are already signed up for another role on this shift."))
                current_count = ShiftAssignment.objects.filter(shift=shift, role_id=sra.role_id).exclude(team_member=request.user).count()
                if current_count >= sra_locked.capacity:
                    return fail(_("Sorry, this role is now full."))
                _lock_member_for_overlap_check(request.user)
                # Recheck under the lock "Remove from team" also takes, so a removal can't slip in between.
                if (
                    self.member_application is not None
                    and not TeamMemberApplication.objects.filter(pk=self.member_application.pk, status=ApplicationStatus.ACCEPTED).exists()
                ):
                    return fail(_("You need to be an accepted team member to view the shift schedule."))
                if shift.start_time and shift.end_time:
                    conflicting = (
                        ShiftAssignment.objects.filter(
                            team_member=request.user,
                            shift__event=event,
                            shift__start_time__lt=shift.end_time,
                            shift__end_time__gt=shift.start_time,
                        )
                        .exclude(shift=shift)
                        .select_related("shift")
                        .first()
                    )
                    if conflicting:
                        return fail(_("You are already assigned to another shift during this time."))
                if locked_shift.start_time <= now():
                    return fail(shift_started_message)
                if not is_teamshifts_manager and not CallForTeamMembers.objects.get(event=event).self_signup_open:
                    return fail(signup_closed_message)
                previous_role_id = existing.role_id if existing else None
                if self.member_application is None:
                    application, promoted = accept_manager_as_member(event=event, user=request.user)
                    self.member_application = application
                    if promoted:
                        transaction.on_commit(lambda app=application: _queue_lifecycle_email_safely(app, EmailTemplateRoles.APPLICATION_ACCEPTED))
                _assignment, created = ShiftAssignment.objects.update_or_create(
                    shift=shift,
                    team_member=request.user,
                    defaults={"role_id": sra.role_id, "assigned_by": None},
                )
            send_email = _resolve_shift_action_emails(self.member_application, requested_send_email)
            if created or previous_role_id != sra.role_id:
                transaction.on_commit(lambda event=event, user=request.user: _queue_shift_summary_safely(event, user))
            if send_email and (created or previous_role_id != sra.role_id):
                transaction.on_commit(
                    lambda event=event, user=request.user, shift=shift, role=sra.role: _notify_shift_change_safely(
                        event, user, shift, role, EmailTemplateRoles.SHIFT_CLAIMED_BY_VOLUNTEER
                    )
                )
            shift = Shift.objects.prefetch_related(
                "role_assignments__role",
                "assignments__team_member",
                "assignments__role",
            ).get(pk=shift.pk)

        if _wants_json(request):
            return JsonResponse({"status": "ok", "roles": _shift_roles_payload(shift), "shift_action_emails": send_email})
        if created:
            messages.success(request, _("You have been signed up for the shift."))
        else:
            messages.info(request, _("You were already signed up for this shift."))
        return redirect(schedule_url)


class ShiftDetailView(PublicShiftScheduleMixin, TemplateView):
    template_name = "teamshifts/shift_detail.html"
    allow_teamshifts_managers = True

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        event = self.event

        with scope(event=event):
            shift = get_object_or_404(Shift, pk=self.kwargs["pk"], event=event)
            assigned_counts_by_role = {
                row["role_id"]: row["assigned_count"]
                for row in ShiftAssignment.objects.filter(shift=shift).values("role_id").annotate(assigned_count=Count("id"))
            }
            role_rows = []
            for sra in shift.role_assignments.select_related("role").all():
                role_rows.append(
                    {
                        "role": sra.role,
                        "capacity": sra.capacity,
                        "assigned_count": assigned_counts_by_role.get(sra.role_id, 0),
                        "is_restricted": sra.role.is_restricted,
                    }
                )

            my_assignment = ShiftAssignment.objects.filter(shift=shift, team_member=self.request.user).first()

        ctx.update(
            {
                "event": event,
                "shift": shift,
                "role_rows": role_rows,
                "my_assignment": my_assignment,
            }
        )
        return ctx


class ShiftWithdrawView(PublicShiftScheduleMixin, View):
    allow_teamshifts_managers = True

    def post(self, request, *args, **kwargs):
        event = self.event
        shift_pk = kwargs["pk"]
        role_id = _request_role_id(request)
        requested_send_email = _request_send_email(request)
        schedule_url = reverse(
            "plugins:teamshifts:public_shift_schedule",
            kwargs={"organizer": self.organizer.slug, "event": event.slug},
        )

        def fail(message, status=400):
            if _wants_json(request):
                return JsonResponse({"status": "error", "error": str(message)}, status=status)
            messages.error(request, message)
            return redirect(schedule_url)

        with scope(event=event):
            shift = get_object_or_404(Shift, pk=shift_pk, event=event)
            assignment_qs = ShiftAssignment.objects.filter(shift=shift, team_member=request.user)
            if role_id is not None:
                assignment_qs = assignment_qs.filter(role_id=role_id)
            assignment = assignment_qs.first()

            if assignment is None:
                return fail(_("You are not signed up for this shift."))

            if shift.start_time <= now() and not has_any_teamshifts_permission(request.user, self.organizer, event, request=request):
                return fail(_("This shift has already started, so it can no longer be dropped. Please contact the organizers."))

            role = assignment.role
            # A concurrent withdrawal may have deleted the row since the lookup. Only the
            # request that actually deletes it sends the drop emails.
            deleted, _details = ShiftAssignment.objects.filter(pk=assignment.pk).delete()
            if not deleted:
                return fail(_("You are not signed up for this shift."))
            send_email = _resolve_shift_action_emails(self._email_choice_application(), requested_send_email)
            transaction.on_commit(lambda event=event, user=request.user: _queue_shift_summary_safely(event, user))
            if send_email:
                transaction.on_commit(
                    lambda event=event, user=request.user, shift=shift, role=role: _notify_shift_change_safely(
                        event, user, shift, role, EmailTemplateRoles.SHIFT_DROPPED_BY_VOLUNTEER
                    )
                )
            shift = Shift.objects.prefetch_related(
                "role_assignments__role",
                "assignments__team_member",
                "assignments__role",
            ).get(pk=shift.pk)

        transaction.on_commit(lambda: _notify_organizers_shift_dropped_safely(event, request.user, shift, role))
        if _wants_json(request):
            return JsonResponse({"status": "ok", "roles": _shift_roles_payload(shift), "shift_action_emails": send_email})
        messages.success(request, _("You have been withdrawn from the shift."))
        return redirect(schedule_url)


def _notify_organizers_shift_dropped_safely(event, volunteer, shift, role=None):
    # The drop is already saved when this runs, so a failure here must not turn it into an error response.
    try:
        _notify_organizers_shift_dropped(event, volunteer, shift, role)
    except Exception:
        logger.exception(
            "[TeamShifts] Failed to notify organizers that user %s dropped shift %s",
            volunteer.pk,
            shift.pk,
        )


def _notify_organizers_shift_dropped(event, volunteer, shift, role=None):
    try:
        cfm = event.call_for_team_members
    except CallForTeamMembers.DoesNotExist:
        return

    try:
        template = cfm.get_mail_template(EmailTemplateRoles.SHIFT_DROPPED_ORGANIZER)
    except Exception:
        logger.exception("Failed to load shift-dropped email template for event %s", event.pk)
        return

    with scopes_disabled():
        organizer_users = list(
            User.objects.filter(
                Q(teams__all_events=True) | Q(teams__limit_events=event),
                teams__organizer=event.organizer,
                teams__can_change_event_settings=True,
            ).distinct()
        )

    if not organizer_users:
        return

    queue_email(
        event=event,
        subject=template.subject,
        message=template.body,
        recipients=organizer_users,
        user=volunteer,
        shift=shift,
        shift_role=role,
        status_filter="",
        mail_type=EmailTemplateRoles.SHIFT_DROPPED_ORGANIZER,
    )


def _notify_organizers_new_application(event, application):
    try:
        cfm = event.call_for_team_members
    except CallForTeamMembers.DoesNotExist:
        return

    template = cfm.get_mail_template(EmailTemplateRoles.NEW_APPLICATION_ORGANIZER)

    with scopes_disabled():
        team_users = list(
            User.objects.filter(
                teams__organizer=event.organizer,
            )
            .filter(Q(teams__all_events=True) | Q(teams__limit_events=event))
            .distinct()
        )

        organizer_users = [
            user
            for user in team_users
            if has_teamshifts_permission(
                user,
                event.organizer,
                event,
                "can_teamshifts_manage_applicants",
            )
        ]

        if not organizer_users:
            organizer_users = [
                user
                for user in team_users
                if has_teamshifts_permission(
                    user,
                    event.organizer,
                    event,
                    "can_change_event_settings",
                )
            ]

    if not organizer_users:
        return

    queue_email(
        event=event,
        subject=template.subject,
        message=template.body,
        recipients=organizer_users,
        user=application.user,
        status_filter="",
        mail_type=EmailTemplateRoles.NEW_APPLICATION_ORGANIZER,
    )


class MyShiftsRedirectView(RedirectView):
    permanent = False
    query_string = False

    def get_redirect_url(self, *args, **kwargs):
        url = reverse("plugins:teamshifts:my_shifts_global")
        query = self.request.META.get("QUERY_STRING", "")
        if query:
            url = f"{url}?{query}"
        return url


class ShiftCheckOutRedirectView(View):
    def dispatch(self, request, *args, **kwargs):
        query = request.META.get("QUERY_STRING", "")
        if request.method == "POST":
            url = reverse("plugins:teamshifts:shift_checkout", kwargs={"pk": kwargs["pk"]})
            if query:
                url = f"{url}?{query}"
            response = HttpResponseRedirect(url)
            response.status_code = 307
            return response
        url = reverse("plugins:teamshifts:my_shifts_global")
        if query:
            url = f"{url}?{query}"
        return redirect(url)


class ShiftCheckOutView(LoginRequiredMixin, View):
    def post(self, request, *args, **kwargs):
        assignment_pk = kwargs["pk"]

        with scopes_disabled(), transaction.atomic():
            assignment = (
                ShiftAssignment.objects.select_for_update()
                .filter(
                    pk=assignment_pk,
                    team_member=request.user,
                    shift__event__plugins__contains="teamshifts",
                )
                .select_related("shift", "shift__event")
                .first()
            )

            if assignment is None:
                return JsonResponse({"status": "error", "error": str(_("Shift assignment not found."))}, status=404)

            # Someone removed from the team mid-shift may still close the shift they had started,
            # so its hours count. Nothing else is opened up for them.
            allowed_statuses = [ApplicationStatus.ACCEPTED]
            if assignment.started_at and not assignment.ended_at:
                allowed_statuses.append(ApplicationStatus.REMOVED)
            may_check_out = TeamMemberApplication.objects.filter(
                user=request.user,
                event=assignment.shift.event,
                status__in=allowed_statuses,
            ).exists()
            if not may_check_out:
                return JsonResponse(
                    {"status": "error", "error": str(_("You need to be an accepted team member to check out of this shift."))},
                    status=403,
                )

            current_time = now()

            if not assignment.started_at:
                return JsonResponse({"status": "error", "error": str(_("You have not checked in for this shift yet."))}, status=400)

            if assignment.shift.start_time > current_time:
                return JsonResponse({"status": "error", "error": str(_("This shift has not started yet."))}, status=400)

            if assignment.ended_at:
                return JsonResponse({"status": "error", "error": str(_("You have already checked out of this shift."))}, status=400)

            stamp_shift_end(assignment, current_time)

        evaluate_shift_certificate(assignment)

        return JsonResponse({"status": "ok", "ended_at": assignment.ended_at.isoformat()})


class MyShiftsGlobalView(LoginRequiredMixin, PaginationMixin, ListView):
    template_name = "teamshifts/my_shifts_global.html"
    context_object_name = "assignments"
    paginate_by = 25

    @cached_property
    def filter_form(self):
        return MyShiftsFilterForm(self.request.GET, user=self.request.user)

    def get_queryset(self):
        with scopes_disabled():
            qs = (
                ShiftAssignment.objects.filter(
                    team_member=self.request.user,
                    shift__event__plugins__contains="teamshifts",
                )
                .exclude(hidden_after_removal_filter(self.request.user))
                .select_related(
                    "shift",
                    "shift__event",
                    "shift__event__organizer",
                    "shift__location",
                    "role",
                    "assigned_by",
                )
                .order_by("shift__event__name", "shift__event_id", "shift__start_time", "pk")
            )

            if self.filter_form.is_valid():
                event = self.filter_form.cleaned_data.get("event")
                search = self.filter_form.cleaned_data.get("search")
                if event:
                    qs = qs.filter(shift__event=event)
                if search:
                    qs = qs.filter(shift__name__icontains=search)

            return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["filter_form"] = self.filter_form

        event_ids = {assignment.shift.event_id for assignment in ctx["assignments"]}
        with scopes_disabled():
            cert_event_ids = set(
                MemberCertificate.objects.filter(
                    Q(notified_at__isnull=False) | Q(downloaded_at__isnull=False),
                    application__user=self.request.user,
                    application__event_id__in=event_ids,
                    file__isnull=False,
                )
                .exclude(file="")
                .values_list("application__event_id", flat=True)
            )
            # Events from which a member was removed only list the shift still in progress there,
            # which they may still check out of.
            checkout_event_ids = set(
                TeamMemberApplication.objects.filter(
                    user=self.request.user,
                    event_id__in=event_ids,
                    status__in=[ApplicationStatus.ACCEPTED, ApplicationStatus.REMOVED],
                ).values_list("event_id", flat=True)
            )
            published_event_ids = set(
                CallForTeamMembers.objects.filter(event_id__in=event_ids, shift_schedule_published=True).values_list("event_id", flat=True)
            )
        ctx["cert_event_ids"] = cert_event_ids
        ctx["checkout_event_ids"] = checkout_event_ids
        ctx["published_event_ids"] = published_event_ids
        ctx["now"] = now()

        token = get_or_create_calendar_token(self.request.user)
        ctx["calendar_links"] = _my_shifts_calendar_links(token.token)
        ctx["event_calendar_links"] = {event_id: _my_shifts_calendar_links(token.token, event_id) for event_id in event_ids}
        return ctx


def _my_shifts_calendar_query(event_id):
    return f"?{urlencode({'event': event_id})}" if event_id is not None else ""


def _my_shifts_ics_url(token, event_id=None):
    path = reverse("plugins:teamshifts:my_shifts_calendar_feed", kwargs={"token": token})
    return urljoin(settings.SITE_URL, path) + _my_shifts_calendar_query(event_id)


def _to_webcal_url(url):
    return urlunparse(("webcal",) + urlparse(url)[1:])


def _my_shifts_calendar_links(token, event_id=None):
    query = _my_shifts_calendar_query(event_id)
    return {
        "feed": _to_webcal_url(_my_shifts_ics_url(token, event_id)),
        "google": reverse("plugins:teamshifts:my_shifts_calendar_google") + query,
        "webcal": reverse("plugins:teamshifts:my_shifts_calendar_webcal") + query,
        "download": reverse("plugins:teamshifts:my_shifts_calendar_download") + query,
    }


def _get_calendar_event_id(request):
    raw = request.GET.get("event")
    if raw is None:
        return None
    if not (raw.isascii() and raw.isdigit()):
        raise Http404
    with scopes_disabled():
        if not Event.objects.filter(pk=raw, plugins__contains="teamshifts").exists():
            raise Http404
    return int(raw)


def _my_shifts_calendar_response(request, user, event_id):
    with scopes_disabled():
        event = Event.objects.filter(pk=event_id).first() if event_id is not None else None
    exporter = MyShiftsICalExporter(event, get_member_assignments(user, event_id))
    file_name, file_type, data = exporter.render(request=request)
    etag = quote_etag(hashlib.sha1(str(data).encode()).hexdigest())
    headers = {
        "ETag": etag,
        "Content-Disposition": f'attachment; filename="{safe_filename(file_name)}"',
    }
    response = HttpResponse(data, content_type=file_type, headers=headers)
    return get_conditional_response(request, etag=etag, response=response)


class MyShiftsCalendarDownloadView(LoginRequiredMixin, View):
    def get(self, request):
        return _my_shifts_calendar_response(request, request.user, _get_calendar_event_id(request))


class MyShiftsCalendarFeedView(View):
    def get(self, request, token):
        user = get_calendar_token_user(token)
        if user is None:
            raise Http404
        return _my_shifts_calendar_response(request, user, _get_calendar_event_id(request))


class MyShiftsCalendarRedirectView(LoginRequiredMixin, View):
    def get(self, request):
        url_name = request.resolver_match.url_name if request.resolver_match else ""
        is_google = url_name == "my_shifts_calendar_google"
        token = get_or_create_calendar_token(request.user)
        ics_url = _my_shifts_ics_url(token.token, _get_calendar_event_id(request))

        if is_google:
            google_url = f"https://calendar.google.com/calendar/r?{urlencode({'cid': ics_url})}"
            return HttpResponseRedirect(google_url)

        response = HttpResponse(status=302)
        response["Location"] = _to_webcal_url(ics_url)
        return response


class MyShiftsCalendarResetView(LoginRequiredMixin, View):
    def post(self, request):
        get_or_create_calendar_token(request.user).regenerate()
        messages.success(request, _("Your calendar link has been reset. The old link no longer works."))
        return redirect("plugins:teamshifts:my_shifts_global")


class MyShiftsCertificateDownloadView(LoginRequiredMixin, View):
    def get(self, request, event_id):
        with scopes_disabled():
            application = TeamMemberApplication.objects.filter(
                user=request.user,
                event_id=event_id,
                status=ApplicationStatus.ACCEPTED,
                event__plugins__contains="teamshifts",
            ).first()
        if not application:
            raise Http404
        certificate = getattr(application, "certificate", None)
        if not certificate or not certificate.file or certificate.status not in (CertificateStatus.SENT, CertificateStatus.DOWNLOADED):
            raise Http404
        response = FileResponse(
            certificate.file.open("rb"),
            content_type="application/pdf",
        )
        response["Content-Disposition"] = f'attachment; filename="certificate-{application.event.slug}.pdf"'
        certificate.downloaded_at = now()
        certificate.save(update_fields=["downloaded_at"])
        return response


class BulkSendCertificatesView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, AsyncAction, View):
    permission = "can_teamshifts_manage_applicants"
    task = send_selected_certificates_task

    def get_success_url(self, value):
        return reverse("plugins:teamshifts:members", kwargs={"organizer": self.request.organizer.slug, "event": self.request.event.slug})

    def get_error_url(self):
        return self.get_success_url(None)

    def get_success_message(self, value):
        parts = []
        if value["sent"]:
            parts.append(ngettext("Certificate sent to %(count)d member.", "Certificates sent to %(count)d members.", value["sent"]) % {"count": value["sent"]})
        if value["resent"]:
            parts.append(
                ngettext("Certificate resent to %(count)d member.", "Certificates resent to %(count)d members.", value["resent"]) % {"count": value["resent"]}
            )
        if value["not_qualified"]:
            parts.append(
                ngettext(
                    "%(count)d skipped (does not meet the certificate conditions).",
                    "%(count)d skipped (do not meet the certificate conditions).",
                    value["not_qualified"],
                )
                % {"count": value["not_qualified"]}
            )
        if value["no_email"]:
            parts.append(
                ngettext(
                    "%(count)d skipped (no email address on file).",
                    "%(count)d skipped (no email address on file).",
                    value["no_email"],
                )
                % {"count": value["no_email"]}
            )
        if value["failed"]:
            parts.append(
                ngettext(
                    "%(count)d could not be generated. Try again later.",
                    "%(count)d could not be generated. Try again later.",
                    value["failed"],
                )
                % {"count": value["failed"]}
            )
        return " ".join(str(part) for part in parts) or _("No certificates were sent.")

    def post(self, request, *args, **kwargs):
        member_ids = [int(pk) for pk in request.POST.getlist("member_ids") if pk.isdigit()]
        if not member_ids:
            messages.warning(request, _("No members selected."))
            return redirect(self.get_success_url(None))
        return self.do(request.event.pk, member_ids)


class VoucherSettingsView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"
    template_name = "teamshifts/voucher_settings.html"

    def _get_settings(self):
        with scope(event=self.request.event):
            obj, _created = VolunteerVoucherSettings.objects.get_or_create(event=self.request.event)
        return obj

    def _send_vouchers_url(self):
        url = reverse(
            "plugins:teamshifts:members",
            kwargs={"organizer": self.request.organizer.slug, "event": self.request.event.slug},
        )
        return f"{url}?{urlencode({'voucher': VoucherStatus.NOT_SENT})}"

    def _send_vouchers_blocker(self, settings):
        """Return why vouchers cannot be sent yet with the saved settings, or None if they can."""
        if not settings.enabled:
            return _("Enable volunteer vouchers and save to start sending.")
        if not settings.voucher_tag:
            return _("Select a voucher batch and save to start sending.")
        with scope(event=self.request.event):
            if settings.batch_remaining_count() == 0:
                return _("All codes in this batch have been used. Add more codes in Tickets → Vouchers.")
        return None

    def _render(self, form, settings):
        return render(
            self.request,
            self.template_name,
            {
                "form": form,
                "voucher_settings": settings,
                "send_vouchers_url": self._send_vouchers_url(),
                "send_vouchers_blocker": self._send_vouchers_blocker(settings),
            },
        )

    def get(self, request, *args, **kwargs):
        settings = self._get_settings()
        form = VoucherSettingsForm(
            event=request.event,
            initial={
                "enabled": settings.enabled,
                "voucher_tag": settings.voucher_tag,
            },
        )
        return self._render(form, settings)

    def post(self, request, *args, **kwargs):
        settings = self._get_settings()
        form = VoucherSettingsForm(request.POST, event=request.event)
        if form.is_valid():
            settings.enabled = form.cleaned_data["enabled"]
            settings.voucher_tag = form.cleaned_data["voucher_tag"]
            settings.save(update_fields=["enabled", "voucher_tag"])
            if self._send_vouchers_blocker(settings) is None:
                messages.success(
                    request,
                    format_html(
                        _('Voucher settings saved. Next: <a href="{url}">send vouchers to your team members</a>.'),
                        url=self._send_vouchers_url(),
                    ),
                )
            else:
                messages.success(request, _("Voucher settings saved."))
            return redirect(
                "plugins:teamshifts:voucher_settings",
                organizer=request.organizer.slug,
                event=request.event.slug,
            )
        return self._render(form, settings)


class BulkSendVouchersView(PluginActiveMixin, TeamShiftsPermissionRequiredMixin, View):
    permission = "can_teamshifts_manage_applicants"
    # Members list filters and sort that the form posts back so the organizer returns to the same view.
    # The page is left out: sending a voucher can shrink a filtered list, and a page past the end is a 404.
    LIST_PARAMS = ("q", "role", "voucher", "certificate", "hours", "sort", "page_size")

    def _members_redirect(self, request):
        url = reverse("plugins:teamshifts:members", kwargs={"organizer": request.organizer.slug, "event": request.event.slug})
        params = {key: request.GET[key] for key in self.LIST_PARAMS if request.GET.get(key)}
        return redirect(f"{url}?{urlencode(params)}" if params else url)

    def post(self, request, *args, **kwargs):
        from .services.vouchers import allocate_and_send_vouchers

        event = request.event
        member_ids = request.POST.getlist("member_ids")

        if not member_ids:
            messages.warning(request, _("No members selected."))
            return self._members_redirect(request)

        try:
            settings = event.volunteer_voucher_settings
        except VolunteerVoucherSettings.DoesNotExist:
            settings = None

        if not settings or not settings.enabled or not settings.voucher_tag:
            messages.error(request, _("Configure a voucher batch in settings first."))
            return self._members_redirect(request)

        with scope(event=event):
            applications = list(
                TeamMemberApplication.objects.filter(
                    event=event,
                    pk__in=member_ids,
                    status=ApplicationStatus.ACCEPTED,
                ).select_related("user")
            )

        result = allocate_and_send_vouchers(event, settings, applications)

        parts = []
        if result["sent"]:
            parts.append(
                ngettext(
                    "Voucher sent to %(count)d member.",
                    "Vouchers sent to %(count)d members.",
                    result["sent"],
                )
                % {"count": result["sent"]}
            )
        if result["resent"]:
            parts.append(
                ngettext(
                    "%(count)d voucher resent.",
                    "%(count)d vouchers resent.",
                    result["resent"],
                )
                % {"count": result["resent"]}
            )
        if result["skipped_claimed"]:
            parts.append(
                ngettext(
                    "%(count)d skipped (already claimed).",
                    "%(count)d skipped (already claimed).",
                    result["skipped_claimed"],
                )
                % {"count": result["skipped_claimed"]}
            )
        if result["skipped_no_vouchers"]:
            parts.append(_("Voucher batch is empty. Add more codes in Tickets → Vouchers."))
        if result["skipped_no_email"]:
            parts.append(
                ngettext(
                    "%(count)d skipped (no email address on file).",
                    "%(count)d skipped (no email address on file).",
                    result["skipped_no_email"],
                )
                % {"count": result["skipped_no_email"]}
            )

        summary = " ".join(str(p) for p in parts) or str(_("No vouchers were sent."))
        if result["sent"] or result["resent"]:
            messages.success(request, summary)
        else:
            messages.warning(request, summary)

        return self._members_redirect(request)
