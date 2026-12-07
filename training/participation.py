"""训练日期对应的选手名单与既有任务的分配联动。"""

from collections import defaultdict

from django.db.models import Prefetch, Q
from django.utils import timezone

from .models import (
    TaskExecution, TrainingAssignmentCoach, TrainingCompetitorDeparture, TrainingPlan,
    TrainingPlanParticipant, TrainingTask,
)


def competitors_for_date(plan, day):
    if day < timezone.localdate():
        from .selectors import _daily_competitors

        return _daily_competitors(plan, [day], include_backfill=False)[day][0]
    from django.contrib.auth import get_user_model

    from .participation_ranges import adjusted_roster, date_adjustments

    current = set(plan.participants.filter(is_active=True).values_list("user_id", flat=True))
    decisions, _ = date_adjustments(plan, [day])
    return set(get_user_model().objects.filter(pk__in=adjusted_roster(current, decisions.get(day, {}))).filter(
        Q(profile__leave_date__isnull=True) | Q(profile__leave_date__gt=day)
    ).values_list("pk", flat=True))


def apply_departures(rosters, *, proposed=None):
    if not rosters:
        return rosters
    users = set().union(*(ids for ids, _ in rosters.values()))
    events = defaultdict(list)
    for user_id, start, departure in TrainingCompetitorDeparture.objects.filter(
        user_id__in=users, applies_from__lte=max(rosters),
    ).values_list("user_id", "applies_from", "leave_date"):
        events[user_id].append((start, departure))
    for user_id, event in (proposed or {}).items():
        events[user_id].append(event)
    for day, (ids, complete) in rosters.items():
        eligible = set(ids)
        for user_id in ids & events.keys():
            for start, departure in reversed(events[user_id]):
                if start <= day:
                    if departure and day >= departure:
                        eligible.remove(user_id)
                    break
        rosters[day] = eligible, complete
    return rosters


def assignment_tasks(plan):
    return plan.tasks.filter(schedule_slot__isnull=False).filter(
        Q(status=TrainingTask.Status.PUBLISHED)
        | Q(status=TrainingTask.Status.DRAFT, executions__isnull=False)
    )


def assignment_states(tasks, user_ids):
    from .entry_operations import execution_facts

    tasks = tasks.select_related("schedule_slot__day").distinct().order_by("pk")
    executions = TaskExecution.objects.filter(user_id__in=user_ids)
    protected = set(execution_facts(tasks).filter(user_id__in=user_ids).values_list("pk", flat=True))
    for task in tasks.prefetch_related(Prefetch("executions", queryset=executions, to_attr="member_executions")):
        yield task, {entry.user_id: entry for entry in task.member_executions}, protected


def assignment_changes(plan, user_ids, should_change, *, add, now, task_id=None, restoring_departure=False):
    """选择尚未开始、可按名单变更的分配，保留已经发生的执行事实。"""
    if not user_ids:
        return []
    tasks = assignment_tasks(plan).filter(schedule_slot__starts_at__gt=now)
    if task_id is not None:
        tasks = tasks.filter(pk=task_id)
    changes = []
    for task, existing, protected in assignment_states(tasks, user_ids):
        for user_id in sorted(user_ids):
            if not should_change(user_id, task.schedule_slot.day.date):
                continue
            entry = existing.get(user_id)
            if entry and (entry.pk in protected or entry.status != TaskExecution.Status.ASSIGNED):
                continue
            unassigned = entry is None and (task.assign_all or not restoring_departure)
            if add and (unassigned or entry and entry.revoked_at and entry.revoked_by_roster):
                changes.append((task, user_id, entry))
            elif not add and entry and not entry.revoked_at:
                changes.append((task, user_id, entry))
    return changes


def apply_assignment_changes(plan, actor, changes, *, add, reason, now):
    from .scheduling import audit, require_plan_unarchived

    if changes:
        require_plan_unarchived(plan)

    by_task = defaultdict(list)
    for task, user_id, entry in changes:
        by_task[task].append((user_id, entry))
    for task, entries in by_task.items():
        ids = [user_id for user_id, _ in entries]
        if add:
            coaches = list(task.schedule_slot.coaches.values_list("pk", flat=True))
            for user_id, entry in entries:
                if entry is None:
                    entry = TaskExecution.objects.create(training_task=task, user_id=user_id)
                else:
                    entry.revoked_at = entry.revoked_by_id = None
                    entry.revoke_reason = ""
                    entry.revoked_by_roster = False
                    entry.status = TaskExecution.Status.ASSIGNED
                    entry.save(update_fields=["revoked_at", "revoked_by", "revoke_reason", "revoked_by_roster", "status", "updated_at"])
                TrainingAssignmentCoach.objects.bulk_create(
                    [TrainingAssignmentCoach(execution=entry, user_id=coach_id) for coach_id in coaches],
                    ignore_conflicts=True,
                )
            task.selected_competitors.add(*ids)
        else:
            TaskExecution.objects.filter(pk__in=[entry.pk for _, entry in entries]).update(
                revoked_at=now, revoked_by=actor, revoke_reason=reason, revoked_by_roster=True, updated_at=now,
            )
            task.selected_competitors.remove(*ids)
        task.save(update_fields=["updated_at"])
        audit(plan, actor, "按名单调整选手分配", task=task, after={
            "补分配选手" if add else "撤销分配选手": ids,
        }, reason=reason)


def departure_impact(dates, new_date, *, lock=False, now=None):
    """跨计划预览或复核离班日期变化，确认时锁住计划和相关执行。"""
    from .participation_ranges import date_adjustments, roster_decision

    if not dates:
        return []
    now = now or timezone.now()
    proposed = {
        user_id: (min(day for day in (previous, new_date) if day is not None), new_date)
        for user_id, previous in dates.items()
    }
    memberships = defaultdict(dict)
    for plan_id, user_id, active in TrainingPlanParticipant.objects.filter(user_id__in=dates).values_list(
        "training_plan_id", "user_id", "is_active",
    ):
        memberships[plan_id][user_id] = active
    plans = TrainingPlan.objects.filter(
        pk__in=memberships, end_date__gte=min(day for day, _ in proposed.values()),
    ).order_by("pk")
    if lock:
        plans = plans.select_for_update()
    impacts = []
    for plan in plans:
        relevant = memberships[plan.pk]
        if plan.is_archived:
            log_dates = departure_log_dates(plan, {user_id: proposed[user_id] for user_id in relevant})
            if log_dates:
                impacts.append((plan, [], [], log_dates))
            continue
        task_dates = list(assignment_tasks(plan).filter(schedule_slot__starts_at__gt=now)
                          .order_by("schedule_slot__day__date").values_list("schedule_slot__day__date", flat=True).distinct())
        decisions, _ = date_adjustments(plan, task_dates)
        if lock:
            lock_member_executions(plan, relevant, now)
        removed = assignment_changes(plan, relevant, lambda user_id, day: (
            roster_decision(decisions.get(day, {}), user_id, relevant[user_id])
            and (dates[user_id] is None or day < dates[user_id]) and new_date is not None and day >= new_date
        ), add=False, now=now)
        added = assignment_changes(plan, relevant, lambda user_id, day: (
            roster_decision(decisions.get(day, {}), user_id, relevant[user_id])
            and dates[user_id] is not None and day >= dates[user_id] and (new_date is None or day < new_date)
        ), add=True, now=now, restoring_departure=True)
        log_dates = departure_log_dates(plan, {user_id: proposed[user_id] for user_id in relevant})
        if added or removed or log_dates:
            impacts.append((plan, added, removed, log_dates))
    return impacts


def departure_log_dates(plan, proposed):
    from .selectors import _daily_competitors, training_log_stat_slots

    if not plan.published_at:
        return []
    start = max(plan.start_date, min(day for day, _ in proposed.values()))
    dates = list(training_log_stat_slots(plan, start, plan.end_date).order_by("day__date")
                 .values_list("day__date", flat=True).distinct())
    if not dates:
        return []
    original = _daily_competitors(plan, dates, include_departures=False)
    before = apply_departures(original.copy())
    after = apply_departures(original, proposed=proposed)
    changed = defaultdict(list)
    for day in dates:
        for user_id in (before[day][0] ^ after[day][0]) & proposed.keys():
            changed[user_id].append(day.isoformat())
    return sorted(changed.items())


def lock_member_executions(plan, user_ids, now):
    list(TaskExecution.objects.select_for_update(of=("self",)).filter(
        training_task__training_plan=plan, training_task__schedule_slot__starts_at__gt=now,
        user_id__in=user_ids,
    ).order_by("pk"))
