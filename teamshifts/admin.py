from django.contrib import admin
from django.db import transaction
from django_scopes import scopes_disabled
from eventyay.base.models import Event

from .models import (
    CallForTeamMembers,
    Shift,
    ShiftAssignment,
    ShiftRoleAssignment,
    TeamApplicationAnswer,
    TeamApplicationQuestion,
    TeamMemberApplication,
    TeamRole,
)


@admin.register(CallForTeamMembers)
class CallForTeamMembersAdmin(admin.ModelAdmin):
    list_display = ("event", "title", "active", "deadline")
    list_filter = ("active",)
    search_fields = ("event__name", "event__slug")

    def get_readonly_fields(self, request, obj=None):
        # Allow selecting the event when creating; lock it on edits.
        if obj is not None:
            return ("event",)
        return ()


@admin.register(TeamRole)
class TeamRoleAdmin(admin.ModelAdmin):
    list_display = ("name", "event")
    list_filter = ("event__organizer",)
    search_fields = ("name", "event__name", "event__slug")


@admin.register(TeamMemberApplication)
class TeamMemberApplicationAdmin(admin.ModelAdmin):
    list_display = ("user", "status", "created_at", "updated_at")
    list_filter = ("status",)
    search_fields = ("user__email", "event__slug")
    readonly_fields = ("created_at", "updated_at")


@admin.register(Shift)
class ShiftAdmin(admin.ModelAdmin):
    list_display = ("name", "event", "location", "start_time", "end_time")
    list_filter = ("event__organizer",)
    search_fields = ("name", "event__slug", "location__name", "location_text")


@admin.register(ShiftRoleAssignment)
class ShiftRoleAssignmentAdmin(admin.ModelAdmin):
    list_display = ("shift", "role", "capacity")
    list_filter = ("role__event__organizer",)
    search_fields = ("shift__name", "role__name")


@admin.register(ShiftAssignment)
class ShiftAssignmentAdmin(admin.ModelAdmin):
    list_display = ("team_member", "shift", "is_moderator", "notified", "assigned_at")
    list_filter = ("is_moderator", "notified")
    search_fields = ("team_member__email", "shift__name")
    readonly_fields = ("assigned_at", "assigned_by", "shift", "team_member")

    def has_add_permission(self, request):
        # Assignments must go through plugin views to enforce capacity limits
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(TeamApplicationQuestion)
class TeamApplicationQuestionAdmin(admin.ModelAdmin):
    list_display = ("event", "variant", "required", "active")
    list_filter = ("variant", "required", "active", "event__organizer")
    search_fields = ("event__slug",)
    ordering = ("event", "pk")

    def _remove_questions_from_order(self, event_id, question_ids):
        try:
            cfm = CallForTeamMembers.objects.get(event_id=event_id)
        except CallForTeamMembers.DoesNotExist:
            return

        deleted_ids = question_ids | {str(pk) for pk in question_ids}
        cfm.field_order = [item for item in cfm.field_order if item not in deleted_ids]
        cfm.save(update_fields=["field_order"])

    def delete_model(self, request, obj):
        with transaction.atomic(), scopes_disabled():
            Event.objects.select_for_update().get(pk=obj.event_id)
            self._remove_questions_from_order(obj.event_id, {obj.pk})
            super().delete_model(request, obj)

    def delete_queryset(self, request, queryset):
        with scopes_disabled():
            selected_questions = list(queryset.values_list("event_id", "pk"))
            questions_by_event = {}
            selected_question_ids = set()

            for event_id, question_id in selected_questions:
                questions_by_event.setdefault(event_id, set()).add(question_id)
                selected_question_ids.add(question_id)

            with transaction.atomic():
                list(Event.objects.select_for_update().filter(pk__in=questions_by_event).order_by("pk"))

                for event_id, question_ids in questions_by_event.items():
                    self._remove_questions_from_order(event_id, question_ids)

                fixed_queryset = self.model._base_manager.using(queryset.db).filter(
                    pk__in=selected_question_ids
                )
                super().delete_queryset(request, fixed_queryset)


@admin.register(TeamApplicationAnswer)
class TeamApplicationAnswerAdmin(admin.ModelAdmin):
    list_display = ("application", "question")
    search_fields = (
        "application__user__email",
        "question__event__slug",
    )
    readonly_fields = ("application", "question")
