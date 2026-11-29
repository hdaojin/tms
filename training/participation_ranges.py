"""按计划日期更正所选选手的参与状态及任务分配。"""

import hashlib
import json
from collections import defaultdict
from datetime import date, timedelta

from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.services.user_management import normalize_ids
from accounts.services.users import annotate_identity_labels, get_user_display_name

from .models import TaskExecution, TrainingChangeRecord, TrainingCycle, TrainingCycleMember, TrainingLog, TrainingPlan
from .plan_members import require_manager
from .scheduling import audit

ACTION = "按日期调整参与选手"
SALT = "training.participation-roster"


def adjustment_history(plan):
    return plan.change_records.filter(action=ACTION)


def _covering(records, start, end):
    return records.filter(after__start__lte=end.isoformat(), after__end__gte=start.isoformat()).order_by("pk")


def current_dated_plan_ids(plans, user):
    today = timezone.localdate()
    eligible = plans.filter(
        Q(participants__user__profile__leave_date__isnull=True) | Q(participants__user__profile__leave_date__gt=today),
        start_date__lte=today, end_date__gte=today, participants__user=user, participants__is_active=False,
    )
    records = _covering(TrainingChangeRecord.objects.filter(
        action=ACTION, training_plan_id__in=eligible.order_by().values("pk"),
    ), today, today)
    decisions = {}
    for plan_id, decision in records.values_list("training_plan_id", "after"):
        if decision.get("replace"):
            decisions[plan_id] = user.pk in decision["user_ids"]
        elif user.pk in decision["user_ids"]:
            decisions[plan_id] = decision["participates"]
    return [plan_id for plan_id, participates in decisions.items() if participates]


def date_adjustments(plan, dates):
    """按确认顺序重放区间。None 键表示完整名单中未列出的人员都不参加。"""
    dates = set(dates)
    if not dates:
        return {}, {}
    decisions = defaultdict(dict)
    additions = defaultdict(set)
    records = _covering(adjustment_history(plan), min(dates), max(dates)).values_list("after", flat=True)
    for record in records:
        start, end = date.fromisoformat(record["start"]), date.fromisoformat(record["end"])
        ids = record["user_ids"]
        for day, pk in record.get("retained_submissions", ()):
            retained_day = date.fromisoformat(day)
            if retained_day in dates:
                additions[retained_day].add(pk)
        for day in dates:
            if start <= day <= end:
                if record.get("replace"):
                    decisions[day] = {None: False, **dict.fromkeys(ids, True)}
                    additions[day].update(ids)
                    continue
                participates = record["participates"]
                decisions[day].update(dict.fromkeys(ids, participates))
                if participates:
                    additions[day].update(ids)
    return decisions, additions


def adjusted_roster(roster, decisions):
    if None in decisions:
        return {pk for pk, participates in decisions.items() if participates}
    return (roster - decisions.keys()) | {pk for pk, participates in decisions.items() if participates}


def roster_decision(decisions, user_id, default=None):
    return decisions.get(user_id, decisions.get(None, default))


def _task_impact(tasks, ids, selected):
    from .participation import assignment_states
    impacts = defaultdict(list)
    conflicts = defaultdict(list)
    changes = []
    for task, existing, protected in assignment_states(tasks, ids):
        day = task.schedule_slot.day.date
        for pk in ids:
            add = pk in selected
            entry = existing.get(pk)
            active = entry and not entry.revoked_at and entry.status != TaskExecution.Status.CANCELLED
            if bool(active) == add:
                continue
            if entry and entry.pk in protected:
                conflicts[day, pk].append(f"「{task.title}」已有执行记录")
                continue
            impacts[day, pk].append({
                "id": task.pk, "title": task.title, "period": task.schedule_slot.get_period_display(),
                "version": task.updated_at.isoformat(), "execution": entry.pk if entry else None,
            })
            changes.append((add, (task, pk, entry)))
    return impacts, conflicts, changes


def _log_impact(plan, start, end, ids):
    from .log_exemptions import exempt_users, exemption_history, exemption_rules
    from .selectors import training_log_stat_slots

    if not plan.published_at or not plan.schedule_published_at:
        return set(), {}, set()
    days = set(training_log_stat_slots(plan, start, end).values_list("day__date", flat=True))
    exemptions = exempt_users(exemption_rules(exemption_history(plan)), days)
    submitted = set(TrainingLog.objects.filter(
        training_cycle=plan.training_cycle, training_date__in=days, author_id__in=ids,
    ).values_list("training_date", "author_id"))
    return days, exemptions, submitted


def range_rosters(plan, start, end):
    from .participation import apply_departures
    from .selectors import _daily_competitors

    if not plan.start_date <= start <= end <= plan.end_date:
        raise ValidationError("开始和结束日期须在计划范围内，且结束日期不能早于开始日期。")
    dates = [start + timedelta(days=offset) for offset in range((end - start).days + 1)]
    today = timezone.localdate()
    rosters = _daily_competitors(plan, [day for day in dates if day < today])
    upcoming = [day for day in dates if day >= today]
    if upcoming:
        current = set(plan.participants.filter(is_active=True).values_list("user_id", flat=True))
        decisions, _ = date_adjustments(plan, upcoming)
        rosters.update(apply_departures({
            day: (adjusted_roster(current, decisions.get(day, {})), True) for day in upcoming
        }))
    return rosters


def roster_candidates(plan, start, end):
    from .historical_rosters import historical_candidates
    from .participation import assignment_tasks

    users = annotate_identity_labels(historical_candidates(plan)).select_related("profile").order_by(
        "last_name", "first_name", "pk",
    )
    cycle_competitors = set(plan.training_cycle.members.filter(
        role=TrainingCycleMember.Role.COMPETITOR,
    ).values_list("user_id", flat=True))
    users = list(users)
    not_competitors = {user.pk for user in users} - cycle_competitors
    tasks = assignment_tasks(plan).filter(schedule_slot__day__date__range=(start, end))
    missing_assignments = set()
    if not_competitors:
        task_ids = set(tasks.order_by().values_list("pk", flat=True))
        assigned = defaultdict(set)
        for user_id, task_id in TaskExecution.objects.filter(
            training_task_id__in=task_ids, user_id__in=not_competitors,
        ).values_list("user_id", "training_task_id"):
            assigned[user_id].add(task_id)
        missing_assignments = {pk for pk in not_competitors if task_ids - assigned[pk]}
    today = timezone.localdate()
    blocked = {}
    for user in users:
        departure = getattr(getattr(user, "profile", None), "leave_date", None)
        if departure and departure <= end:
            blocked[user.pk] = f"离开精英班日期为 {departure:%Y-%m-%d}"
        elif end >= today and (user.pk not in cycle_competitors or not user.is_active):
            blocked[user.pk] = "今天及之后须有有效账号和本周期选手身份"
        elif user.pk in missing_assignments:
            blocked[user.pk] = "补发任务须有本周期选手身份"
        elif user.identity_invalid:
            blocked[user.pk] = "同名选手的区分备注缺失或重复"
    return users, blocked


def _snapshot(plan, params):
    from .participation import assignment_tasks
    from .selectors import _daily_competitors

    start, end = date.fromisoformat(params["start"]), date.fromisoformat(params["end"])
    today = timezone.localdate()
    reason = params["reason"]
    if start < today and not reason:
        raise ValidationError("调整过去日期须填写依据。")
    if len(reason) > 2000:
        raise ValidationError("调整依据最多 2000 字。")
    rosters = range_rosters(plan, start, end)
    log_rosters = _daily_competitors(plan, [today]) if today in rosters else {}
    selected = set(params["user_ids"])
    users, blocked = roster_candidates(plan, start, end)
    names = {user.pk: get_user_display_name(user) for user in users}
    if not selected <= names.keys():
        raise ValidationError("请选择本计划所属周期的选手。")
    if conflicts := selected & blocked.keys():
        raise ValidationError([f"{names[pk]} · {blocked[pk]}" for pk in sorted(conflicts)])

    tasks = assignment_tasks(plan).filter(schedule_slot__day__date__range=(start, end))
    assigned = defaultdict(set)
    for day, user_id in TaskExecution.objects.filter(
        training_task__in=tasks, revoked_at__isnull=True,
    ).exclude(status=TaskExecution.Status.CANCELLED).values_list(
        "training_task__schedule_slot__day__date", "user_id",
    ):
        assigned[day].add(user_id)
    ids = selected | set().union(
        *(roster for roster, _ in rosters.values()), *(roster for roster, _ in log_rosters.values()), *assigned.values(),
    )
    names.update({
        user.pk: get_user_display_name(user) for user in get_user_model().objects.filter(pk__in=ids - names.keys())
    })
    previous, _ = date_adjustments(plan, rosters)
    impacts, conflicts, changes = _task_impact(tasks, sorted(ids), selected)
    log_days, exemptions, submitted = _log_impact(plan, start, end, ids)
    rows = []
    retained_submissions = []
    for day, (roster, complete) in rosters.items():
        log_roster, log_complete = log_rosters.get(day, (roster, complete))
        for pk in sorted(roster | selected | assigned[day] | log_roster):
            key = day, pk
            add = pk in selected
            member = pk in roster
            prior = roster_decision(previous.get(day, {}), pk)
            log_required = day in log_days and pk not in exemptions[day]
            before_required = pk in log_roster and log_required
            after_required = add and log_required
            already_submitted = key in submitted
            before_missing = before_required and not already_submitted and (log_complete or prior is True) and day <= today
            after_missing = after_required and not already_submitted and day <= today
            required_delta, missing_delta = int(after_required) - int(before_required), int(after_missing) - int(before_missing)
            if already_submitted and (pk in log_roster or pk in assigned[day]) and not add:
                retained_submissions.append([day.isoformat(), pk])
            if member == add and not impacts[key] and not conflicts[key] and not missing_delta and not required_delta:
                continue
            rows.append({
                "day": day.isoformat(), "name": names[pk], "user_id": pk,
                "before": "参加" if member else "未参加" if complete or prior is False else "待核定",
                "after": "参加" if add else "不参加", "participates": add,
                "overrides": prior is not None and prior != add, "tasks": impacts[key], "conflicts": conflicts[key],
                "required_delta": required_delta, "missing_delta": missing_delta, "submitted": already_submitted,
            })
    snapshot = {
        "params": params, "rows": rows, "today": today.isoformat(), "affected_ids": sorted(ids),
        "names": [names[pk] for pk in params["user_ids"]],
        "retained_submissions": retained_submissions,
        "revision": adjustment_history(plan).order_by("-pk").values_list("pk", flat=True).first(),
    }
    return snapshot, changes


def _digest(snapshot):
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def preview_adjustment(actor, plan, *, start, end, ids, reason, empty=False):
    require_manager(actor, plan)
    ids = list(ids)
    if bool(ids) == empty:
        raise ValidationError("请选择参与选手，或勾选确认本区间无人参加。")
    params = {
        "start": start.isoformat(), "end": end.isoformat(), "user_ids": normalize_ids(ids) if ids else [],
        "reason": reason.strip(),
    }
    snapshot, _ = _snapshot(plan, params)
    can_confirm = not any(row["conflicts"] for row in snapshot["rows"])
    token = signing.dumps({
        "actor": actor.pk, "plan": plan.pk, "params": params, "digest": _digest(snapshot),
        "affected_ids": snapshot["affected_ids"],
    }, salt=SALT, compress=True) if can_confirm else ""
    return snapshot, token


@transaction.atomic
def confirm_adjustment(actor, plan, token):
    from .participation import apply_assignment_changes

    try:
        data = signing.loads(token, salt=SALT, max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError("预览已过期或无效，请重新预览。") from exc
    if data["actor"] != actor.pk or data["plan"] != plan.pk:
        raise PermissionDenied
    params = data["params"]
    ids = data["affected_ids"]
    list(get_user_model().objects.select_for_update(no_key=True).filter(pk__in=ids).order_by("pk"))
    TrainingCycle.objects.select_for_update().get(pk=plan.training_cycle_id)
    plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
    actor = require_manager(actor, plan)
    list(TaskExecution.objects.select_for_update(of=("self",)).filter(
        user_id__in=ids, training_task__training_plan=plan,
        training_task__schedule_slot__day__date__range=(params["start"], params["end"]),
    ).order_by("pk").values_list("pk", flat=True))
    snapshot, changes = _snapshot(plan, params)
    if any(row["conflicts"] for row in snapshot["rows"]) or _digest(snapshot) != data["digest"]:
        raise ValidationError("参与名单、任务或日志情况已有变化，请重新预览。")
    for pk in params["user_ids"]:
        plan.participants.get_or_create(user_id=pk, defaults={"is_active": False})
    now = timezone.now()
    for add in (False, True):
        apply_assignment_changes(
            plan, actor, [change for direction, change in changes if direction == add],
            add=add, reason=params["reason"] or ACTION, now=now,
        )
    audit(plan, actor, ACTION, reason=params["reason"], after={
        "start": params["start"], "end": params["end"], "replace": True, "user_ids": params["user_ids"],
        "names": snapshot["names"], "retained_submissions": snapshot["retained_submissions"],
        "log_changes": [
            [row["day"], row["user_id"], row["required_delta"], row["missing_delta"]] for row in snapshot["rows"]
            if row["required_delta"] or row["missing_delta"]
        ],
    })
