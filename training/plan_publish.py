"""任务的单条、批量发布预览和原子确认。"""

import hashlib
import json

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from accounts.services.users import annotate_identity_labels, get_user_display_name
from . import entry_operations, scheduling
from .models import TaskExecution, TrainingPlan, TrainingScheduleDay, TrainingScheduleSlot


def batch_task_drafts(plan, user):
    if plan.is_archived:
        return None
    drafts = plan.tasks.filter(status="draft")
    if user.has_perm("training.change_trainingtask") and scheduling.can_schedule(user, plan):
        return drafts
    if scheduling.can_student_compile(user, plan):
        return drafts.filter(schedule_slot__isnull=False)
    if not user.has_perm("training.change_trainingtask"):
        return None
    slots = user.training_schedule_slots.filter(
        day__training_plan=plan, day__schedule_published_at__isnull=False,
        is_configured=True, kind__in=scheduling.ACTIVE_KINDS,
    ).exclude(kind=TrainingScheduleSlot.Kind.TECHNICAL, primary_domain__isnull=True)
    if not slots.exists():
        return None
    return drafts.filter(created_by=user, schedule_slot__in=slots)


@transaction.atomic
def preview(plan, user, *, task_id=None, target_ids=None):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    drafts = batch_task_drafts(plan, user) if task_id is None else plan.tasks.filter(status="draft", pk=task_id)
    if drafts is None:
        raise PermissionDenied
    if not plan.published_at:
        raise ValidationError("请先发布训练计划。")
    if target_ids is not None:
        drafts = drafts.filter(pk__in=target_ids)
    tasks = list(drafts.select_related("schedule_slot__day").order_by("planned_date", "order", "pk"))
    if not tasks:
        if target_ids:
            raise ValidationError("任务、排班或选手名单已经变化，请重新预览。")
        raise ValidationError("没有待发布的任务草稿。")
    rows = []
    for task in tasks:
        row = {"task": task, "people": [], "error": ""}
        if not task.schedule_slot_id:
            row["error"] = "历史任务没有所属时段，无法发布。"
        elif not task.schedule_slot.day.schedule_published_at:
            row["error"] = "请先发布当天排班。"
        else:
            try:
                with transaction.atomic():
                    published = scheduling.publish_slot_task(task, user)
                    row["people"] = list(published.executions.filter(revoked_at__isnull=True).exclude(
                        status="cancelled",
                    ).order_by("user_id").values_list("user_id", flat=True))
                    transaction.set_rollback(True)
            except PermissionDenied:
                row["error"] = "时段未完成排班或没有权限发布该任务。"
            except ValidationError as exc:
                row["error"] = "；".join(exc.messages)
        rows.append(row)
    user_ids = {user_id for row in rows for user_id in row["people"]}
    users = annotate_identity_labels(get_user_model().objects.filter(pk__in=user_ids))
    names = {user.pk: get_user_display_name(user) for user in users}
    for row in rows:
        row["people"] = [(user_id, names[user_id]) for user_id in row["people"]]
    targets = [row for row in rows if not row["error"]]
    slot_ids = [row["task"].schedule_slot_id for row in targets]
    day_ids = [row["task"].schedule_slot.day_id for row in targets]
    guard = {
        "fingerprint": entry_operations.fingerprint(
            plan, slot_ids, day_ids, task_ids=[row["task"].pk for row in targets],
        ),
        "results": [(row["task"].pk, row["people"]) for row in targets],
    }
    return {
        "rows": rows,
        "target_ids": [row["task"].pk for row in targets],
        "digest": digest(guard),
        "can_confirm": bool(targets),
    }


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()


@transaction.atomic
def publish(plan, user, expected_digest, *, task_id=None, target_ids=None):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    tasks = plan.tasks.all()
    ids = [task_id] if task_id is not None else target_ids
    if ids is not None:
        tasks = tasks.filter(pk__in=ids)
    slots = TrainingScheduleSlot.objects.filter(pk__in=tasks.values("schedule_slot_id"))
    days = TrainingScheduleDay.objects.filter(pk__in=slots.values("day_id"))
    list(days.select_for_update().order_by("pk"))
    list(slots.select_for_update().order_by("pk"))
    list(tasks.select_for_update().order_by("pk"))
    list(TaskExecution.objects.select_for_update().filter(training_task__in=tasks).order_by("pk"))
    result = preview(plan, user, task_id=task_id, target_ids=target_ids)
    if result["digest"] != expected_digest or (ids is not None and set(ids) != set(result["target_ids"])):
        raise ValidationError("任务、排班或选手名单已经变化，请重新预览。")
    if not result["can_confirm"]:
        raise ValidationError("没有可发布的任务，请处理后重新预览。")
    for row in result["rows"]:
        if not row["error"]:
            scheduling.publish_slot_task(row["task"], user)
    return len(result["target_ids"])


@transaction.atomic
def preview_schedule(plan, user, *, day_id=None, target_ids=None):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    if not scheduling.can_compile(user, plan):
        raise PermissionDenied
    if not plan.published_at:
        raise ValidationError("请先发布计划，再发布排班。")
    scheduling.require_rosters(plan)
    days = plan.schedule_days.prefetch_related(
        "duty_coaches__profile", "slots__coaches__profile", "slots__domains",
    )
    if day_id is not None:
        days = days.filter(pk=day_id)
    elif target_ids is None:
        days = days.filter(schedule_published_at__isnull=True)
    if target_ids is not None:
        days = days.filter(pk__in=target_ids)
    duty = list(plan.duty_personnel.select_related("profile").order_by("pk"))
    coaches = list(plan.responsible_coaches.select_related("profile").order_by("pk"))
    duty_ids = {person.pk for person in duty}
    rows, ready_days, ready_slots = [], [], []
    period_order = {period: index for index, period in enumerate(TrainingScheduleSlot.Period.values)}
    for day in days:
        slots = sorted(day.slots.all(), key=lambda slot: period_order.get(slot.period, len(period_order)))
        error = ""
        try:
            scheduling.validate_schedule_day(plan, day, slots, all_duty=duty_ids)
        except ValidationError as exc:
            error = "；".join(exc.messages)
        else:
            ready_days.append(day.pk)
            ready_slots.extend(slot.pk for slot in slots)
        duty_people = list(day.duty_coaches.all())
        rows.append({
            "day": day,
            "duty": [get_user_display_name(person) for person in (duty if day.duty_all and not duty_people else duty_people)],
            "slots": [
                {
                    "period": slot.get_period_display(),
                    "kind": slot.get_kind_display(),
                    "domains": [domain.name for domain in slot.domains.all()],
                    "coaches": [
                        get_user_display_name(person)
                        for person in (coaches if slot.coaches_all and not list(slot.coaches.all()) else slot.coaches.all())
                    ],
                }
                for slot in slots if slot.is_configured
            ],
            "error": error,
        })
    guard = {
        "fingerprint": entry_operations.fingerprint(plan, ready_slots, ready_days),
        "targets": ready_days,
        "duty": [(person.pk, get_user_display_name(person)) for person in duty],
        "coaches": [(person.pk, get_user_display_name(person)) for person in coaches],
        "rows": [(row["day"].pk, row["duty"], row["slots"]) for row in rows if not row["error"]],
    }
    return {"rows": rows, "target_ids": ready_days, "digest": digest(guard), "can_confirm": bool(ready_days)}


@transaction.atomic
def publish_schedule(plan, user, expected_digest, *, day_id=None, target_ids):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    result = preview_schedule(plan, user, day_id=day_id, target_ids=target_ids)
    if result["digest"] != expected_digest or set(target_ids) != set(result["target_ids"]):
        raise ValidationError("排班内容或人员名单已经变化，请重新预览。")
    scheduling.publish_schedule(plan, user, day_ids=target_ids)
    return len(target_ids)
