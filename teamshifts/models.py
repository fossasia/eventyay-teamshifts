import secrets
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import models
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import get_random_string
from django.utils.translation import gettext_lazy as _
from django_scopes import ScopedManager, scope, scopes_disabled
from eventyay.base.models import Voucher
from i18nfield.fields import I18nCharField, I18nTextField


def generate_cfm_secret():
    return secrets.token_urlsafe(24)


def generate_calendar_token():
    return secrets.token_urlsafe(32)


CFM_BUILTIN_FIELD_KEYS = ("full_name", "email", "phone", "availability")

CFM_LOCKED_FIELDS = frozenset({"email"})


def normalize_field_order(order: list) -> list:
    builtin = list(CFM_BUILTIN_FIELD_KEYS)
    builtin_set = set(builtin)
    missing = [f for f in builtin if f not in order]
    if not missing:
        return order
    result = list(order)
    for field in missing:
        canonical_idx = builtin.index(field)
        insert_after = -1
        for i, item in enumerate(result):
            if item in builtin_set and builtin.index(item) < canonical_idx:
                insert_after = i
        result.insert(insert_after + 1, field)
    return result


class ApplicationStatus(models.TextChoices):
    PENDING = "pending", _("Pending")
    ACCEPTED = "accepted", _("Accepted")
    REJECTED = "rejected", _("Rejected")
    REMOVED = "removed", _("Removed")


class AskChoices(models.TextChoices):
    DO_NOT_ASK = "do_not_ask", _("Do not ask")
    OPTIONAL = "optional", _("Optional")
    REQUIRED = "required", _("Required")


class CallForTeamMembers(models.Model):
    """
    Call for Team Members settings for an event.
    One per event. The organiser can customise the public-facing title
    (e.g. "Call for Volunteers", "Call for Team Members").
    """

    event = models.OneToOneField(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="call_for_team_members",
    )
    active = models.BooleanField(default=False, verbose_name=_("Active"), help_text=_("When enabled, the application form accepts new submissions."))
    show_on_menu = models.BooleanField(
        default=True,
        verbose_name=_("Show in public navigation"),
        help_text=_("Show a link to the application form in the public event navigation. Only visible when Active is enabled."),
    )
    cfm_private = models.BooleanField(
        default=False,
        verbose_name=_("Private (secret link only)"),
        help_text=_("When enabled, the call is not linked from public pages. Only people with the secret link can access it."),
    )
    cfm_secret = models.CharField(
        max_length=64,
        default=generate_cfm_secret,
        verbose_name=_("Secret token"),
    )
    deadline = models.DateTimeField(null=True, blank=True, verbose_name=_("Deadline"))
    title = models.CharField(
        max_length=200,
        default=_("Call for Team Members"),
        verbose_name=_("Title"),
        help_text=_("Displayed to applicants. Can be customised, e.g. 'Call for Volunteers' or 'Call for Staff'."),
    )
    description = I18nTextField(verbose_name=_("Description"), blank=True, null=True)

    ask_full_name = models.CharField(
        max_length=20,
        choices=AskChoices.choices,
        default=AskChoices.OPTIONAL,
        verbose_name=_("Full name"),
    )
    ask_email = models.CharField(
        max_length=20,
        choices=AskChoices.choices,
        default=AskChoices.REQUIRED,
        verbose_name=_("Email address"),
    )
    ask_phone = models.CharField(
        max_length=20,
        choices=AskChoices.choices,
        default=AskChoices.OPTIONAL,
        verbose_name=_("Phone / Mobile"),
    )
    ask_availability = models.CharField(
        max_length=20,
        choices=AskChoices.choices,
        default=AskChoices.OPTIONAL,
        verbose_name=_("Availability notes"),
    )

    field_order = models.JSONField(default=list, verbose_name=_("Field order"))

    shift_schedule_published = models.BooleanField(
        default=False,
        verbose_name=_("Shift schedule published"),
        help_text=_("When enabled, accepted team members can view the shift schedule. Changes are live after the first publish."),
    )
    self_signup_closes_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Self sign-up closes at"),
        help_text=_(
            "After this time, team members can no longer sign up for shifts themselves. Organizers can still assign people. Leave empty to keep sign-up open."
        ),
    )

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Call for Team Members")
        verbose_name_plural = _("Calls for Team Members")

    @property
    def effective_show_on_menu(self) -> bool:
        return self.active and not self.cfm_private and self.show_on_menu

    @property
    def is_open(self):
        if not self.active:
            return False
        if self.deadline and timezone.now() > self.deadline:
            return False
        return True

    @property
    def self_signup_open(self) -> bool:
        return self.self_signup_closes_at is None or timezone.now() < self.self_signup_closes_at

    def regenerate_secret(self):
        self.cfm_secret = generate_cfm_secret()
        self.save(update_fields=["cfm_secret"])

    def get_ask_state(self, field_key: str) -> str:
        if field_key in CFM_LOCKED_FIELDS:
            return AskChoices.REQUIRED
        mapping = {
            "full_name": self.ask_full_name,
            "email": self.ask_email,
            "phone": self.ask_phone,
            "availability": self.ask_availability,
        }
        return mapping.get(field_key, AskChoices.DO_NOT_ASK)

    def get_mail_template(self, role: str) -> "TeamShiftsEmailTemplate":
        from i18nfield.strings import LazyI18nString

        from .mail.default_templates import get_default_template

        try:
            with scope(event=self.event):
                template = self.event.teamshifts_email_templates.get(role=role)
            default_subject, default_text = get_default_template(role)
            stored_subject = template.subject.data if isinstance(template.subject, LazyI18nString) else {}
            stored_body = template.body.data if isinstance(template.body, LazyI18nString) else {}
            missing_locales = [loc for loc in self.event.locales if loc and not stored_subject.get(loc)]
            if missing_locales:
                fallback_subject = str(default_subject.localize("en") or default_subject)
                fallback_body = str(default_text.localize("en") or default_text)
                for locale in missing_locales:
                    stored_subject[locale] = str(default_subject.localize(locale)) or fallback_subject
                    stored_body[locale] = str(default_text.localize(locale)) or fallback_body
                template.subject = LazyI18nString(stored_subject)
                template.body = LazyI18nString(stored_body)
                with scope(event=self.event):
                    template.save(update_fields=["subject", "body"])
            return template
        except TeamShiftsEmailTemplate.DoesNotExist:
            subject, body = self.default_mail_texts(role)
            with scope(event=self.event):
                template, _ = TeamShiftsEmailTemplate.objects.get_or_create(
                    event=self.event,
                    role=role,
                    defaults={"subject": subject, "body": body},
                )
            return template

    def reset_mail_template(self, role: str) -> "TeamShiftsEmailTemplate":
        """Restore the default subject and body, keeping the template's other settings."""
        template = self.get_mail_template(role)
        template.subject, template.body = self.default_mail_texts(role)
        with scope(event=self.event):
            template.save(update_fields=["subject", "body"])
        return template

    def default_mail_texts(self, role: str):
        from i18nfield.strings import LazyI18nString

        from .mail.default_templates import get_default_template

        default_subject, default_text = get_default_template(role)
        fallback_subject = str(default_subject.localize("en") or default_subject)
        fallback_body = str(default_text.localize("en") or default_text)
        subject_data = {}
        body_data = {}
        for locale in self.event.locales:
            if locale:
                subject_data[locale] = str(default_subject.localize(locale)) or fallback_subject
                body_data[locale] = str(default_text.localize(locale)) or fallback_body
        subject = LazyI18nString(subject_data) if subject_data else default_subject
        body = LazyI18nString(body_data) if body_data else default_text
        return subject, body

    def __str__(self):
        return f"{self.title} — {self.event.slug} ({'active' if self.active else 'inactive'})"


class TeamRole(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="team_roles",
    )
    name = models.CharField(max_length=190, verbose_name=_("Role Name"))
    description = models.TextField(blank=True, verbose_name=_("Description"))
    is_restricted = models.BooleanField(
        default=False,
        verbose_name=_("Restricted role"),
        help_text=_("If checked, volunteers cannot self-claim shifts for this role. It requires manual assignment by an organizer."),
    )
    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Team Role")
        verbose_name_plural = _("Team Roles")
        unique_together = ("event", "name")

    def __str__(self):
        return f"{self.name} ({self.event.slug})"


class ShiftLocation(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="shift_locations",
    )
    name = models.CharField(max_length=190, verbose_name=_("Location Name"))
    description = models.TextField(blank=True, verbose_name=_("Description"))
    position = models.IntegerField(default=0)
    linked_room = models.OneToOneField(
        "base.Room",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="shift_location",
        verbose_name=_("Linked Talks Room"),
        help_text=_("If set, this location mirrors a room from the Talks schedule."),
    )

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Shift Location")
        verbose_name_plural = _("Shift Locations")
        unique_together = ("event", "name")
        ordering = ["position", "name"]

    @property
    def is_from_talks(self) -> bool:
        """Whether this location is linked to a talks Room."""
        return self.linked_room_id is not None

    @property
    def linked_room_deleted(self) -> bool:
        """Whether the linked talks Room has been soft-deleted."""
        if not self.is_from_talks:
            return False
        room = self.linked_room
        return room is not None and room.deleted

    @property
    def linked_room_unscheduled(self) -> bool:
        """Whether the linked talks Room has been marked as unscheduled."""
        if not self.is_from_talks:
            return False
        room = self.linked_room
        return room is not None and room.is_unscheduled

    @property
    def linked_room_unavailable(self) -> bool:
        """Whether the linked talks Room is deleted or unscheduled."""
        return self.linked_room_deleted or self.linked_room_unscheduled

    def display_name(self, locale: str = "en") -> str:
        """Return the room name, resolving I18n from the linked talks Room if present."""
        if self.linked_room_id is not None and self.linked_room is not None:
            room_name = self.linked_room.name
            if hasattr(room_name, "data") and isinstance(room_name.data, dict):
                return room_name.data.get(locale) or str(room_name)
            return str(room_name)
        return self.name

    def __str__(self):
        return f"{self.name} ({self.event.slug})"


class TeamMemberApplication(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="team_member_applications",
    )
    user = models.ForeignKey(
        "base.User",
        on_delete=models.CASCADE,
        related_name="team_member_applications",
    )
    status = models.CharField(
        max_length=20,
        choices=ApplicationStatus.choices,
        default=ApplicationStatus.PENDING,
        verbose_name=_("Status"),
    )
    arrived = models.BooleanField(
        default=False,
        verbose_name=_("Arrived"),
        help_text=_("Indicates if the team member has arrived on the event day."),
    )
    availability_notes = models.TextField(
        blank=True,
        verbose_name=_("Availability Notes"),
        help_text=_("Applicant's notes on their availability for shifts."),
    )
    phone = models.CharField(
        max_length=50,
        blank=True,
        verbose_name=_("Phone / Mobile"),
        help_text=_("Optional contact number for shift coordination."),
    )
    attendance_confirmed = models.BooleanField(
        null=True,
        blank=True,
        verbose_name=_("Attendance confirmed"),
        help_text=_("Whether the team member has confirmed they will attend. None = not yet responded, True = confirmed, False = declined."),
    )
    added_by_organizer = models.BooleanField(
        default=False,
        verbose_name=_("Added by organizer"),
        help_text=_("Whether this member was added directly by an organizer instead of applying through the public Call for Team Members."),
    )
    shift_action_emails = models.BooleanField(
        default=True,
        verbose_name=_("Email on shift sign-up and drop"),
        help_text=_("Whether the member gets an email when they sign up for or drop a shift on the shift schedule."),
    )
    created_at = models.DateTimeField(auto_now_add=True, verbose_name=_("Applied At"))
    updated_at = models.DateTimeField(auto_now=True, verbose_name=_("Updated At"))

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Team Member Application")
        verbose_name_plural = _("Team Member Applications")
        unique_together = (("event", "user"),)

    def __str__(self):
        return f"{self.user.email} ({self.get_status_display()})"

    @property
    def certificate_status(self) -> "CertificateStatus":
        try:
            return self.certificate.status
        except ObjectDoesNotExist:
            return CertificateStatus.NOT_GENERATED

    @property
    def allowed_next_statuses(self) -> frozenset[str]:
        """Statuses an organizer may move this application to with the status dropdown or a bulk action.

        An accepted member leaves the team only through Remove from team, which frees their upcoming
        shifts. Someone an organizer added never applied, so they can only be accepted back.
        """
        if self.status == ApplicationStatus.ACCEPTED:
            return frozenset()
        if self.added_by_organizer:
            return frozenset({ApplicationStatus.ACCEPTED})
        return frozenset({ApplicationStatus.PENDING, ApplicationStatus.ACCEPTED, ApplicationStatus.REJECTED} - {self.status})

    @property
    def acceptance_email_role(self) -> str:
        """The email for being accepted: people an organizer added get the added-to-team email, as they never applied."""
        if self.added_by_organizer:
            return EmailTemplateRoles.MEMBER_ADDED_BY_ORGANIZER
        return EmailTemplateRoles.APPLICATION_ACCEPTED


class Shift(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="shifts",
    )
    name = models.CharField(max_length=190, blank=True, verbose_name=_("Shift Name"))
    location_text = models.CharField(max_length=190, blank=True, verbose_name=_("Location Text"))
    location = models.ForeignKey(ShiftLocation, on_delete=models.SET_NULL, null=True, blank=True, related_name="shifts", verbose_name=_("Location"))
    start_time = models.DateTimeField(verbose_name=_("Start Time"))
    end_time = models.DateTimeField(verbose_name=_("End Time"))
    description = models.TextField(blank=True, verbose_name=_("Description"))

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Shift")
        verbose_name_plural = _("Shifts")
        ordering = ["start_time"]

    def clean(self):
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            raise ValidationError({"end_time": _("End time must be after start time.")})

    def __str__(self):
        label = self.name or (self.location.name if getattr(self, "location_id", None) else "Shift")
        return f"{label} ({self.start_time:%Y-%m-%d %H:%M} – {self.end_time:%H:%M})"

    @property
    def filled_count(self):
        return self.assignments.count()


class ShiftRoleAssignment(models.Model):
    shift = models.ForeignKey(Shift, on_delete=models.CASCADE, related_name="role_assignments")
    role = models.ForeignKey(TeamRole, on_delete=models.CASCADE, related_name="shift_assignments")
    capacity = models.PositiveIntegerField(default=1, verbose_name=_("Capacity"))

    class Meta:
        verbose_name = _("Shift Role Assignment")
        verbose_name_plural = _("Shift Role Assignments")
        unique_together = ("shift", "role")

    def __str__(self):
        return f"{self.role.name} ({self.capacity}) - {self.shift}"


class ShiftAssignment(models.Model):
    shift = models.ForeignKey(
        Shift,
        on_delete=models.CASCADE,
        related_name="assignments",
    )
    team_member = models.ForeignKey(
        "base.User",
        on_delete=models.CASCADE,
        related_name="shift_assignments",
    )
    role = models.ForeignKey(
        TeamRole,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="member_assignments",
    )
    assigned_by = models.ForeignKey(
        "base.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="assignments_made",
    )
    assigned_at = models.DateTimeField(auto_now_add=True, verbose_name=_("Assigned At"))
    started_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Started At"),
        help_text=_("Set when the member checks in on My Shifts."),
    )
    ended_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Ended At"),
        help_text=_("Set when the member checks out on My Shifts. A shift counts as completed once this is set."),
    )
    is_moderator = models.BooleanField(default=False, verbose_name=_("Is Moderator"))
    notified = models.BooleanField(default=False, verbose_name=_("Notified"))

    objects = ScopedManager(event="shift__event")

    class Meta:
        verbose_name = _("Shift Assignment")
        verbose_name_plural = _("Shift Assignments")
        unique_together = ("shift", "team_member")

    def __str__(self):
        return f"{self.team_member.email} → {self.shift}"

    def build_ical(self, calendar, creation_time=None, netloc=None):
        shift = self.shift
        event = shift.event
        netloc = netloc or urlparse(settings.SITE_URL).netloc
        my_shifts_url = urljoin(settings.SITE_URL, reverse("plugins:teamshifts:my_shifts_global"))
        title = shift.name or (shift.location.name if shift.location_id else str(_("Shift")))
        location = shift.location.name if shift.location_id else shift.location_text

        vevent = calendar.add("vevent")
        vevent.add("summary").value = f"{title} – {self.role.name}" if self.role_id else title
        vevent.add("dtstamp").value = (creation_time or self.assigned_at).astimezone(ZoneInfo("UTC"))
        if location:
            vevent.add("location").value = str(location)
        vevent.add("uid").value = f"teamshifts-{event.slug}-{shift.pk}-{self.team_member_id}@{netloc}"

        vevent.add("dtstart").value = shift.start_time.astimezone(event.tz)
        vevent.add("dtend").value = shift.end_time.astimezone(event.tz)
        vevent.add("description").value = f"{event.name}\n{my_shifts_url}"
        vevent.add("url").value = my_shifts_url


class ShiftCalendarToken(models.Model):
    user = models.OneToOneField(
        "base.User",
        on_delete=models.CASCADE,
        related_name="shift_calendar_token",
    )
    token = models.CharField(
        max_length=64,
        unique=True,
        default=generate_calendar_token,
        verbose_name=_("Calendar token"),
    )
    created_at = models.DateTimeField(auto_now_add=True)
    regenerated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = _("Shift calendar token")
        verbose_name_plural = _("Shift calendar tokens")

    def __str__(self):
        return f"Calendar token for {self.user.email}"

    def regenerate(self):
        self.token = generate_calendar_token()
        self.regenerated_at = timezone.now()
        self.save(update_fields=["token", "regenerated_at"])


class ShiftReminder(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="teamshifts_shift_reminders",
    )
    user = models.ForeignKey(
        "base.User",
        on_delete=models.CASCADE,
        related_name="teamshifts_shift_reminders",
    )
    day = models.DateField(help_text=_("Event-local date of the shifts this reminder covered."))
    claimed_at = models.DateTimeField(auto_now_add=True)
    attempts = models.PositiveSmallIntegerField(default=1)
    sent_at = models.DateTimeField(null=True, blank=True)

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Shift reminder")
        verbose_name_plural = _("Shift reminders")
        unique_together = ("event", "user", "day")

    def __str__(self):
        return f"{self.user.email} · {self.day}"


class QuestionVariant(models.TextChoices):
    STRING = "string", _("Text (one line)")
    TEXT = "text", _("Multi-line text")
    NUMBER = "number", _("Number")
    BOOLEAN = "boolean", _("Confirmation (checkbox)")
    DATE = "date", _("Date")
    DATETIME = "datetime", _("Date and time")
    URL = "url", _("URL")
    CHOICES = "choices", _("Radio button (choose one option)")
    CHOICES_DROPDOWN = "choices_dropdown", _("Dropdown (choose one option)")
    MULTIPLE = "multiple_choice", _("Checkbox (choose one or more options)")
    COUNTRY = "country", _("Country")
    PHONE = "phone", _("Phone number")


class TeamApplicationQuestion(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="team_application_questions",
    )
    question = I18nTextField(verbose_name=_("Question"))
    help_text = I18nTextField(verbose_name=_("Help text"), blank=True, null=True)
    variant = models.CharField(
        max_length=20,
        choices=QuestionVariant.choices,
        default=QuestionVariant.STRING,
        verbose_name=_("Field type"),
    )
    required = models.BooleanField(default=False, verbose_name=_("Required"))
    active = models.BooleanField(default=True, verbose_name=_("Active"))

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Application Question")
        verbose_name_plural = _("Application Questions")
        ordering = ["pk"]

    def get_options(self):
        """Return the options list for choice-style variants."""
        needs_options = (QuestionVariant.CHOICES, QuestionVariant.CHOICES_DROPDOWN, QuestionVariant.MULTIPLE)
        if self.variant not in needs_options:
            return []
        return [str(option.answer) for option in self.option_records.all()]

    def __str__(self):
        return f"{self.question} ({self.get_variant_display()})"


class TeamApplicationQuestionOption(models.Model):
    question = models.ForeignKey(
        "TeamApplicationQuestion",
        related_name="option_records",
        on_delete=models.CASCADE,
    )
    answer = I18nCharField(verbose_name=_("Answer"))
    position = models.IntegerField(default=0)

    objects = ScopedManager(event="question__event")

    def __str__(self):
        return str(self.answer)

    class Meta:
        verbose_name = _("Application question option")
        verbose_name_plural = _("Application question options")
        ordering = ("position", "id")


class TeamApplicationAnswer(models.Model):
    """
    The applicant's answer to a single :class:`TeamApplicationQuestion`.

    The raw answer is stored as text. For ``MULTIPLE`` variants the value is a
    newline-separated list of selected option labels. For ``BOOLEAN`` it is
    "true" or "false".
    """

    application = models.ForeignKey(
        TeamMemberApplication,
        on_delete=models.CASCADE,
        related_name="answers",
    )
    question = models.ForeignKey(
        TeamApplicationQuestion,
        on_delete=models.CASCADE,
        related_name="answers",
    )
    answer = models.TextField(blank=True, verbose_name=_("Answer"))

    objects = ScopedManager(event="application__event")

    class Meta:
        verbose_name = _("Application Answer")
        verbose_name_plural = _("Application Answers")
        unique_together = ("application", "question")

    def __str__(self):
        return f"{self.application} → {self.question}: {self.answer[:30]}"


class EmailTemplateRoles(models.TextChoices):
    APPLICATION_RECEIVED = "teamshifts.application.received", _("Application received")
    APPLICATION_ACCEPTED = "teamshifts.application.accepted", _("Application accepted")
    APPLICATION_REJECTED = "teamshifts.application.rejected", _("Application rejected")
    NEW_APPLICATION_ORGANIZER = "teamshifts.application.organizer", _("New application (organizer notification)")
    MEMBER_ADDED_BY_ORGANIZER = "teamshifts.member.added_by_organizer", _("Added as volunteer by organizer")
    MEMBER_REMOVED = "teamshifts.member.removed", _("Removed from team")
    SHIFT_ASSIGNED_BY_ORGANIZER = "teamshifts.shift.assigned_by_organizer", _("Shift assigned by organizer")
    SHIFT_UNASSIGNED_BY_ORGANIZER = "teamshifts.shift.unassigned_by_organizer", _("Shift unassigned by organizer")
    SHIFT_CLAIMED_BY_VOLUNTEER = "teamshifts.shift.claimed_by_volunteer", _("Shift sign-up confirmation")
    SHIFT_DROPPED_BY_VOLUNTEER = "teamshifts.shift.dropped_by_volunteer", _("Shift drop confirmation")
    SHIFT_DROPPED_ORGANIZER = "teamshifts.shift.dropped_organizer", _("Shift dropped (organizer notification)")
    SHIFT_SUMMARY = "teamshifts.shift.summary", _("Daily shift summary")
    VOUCHER_SENT = "teamshifts.voucher.sent", _("Voucher sent to volunteer")
    CERTIFICATE_GENERATED = "teamshifts.certificate.generated", _("Certificate of participation generated")
    SHIFT_REMINDER = "teamshifts.shift.reminder", _("Shift reminder (24 hours before)")


EMAIL_TYPE_LABELS = {
    EmailTemplateRoles.APPLICATION_RECEIVED: _("Application received"),
    EmailTemplateRoles.APPLICATION_ACCEPTED: _("Application accepted"),
    EmailTemplateRoles.APPLICATION_REJECTED: _("Application rejected"),
    EmailTemplateRoles.NEW_APPLICATION_ORGANIZER: _("Organizer notification"),
    EmailTemplateRoles.MEMBER_ADDED_BY_ORGANIZER: _("Added by organizer"),
    EmailTemplateRoles.MEMBER_REMOVED: _("Removed from team"),
    EmailTemplateRoles.SHIFT_ASSIGNED_BY_ORGANIZER: _("Shift assigned"),
    EmailTemplateRoles.SHIFT_UNASSIGNED_BY_ORGANIZER: _("Shift unassigned"),
    EmailTemplateRoles.SHIFT_CLAIMED_BY_VOLUNTEER: _("Shift sign-up"),
    EmailTemplateRoles.SHIFT_DROPPED_BY_VOLUNTEER: _("Shift dropped"),
    EmailTemplateRoles.SHIFT_DROPPED_ORGANIZER: _("Organizer notification"),
    EmailTemplateRoles.SHIFT_SUMMARY: _("Shift summary"),
    EmailTemplateRoles.VOUCHER_SENT: _("Voucher"),
    EmailTemplateRoles.CERTIFICATE_GENERATED: _("Certificate"),
    EmailTemplateRoles.SHIFT_REMINDER: _("Shift reminder"),
}


class RecipientGroup(models.TextChoices):
    """A narrower group of accepted members. Membership is checked again when a queued email is sent."""

    WITHOUT_SHIFTS = "without_shifts", _("Without shifts")
    VOUCHER_NOT_USED = "voucher_not_used", _("Voucher not used")

    def applications(self, event):
        accepted = TeamMemberApplication.objects.filter(event=event, status=ApplicationStatus.ACCEPTED)
        if self == RecipientGroup.WITHOUT_SHIFTS:
            return accepted.exclude(user_id__in=ShiftAssignment.objects.filter(shift__event=event).values("team_member_id"))
        # A redeemed voucher counts as used even before its status has been synced to claimed.
        return accepted.filter(voucher_assignment__status=VoucherStatus.SENT, voucher_assignment__voucher__redeemed=0)


class TeamShiftsEmailQueue(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="teamshifts_email_queue",
    )
    user = models.ForeignKey(
        "base.User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    subject = I18nTextField()
    message = I18nTextField()
    reply_to = models.CharField(max_length=200, blank=True, default="")
    bcc = models.TextField(blank=True, default="")
    locale = models.CharField(max_length=16, blank=True, default="")
    role_filter = models.ForeignKey(
        TeamRole,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    shift = models.ForeignKey(
        Shift,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    shift_role = models.ForeignKey(
        TeamRole,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    status_filter = models.CharField(
        max_length=20,
        choices=ApplicationStatus.choices,
        blank=True,
        default="",
    )
    # db_default keeps inserts from app versions without these fields working during a rolling deploy.
    individual_recipients = models.BooleanField(
        default=False,
        db_default=False,
        verbose_name=_("Specific people"),
        help_text=_("Sent to hand-picked people instead of everyone matching the status filter."),
    )
    recipient_group = models.CharField(
        max_length=20,
        choices=RecipientGroup.choices,
        blank=True,
        default="",
        db_default="",
    )
    mail_type = models.CharField(max_length=40, blank=True, default="")
    is_shift_summary = models.BooleanField(default=False)
    send_after = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    is_draft = models.BooleanField(
        default=False,
        verbose_name=_("Draft"),
        help_text=_("Drafts are kept out of the outbox and are never sent until they are moved there."),
    )
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Queued email")
        verbose_name_plural = _("Queued emails")
        ordering = ["-created"]

    def __str__(self):
        if self.is_draft:
            return f"{self.event.slug} · draft · {self.subject}"
        state = "sent" if self.sent_at else ("scheduled" if self.send_after else "pending")
        return f"{self.event.slug} · {state} · {self.subject}"

    @property
    def mail_type_label(self):
        return EMAIL_TYPE_LABELS.get(self.mail_type, _("Custom"))


class TeamShiftsEmailQueueRecipient(models.Model):
    queue = models.ForeignKey(
        TeamShiftsEmailQueue,
        on_delete=models.CASCADE,
        related_name="recipients",
    )
    user = models.ForeignKey(
        "base.User",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    email = models.EmailField()
    subject = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    error = models.TextField(blank=True, default="")

    objects = ScopedManager(event="queue__event")

    class Meta:
        verbose_name = _("Email recipient")
        verbose_name_plural = _("Email recipients")
        unique_together = ("queue", "email")

    def __str__(self):
        return f"{self.email} ({'sent' if self.sent_at else 'pending'})"

    @property
    def display_subject(self):
        return self.subject or str(self.queue.subject)


class TeamShiftsEmailTemplate(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="teamshifts_email_templates",
    )
    role = models.CharField(max_length=40, choices=EmailTemplateRoles.choices)
    subject = I18nTextField()
    body = I18nTextField()
    send_automatically = models.BooleanField(default=True, db_default=True, verbose_name=_("Send automatically"))
    updated = models.DateTimeField(auto_now=True)

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Email template")
        verbose_name_plural = _("Email templates")
        unique_together = ("event", "role")
        ordering = ["role"]

    def __str__(self):
        return f"{self.event.slug} · {self.get_role_display()}"


class TeamShiftsCustomEmailTemplate(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="teamshifts_custom_email_templates",
    )
    name = models.CharField(max_length=200)
    subject = I18nTextField()
    body = I18nTextField()
    created = models.DateTimeField(auto_now_add=True)
    updated = models.DateTimeField(auto_now=True)

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Custom email template")
        verbose_name_plural = _("Custom email templates")
        ordering = ["name"]

    def __str__(self):
        return f"{self.event.slug} · {self.name}"


class CertificateMatchMode(models.TextChoices):
    ALL = "all", _("Require all selected conditions")
    ANY = "any", _("Require any one selected condition")


class CertificateTrigger(models.TextChoices):
    AUTO = "auto", _("Automatically")
    MANUAL = "manual", _("Manually")


class CertificateStatus(models.TextChoices):
    NOT_GENERATED = "not_generated", _("Not generated")
    GENERATED = "generated", _("Generated — not sent")
    SENT = "sent", _("Sent — not downloaded")
    DOWNLOADED = "downloaded", _("Downloaded")

    @property
    def label_class(self) -> str:
        return {
            CertificateStatus.NOT_GENERATED: "label-default",
            CertificateStatus.GENERATED: "label-warning",
            CertificateStatus.SENT: "label-info",
            CertificateStatus.DOWNLOADED: "label-success",
        }[self]


def certificate_background_name(instance, filename: str) -> str:
    secret = get_random_string(16)
    return f"pub/{instance.event.organizer.slug}/{instance.event.slug}/teamshifts/certificates/bg-{instance.pk}-{secret}.pdf"


def member_certificate_name(instance, filename: str) -> str:
    secret = get_random_string(16)
    return f"pub/{instance.application.event.organizer.slug}/{instance.application.event.slug}/teamshifts/certificates/{instance.pk}-{secret}.pdf"


class CertificateSettings(models.Model):
    event = models.OneToOneField(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="teamshifts_certificate_settings",
    )
    require_arrived = models.BooleanField(
        default=True,
        verbose_name=_("Marked as arrived at the event"),
    )
    require_min_shifts = models.BooleanField(
        default=False,
        verbose_name=_("Completed at least a minimum number of shifts"),
    )
    min_shifts = models.PositiveIntegerField(
        default=1,
        verbose_name=_("Minimum completed shifts"),
    )
    match_mode = models.CharField(
        max_length=8,
        choices=CertificateMatchMode.choices,
        default=CertificateMatchMode.ALL,
        verbose_name=_("How conditions combine"),
    )
    trigger = models.CharField(
        max_length=8,
        choices=CertificateTrigger.choices,
        default=CertificateTrigger.MANUAL,
        verbose_name=_("Certificate generation trigger"),
    )
    require_after_event_end = models.BooleanField(
        default=False,
        verbose_name=_("Only after the event has ended"),
    )
    after_event_end_issuing_since = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Automatic issuing after the event enabled at"),
        help_text=_(
            "Set when automatic generation and the after-event-end condition are both switched on. "
            "Certificates are only issued at the end of the event if this was set before the event ended."
        ),
    )
    layout = models.TextField(blank=True)
    background = models.FileField(null=True, blank=True, upload_to=certificate_background_name, max_length=255)
    updated_at = models.DateTimeField(auto_now=True)

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Certificate settings")
        verbose_name_plural = _("Certificate settings")

    def __str__(self):
        return f"Certificates ({self.event.slug})"

    @property
    def issues_after_event_end(self) -> bool:
        return self.trigger == CertificateTrigger.AUTO and self.require_after_event_end


class MemberCertificate(models.Model):
    application = models.OneToOneField(
        TeamMemberApplication,
        on_delete=models.CASCADE,
        related_name="certificate",
    )
    file = models.FileField(null=True, blank=True, upload_to=member_certificate_name, max_length=255)
    generated_at = models.DateTimeField(auto_now=True)
    downloaded_at = models.DateTimeField(null=True, blank=True)
    notified_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Notified at"),
        help_text=_("Timestamp of the latest certificate email notification. Null means no notification has been sent yet."),
    )

    objects = ScopedManager(event="application__event")

    class Meta:
        verbose_name = _("Member certificate")
        verbose_name_plural = _("Member certificates")

    def __str__(self):
        return f"Certificate for {self.application}"

    @property
    def status(self) -> str:
        if self.downloaded_at:
            return CertificateStatus.DOWNLOADED
        if self.notified_at:
            return CertificateStatus.SENT
        if self.file:
            return CertificateStatus.GENERATED
        return CertificateStatus.NOT_GENERATED


class VoucherStatus(models.TextChoices):
    NOT_SENT = "not_sent", _("Not sent")
    SENT = "sent", _("Sent — not claimed")
    CLAIMED = "claimed", _("Claimed")


class VolunteerVoucherSettings(models.Model):
    event = models.OneToOneField(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="volunteer_voucher_settings",
    )
    enabled = models.BooleanField(
        default=False,
        verbose_name=_("Enable volunteer vouchers"),
        help_text=_("Allow sending ticket vouchers to accepted team members."),
    )
    voucher_tag = models.CharField(
        max_length=255,
        blank=True,
        default="",
        verbose_name=_("Voucher batch (tag)"),
        help_text=_("The tag that identifies the voucher batch in Tickets → Vouchers."),
    )

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Volunteer voucher settings")
        verbose_name_plural = _("Volunteer voucher settings")

    def __str__(self):
        return f"Voucher settings for {self.event.slug}"

    def get_available_vouchers(self):
        if not self.voucher_tag:
            return Voucher.objects.none()
        assigned_voucher_ids = MemberVoucher.objects.filter(
            event=self.event,
        ).values_list("voucher_id", flat=True)
        with scopes_disabled():
            return Voucher.objects.filter(
                event=self.event,
                tag=self.voucher_tag,
                redeemed=0,
            ).exclude(pk__in=assigned_voucher_ids)

    def batch_total_count(self) -> int:
        if not self.voucher_tag:
            return 0
        with scopes_disabled():
            return Voucher.objects.filter(event=self.event, tag=self.voucher_tag).count()

    def batch_remaining_count(self) -> int:
        return self.get_available_vouchers().count()


class MemberVoucher(models.Model):
    event = models.ForeignKey(
        "base.Event",
        on_delete=models.CASCADE,
        related_name="teamshifts_member_vouchers",
    )
    # Kept (with application=NULL) when the application is deleted, so a code that
    # was already emailed is never handed to another member.
    application = models.OneToOneField(
        TeamMemberApplication,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="voucher_assignment",
    )
    voucher = models.OneToOneField(
        "base.Voucher",
        on_delete=models.CASCADE,
        related_name="teamshifts_member_link",
    )
    status = models.CharField(
        max_length=20,
        choices=VoucherStatus.choices,
        default=VoucherStatus.NOT_SENT,
        verbose_name=_("Voucher status"),
    )
    sent_at = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name=_("Sent at"),
    )
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ScopedManager(event="event")

    class Meta:
        verbose_name = _("Member voucher")
        verbose_name_plural = _("Member vouchers")

    def __str__(self):
        if self.application is None:
            return f"(deleted member) → {self.voucher.code}"
        return f"{self.application.user.email} → {self.voucher.code}"

    def refresh_claimed_status(self) -> bool:
        if self.status == VoucherStatus.CLAIMED:
            return False
        self.voucher.refresh_from_db(fields=["redeemed"])
        if self.voucher.redeemed > 0:
            self.status = VoucherStatus.CLAIMED
            self.save(update_fields=["status"])
            return True
        return False
