"""训练计划三类人员名单及其事务写入。"""

from django import forms
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.services.user_management import normalize_ids
from accounts.services.users import get_user_display_name, require_distinguishable_users
from core.utils.forms import StyledFormMixin

from .models import (
    TrainingCycle, TrainingCycleMember, TrainingPlan, TrainingPlanDomainCoach, TrainingPlanDutyOrder,
    TrainingPlanParticipant,
)
from .plan_people import PlanStaffSelect, eligible_staff
from .scheduling import audit, check_roster_removal, plan_manager, visible_plans

ROSTER_LABELS = {"responsible_coaches": "负责教练", "duty_personnel": "值班人员"}
DOMAIN_COACH_ACTION = "维护领域默认教练"
STUDENT_COMPILER_ACTION = "维护选手编排人"

SALT = "training.plan-members.v2"
User = get_user_model()


class PlanMemberActionForm(StyledFormMixin, forms.Form):
    operation = forms.ChoiceField(
        label="操作", choices=[("", "请选择操作"), ("add", "添加计划成员")],
        widget=forms.Select(attrs={"data-bulk-operation": ""}),
    )


class PlanRosterForm(StyledFormMixin, forms.Form):
    def __init__(self, *args, plan, role, **kwargs):
        super().__init__(*args, **kwargs)
        widget = PlanStaffSelect()
        widget.plan_id = plan.pk
        members = list(getattr(plan, role).all())
        self.fields[role] = forms.ModelMultipleChoiceField(
            label=ROSTER_LABELS[role], queryset=User.objects.all(), required=False,
            widget=widget, initial=members,
        )
        field = self[role]
        ids = [str(pk) for pk in (field.value() or []) if str(pk).isdecimal()]
        widget.selected = [
            {"id": user.pk, "label": get_user_display_name(user)}
            for user in User.objects.filter(pk__in=ids).order_by("last_name", "first_name", "pk")
        ]


@transaction.atomic
def save_roster(actor, plan, role, selected):
    if role not in ROSTER_LABELS:
        raise PermissionDenied
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    actor = require_manager(actor, plan)
    roster = getattr(plan, role)
    before = set(roster.values_list("pk", flat=True))
    added = selected - before
    if set(eligible_staff(role, plan).filter(pk__in=added).values_list("pk", flat=True)) != added:
        raise ValidationError("新指定的人员必须账号有效且符合该职责的候选条件。")
    if added:
        visible = User.objects.filter(pk__in=eligible_staff(role, plan).values("pk") | roster.values("pk"))
        require_distinguishable_users(visible, added)
    check_roster_removal(plan, role, before - selected)
    label = ROSTER_LABELS[role]
    if plan.published_at and before and not selected:
        raise ValidationError(f"已发布计划至少保留一名{label}。")
    if selected != before:
        roster.set(selected)
        if role == "responsible_coaches":
            plan.domain_coaches.filter(coach_id__in=before - selected).delete()
        if role == "duty_personnel":
            TrainingPlanDutyOrder.objects.filter(training_plan=plan, user_id__in=before - selected).delete()
            max_order = max(TrainingPlanDutyOrder.objects.filter(training_plan=plan).values_list("order", flat=True), default=0)
            TrainingPlanDutyOrder.objects.bulk_create([
                TrainingPlanDutyOrder(training_plan=plan, user_id=user_id, order=max_order + index)
                for index, user_id in enumerate(sorted(added), 1)
            ], ignore_conflicts=True)
        TrainingPlan.objects.filter(pk=plan.pk).update(updated_at=timezone.now())
        audit(plan, actor, f"维护{label}", before={label: sorted(before)}, after={label: sorted(selected)})


@transaction.atomic
def change_coaches(*, actor, plan, ids, operation):
    ids = normalize_ids(ids)
    list(User.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    TrainingCycle.objects.select_for_update().get(pk=plan.training_cycle_id)
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    require_manager(actor, plan)
    current = set(plan.responsible_coaches.values_list("pk", flat=True))
    selected = set(ids)
    if operation == "add":
        if current & selected or set(eligible_staff("responsible_coaches", plan).filter(
            pk__in=selected
        ).values_list("pk", flat=True)) != selected:
            raise ValidationError("所选教练已加入或不再符合候选条件，请重新选择。")
        updated = current | selected
    elif operation == "remove" and len(selected) == 1 and selected <= current:
        updated = current - selected
    else:
        raise ValidationError("所选教练不在计划名单中，请重新选择。")
    save_roster(actor, plan, "responsible_coaches", updated)


def ordered_duty(plan):
    from django.db.models import IntegerField, OuterRef, Subquery, Value
    from django.db.models.functions import Coalesce

    orders = TrainingPlanDutyOrder.objects.filter(training_plan=plan, user_id=OuterRef("pk"))
    return plan.duty_personnel.annotate(
        duty_order=Coalesce(Subquery(orders.values("order")[:1]), Value(0), output_field=IntegerField())
    ).order_by("duty_order", "last_name", "first_name", "pk")


@transaction.atomic
def change_duty(*, actor, plan, operation, orders):
    ids = normalize_ids(orders)
    try:
        values = {int(pk): int(value) for pk, value in orders.items()}
    except (TypeError, ValueError) as exc:
        raise ValidationError("排序号必须是非负整数。") from exc
    if any(value < 0 or value > 2147483647 for value in values.values()):
        raise ValidationError("排序号必须是非负整数。")
    list(User.objects.select_for_update().filter(pk__in=ids).order_by("pk"))
    TrainingCycle.objects.select_for_update().get(pk=plan.training_cycle_id)
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    require_manager(actor, plan)
    current = set(plan.duty_personnel.values_list("pk", flat=True))
    selected = set(ids)
    before = list(TrainingPlanDutyOrder.objects.filter(training_plan=plan).order_by("user_id").values_list("user_id", "order"))
    if operation == "add":
        eligible = set(eligible_staff("duty_personnel", plan).filter(pk__in=ids).values_list("pk", flat=True))
        if selected & current or selected != eligible:
            raise ValidationError("所选值班人员已加入或不再符合候选条件，请重新选择。")
        save_roster(actor, plan, "duty_personnel", current | selected)
    elif operation == "remove" and len(selected) == 1 and selected <= current:
        save_roster(actor, plan, "duty_personnel", current - selected)
        TrainingPlanDutyOrder.objects.filter(training_plan=plan, user_id__in=ids).delete()
        after = list(TrainingPlanDutyOrder.objects.filter(training_plan=plan).order_by("user_id").values_list("user_id", "order"))
        if before != after:
            audit(plan, actor, "调整值班顺序", before={"值班顺序": before}, after={"值班顺序": after})
        return
    elif operation != "order" or selected != current:
        raise ValidationError("值班名单已变化，请刷新后重新操作。")
    for pk, order in values.items():
        TrainingPlanDutyOrder.objects.update_or_create(training_plan=plan, user_id=pk, defaults={"order": order})
    after = list(TrainingPlanDutyOrder.objects.filter(training_plan=plan).order_by("user_id").values_list("user_id", "order"))
    if before != after:
        TrainingPlan.objects.filter(pk=plan.pk).update(updated_at=timezone.now())
        audit(plan, actor, "调整值班顺序", before={"值班顺序": before}, after={"值班顺序": after})


def can_manage_members(actor, plan):
    return actor.is_active and plan_manager(actor, plan) and visible_plans(actor).filter(pk=plan.pk).exists()


def require_manager(actor, plan):
    actor = User.objects.get(pk=actor.pk)
    if not can_manage_members(actor, plan):
        raise PermissionDenied
    return actor


def student_compiler_candidates(plan):
    return User.objects.filter(
        is_active=True, training_plan_participations__training_plan=plan,
        training_plan_participations__is_active=True,
    ).filter(Q(profile__leave_date__isnull=True) | Q(profile__leave_date__gt=timezone.localdate()))


@transaction.atomic
def save_student_compiler(actor, plan, selected, expected):
    if selected is not None:
        list(User.objects.select_for_update(no_key=True).filter(pk=selected))
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    actor = require_manager(actor, plan)
    if plan.student_compiler_id != expected:
        raise ValidationError("选手编排人已变化，请核对后重新保存。")
    if selected == expected:
        return
    if selected is not None:
        eligible = student_compiler_candidates(plan)
        candidate = eligible.filter(pk=selected).first()
        if not candidate or not candidate.has_perms(("training.view_trainingplan", "training.view_trainingtask")):
            raise ValidationError("请选择本计划中具备计划和任务查看权限的有效参与选手。")
        require_distinguishable_users(eligible, [selected])
    plan.student_compiler_id = selected
    plan.save(update_fields=["student_compiler", "updated_at"])
    audit(plan, actor, STUDENT_COMPILER_ACTION, before={"选手编排人": expected}, after={"选手编排人": selected})


def eligible_domain_coaches(plan):
    return eligible_staff("responsible_coaches", plan).filter(
        pk__in=plan.responsible_coaches.values("pk"),
    ).order_by("last_name", "first_name", "pk")


def domain_coach_defaults(plan):
    defaults = {}
    assignments = plan.domain_coaches.filter(
        cycle_domain__training_cycle_id=plan.training_cycle_id,
        coach_id__in=eligible_domain_coaches(plan).values("pk"),
    ).order_by("coach_id")
    for domain_id, coach_id in assignments.values_list("cycle_domain__technical_domain_id", "coach_id"):
        defaults.setdefault(str(domain_id), []).append(str(coach_id))
    return defaults


@transaction.atomic
def save_domain_coaches(actor, plan, link_id, selected, expected):
    TrainingCycle.objects.select_for_update().get(pk=plan.training_cycle_id)
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    actor = require_manager(actor, plan)
    link = plan.training_cycle.skill_tree_version_links.filter(pk=link_id).first()
    if link is None:
        raise ValidationError("该领域不在计划所属训练周期内。")
    assignments = plan.domain_coaches.filter(cycle_domain=link)
    current = set(assignments.values_list("coach_id", flat=True))
    if current != expected:
        raise ValidationError("该领域的默认教练已被修改，请核对后重新保存。")
    eligible = eligible_domain_coaches(plan)
    if selected != set(eligible.filter(pk__in=selected).values_list("pk", flat=True)):
        raise ValidationError("请选择本计划负责教练名单中的有效教练。")
    if selected == current:
        return
    require_distinguishable_users(eligible, selected - current)
    assignments.filter(coach_id__in=current - selected).delete()
    TrainingPlanDomainCoach.objects.bulk_create([
        TrainingPlanDomainCoach(training_plan=plan, cycle_domain=link, coach_id=pk)
        for pk in sorted(selected - current)
    ])
    audit(plan, actor, DOMAIN_COACH_ACTION,
          before={"primary_domain": link.technical_domain_id, "coaches": sorted(current)},
          after={"primary_domain": link.technical_domain_id, "coaches": sorted(selected)})


def candidates(plan):
    return User.objects.filter(
        is_active=True, training_cycle_memberships__training_cycle_id=plan.training_cycle_id,
        training_cycle_memberships__role=TrainingCycleMember.Role.COMPETITOR,
    ).filter(Q(profile__leave_date__isnull=True) | Q(profile__leave_date__gt=timezone.localdate())).exclude(
        training_plan_participations__in=plan.participants.filter(is_active=True)
    )


def _state(plan, ids, operation):
    from .participation import assignment_changes, assignment_tasks
    from .participation_ranges import date_adjustments, roster_decision

    users = list(User.objects.filter(pk__in=ids).select_related("profile").order_by("pk"))
    participants = list(plan.participants.filter(user_id__in=ids).order_by("user_id"))
    if len(users) != len(ids):
        raise ValidationError("部分用户已不存在，请重新选择。")
    if operation == "add":
        if set(candidates(plan).filter(pk__in=ids).values_list("pk", flat=True)) != set(ids):
            raise ValidationError("仅可添加所属周期中账号有效且尚未参与本计划的选手。")
        eligible = User.objects.filter(training_cycle_memberships__training_cycle_id=plan.training_cycle_id,
                                       training_cycle_memberships__role=TrainingCycleMember.Role.COMPETITOR)
        require_distinguishable_users(eligible, ids)
    elif operation == "remove":
        if len(ids) != 1 or len(participants) != 1 or not participants[0].is_active:
            raise ValidationError("成员已退出或不属于本计划，请重新选择。")
    else:
        raise ValidationError("成员操作无效。")
    now = timezone.now()
    leaving = {user.pk: getattr(getattr(user, "profile", None), "leave_date", None) for user in users}
    task_dates = list(assignment_tasks(plan).filter(schedule_slot__starts_at__gt=now)
                      .order_by("schedule_slot__day__date").values_list("schedule_slot__day__date", flat=True).distinct())
    decisions, _ = date_adjustments(plan, task_dates)
    changes = assignment_changes(plan, set(ids), lambda user_id, day: (
        roster_decision(decisions.get(day, {}), user_id) is None
        and (operation == "remove" or not leaving[user_id] or day < leaving[user_id])
    ), add=operation == "add", now=now)
    state = {
        "date": timezone.localdate(now).isoformat(),
        "plan": [plan.training_cycle_id, plan.title],
        "users": [[u.pk, u.last_name, u.first_name, u.is_active, str(leaving[u.pk])] for u in users],
        "participants": [[p.pk, p.user_id, p.is_active, p.updated_at.isoformat()] for p in participants],
        "tasks": [[task.pk, user_id, task.updated_at.isoformat()] for task, user_id, _ in changes],
    }
    return users, state, changes


def preview_members(*, actor, plan, ids, operation, return_query=""):
    plan = TrainingPlan.objects.get(pk=plan.pk)
    require_manager(actor, plan)
    ids = normalize_ids(ids)
    users, state, changes = _state(plan, ids, operation)
    token = signing.dumps({
        "actor": actor.pk, "plan": plan.pk, "ids": ids, "operation": operation,
        "state": state, "return_query": return_query,
    }, salt=SALT, compress=True)
    return {
        "token": token, "operation": operation, "return_query": return_query,
        "task_count": len({task.pk for task, _, _ in changes}),
        "rows": [{"name": get_user_display_name(user)} for user in users],
    }


@transaction.atomic
def confirm_members(*, actor, plan, token):
    from .participation import apply_assignment_changes, lock_member_executions

    try:
        data = signing.loads(token, salt=SALT, max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError("操作已过期或无效，请返回列表重新预览。") from exc
    if data["actor"] != actor.pk or data["plan"] != plan.pk:
        raise ValidationError("操作名单与当前页面不符，请重新预览。")
    # 与周期成员维护保持用户、周期的锁顺序，再锁计划串行化成员变更。
    list(User.objects.select_for_update(no_key=True).filter(pk__in=data["ids"]).order_by("pk"))
    TrainingCycle.objects.select_for_update().get(pk=plan.training_cycle_id)
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    actor = require_manager(actor, plan)
    now = timezone.now()
    lock_member_executions(plan, data["ids"], now)
    _users, state, changes = _state(plan, data["ids"], data["operation"])
    if state != data["state"]:
        raise ValidationError("计划或所选成员状态已变化，请返回列表重新预览。")
    before = {"参与选手": sorted(plan.participants.filter(is_active=True).values_list("user_id", flat=True))}
    for user_id in data["ids"]:
        if data["operation"] == "add":
            participant, created = TrainingPlanParticipant.objects.get_or_create(training_plan=plan, user_id=user_id)
            if not created:
                participant.is_active = True
                participant.save(update_fields=["is_active", "updated_at"])
        else:
            participant = plan.participants.get(user_id=user_id)
            participant.is_active = False
            participant.save(update_fields=["is_active", "updated_at"])
            if plan.student_compiler_id == user_id:
                plan.student_compiler_id = None
                plan.save(update_fields=["student_compiler", "updated_at"])
                audit(plan, actor, STUDENT_COMPILER_ACTION, before={"选手编排人": user_id}, after={"选手编排人": None})
    after = {"参与选手": sorted(plan.participants.filter(is_active=True).values_list("user_id", flat=True))}
    apply_assignment_changes(plan, actor, changes, add=data["operation"] == "add",
                             reason="添加计划成员" if data["operation"] == "add" else "退出计划成员", now=now)
    audit(plan, actor, "添加计划成员" if data["operation"] == "add" else "退出计划成员", before=before, after=after)
    return data["return_query"]
