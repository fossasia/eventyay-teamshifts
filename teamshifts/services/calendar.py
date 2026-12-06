import datetime as dt
from urllib.parse import urlencode, urlparse, urlunparse

from django_scopes import scopes_disabled
from eventyay.agenda.views.utils import build_google_calendar_url

from ..models import ShiftAssignment, ShiftCalendarToken
from .members import removed_event_ids

GOOGLE_CALENDAR_DATE_FORMAT = "%Y%m%dT%H%M%SZ"
GOOGLE_CALENDAR_SUBSCRIPTION_URL = "https://calendar.google.com/calendar/r"


def get_member_assignments(user, event_id=None):
    with scopes_disabled():
        qs = (
            ShiftAssignment.objects.filter(
                team_member=user,
                shift__event__plugins__contains="teamshifts",
            )
            .exclude(shift__event_id__in=removed_event_ids(user))
            .select_related(
                "shift",
                "shift__event",
                "shift__event__organizer",
                "shift__location",
                "role",
            )
            .order_by("shift__start_time")
        )
        if event_id is not None:
            qs = qs.filter(shift__event_id=event_id)
    return qs


def get_or_create_calendar_token(user):
    token, _created = ShiftCalendarToken.objects.get_or_create(user=user)
    return token


def get_calendar_token_user(token_value):
    token = ShiftCalendarToken.objects.select_related("user").filter(token=token_value).first()
    return token.user if token else None


def build_assignment_google_calendar_url(assignment):
    shift = assignment.shift
    start = shift.start_time.astimezone(dt.UTC).strftime(GOOGLE_CALENDAR_DATE_FORMAT)
    end = shift.end_time.astimezone(dt.UTC).strftime(GOOGLE_CALENDAR_DATE_FORMAT)
    return build_google_calendar_url(
        assignment.calendar_summary,
        f"{start}/{end}",
        assignment.calendar_location,
        assignment.calendar_description,
    )


def build_google_calendar_subscription_url(ics_url):
    # As in core, subscribe over http: Google Calendar often fails to add https feeds.
    feed_url = urlunparse(("http",) + urlparse(ics_url)[1:])
    return f"{GOOGLE_CALENDAR_SUBSCRIPTION_URL}?{urlencode({'cid': feed_url})}"
