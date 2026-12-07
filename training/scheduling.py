"""训练排班及计划内任务的事务入口。"""

from datetime import datetime, timedelta

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Exists, F, OuterRef, Q
from django.utils import timezone

from .models import (
    TaskExecution,
    TrainingBoardPlan,
    TrainingChangeRecord,
    TrainingPlan,
    TrainingPlanStaff,
    TrainingScheduleChange,
    TrainingScheduleDay,
    TrainingScheduleSlot,
    TrainingTask,
    TrainingTaskCoach,
    TrainingTaskDomain,
    TrainingTaskSkill,
)


SLOT_KIND = TrainingScheduleSlot.Kind
SPECIAL_DOMAIN_KINDS = {
    "comprehensive": SLOT_KIND.COMPREHENSIVE,
    "other": SLOT_KIND.GENERAL,
    "rest": SLOT_KIND.REST,
    "unused": SLOT_KIND.UNUSED,
}
SPECIAL_DOMAIN_CHOICES = [(choice, kind.label) for choice, kind in SPECIAL_DOMAIN_KINDS.items()]
SPECIAL_DOMAIN_BY_KIND = {kind: choice for choice, kind in SPECIAL_DOMAIN_KINDS.items()}
ACTIVE_KINDS = {SLOT_KIND.TECHNICAL, SLOT_KIND.GENERAL, SLOT_KIND.COMPREHENSIVE}
TASK_PUBLISHED_ACTION = "发布任务"


def privileged(user):
    return user.is_active and user.is_superuser


def _in_role(user, plan, name):
    cache_name = f"_schedule_role_{name}"
    if not hasattr(plan, cache_name):
        setattr(plan, cache_name, {person.pk for person in getattr(plan, name).all()})
    return user.pk in getattr(plan, cache_name)


def plan_manager(user, plan):
    return not plan.is_archived and _plan_manager(user, plan)


def _plan_manager(user, plan):
    return privileged(user) or (
        user.has_perm("training.change_trainingplan")
        and (plan.created_by_id == user.pk or _scheduler(user, plan))
    )


def can_schedule(user, plan):
    return not plan.is_archived and _scheduler(user, plan)


def student_compilation_plans(user):
    if not user.is_active or not user.has_perms(("training.view_trainingplan", "training.view_trainingtask")):
        return TrainingPlan.objects.none()
    return TrainingPlan.objects.filter(
        student_compiler=user, student_compiler__is_active=True, published_at__isnull=False,
        participants__user=user, participants__is_active=True,
    ).filter(
        Q(student_compiler__profile__leave_date__isnull=True)
        | Q(student_compiler__profile__leave_date__gt=timezone.localdate())
    ).exclude(status=TrainingPlan.Status.ARCHIVED)


def can_student_compile(user, plan):
    if plan.student_compiler_id != user.pk or user.pk is None:
        return False
    if not hasattr(plan, "_student_compiler_allowed"):
        plan._student_compiler_allowed = student_compilation_plans(user).filter(pk=plan.pk).exists()
    return plan._student_compiler_allowed


def can_compile(user, plan):
    return can_schedule(user, plan) or can_student_compile(user, plan)


def _scheduler(user, plan):
    return privileged(user) or (
        user.has_perm("training.schedule_trainingplan")
        and _in_role(user, plan, "schedulers")
    )


def can_approve(user, plan):
    return privileged(user) or (user.has_perm("training.approve_trainingplan") and _in_role(user, plan, "approvers"))


def task_manager(user, plan):
    return can_schedule(user, plan)


def _plan_has_relation(**filters):
    # 独立检查每个关系，避免多个一对多关系在同一查询中相乘。
    return Exists(TrainingPlan.objects.filter(pk=OuterRef("pk"), **filters))


def visible_plans(user):
    if not user.has_perm("training.view_trainingplan"):
        return TrainingPlan.objects.none()
    if privileged(user):
        return TrainingPlan.objects.all()
    return TrainingPlan.objects.filter(
        Q(created_by=user)
        | _plan_has_relation(schedulers=user)
        | _plan_has_relation(approvers=user)
        | _plan_has_relation(schedule_days__slots__coaches=user)
        | _plan_has_relation(
            staff_members__user=user, staff_members__role=TrainingPlanStaff.Role.COACH, staff_members__is_active=True,
        )
        | _plan_has_relation(schedule_changes__confirmation_users=user)
        | (
            (
                _plan_has_relation(participants__user=user)
                | _plan_has_relation(tasks__executions__user=user)
                | _plan_has_relation(schedule_days__duty_coaches=user)
            )
            & Q(published_at__isnull=False)
        )
    )


def my_plans(queryset, user):
    from .participation_ranges import current_dated_plan_ids

    return queryset.filter(
        _plan_has_relation(participants__user=user, participants__is_active=True)
        | Q(pk__in=current_dated_plan_ids(queryset, user))
        | _plan_has_relation(
            staff_members__user=user, staff_members__role=TrainingPlanStaff.Role.COACH, staff_members__is_active=True,
        )
        | _plan_has_relation(schedulers=user)
        | _plan_has_relation(schedule_days__slots__coaches=user)
    )


def staff(user, plan):
    return _plan_manager(user, plan) or _scheduler(user, plan) or can_approve(user, plan)


def can_fill(user, slot, *, create=False, skills_only=False, allow_student=True):
    plan = slot.day.training_plan
    if plan.is_archived or not plan.published_at or not slot.day.schedule_published_at or not slot_complete(slot) or slot.kind not in ACTIVE_KINDS:
        return False
    if allow_student and can_student_compile(user, plan):
        return True
    permission = "training.add_trainingtask" if create else "training.change_trainingtask"
    if not user.has_perm(permission):
        return False
    return privileged(user) or can_schedule(user, plan) or (
        any(coach.pk == user.pk for coach in slot.coaches.all())
    )


def day_task_slots(user, slots):
    configured = [slot for slot in slots if slot.is_configured and slot.kind in ACTIVE_KINDS]
    required = {"morning", "afternoon", "evening"}
    coaches = {slot.period: {coach.pk for coach in slot.coaches.all()} for slot in configured}
    common = set.intersection(*(coaches.get(period, set()) for period in required))
    if not privileged(user):
        common &= {user.pk}
    return [slot for slot in configured if common & coaches[slot.period]]


def audit(plan, user, action, *, before=None, after=None, reason="", task=None):
    record = TrainingChangeRecord.objects.create(
        training_plan=plan,
        actor=user,
        action=action,
        before=before or {},
        after=after or {},
        reason=reason,
        task=task,
    )
    TrainingPlan.objects.filter(pk=plan.pk).update(updated_at=timezone.now())
    return record


def day_snapshot(day):
    return {
        "date": day.date.isoformat(),
        "duty_all": day.duty_all,
        "duty_coaches": sorted(person.pk for person in day.duty_coaches.all()),
        "note": day.note,
        "has_been_filled": day.has_been_filled,
    }


def slot_snapshot(slot):
    return {
        "period": slot.period,
        "kind": slot.kind,
        "domains": sorted(domain.pk for domain in slot.domains.all()),
        "primary_domain": slot.primary_domain_id,
        "coaches_all": slot.coaches_all,
        "coaches": sorted(person.pk for person in slot.coaches.all()),
        "has_been_filled": slot.has_been_filled,
    }


def task_snapshot(task):
    return {
        name: getattr(task, name)
        for name in (
            "title",
            "overview",
            "subtasks",
            "requirements",
            "estimated_minutes",
            "priority",
            "order",
            "status",
            "assign_all",
        )
    } | {
        "skills": sorted(link.skill_id for link in task.skill_links.all()),
        "selected_competitors": sorted(person.pk for person in task.selected_competitors.all()),
    } | ({"coach_link": task.coach_link} if task.coach_link else {})



def coach_ids(plan):
    return set(plan.responsible_coaches.values_list("pk", flat=True))


def duty_ids(plan):
    return set(plan.duty_personnel.values_list("pk", flat=True))


def check_roster_removal(plan, role, removed):
    if not removed:
        return
    now, today = timezone.now(), timezone.localdate()
    slots = TrainingScheduleSlot.objects.filter(day__training_plan=plan, is_configured=True).filter(
        Q(ends_at__gt=now) | Q(ends_at__isnull=True, day__date__gte=today)
    )
    if role == "responsible_coaches":
        assigned = slots.filter(Q(coaches__pk__in=removed) | Q(coaches_all=True, coaches__isnull=True)).values_list("day__date", flat=True).first()
    else:
        assigned = plan.schedule_days.filter(
            Q(duty_coaches__pk__in=removed) | Q(duty_all=True, duty_coaches__isnull=True),
            date__gte=today,
        ).values_list("date", flat=True).first()
    if assigned is not None:
        raise ValidationError(f"请先处理 {assigned} 的相关排班或任务分配，再移除人员。")
    keys = {
        "responsible_coaches": ("coaches", "coaches_all"),
        "duty_personnel": ("duty_coaches", "duty_all"),
    }
    people, everyone = keys[role]
    for change in plan.schedule_changes.filter(status="pending"):
        for item in change.payload:
            for snapshot in (item.get("before"), item.get("after"), item.get("values")):
                for values in snapshot if isinstance(snapshot, list) else [snapshot]:
                    if isinstance(values, dict) and (
                        values.get(everyone) or removed.intersection(values.get(people, ()))
                    ):
                        raise ValidationError(f"请先处理待审批调整 #{change.pk}，再移除人员。")


def require_rosters(plan):
    if not coach_ids(plan) or not duty_ids(plan) or not plan.participants.filter(is_active=True).exists():
        raise ValidationError("请先指定负责教练、参与选手和值班人员，每类至少一人。")


@transaction.atomic
def initialize_schedule(plan):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    require_plan_unarchived(plan)
    if plan.schedule_days.filter(schedule_published_at__isnull=False).exists():
        return
    # 兼容显式初始化旧调用；正常新建表单始终提交计划自己的八个时间字段。
    if not any(getattr(plan, name) for name in TrainingPlan.TIME_FIELDS):
        configs = period_configs()
        for period, config in configs.items():
            setattr(plan, f"{period}_start", config.start_time)
            setattr(plan, f"{period}_end", config.end_time)
        plan.save(update_fields=[*TrainingPlan.TIME_FIELDS, "updated_at"])
    plan.full_clean()
    current = plan.start_date
    while current <= plan.end_date:
        day, _ = TrainingScheduleDay.objects.get_or_create(training_plan=plan, date=current)
        for period, _label in TrainingScheduleSlot.Period.choices:
            start = getattr(plan, f"{period}_start")
            end = getattr(plan, f"{period}_end")
            TrainingScheduleSlot.objects.get_or_create(
                day=day, period=period, defaults={
                    "is_configured": start is not None,
                    "kind": "pending" if start else "unused",
                    "starts_at": timezone.make_aware(datetime.combine(current, start), timezone.get_default_timezone()) if start else None,
                    "ends_at": timezone.make_aware(datetime.combine(current, end), timezone.get_default_timezone()) if end else None,
                }
            )
        current += timedelta(days=1)


def period_configs():
    from .models import TrainingPeriodConfig
    configs = {config.period: config for config in TrainingPeriodConfig.objects.all()}
    if set(configs) != set(TrainingScheduleSlot.Period.values):
        raise ValidationError("请管理员先完整配置四个训练时段的开始、结束时间。")
    previous_end = None
    for period in TrainingScheduleSlot.Period.values:
        config = configs[period]
        config.full_clean()
        if previous_end and config.start_time < previous_end:
            raise ValidationError("四个训练时段不能重叠，须按早读、上午、下午、晚上顺序配置。")
        previous_end = config.end_time
    return configs


def plan_snapshot(plan):
    return {
        "标题": plan.full_title,
        "状态": plan.status,
        "周期": plan.training_cycle_id,
        "开始日期": plan.start_date.isoformat(),
        "结束日期": plan.end_date.isoformat(),
        "训练目标": plan.objective,
        "实施对象": plan.implementation_audience,
        "优先计划": plan.is_priority,
        "计划已发布": bool(plan.published_at),
        "时段时间": {name: getattr(plan, name).isoformat() if getattr(plan, name) else None for name in TrainingPlan.TIME_FIELDS},
        "原始文件": plan.source_file.name if plan.source_file else "",
        "参与选手": sorted(plan.participants.filter(is_active=True).values_list("user_id", flat=True)),
        "创建时选手": sorted(plan.participants.filter(was_initial=True).values_list("user_id", flat=True)),
        **{
            label: sorted(getattr(plan, field).values_list("pk", flat=True))
            for field, label in (("schedulers", "排班人员"), ("approvers", "审批人员"), ("task_managers", "任务管理员"),
                                 ("responsible_coaches", "负责教练"), ("duty_personnel", "值班人员"))
        },
    }


def require_plan_unarchived(plan):
    if plan.is_archived:
        raise ValidationError("训练计划已归档，请先解锁后再修改。")


def plan_archive_blocked_reason(plan):
    if not plan.published_at or plan.end_date >= timezone.localdate():
        return "只能归档已发布且已结束的训练计划。"
    if plan.schedule_changes.filter(status=TrainingScheduleChange.Status.PENDING).exists():
        return "请先处理该计划待审的调整申请。"
    return ""


@transaction.atomic
def set_plan_archive(plan, actor, *, archived):
    if not privileged(actor):
        raise PermissionDenied
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    if plan.is_archived == archived:
        return plan
    if archived and (reason := plan_archive_blocked_reason(plan)):
        raise ValidationError(reason)
    before = {"状态": plan.get_status_display(), "优先计划": plan.is_priority}
    if archived:
        plan.status = TrainingPlan.Status.ARCHIVED
        plan.is_priority = False
    elif not plan.published_at:
        plan.status = TrainingPlan.Status.DRAFT
    else:
        plan.status = TrainingPlan.Status.COMPLETED if plan.end_date < timezone.localdate() else TrainingPlan.Status.PUBLISHED
    plan.save(update_fields=["status", "is_priority", "updated_at"])
    audit(plan, actor, "归档训练计划" if archived else "解除训练计划归档",
          before=before, after={"状态": plan.get_status_display(), "优先计划": plan.is_priority})
    return plan


def check_plan_structure_edit(plan, start_date, end_date, *, changed_periods=()):
    from .plan_clear import has_schedule_content

    require_plan_unarchived(plan)
    if plan.logs_locked:
        raise ValidationError("请先解除训练日志归档锁定，再修改计划日期或时段。")
    if plan.published_at or plan.schedule_days.filter(schedule_published_at__isnull=False).exists():
        raise ValidationError("请先撤回计划发布，再修改日期范围或每日时段。")
    if plan.tasks.exclude(status="cancelled").exists() or has_schedule_content(plan):
        raise ValidationError("请先清空任务和排班，再修改日期范围或每日时段。")
    if start_date and end_date and (
        plan.tasks.filter(
            Q(planned_date__lt=start_date) | Q(planned_date__gt=end_date) |
            Q(schedule_slot__day__date__lt=start_date) | Q(schedule_slot__day__date__gt=end_date)
        ).exists()
        or plan.personal_tasks.exclude(date__range=(start_date, end_date)).exists()
    ):
        raise ValidationError("日期范围须保留已有历史任务的日期。")
    if start_date and end_date and (
        plan.training_logs.exclude(training_date__range=(start_date, end_date)).exists()
        or plan.training_log_drafts.exclude(training_date__range=(start_date, end_date)).exists()
    ):
        raise ValidationError("日期范围须保留已有训练日志和草稿的日期。")
    if changed_periods and plan.tasks.filter(schedule_slot__period__in=changed_periods).exists():
        raise ValidationError("每日时段已关联历史任务，不能修改时间快照。")


def _sync_empty_framework(plan, previous):
    plan.schedule_days.exclude(date__range=(plan.start_date, plan.end_date)).delete()
    changed_periods = [
        period for period in TrainingScheduleSlot.Period.values
        if any(getattr(previous, f"{period}_{edge}") != getattr(plan, f"{period}_{edge}") for edge in ("start", "end"))
    ]
    for slot in TrainingScheduleSlot.objects.filter(day__training_plan=plan, period__in=changed_periods).select_related("day"):
        start, end = (getattr(plan, f"{slot.period}_{edge}") for edge in ("start", "end"))
        slot.is_configured = start is not None
        slot.kind = "pending" if start else "unused"
        slot.starts_at = timezone.make_aware(datetime.combine(slot.day.date, start)) if start else None
        slot.ends_at = timezone.make_aware(datetime.combine(slot.day.date, end)) if end else None
        slot.revision += 1
        slot.save(update_fields=["is_configured", "kind", "starts_at", "ends_at", "revision", "updated_at"])
    initialize_schedule(plan)


@transaction.atomic
def publish_plan(plan, user):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    if not plan_manager(user, plan):
        raise PermissionDenied
    if plan.published_at:
        raise ValidationError("计划已发布。")
    require_rosters(plan)
    plan.published_at = timezone.now()
    plan.status = "published"
    plan.save(update_fields=["published_at", "status", "updated_at"])
    audit(plan, user, "发布计划")
    return plan


def _save_board_settings(plan, user, *, original, enabled, show_task_details):
    if not privileged(user):
        raise PermissionDenied
    desired = ("details" if show_task_details else "summary") if enabled else "off"
    if desired == original:
        return
    # 计划定义保存和撤回发布共同持有计划行锁。
    listing = TrainingBoardPlan.objects.filter(training_plan=plan).first()
    current = ("details" if listing.show_task_details else "summary") if listing else "off"
    if current == desired:
        return
    if current != original:
        raise ValidationError("训练大屏设置已经变化，请刷新页面后重新编辑。")
    if not enabled:
        listing.delete()
        audit(plan, user, "移出训练大屏", before={"show_task_details": listing.show_task_details})
    elif listing is None:
        TrainingBoardPlan.objects.create(training_plan=plan, show_task_details=show_task_details)
        audit(plan, user, "加入训练大屏", after={"show_task_details": show_task_details})
    else:
        before = listing.show_task_details
        listing.show_task_details = show_task_details
        listing.save(update_fields=["show_task_details", "updated_at"])
        audit(plan, user, "调整大屏公开内容",
              before={"show_task_details": before}, after={"show_task_details": show_task_details})


@transaction.atomic
def save_plan_definition(form, user):
    before = {}
    previous = None
    structure_changed = False
    if form.instance.pk:
        previous = TrainingPlan.objects.select_for_update().get(pk=form.instance.pk)
        if not plan_manager(user, previous):
            raise PermissionDenied
        form.instance.is_priority = previous.is_priority
        form.instance.logs_locked = previous.logs_locked
        if previous.published_at != form.instance.published_at:
            raise ValidationError("计划发布状态已经变化，请刷新后重新提交。")
        form.clean()
        if form.errors:
            raise ValidationError("计划已经变化，请根据表单提示重新提交。")
        before = plan_snapshot(previous)
        structure_fields = ("start_date", "end_date", *TrainingPlan.TIME_FIELDS)
        structure_changed = any(getattr(previous, name) != getattr(form.instance, name) for name in structure_fields)
    else:
        if not user.has_perm("training.add_trainingplan"):
            raise PermissionDenied
        form.instance.created_by = user
    plan = form.save()
    if "is_priority" in form.changed_data:
        if not privileged(user):
            raise PermissionDenied
        desired = form.cleaned_data["is_priority"]
        if desired != plan.is_priority:
            if desired:
                old_priority = TrainingPlan.objects.select_for_update().filter(is_priority=True).first()
                if old_priority is not None:
                    require_plan_unarchived(old_priority)
                    old_priority.is_priority = False
                    old_priority.save(update_fields=["is_priority", "updated_at"])
                    audit(old_priority, user, "取消优先计划", before={"优先计划": True}, after={"优先计划": False})
                    form.replaced_priority_title = old_priority.full_title
            plan.is_priority = desired
            try:
                plan.save(update_fields=["is_priority", "updated_at"])
            except IntegrityError as exc:
                raise ValidationError("优先计划已被其他管理员修改，请重新提交。") from exc
    if previous is None:
        initialize_schedule(plan)
    elif structure_changed:
        _sync_empty_framework(plan, previous)
    audit(plan, user, "保存计划及职责", before=before, after=plan_snapshot(plan))
    if original := form.cleaned_data.get("board_original"):
        _save_board_settings(
            plan, user, original=original, enabled=form.cleaned_data["board_enabled"],
            show_task_details=form.cleaned_data["board_show_task_details"],
        )
    return plan


def validate_day(plan, values, *, previous_people=()):
    from datetime import date

    try:
        when = date.fromisoformat(values["date"])
    except (ValueError, TypeError):
        raise ValidationError("日期格式不正确。")
    if not plan.start_date <= when <= plan.end_date:
        raise ValidationError("安排日期必须位于计划范围内。")
    if not set(values["duty_coaches"]).issubset(duty_ids(plan).union(previous_people)):
        raise ValidationError("值班人员必须在本计划的值班名单内。")
    if values["duty_all"] and not (values["duty_coaches"] or duty_ids(plan)):
        raise ValidationError("本计划暂无值班人员，不能选择全体值班。")


def validate_slot(plan, values, *, publishing=False, previous_people=()):
    if (
        values["period"] not in TrainingScheduleSlot.Period.values
        or values["kind"] not in TrainingScheduleSlot.Kind.values
    ):
        raise ValidationError("时段或类型不正确。")
    if values["kind"] in {"rest", "unused"}:
        values.update(domains=[], primary_domain=None)
    domains = set(values["domains"])
    if len(domains) > 1:
        raise ValidationError("每个时段最多设置一个训练领域。")
    values["primary_domain"] = next(iter(domains), None)
    allowed = set(plan.training_cycle.skill_tree_version_links.values_list("technical_domain_id", flat=True))
    if not domains.issubset(allowed):
        raise ValidationError("只能选择周期已绑定的技术领域。")
    if values["primary_domain"] and values["primary_domain"] not in domains:
        raise ValidationError("主要领域必须包含在所选领域中。")
    coaches = set(values["coaches"])
    if not coaches.issubset(coach_ids(plan).union(previous_people)):
        raise ValidationError("负责教练必须在本计划的负责教练名单内。")
    if publishing:
        if values["kind"] == "pending":
            raise ValidationError("发布前请完成所有待排班时段。")
        if values["kind"] == "technical" and (not domains or not values["primary_domain"]):
            raise ValidationError("技术训练必须选择领域和主要领域。")
        if (
            values["kind"] in ACTIVE_KINDS
            and not values["coaches_all"]
            and not coaches
        ):
            raise ValidationError("训练或活动必须指定负责教练，或选择全体。")
        if values["kind"] in ACTIVE_KINDS and values["coaches_all"] and not coach_ids(plan):
            raise ValidationError("全体负责需要周期内至少有一名教练。")


def _sync_task(task, slot, *, approved=False, actor=None):
    from .models import TrainingAssignmentCoach

    for execution in task.executions.all():
        for coach_id in set(slot.coaches.values_list("pk", flat=True)) | set(task.coach_links.values_list("user_id", flat=True)):
            TrainingAssignmentCoach.objects.get_or_create(execution=execution, user_id=coach_id)
    previous_date = task.planned_date
    task._definition_approved = approved
    task.planned_date = slot.day.date
    task.save(update_fields=["planned_date", "updated_at"])
    # 审批入口已经校验执行锁定；仅在领域实际变化时重建，人员交接不触碰锁定领域。
    domains = set(slot.domains.values_list("pk", flat=True))
    existing = dict(task.domain_links.values_list("technical_domain_id", "role"))
    expected = {pk: "primary" if pk == slot.primary_domain_id else "related" for pk in domains}
    if existing != expected:
        task.domain_links.all().delete()
        for pk, role in expected.items():
            TrainingTaskDomain.objects.create(training_task=task, technical_domain_id=pk, role=role)
    task.coach_links.all().delete()
    for pk in slot.coaches.values_list("pk", flat=True):
        TrainingTaskCoach.objects.create(
            training_task=task, user_id=pk
        )
    now = timezone.now()
    if actor and previous_date and previous_date != slot.day.date and slot.starts_at and (
        min(slot.starts_at, slot.starts_at + (previous_date - slot.day.date)) > now
    ):
        from .participation import (
            apply_assignment_changes, assignment_changes, competitors_for_date, lock_member_executions,
        )

        plan = slot.day.training_plan
        before = competitors_for_date(plan, previous_date)
        after = competitors_for_date(plan, slot.day.date)
        lock_member_executions(plan, before ^ after, now)
        for add, ids in ((True, after - before), (False, before - after)):
            if ids:
                changes = assignment_changes(plan, ids, lambda *_: True, add=add, now=now, task_id=task.pk)
                apply_assignment_changes(plan, actor, changes, add=add, reason="调整训练日期", now=now)


def _apply_changes(plan, payload, actor=None, *, approved=False, draft_import=False):
    require_plan_unarchived(plan)
    if not plan.published_at:
        raise ValidationError("请先发布计划，再填写排班。")
    days = {obj.pk: obj for obj in plan.schedule_days.select_for_update().all()}
    slots = {
        obj.pk: obj
        for obj in TrainingScheduleSlot.objects.select_for_update()
        .filter(day__training_plan=plan)
        .select_related("day__training_plan")
    }
    time_by_date = {(slot.day.date, slot.period): (slot.starts_at, slot.ends_at) for slot in slots.values()}
    seen = set()
    for change in payload:
        key = (change["type"], change["id"])
        if key in seen:
            raise ValidationError("同一条目不能重复提交。")
        seen.add(key)
        obj = (days if change["type"] == "day" else slots).get(change["id"])
        if not obj or obj.revision != change["revision"]:
            raise ValidationError("安排已经变化，请刷新后重新提交。")
        if change["before"] != (day_snapshot(obj) if change["type"] == "day" else slot_snapshot(obj)):
            raise ValidationError("安排已经变化，请刷新后重新提交。")
        values = change["after"]
        if change["type"] == "day":
            if values["duty_all"] and values["duty_coaches"] and (not obj.duty_all or values["duty_coaches"] != change["before"]["duty_coaches"]):
                raise ValidationError("全体值班与具体名单不能同时选择。")
            if not approved and day_snapshot(obj) != values and any(slot.is_locked for slot in obj.slots.filter(is_configured=True)):
                if any(day_snapshot(obj)[field] != values[field] for field in ("date", "duty_all", "duty_coaches")):
                    raise ValidationError("当日已有锁定时段，不能修改日期或值班人员。")
            if obj.schedule_published_at and values["duty_all"]:
                if not change["before"]["duty_all"] or values["duty_coaches"] != change["before"]["duty_coaches"]:
                    values["duty_coaches"] = sorted(duty_ids(plan))
            previous_people = change["before"]["duty_coaches"] if obj.date.isoformat() == values["date"] else ()
            validate_day(plan, values, previous_people=previous_people)
            if obj.date.isoformat() != values["date"]:
                if not approved and any(task.is_locked for task in TrainingTask.objects.filter(schedule_slot__day=obj)):
                    raise ValidationError("已有任务开始执行，不能移动日期。")
        else:
            if values["coaches_all"] and values["coaches"] and (not obj.coaches_all or values["coaches"] != change["before"]["coaches"]):
                raise ValidationError("全体负责与具体名单不能同时选择。")
            if not obj.is_configured:
                raise ValidationError("该时段未设置，不能安排训练。")
            if obj.is_locked and not approved:
                raise ValidationError("时段已锁定，不能调整排班。")
            if obj.day.schedule_published_at and values["coaches_all"]:
                if not change["before"]["coaches_all"] or values["coaches"] != change["before"]["coaches"]:
                    values["coaches"] = sorted(coach_ids(plan))
            validate_slot(
                plan, values, publishing=not draft_import or bool(change.get("import_task")),
                previous_people=change["before"]["coaches"] if obj.is_locked else (),
            )
            before = slot_snapshot(obj)
            tasks = list(obj.tasks.select_for_update().exclude(status="cancelled"))
            if change.get("import_task") and tasks:
                raise ValidationError("目标时段已有任务，请重新预览导入；不能覆盖或重复导入。")
            if tasks and values["kind"] not in ACTIVE_KINDS:
                if any(task.status != "cancelled" for task in tasks):
                    raise ValidationError("请先取消该时段的现有任务，再改为休息或不安排。")
            protected = ("period", "kind", "domains", "primary_domain")
            if not approved and any(before[field] != values[field] for field in protected) and any(task.is_locked for task in tasks):
                raise ValidationError("时段已锁定，不能调整排班。")
            # 保证已有技能仍与新领域相容。
            if set(values["domains"]) != set(before["domains"]):
                for task in tasks:
                    validate_skills(task, list(task.skill_links.values_list("skill_id", flat=True)), values["domains"])
    # 时段互换先腾出唯一键，所有对象仍位于同一事务中。
    for change in payload:
        if change["type"] == "day" and days[change["id"]].date.isoformat() != change["after"]["date"]:
            from datetime import date

            TrainingScheduleDay.objects.filter(pk=change["id"]).update(
                date=date(1, 1, 1) + timedelta(days=change["id"])
            )
        if change["type"] == "slot" and slots[change["id"]].period != change["after"]["period"]:
            TrainingScheduleSlot.objects.filter(pk=change["id"]).update(period=f"tmp{change['id']}")
    for change in payload:
        values = change["after"]
        obj = (days if change["type"] == "day" else slots)[change["id"]]
        fields = (
            ("date", "duty_all", "note")
            if change["type"] == "day"
            else ("period", "kind", "primary_domain_id", "coaches_all")
        )
        for field in fields:
            value = values[field.removesuffix("_id")]
            if field == "date":
                from datetime import date
                value = date.fromisoformat(value)
            setattr(obj, field, value)
        if change["type"] == "slot" and obj.period != change["before"]["period"]:
            obj.starts_at, obj.ends_at = time_by_date[(obj.day.date, obj.period)]
        obj.has_been_filled = True
        obj.revision += 1
        obj.save()
        if change["type"] == "day":
            from datetime import date
            delta = obj.date - date.fromisoformat(change["before"]["date"])
            if delta.days:
                for slot in obj.slots.all():
                    if slot.starts_at and slot.ends_at:
                        slot.starts_at, slot.ends_at = time_by_date[(obj.date, slot.period)]
                        slot.save(update_fields=["starts_at", "ends_at", "updated_at"])
            obj.duty_coaches.set(values["duty_coaches"])
            obj.slots.update(revision=F("revision") + 1, updated_at=timezone.now())
        else:
            obj.domains.set(values["domains"])
            obj.coaches.set(values["coaches"])
    # 最终结构检查在事务内完成，避免互换时产生半完成状态。
    for day in days.values():
        periods = list(day.slots.values_list("period", flat=True))
        if len(periods) != 4 or set(periods) != set(TrainingScheduleSlot.Period.values):
            raise ValidationError("每天必须保留四个不同的时段。")
    actual_dates = set(plan.schedule_days.values_list("date", flat=True))
    expected_dates = {
        plan.start_date + timedelta(days=index) for index in range((plan.end_date - plan.start_date).days + 1)
    }
    if actual_dates != expected_dates:
        raise ValidationError("日期调整必须保持完整日期框架；对调请同时提交相关日期。")
    changed_days = {change["id"] for change in payload if change["type"] == "day" and change["before"]["date"] != change["after"]["date"]}
    for slot in TrainingScheduleSlot.objects.filter(day_id__in=changed_days).select_related("day__training_plan"):
        for task in slot.tasks.select_for_update().exclude(status="cancelled"):
            _sync_task(task, slot, approved=approved, actor=actor)
    for change in payload:
        if change["type"] == "slot":
            slot = TrainingScheduleSlot.objects.select_related("day__training_plan").get(pk=change["id"])
            for task in slot.tasks.select_for_update().exclude(status="cancelled"):
                _sync_task(task, slot, approved=approved)
            if change.get("import_task"):
                from .checklists import outline_items

                text = change["import_task"]
                title, *outline = text.splitlines()
                overview = text if len(title) > 180 else "\n".join(outline)
                save_slot_task(slot, actor, {
                    "title": title[:180], "overview": overview, "subtask_titles": outline_items(overview),
                }, _importing=True, _approved=approved)


def slot_complete(slot, *, has_plan_coaches=None):
    if not slot.is_configured or slot.kind == "pending":
        return False
    if slot.kind in {"rest", "unused"}:
        return True
    if slot.coaches_all and has_plan_coaches is None:
        has_plan_coaches = bool(coach_ids(slot.day.training_plan))
    has_coaches = bool(list(slot.coaches.all())) or (slot.coaches_all and has_plan_coaches)
    return bool(has_coaches and (
        slot.kind in {SLOT_KIND.GENERAL, SLOT_KIND.COMPREHENSIVE} or slot.primary_domain_id
    ))


def was_filled(obj):
    if obj.has_been_filled:
        return True
    if isinstance(obj, TrainingScheduleDay):
        return bool(obj.duty_all or obj.note.strip() or list(obj.duty_coaches.all()))
    return bool(obj.is_configured and obj.kind != "pending" or list(obj.domains.all()) or
                list(obj.coaches.all()) or obj.tasks.exists())


@transaction.atomic
def save_schedule(plan, user, payload, reason="", *, consultation_confirmed=False):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    if not can_compile(user, plan):
        raise PermissionDenied
    if any(item.get("import_task") for item in payload):
        raise ValidationError("Excel 任务须通过空计划导入入口保存。")
    if not plan.published_at:
        raise ValidationError("请先发布计划，再填写排班。")
    require_rosters(plan)
    if not payload:
        raise ValidationError("没有需要保存的调整。")
    initial = True
    needs_approval = False
    for item in payload:
        model = TrainingScheduleDay if item["type"] == "day" else TrainingScheduleSlot
        scope = {"training_plan": plan} if item["type"] == "day" else {"day__training_plan": plan}
        obj = model.objects.select_for_update().filter(pk=item["id"], **scope).first()
        if obj is None:
            raise PermissionDenied
        filled = was_filled(obj)
        day = obj if item["type"] == "day" else obj.day
        initial = initial and not filled
        needs_approval = needs_approval or (filled and bool(day.schedule_published_at))
        item["after"]["has_been_filled"] = True
    if needs_approval and not privileged(user):
        if not reason.strip():
            raise ValidationError("修改已填写的排班或日级信息时，请填写调整原因。")
        from .change_workflow import create_change

        return create_change(plan, user, payload, reason, consultation_confirmed=consultation_confirmed)
    _apply_changes(plan, payload, user, approved=True)
    audit(plan, user, "首次填写排班" if initial else "保存排班", after={"调整": payload}, reason=reason)


def validate_schedule_day(plan, day, slots, *, all_duty):
    if day.schedule_published_at:
        raise ValidationError("当天排班已发布。")
    if not plan.start_date <= day.date <= plan.end_date or {slot.period for slot in slots} != set(TrainingScheduleSlot.Period.values):
        raise ValidationError("当天时段框架不完整。")
    active_slots = [slot for slot in slots if slot.is_configured]
    day_values = day_snapshot(day)
    day_ended = day.date < timezone.localdate() and all(slot.is_locked for slot in active_slots)
    validate_day(plan, day_values, previous_people=day_values["duty_coaches"] if day_ended else ())
    duty_optional = bool(active_slots) and all(slot.kind in {"rest", "unused"} for slot in active_slots)
    if not duty_optional and not (day.duty_all and all_duty or day_values["duty_coaches"]):
        raise ValidationError(f"{day.date} 尚未安排值班人员。")
    for slot in active_slots:
        values = slot_snapshot(slot)
        validate_slot(plan, values, publishing=True, previous_people=values["coaches"] if slot.is_locked else ())


@transaction.atomic
def publish_schedule(plan, user, *, day_ids=None):
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    if not can_compile(user, plan):
        raise PermissionDenied
    if not plan.published_at:
        raise ValidationError("请先发布计划，再发布排班。")
    require_rosters(plan)
    days = plan.schedule_days.select_for_update()
    if day_ids is not None:
        days = days.filter(pk__in=day_ids)
    days = list(days)
    if not days or (day_ids is not None and len(days) != len(day_ids)):
        raise ValidationError("没有可发布的排班日期，或目标日期已变化。")
    if day_ids is None and len(days) != (plan.end_date - plan.start_date).days + 1:
        raise ValidationError("日期框架不完整，请先初始化排班。")
    all_coaches = coach_ids(plan)
    all_duty = duty_ids(plan)
    published_at = timezone.now()
    dates = []
    for day in days:
        slots = list(day.slots.select_for_update().prefetch_related("coaches", "domains"))
        validate_schedule_day(plan, day, slots, all_duty=all_duty)
        if day.duty_all and not day.duty_coaches.exists():
            day.duty_coaches.set(all_duty)
        for slot in slots:
            if slot.coaches_all and not slot.coaches.all():
                slot.coaches.set(all_coaches)
            for task in slot.tasks.exclude(status="cancelled"):
                _sync_task(task, slot, approved=True)
            slot.revision += 1
            slot.save(update_fields=["revision", "updated_at"])
        day.schedule_published_at = published_at
        day.revision += 1
        day.save(update_fields=["schedule_published_at", "revision", "updated_at"])
        dates.append(day.date.isoformat())
    audit(plan, user, "发布排班", after={"日期": dates})


def review_change(change, user, *, approve, note="", stage=None):
    from .change_workflow import review
    return review(change, user, approve=approve, note=note, stage=stage)


def validate_skills(task, skill_ids, domain_ids=None):
    from standards.models import Skill

    skills = list(Skill.objects.filter(pk__in=skill_ids).prefetch_related("related_domains"))
    if len(skills) != len(set(skill_ids)):
        raise ValidationError("技能不存在。")
    domains = set(
        domain_ids if domain_ids is not None else task.domain_links.values_list("technical_domain_id", flat=True)
    )
    for skill in skills:
        if skill.skill_project_id != task.skill_project.pk:
            raise ValidationError("技能必须属于计划对应项目。")
        if domains and not domains.intersection(
            {skill.primary_domain_id, *skill.related_domains.values_list("pk", flat=True)}
        ):
            raise ValidationError("技能与任务技术领域必须至少有一个交集。")


def matching_day_tasks(slot, title):
    return TrainingTask.objects.filter(
        schedule_slot__day_id=slot.day_id,
        schedule_slot__primary_domain_id=slot.primary_domain_id,
        schedule_slot__kind=slot.kind,
        title=title,
    ).exclude(status="cancelled").order_by("pk")


SHARED_TASK_FIELDS = ("overview", "requirements", "subtask_titles", "skills", "attachments", "coach_link")


def shared_task_versions(tasks):
    return [
        {
            "id": task.pk, "updated_at": task.updated_at.isoformat(),
            "slot": task.schedule_slot_id, "revision": task.schedule_slot.revision,
        }
        for task in tasks
    ]


def _task_change_requires_approval(user, task, *, is_locked):
    if task.status == "draft" or not is_locked or privileged(user):
        return False
    if task.status != "published":
        return True
    publisher_id = task.change_records.filter(action=TASK_PUBLISHED_ACTION).order_by("-pk").values_list(
        "actor_id", flat=True,
    ).first()
    return publisher_id != user.pk


def task_edit_requires_approval(user, task, *, title=None):
    if not task or not task.schedule_slot_id or privileged(user):
        return False
    if task.status == "published" and _task_change_requires_approval(user, task, is_locked=task.schedule_slot.is_locked):
        return True
    if title is not None and task.title != title:
        return False
    peers = matching_day_tasks(task.schedule_slot, task.title).exclude(pk=task.pk)
    if peers.filter(pk__lt=task.pk).exists():
        return False
    return any(
        _task_change_requires_approval(user, peer, is_locked=peer.schedule_slot.is_locked)
        for peer in peers.filter(status="published").select_related("schedule_slot")
    )


@transaction.atomic
def save_slot_task(slot, user, values, *, task=None, _importing=False, publish=False, _approved=False,
                   consultation_confirmed=False, written_files=None, _expected_shared_tasks=None):
    from pathlib import Path
    from .models import TrainingTaskAttachment
    plan = TrainingPlan.objects.select_for_update().get(pk=slot.day.training_plan_id)
    slot = TrainingScheduleSlot.objects.select_for_update().select_related("day__training_plan").get(pk=slot.pk)
    import_allowed = (
        _importing and task is None and not publish and plan.published_at and not slot.day.schedule_published_at
        and can_schedule(user, plan) and user.has_perm("training.add_trainingtask")
    )
    if not can_fill(user, slot, create=task is None) and not import_allowed:
        raise PermissionDenied
    creating = task is None
    if creating and slot.tasks.exclude(status="cancelled").exists():
        raise ValidationError("该时段已有任务，请编辑已有任务。")
    snapshot = slot_snapshot(slot)
    validate_slot(
        plan, snapshot, publishing=True,
        previous_people=snapshot["coaches"] if slot.is_locked and not creating and not publish else (),
    )
    if creating or publish:
        require_rosters(plan)
    if task:
        task = TrainingTask.objects.select_for_update().get(pk=task.pk, schedule_slot=slot)
        if task.status == "cancelled":
            raise ValidationError("已取消任务不可编辑，请新增任务。")
        if values.get("replace_attachments"):
            # 填报也锁定执行记录，避免覆盖时并发提交旧子任务清单。
            list(task.executions.select_for_update().order_by("pk").values_list("pk", flat=True))
    else:
        task = TrainingTask(training_plan=plan, schedule_slot=slot, planned_date=slot.day.date, created_by=user)
    from .checklists import update_subtasks, validate_subtask_change

    peers = matching_day_tasks(slot, values.get("title", task.title)).exclude(pk=task.pk)
    source = peers.first()
    joining = creating or task.title != values.get("title", task.title)
    if source and (joining or source.pk < task.pk):
        existing_titles = [item["title"] for item in task.subtasks]
        if not creating and joining and not values.get("confirm_shared_content") and (
            task.overview != source.overview or task.requirements != source.requirements
            or task.coach_link != source.coach_link
            or existing_titles != [item["title"] for item in source.subtasks]
            or set(task.skill_links.values_list("skill_id", flat=True)) != set(source.skill_links.values_list("skill_id", flat=True))
            or task.attachments.exists()
        ):
            raise ValidationError("同名任务的详细内容存在差异，请先核对后再合并。")
        values = {key: value for key, value in values.items() if key not in SHARED_TASK_FIELDS}
        values.pop("replace_attachments", None)
        values.update(
            overview=source.overview, requirements=source.requirements, coach_link=source.coach_link,
            subtask_titles=[item["title"] for item in source.subtasks],
            skills=list(source.skill_links.order_by("order", "pk").values_list("skill_id", flat=True)),
        )
    titles = values.get("subtask_titles")
    shared_peers = list(peers.select_related("schedule_slot__day__training_plan")) if source and not joining and source.pk > task.pk else []
    if shared_peers and any(key in values for key in SHARED_TASK_FIELDS):
        if any(not can_fill(user, peer.schedule_slot) for peer in shared_peers):
            raise PermissionDenied
        for peer in shared_peers:
            list(peer.executions.select_for_update().order_by("pk").values_list("pk", flat=True))
    else:
        shared_peers = []
    if _expected_shared_tasks is not None and shared_task_versions(shared_peers) != _expected_shared_tasks:
        raise ValidationError("关联时段的任务或排班已经变化，请重新申请。")
    if titles is not None:
        for peer in shared_peers:
            validate_subtask_change(peer, titles)
    direct = _approved or privileged(user)
    slot_locked = slot.is_locked
    task_review = not direct and _task_change_requires_approval(user, task, is_locked=slot_locked)
    shared_review = not direct and any(
        _task_change_requires_approval(user, peer, is_locked=peer.schedule_slot.is_locked) for peer in shared_peers
    )
    if task_review or shared_review:
        from .change_workflow import request_task_change
        if titles is not None:
            validate_subtask_change(task, titles)
        return request_task_change(
            plan, slot, task if task.pk else None, user, values, publish,
            consultation_confirmed=consultation_confirmed, shared_tasks=shared_peers, written_files=written_files,
        )
    _approved = direct or task.status == "draft" or slot_locked
    task._definition_approved = _approved
    before = task_snapshot(task) if task.pk else {}
    if titles is not None:
        update_subtasks(task, titles)
    for field in ("title", "overview", "requirements", "coach_link", "estimated_minutes", "priority", "order"):
        if field in values:
            setattr(task, field, values[field])
    task.full_clean(exclude=["selected_competitors"])
    task.save()
    _sync_task(task, slot, approved=_approved)
    _set_skills(task, values.get("skills", before.get("skills", [])))
    for peer in shared_peers:
        previous = task_snapshot(peer)
        peer.overview, peer.requirements = task.overview, task.requirements
        peer.coach_link = task.coach_link
        if titles is not None:
            update_subtasks(peer, titles)
        peer._definition_approved = True
        peer.save(update_fields=["overview", "requirements", "coach_link", "subtasks", "updated_at"])
        _set_skills(peer, values.get("skills", before.get("skills", [])))
        audit(plan, user, "同步同日任务内容", task=peer, before=previous, after=task_snapshot(peer))
    if publish and task.status == "draft":
        publish_slot_task(task, user, _approved=_approved)
        task.refresh_from_db()
    audit(plan, user, "保存任务", task=task, before=before, after=task_snapshot(task), reason=values.get("reason", ""))
    attachments = [TrainingTaskAttachment(training_task=task, file=file, uploaded_by=user, original_filename=Path(file.name).name) for file in values.get("attachments", [])]
    if attachments and not user.has_perm("training.add_trainingtaskattachment"):
        raise PermissionDenied
    if values.get("replace_attachments") and task.attachments.exists():
        previous_files = list(task.attachments.values_list("original_filename", flat=True))
        task.attachments.all().delete()
        audit(plan, user, "替换任务附件", task=task, before={"附件": previous_files})
    for attachment in attachments:
        attachment.full_clean()
    for attachment in attachments:
        attachment.file.seek(0)
        attachment.save()
        if written_files is not None:
            written_files.append((attachment.file.storage, attachment.file.name))
        audit(plan, user, "添加任务附件", task=task, after={"附件": attachment.pk, "文件名": attachment.original_filename})
    return task


def _set_skills(task, skill_ids):
    skill_ids = list(dict.fromkeys(skill_ids))
    validate_skills(task, skill_ids)
    task.skill_links.all().delete()
    for index, pk in enumerate(skill_ids):
        TrainingTaskSkill.objects.create(
            training_task=task, skill_id=pk, role="primary" if index == 0 else "related", order=index
        )


@transaction.atomic
def set_task_skills(task, user, skill_ids, *, reason="", consultation_confirmed=False):
    plan = TrainingPlan.objects.select_for_update().get(pk=task.training_plan_id)
    task = TrainingTask.objects.select_for_update(of=("self",)).select_related("schedule_slot__day__training_plan").get(pk=task.pk)
    allowed = (
        can_fill(user, task.schedule_slot, skills_only=True)
        if task.schedule_slot_id
        else task_manager(user, plan) and user.has_perm("training.change_trainingtask")
    )
    if not allowed:
        raise PermissionDenied
    if task.schedule_slot_id and matching_day_tasks(task.schedule_slot, task.title).exclude(pk=task.pk).exists():
        return save_slot_task(
            task.schedule_slot, user, {"skills": skill_ids, "reason": reason}, task=task,
            consultation_confirmed=consultation_confirmed,
        )
    slot_locked = bool(task.schedule_slot_id and task.schedule_slot.is_locked)
    if _task_change_requires_approval(user, task, is_locked=slot_locked):
        from .change_workflow import request_task_change
        return request_task_change(
            plan, task.schedule_slot, task, user, {"skills": skill_ids, "reason": reason}, False,
            consultation_confirmed=consultation_confirmed,
        )
    task._definition_approved = task.status == "draft" or privileged(user) or slot_locked
    before = task_snapshot(task)
    _set_skills(task, skill_ids)
    task.save(update_fields=["updated_at"])
    audit(plan, user, "修正技能关联", task=task, before=before, after=task_snapshot(task), reason=reason)


@transaction.atomic
def assign_competitors(task, user, *, selected=None, _publishing=False, reason="", _importing=False, _approved=False,
                       consultation_confirmed=False):
    from .models import TrainingAssignmentCoach
    plan = TrainingPlan.objects.select_for_update().get(pk=task.training_plan_id)
    task = TrainingTask.objects.select_for_update(of=("self",)).select_related("schedule_slot__day__training_plan").get(pk=task.pk)
    import_allowed = _importing and task.schedule_slot_id and bool(plan.published_at and task.schedule_slot.day.schedule_published_at) and can_schedule(user, plan) and not task.schedule_slot.is_locked and (privileged(user) or any(coach.pk == user.pk for coach in task.schedule_slot.coaches.all()) or task.schedule_slot.coaches_all)
    if not task.schedule_slot_id or (not can_fill(user, task.schedule_slot, allow_student=_publishing) and not import_allowed):
        raise PermissionDenied
    _approved = _approved or privileged(user)
    if task.schedule_slot.is_locked and not _approved:
        from .change_workflow import request_task_change
        return request_task_change(
            plan, task.schedule_slot, task, user,
            {"assign_all": selected is None, "competitors": list(selected or []), "reason": reason}, False,
            consultation_confirmed=consultation_confirmed,
        )
    task._definition_approved = _approved
    if task.status != "published" and not (_publishing and task.status == "draft"):
        raise ValidationError("只有已发布任务可以调整选手分配。")
    members = set(plan.participants.filter(is_active=True).values_list("user_id", flat=True))
    if _publishing:
        from .participation import competitors_for_date

        members |= competitors_for_date(plan, task.schedule_slot.day.date)
    if _publishing and not task.assign_all:
        members |= set(plan.participants.filter(user_id__in=task.selected_competitors.values("pk")).values_list("user_id", flat=True))
    desired = members if selected is None else set(selected)
    if not desired.issubset(members | set(task.executions.values_list("user_id", flat=True))):
        raise ValidationError("只能分配本计划参与中的选手。")
    if not desired:
        raise ValidationError("发布或分配任务时请至少选择一名选手。")
    before = assignment_snapshot(task)
    for execution in task.executions.select_for_update():
        if execution.user_id not in desired and execution.status != "cancelled" and execution.revoked_at is None:
            if execution.started_at or execution.status != "assigned" or execution.progress_records.exists():
                raise ValidationError("已经开始的执行不能移出。")
            if not reason.strip() and not privileged(user):
                raise ValidationError("撤销分配必须填写原因。")
            execution.revoked_at, execution.revoked_by, execution.revoke_reason = timezone.now(), user, reason
            execution.save(update_fields=["revoked_at", "revoked_by", "revoke_reason", "updated_at"])
    for pk in desired:
        execution, created = TaskExecution.objects.get_or_create(training_task=task, user_id=pk)
        if not created and (execution.status == "cancelled" or execution.revoked_at) and not execution.started_at:
            execution.status = "assigned"
            execution.revoked_at, execution.revoked_by, execution.revoke_reason = None, None, ""
            execution.revoked_by_roster = False
            execution.save(update_fields=["status", "revoked_at", "revoked_by", "revoke_reason", "revoked_by_roster", "updated_at"])
        for coach_id in task.schedule_slot.coaches.values_list("pk", flat=True):
            TrainingAssignmentCoach.objects.get_or_create(execution=execution, user_id=coach_id)
    task.selected_competitors.set(task.executions.filter(revoked_at__isnull=True).exclude(status="cancelled").values_list("user_id", flat=True))
    task.save(update_fields=["updated_at"])
    audit(
        plan,
        user,
        "调整选手分配",
        task=task,
        before={"执行": before},
        after={"执行": assignment_snapshot(task)},
        reason=reason,
    )


def assignment_snapshot(task):
    return [{"user_id": entry.user_id, "status": entry.status, "revoked_at": entry.revoked_at.isoformat() if entry.revoked_at else None, "revoke_reason": entry.revoke_reason} for entry in task.executions.order_by("user_id")]


@transaction.atomic
def publish_slot_task(task, user, *, _approved=False):
    from .participation import competitors_for_date

    plan = TrainingPlan.objects.select_for_update().get(pk=task.training_plan_id)
    task = TrainingTask.objects.select_for_update(of=("self",)).select_related("schedule_slot__day__training_plan").get(pk=task.pk)
    if not task.schedule_slot_id or not can_fill(user, task.schedule_slot):
        raise PermissionDenied
    _approved = _approved or task.status == "draft"
    if task.schedule_slot.is_locked and not _approved:
        from .change_workflow import request_task_change
        return request_task_change(plan, task.schedule_slot, task, user, {}, True)
    task._definition_approved = _approved
    if task.status == "published":
        return task
    if task.status != "draft":
        raise ValidationError("只能发布草稿任务。")
    validate_slot(plan, slot_snapshot(task.schedule_slot), publishing=True)
    selected = competitors_for_date(plan, task.schedule_slot.day.date)
    if task.executions.exists():
        # 撤回后的任务继续使用已确认名单和成员管理已生效的调整。
        selected &= set(task.selected_competitors.values_list("pk", flat=True))
    else:
        task.assign_all = True
    if not selected:
        raise ValidationError("该训练日期没有可分配的参与选手。")
    assign_competitors(
        task,
        user,
        selected=selected,
        _publishing=True,
        _approved=_approved,
    )
    task.status = "published"
    task.save(update_fields=["status", "assign_all", "updated_at"])
    audit(plan, user, TASK_PUBLISHED_ACTION, task=task)
    return task


@transaction.atomic
def cancel_task(task, user, reason, *, _approved=False):
    plan = TrainingPlan.objects.select_for_update().get(pk=task.training_plan_id)
    task = TrainingTask.objects.select_for_update(of=("self",)).select_related("schedule_slot__day__training_plan").get(pk=task.pk)
    if not task.schedule_slot_id or not can_fill(user, task.schedule_slot, allow_student=False):
        raise PermissionDenied
    if not reason.strip():
        raise ValidationError("取消任务需要填写原因。")
    if task.status == "published":
        raise ValidationError("请先由超级管理员撤回任务发布，再清空任务。")
    from .entry_operations import has_execution_facts
    if has_execution_facts(TrainingTask.objects.filter(pk=task.pk)):
        raise ValidationError("任务已有执行或进度事实，不能清空。")
    task._definition_approved = _approved
    if task.status == "cancelled":
        raise ValidationError("任务已经取消。")
    before = task_snapshot(task)
    task.status = "cancelled"
    task.cancelled_at, task.cancelled_by, task.cancel_reason = timezone.now(), user, reason
    task.save(update_fields=["status", "cancelled_at", "cancelled_by", "cancel_reason", "updated_at"])
    for execution in task.executions.select_for_update(of=("self",)).filter(status="assigned", started_at__isnull=True, progress_records__isnull=True):
        execution.revoked_at, execution.revoked_by, execution.revoke_reason = timezone.now(), user, reason
        execution.save(update_fields=["revoked_at", "revoked_by", "revoke_reason", "updated_at"])
    audit(plan, user, "取消任务", task=task, before=before, after=task_snapshot(task), reason=reason)


@transaction.atomic
def attach_legacy_task(task, slot, user):
    plan = TrainingPlan.objects.select_for_update().get(pk=task.training_plan_id)
    if not task_manager(user, plan) or not user.has_perm("training.change_trainingtask"):
        raise PermissionDenied
    task = TrainingTask.objects.select_for_update().get(pk=task.pk)
    slot = TrainingScheduleSlot.objects.select_for_update().select_related("day__training_plan").get(pk=slot.pk)
    if task.schedule_slot_id or task.is_locked or slot.is_locked or slot.day.training_plan_id != plan.pk:
        raise ValidationError("只能整理本计划尚未开始且未分时段的历史任务。")
    if slot.kind not in ACTIVE_KINDS:
        raise ValidationError("请选择已发布的训练或活动时段。")
    if task.status != "cancelled" and slot.tasks.exclude(status="cancelled").exists():
        raise ValidationError("该时段已有任务，请选择空时段。")
    validate_skills(
        task, list(task.skill_links.values_list("skill_id", flat=True)), slot.domains.values_list("pk", flat=True)
    )
    task.schedule_slot = slot
    task.planned_date = slot.day.date
    task.assign_all = False
    task.save()
    task.selected_competitors.set(task.executions.exclude(status="cancelled").values_list("user_id", flat=True))
    _sync_task(task, slot)
    audit(plan, user, "整理历史任务", task=task, after={"时段": str(slot)})
