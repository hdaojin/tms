"""误建训练计划的删除预览与确认。"""

import hashlib
import json

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.db.models import Q

from .log_exemptions import ACTIONS as LOG_EXEMPTION_ACTIONS
from .models import TaskExecution, TrainingChangeRecord, TrainingPlan, TrainingTask
from .participation_ranges import ACTION as PARTICIPATION_RANGE_ACTION
from .plan_members import DOMAIN_COACH_ACTION, STUDENT_COMPILER_ACTION
from .scheduling import privileged


# 仅允许随草稿删除的日常保存记录。未知动作及审批等历史继续阻止删除。
DRAFT_ACTIONS = (
    DOMAIN_COACH_ACTION, STUDENT_COMPILER_ACTION,
    "保存计划及职责", "维护负责教练", "维护值班人员", "调整值班顺序",
    "添加计划成员", "退出计划成员", "首次填写排班", "保存排班", "快捷交换排班",
    "保存任务", "添加任务附件", "修正技能关联", "批量追加任务", "导入排班和任务草稿",
)
PUBLICATION_HISTORY = Q(task__isnull=True) & (
    Q(action__in=("发布计划", "发布排班"))
    | Q(action="撤回发布", after__层级__in=("plan", "schedule", "day"))
)
LOG_EXEMPTION_HISTORY = Q(task__isnull=True, action__in=LOG_EXEMPTION_ACTIONS.values())
PARTICIPATION_RANGE_HISTORY = Q(task__isnull=True, action=PARTICIPATION_RANGE_ACTION)
BOARD_HISTORY = Q(task__isnull=True, action__in=("加入训练大屏", "移出训练大屏", "调整大屏公开内容"))
ARCHIVABLE_HISTORY = PUBLICATION_HISTORY | LOG_EXEMPTION_HISTORY | PARTICIPATION_RANGE_HISTORY | BOARD_HISTORY


def blocked_reason(plan):
    if plan.is_archived:
        return "训练计划已归档，请先解锁后再修改。"
    if plan.logs_locked or plan.training_logs.exists() or plan.training_log_drafts.exists():
        return "该计划已锁定日志，或已有训练日志或草稿，不能删除。"
    if plan.status != TrainingPlan.Status.DRAFT or plan.published_at or plan.schedule_days.filter(schedule_published_at__isnull=False).exists():
        return "仅可删除计划和排班均未发布的草稿计划。"
    if (
        plan.personal_tasks.exists()
        or TaskExecution.objects.filter(training_task__training_plan=plan).exists()
    ):
        return "计划已有任务分配、执行记录或自主任务，不能删除。"
    if plan.schedule_changes.exists():
        return "计划已有调整审批记录，不能删除。"
    if plan.tasks.exclude(status=TrainingTask.Status.DRAFT).exists():
        return "计划已有非草稿任务，不能删除。"
    archivable = plan.change_records.filter(ARCHIVABLE_HISTORY).values("pk")
    if plan.change_records.exclude(action__in=DRAFT_ACTIONS).exclude(pk__in=archivable).exists():
        return "计划已有受保护的历史记录，不能删除。"
    return ""


def preview(plan, user):
    if not privileged(user):
        raise PermissionDenied
    if reason := blocked_reason(plan):
        raise ValidationError(reason)

    people = set(plan.participants.values_list("user_id", flat=True))
    people.update(plan.staff_members.values_list("user_id", flat=True))
    for roster in (plan.responsible_coaches, plan.duty_personnel, plan.schedulers, plan.approvers, plan.task_managers):
        people.update(roster.values_list("pk", flat=True))
    days = plan.schedule_days.count()
    tasks = list(plan.tasks.order_by("pk").values_list("pk", "updated_at"))
    # 正常业务写入持有计划锁，并刷新计划更新时间和追加变更记录。
    revision = plan.change_records.order_by("-pk").values_list("pk", flat=True).first()
    state = [plan.updated_at, revision, sorted(people), days, tasks]
    digest = hashlib.sha256(json.dumps(state, default=str).encode()).hexdigest()
    return {
        "people": len(people), "days": days, "tasks": len(tasks), "digest": digest,
        "publication_records": plan.change_records.filter(PUBLICATION_HISTORY).count(),
        "log_exemption_records": plan.change_records.filter(LOG_EXEMPTION_HISTORY).count(),
        "participation_range_records": plan.change_records.filter(PARTICIPATION_RANGE_HISTORY).count(),
        "board_records": plan.change_records.filter(BOARD_HISTORY).count(),
    }


@transaction.atomic
def execute(plan, user, digest):
    current = TrainingPlan.objects.select_for_update().filter(pk=plan.pk).first()
    if current is None:
        raise ValidationError("训练计划已删除。")
    result = preview(current, user)
    if result["digest"] != digest:
        raise ValidationError("训练计划内容已变化，请重新预览。")
    try:
        records = TrainingChangeRecord._base_manager.filter(training_plan=current)
        if any(result[key] for key in ("publication_records", "log_exemption_records", "participation_range_records", "board_records")):
            snapshot = {
                "id": current.pk, "title": current.full_title, "training_cycle_id": current.training_cycle_id,
                "start_date": current.start_date.isoformat(), "end_date": current.end_date.isoformat(),
            }
            # 保留原记录的主键、时间、操作者和内容，只替换即将删除的计划引用。
            records.filter(ARCHIVABLE_HISTORY).update(training_plan=None, deleted_plan=snapshot)
            TrainingChangeRecord.objects.create(deleted_plan=snapshot, actor=user, action="删除训练计划")
        records.filter(action__in=DRAFT_ACTIONS).delete()
        current.tasks.filter(status=TrainingTask.Status.DRAFT).delete()
        current.participants.all().delete()
        current.staff_members.all().delete()
        current.delete()
    except ProtectedError as exc:
        raise ValidationError("计划存在受保护的关联记录，不能删除。") from exc
