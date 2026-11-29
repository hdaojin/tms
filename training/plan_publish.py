"""单项及整份计划任务的发布预览和原子确认。"""

import hashlib
import json

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction

from accounts.services.users import annotate_identity_labels, get_user_display_name
from . import entry_operations, scheduling
from .models import TaskExecution, TrainingPlan, TrainingScheduleDay, TrainingScheduleSlot, TrainingTask


@transaction.atomic
def preview(plan, user, *, task_id=None):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    if task_id is None and (not scheduling.can_schedule(user, plan) or not user.has_perm("training.change_trainingtask")):
        raise PermissionDenied
    if not plan.published_at or not plan.schedule_published_at:
        raise ValidationError("请先发布训练计划和整份排班。")
    drafts = plan.tasks.filter(status="draft").select_related("schedule_slot__day")
    if task_id is not None:
        drafts = drafts.filter(pk=task_id)
    tasks = list(drafts.order_by("planned_date", "order", "pk"))
    if not tasks:
        raise ValidationError("没有待发布的任务草稿。")
    if task_id is None:
        slot_ids = list(TrainingScheduleSlot.objects.filter(day__training_plan=plan).values_list("pk", flat=True))
        day_ids = list(plan.schedule_days.values_list("pk", flat=True))
    elif tasks[0].schedule_slot_id:
        if not scheduling.can_fill(user, tasks[0].schedule_slot):
            raise PermissionDenied
        slot_ids, day_ids = [tasks[0].schedule_slot_id], [tasks[0].schedule_slot.day_id]
    else:
        raise PermissionDenied
    guard = {
        "fingerprint": entry_operations.fingerprint(plan, slot_ids, day_ids),
        "tasks": [(task.pk, task.status, task.updated_at.isoformat(), task.schedule_slot_id,
                   scheduling.task_snapshot(task)) for task in tasks],
        "members": list(plan.participants.order_by("user_id").values_list("user_id", "is_active")),
    }
    rows = []
    for task in tasks:
        row = {"task": task, "people": [], "error": ""}
        if not task.schedule_slot_id:
            row["error"] = "历史任务没有所属时段，无法发布。"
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
    guard["results"] = [(row["task"].pk, row["people"], row["error"]) for row in rows]
    digest = hashlib.sha256(json.dumps(guard, sort_keys=True, default=str).encode()).hexdigest()
    return {"rows": rows, "digest": digest, "can_confirm": not any(row["error"] for row in rows)}


@transaction.atomic
def publish(plan, user, digest, *, task_id=None):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    tasks = TrainingTask.objects.filter(training_plan=plan)
    slots = TrainingScheduleSlot.objects.filter(day__training_plan=plan)
    days = TrainingScheduleDay.objects.filter(training_plan=plan)
    if task_id is not None:
        tasks = tasks.filter(pk=task_id)
        slots = slots.filter(pk__in=tasks.values("schedule_slot_id"))
        days = days.filter(pk__in=slots.values("day_id"))
    list(days.select_for_update())
    list(slots.select_for_update())
    list(tasks.select_for_update())
    list(TaskExecution.objects.select_for_update().filter(training_task__in=tasks))
    result = preview(plan, user, task_id=task_id)
    if result["digest"] != digest:
        raise ValidationError("任务、排班或选手名单已经变化，请重新预览。")
    if not result["can_confirm"]:
        raise ValidationError("存在无法发布的任务，请处理后重新预览。")
    for row in result["rows"]:
        scheduling.publish_slot_task(row["task"], user)
