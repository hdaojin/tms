"""训练计划详情中的快捷操作及可用状态。"""

from urllib.parse import urlencode

from django.core.exceptions import ValidationError
from django.urls import reverse

from . import entry_operations, plan_clear, plan_publish, plan_workbooks, scheduling


def _reason(check, *args, **kwargs):
    try:
        check(*args, **kwargs)
    except ValidationError as exc:
        return "；".join(exc.messages)
    return ""


def plan_actions(plan, user, return_query):
    actions = []

    def action(label, route=None, *args, reason="", description=""):
        url = reverse(f"training:{route}", args=[plan.pk, *args]) if route else ""
        if route in {"withdraw_publication", "schedule_publish", "publish_all_tasks", "plan_clear", "plan_archive"}:
            url += query
        return {"label": label, "url": url, "reason": reason, "tooltip": reason or description}

    scheduler = scheduling.can_schedule(user, plan)
    compiler = scheduler or scheduling.can_student_compile(user, plan)
    published_days = plan.schedule_days.filter(schedule_published_at__isnull=False)
    has_published_days = bool(plan.published_at and published_days.exists())
    query = "?" + urlencode({"return_query": return_query}) if return_query else ""
    can_add_tasks = user.has_perm("training.add_trainingtask")
    can_change_tasks = user.has_perm("training.change_trainingtask")
    if scheduler and can_add_tasks:
        reason = _reason(plan_workbooks.check_empty_plan, plan, user) or _reason(scheduling.require_rosters, plan)
        actions.append(action("导入 Excel", "plan_import", reason=reason, description="预览并导入排班和任务草稿。"))
    if user.has_perm("training.add_personaltrainingtask") and plan.participants.filter(user=user).exists():
        actions.append(action("添加自主任务", "personal_create", description="为自己添加自主训练任务。"))
    if compiler:
        reason = ""
        if not plan.published_at:
            reason = "请先发布训练计划。"
        elif not plan.schedule_days.filter(schedule_published_at__isnull=True).exists():
            reason = "没有待发布的排班日期。"
        actions.append(action("批量发布排班", "schedule_publish", reason=reason, description="预览并发布当前符合条件的日期。"))
    drafts = plan_publish.batch_task_drafts(plan, user)
    if drafts is not None:
        reason = ""
        if not plan.published_at:
            reason = "请先发布训练计划。"
        elif not drafts.exists():
            reason = "没有待发布的任务草稿。"
        description = "预览并发布当前符合条件的任务草稿。" if compiler else "预览并发布本人创建且当前负责的任务草稿。"
        actions.append(action("批量发布任务", "publish_all_tasks", reason=reason, description=description))
    if user.has_perm("training.view_trainingtask"):
        actions.append(action("导出 Excel", "plan_export", description="下载已发布的训练计划 Excel。", reason="" if has_published_days else "至少发布一天排班后才能导出。"))
    if scheduling.privileged(user):
        if plan.is_archived:
            actions.append(action("解除计划归档", "plan_archive"))
        else:
            if plan.published_at:
                actions.append(action("归档锁定计划", "plan_archive", reason=scheduling.plan_archive_blocked_reason(plan)))
            actions.extend([
                action("撤回全部任务发布", "plan_clear", "withdraw_tasks", description="预览并撤回全部已发布任务。",
                       reason=_reason(plan_clear.state, plan, user, "withdraw_tasks", preview=False)),
                action("撤回全部排班发布", "withdraw_publication", "schedule", description="预览并确认撤回全部排班发布。",
                       reason=_reason(entry_operations.withdrawal_state, plan, user, "schedule", preview=False)),
            ])
    if scheduler:
        actions.extend([
            action(label, "plan_clear", key, description=f"预览并确认{label}。", reason=_reason(plan_clear.state, plan, user, key, preview=False))
            for label, key in (("清空全部任务", "clear_tasks"), ("清空全部排班", "clear_schedule"))
            if key != "clear_tasks" or can_change_tasks
        ])
    return actions
