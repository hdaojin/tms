from __future__ import annotations

from collections import defaultdict

from django.contrib.auth import get_user_model
from django.db.models import Case, Count, Exists, OuterRef, Q, Value, When
from django.utils import timezone

from accounts.services.users import annotate_identity_labels, get_user_display_name, user_name_search_ids
from standards.selectors import scoped_domains_for

from .models import TaskExecution, TrainingCycleMember, TrainingLog, TrainingPlan, TrainingScheduleSlot, TrainingTask


CLOSED_LOG_PLAN_STATUSES = (TrainingPlan.Status.COMPLETED, TrainingPlan.Status.ARCHIVED)


def plan_priority_order(day, *, prefix=""):
    effective = Q(**{
        f"{prefix}is_priority": True,
        f"{prefix}published_at__isnull": False,
        f"{prefix}start_date__lte": day,
        f"{prefix}end_date__gte": day,
    }) & ~Q(**{f"{prefix}status__in": CLOSED_LOG_PLAN_STATUSES})
    return Case(When(effective, then=Value(0)), default=Value(1))


def log_reporting_plans(today):
    from .scheduling import ACTIVE_KINDS

    training_days = TrainingScheduleSlot.objects.filter(
        day__training_plan_id=OuterRef("pk"), day__date__lte=today,
        day__schedule_published_at__isnull=False, kind__in=ACTIVE_KINDS, is_configured=True,
    ).exclude(period=TrainingScheduleSlot.Period.EARLY)
    return TrainingPlan.objects.filter(Exists(training_days), published_at__isnull=False, start_date__lte=today)


def ongoing_log_plans(today):
    return Q(end_date__gte=today) & ~Q(status__in=CLOSED_LOG_PLAN_STATUSES)


def log_plan_is_ongoing(plan, today):
    return plan.end_date >= today and plan.status not in CLOSED_LOG_PLAN_STATUSES


def log_plan_choices(plans, today):
    return [
        (plan.pk, f"{plan.compact_title}（{'进行中' if log_plan_is_ongoing(plan, today) else '已完成'}，{plan.start_date:%Y-%m-%d}）")
        for plan in plans
    ]


def _log_plan_participation(user, plans):
    from .scheduling import ACTIVE_KINDS

    participant = plans.filter(pk=OuterRef("pk"), participants__user=user)
    coach = TrainingScheduleSlot.objects.filter(
        day__training_plan_id=OuterRef("pk"), day__schedule_published_at__isnull=False,
        coaches=user, is_configured=True, kind__in=ACTIVE_KINDS,
    ).exclude(period=TrainingScheduleSlot.Period.EARLY)
    return Exists(participant) | Exists(coach)


def training_log_statistics_plans_for(user):
    if not user.has_perm("training.view_traininglog_statistics"):
        return TrainingPlan.objects.none()
    plans = log_reporting_plans(timezone.localdate()).select_related("training_cycle__skill_project")
    if user.has_perm("training.view_all_traininglog"):
        return plans
    return plans.filter(_log_plan_participation(user, plans))


def training_log_list_plans_for(user, today):
    if not user.has_perm("training.view_traininglog"):
        return TrainingPlan.objects.none()
    if user.is_superuser:
        return TrainingPlan.objects.filter(
            Q(published_at__isnull=False) | Q(logs_locked=True) | Q(training_logs__isnull=False),
        ).distinct().select_related("training_cycle__skill_project")
    plans = log_reporting_plans(today).select_related("training_cycle__skill_project")
    if user.has_perm("training.view_all_traininglog"):
        return plans
    own_logs = TrainingLog.objects.filter(
        author=user, training_plan_id=OuterRef("pk"),
    )
    return plans.filter(_log_plan_participation(user, plans) | Exists(own_logs))


def _daily_competitors(plan, dates, *, include_backfill=True, include_departures=True, include_adjustments=True):
    """按变更当天的最后一份名单统计，缺少完整记录时保留可核实的分配。"""
    participants = list(plan.participants.values_list("user_id", "is_active", "was_initial"))
    current = {pk for pk, active, _ in participants if active}
    initial = {pk for pk, _, was_initial in participants if was_initial}
    records = [
        (timezone.localdate(created), before.get("参与选手"), set(after["参与选手"]))
        for created, before, after in plan.change_records.filter(
            after__has_key="参与选手",
        ).order_by("created_at", "pk").values_list("created_at", "before", "after")
    ]
    if records:
        # 首份变更前的完整名单只在有创建快照时有明确起点。
        known_initial = initial & set(records[0][1] if records[0][1] is not None else records[0][2])
    else:
        known_initial = initial & current

    rosters = {}
    index = 0
    roster = known_initial
    for day in dates:
        while index < len(records) and records[index][0] <= day:
            roster = records[index][2]
            index += 1
        next_before = records[index][1] if index < len(records) else current
        complete = index > 0 and next_before is not None and roster == set(next_before)
        # 有断档时，旧快照里的名单不能用来判断该日缺交。
        rosters[day] = (roster if complete or index == 0 else set(), complete)

    if include_backfill and any(not complete for _, complete in rosters.values()):
        from .historical_rosters import confirmed_rosters

        for day, roster in confirmed_rosters(plan).items():
            if day in rosters and not rosters[day][1]:
                rosters[day] = (roster, True)

    incomplete_days = [day for day, (_, complete) in rosters.items() if not complete]
    if incomplete_days:
        assignments = TaskExecution.objects.filter(
            training_task__training_plan=plan,
            training_task__status=TrainingTask.Status.PUBLISHED,
            training_task__schedule_slot__day__date__in=incomplete_days,
        ).exclude(training_task__schedule_slot__period=TrainingScheduleSlot.Period.EARLY).exclude(
            status=TaskExecution.Status.CANCELLED,
        ).values_list(
            "training_task__schedule_slot__day__date", "user_id", "revoked_at",
        )
        assigned = defaultdict(set)
        for day, user_id, revoked in assignments:
            if revoked is None or timezone.localdate(revoked) > day:
                assigned[day].add(user_id)
        for day in incomplete_days:
            rosters[day] = (rosters[day][0] | assigned[day], False)
    if include_adjustments:
        from .participation_ranges import adjusted_roster, date_adjustments

        decisions, _ = date_adjustments(plan, dates)
        for day, adjustments in decisions.items():
            roster, complete = rosters[day]
            rosters[day] = adjusted_roster(roster, adjustments), complete or None in adjustments
    if include_departures:
        from .participation import apply_departures

        return apply_departures(rosters)
    return rosters


def training_log_stat_slots(plan, start, end, *, include_early=False):
    from .scheduling import ACTIVE_KINDS

    slots = TrainingScheduleSlot.objects.filter(
        day__training_plan=plan, day__date__range=(start, end), day__schedule_published_at__isnull=False,
        kind__in=ACTIVE_KINDS, is_configured=True,
    )
    return slots if include_early else slots.exclude(period=TrainingScheduleSlot.Period.EARLY)


def log_submission_days_for(user, plan, start, end):
    from .participation import competitors_for_date

    today = timezone.localdate()
    start, end = max(start, plan.start_date), min(end, plan.end_date, today)
    if not plan.published_at or start > end:
        return set()
    role = plan.training_cycle.members.filter(user=user).values_list("role", flat=True).first()
    slots = training_log_stat_slots(plan, start, end, include_early=True)
    if role == TrainingCycleMember.Role.COACH:
        return set(slots.filter(coaches=user).values_list("day__date", flat=True))
    if role != TrainingCycleMember.Role.COMPETITOR:
        return set()
    days = set(slots.values_list("day__date", flat=True))
    historical_days = sorted(days - {today})
    rosters = _daily_competitors(plan, historical_days, include_backfill=False) if historical_days else {}
    eligible = {day for day, (roster, _) in rosters.items() if user.pk in roster}
    if today in days and user.pk in competitors_for_date(plan, today):
        eligible.add(today)
    return eligible


def training_log_daily_rosters(plan, start, end, *, include_departures=True, include_adjustments=True):
    slots = training_log_stat_slots(plan, start, end).values_list("day__date", "coaches_all", "coaches")
    coaches = defaultdict(set)
    named_coaches = defaultdict(set)
    for day, coaches_all, coach in slots:
        day_coaches = coaches[day]
        if coach is not None:
            day_coaches.add(coach)
            if not coaches_all:
                named_coaches[day].add(coach)
    coaches = dict(sorted(coaches.items()))
    competitors = _daily_competitors(
        plan, coaches, include_departures=include_departures, include_adjustments=include_adjustments,
    ) if coaches else {}
    return coaches, named_coaches, competitors


def training_log_submission_statistics(user, *, plan, q="", date_from=None, date_to=None):
    from .log_exemptions import exempt_users, exemption_history, exemption_rules
    from .participation import apply_departures
    from .participation_ranges import adjusted_roster, date_adjustments

    if not training_log_statistics_plans_for(user).filter(pk=plan.pk).exists():
        return {}
    start = max(plan.start_date, date_from or plan.start_date)
    end = min(plan.end_date, date_to or plan.end_date, timezone.localdate())
    coaches, named_coaches, planned_competitors = training_log_daily_rosters(
        plan, start, end, include_departures=False, include_adjustments=False,
    )
    dates = list(coaches)
    decisions, additions = date_adjustments(plan, dates)
    competitors = apply_departures({
        day: (adjusted_roster(roster, decisions.get(day, {})), complete or None in decisions.get(day, {}))
        for day, (roster, complete) in planned_competitors.items()
    })
    recorded_competitors = {day: planned_competitors[day][0] | additions.get(day, set()) for day in dates}
    exemptions = exempt_users(exemption_rules(exemption_history(plan)), dates) if dates else {}
    user_ids, expected_users = set(), set()
    for day in dates:
        user_ids.update(coaches[day], recorded_competitors[day])
        expected_users.update(coaches[day], competitors[day][0])
    if not (user.is_superuser or user.has_perm("training.view_all_traininglog")):
        user_ids.intersection_update({user.pk})

    users = get_user_model().objects.filter(pk__in=user_ids)
    if q:
        users = users.filter(pk__in=user_name_search_ids(users, q))
    people = {
        person.pk: {
            "name": get_user_display_name(person), "user_id": person.pk, "count": 0, "expected": 0,
            "required_submitted": 0, "extra_submitted": 0, "missing": 0, "missing_dates": [], "pending_dates": [],
        }
        for person in annotate_identity_labels(users)
    }
    logs = {
        (day, pk): log_id
        for day, pk, log_id in training_logs_visible_to(user).filter(
            training_plan=plan, training_date__in=dates, author_id__in=people,
        ).values_list("training_date", "author_id", "pk")
    }
    possible_competitors = set()
    if people and any(not complete for _, complete in competitors.values()):
        from .historical_rosters import historical_candidates

        possible_competitors.update(historical_candidates(plan).filter(pk__in=people).values_list("pk", flat=True))
        for roster, _ in competitors.values():
            possible_competitors.update(roster & people.keys())
    known_possible = apply_departures({
        day: (adjusted_roster(possible_competitors, decisions.get(day, {})), False)
        for day, (_, complete) in competitors.items() if not complete
    })
    rows = []
    for day in dates:
        roster, complete = competitors[day]
        planned_roster = recorded_competitors[day]
        daily_competitors = roster & people.keys()
        daily_planned_competitors = planned_roster & people.keys()
        daily_coaches = coaches[day] & people.keys()
        daily_named_coaches = named_coaches[day] & people.keys()
        exempt = exemptions[day]
        submitted = {
            pk: {"name": people[pk]["name"], "log_id": logs[day, pk]}
            for pk in daily_planned_competitors | daily_coaches
            if (day, pk) in logs
        }
        known_competitors = daily_competitors if complete else {
            pk for pk in daily_competitors if decisions.get(day, {}).get(pk) is True
        }
        pending = set() if complete else known_possible[day][0] - known_competitors - exempt
        for pk in pending:
            people[pk]["pending_dates"].append(day)
        required_competitors = known_competitors - exempt
        required_coaches = daily_named_coaches - exempt
        missing_competitor_ids = required_competitors - submitted.keys()
        missing_coach_ids = required_coaches - submitted.keys()
        for eligible, required, unresolved in (
            (daily_planned_competitors, required_competitors, pending),
            (daily_coaches, required_coaches, set()),
        ):
            for pk in required:
                people[pk]["expected"] += 1
                people[pk]["required_submitted"] += int(pk in submitted)
            for pk in eligible & submitted.keys():
                people[pk]["count"] += 1
                if pk not in required and pk not in unresolved:
                    people[pk]["extra_submitted"] += 1
        for pk in missing_competitor_ids | missing_coach_ids:
            people[pk]["missing"] += int(pk in missing_competitor_ids) + int(pk in missing_coach_ids)
            people[pk]["missing_dates"].append(day)
        missing_competitors = sorted((people[pk]["name"], pk) for pk in missing_competitor_ids)
        missing_coaches = sorted((people[pk]["name"], pk) for pk in missing_coach_ids)
        rows.append({
            "date": day,
            "submitted_competitors": sorted((submitted[pk] for pk in planned_roster & submitted.keys()), key=lambda p: p["name"]),
            "submitted_coaches": sorted((submitted[pk] for pk in coaches[day] & submitted.keys()), key=lambda p: p["name"]),
            "unsubmitted_competitors": [name for name, _ in missing_competitors],
            "unsubmitted_coaches": [name for name, _ in missing_coaches],
            "own_missing_competitor": next((i for i, (_, pk) in enumerate(missing_competitors) if pk == user.pk), None),
            "own_missing_coach": next((i for i, (_, pk) in enumerate(missing_coaches) if pk == user.pk), None),
            "exempt_competitors": sorted(people[pk]["name"] for pk in daily_competitors & exempt),
            "exempt_coaches": sorted(people[pk]["name"] for pk in daily_named_coaches & exempt),
            "roster_complete": complete,
            "has_missing": bool(missing_competitors or missing_coaches),
        })
    ranked = sorted(
        (person for pk, person in people.items() if pk in expected_users or person["count"] or person["pending_dates"]),
        key=lambda p: (-p["missing"], -p["required_submitted"], p["name"], p["user_id"]),
    )
    return {"rows": rows, "people": ranked}


def visible_training_tasks_for(user, queryset=None):
    queryset = queryset if queryset is not None else TrainingTask.objects.all()
    if not user.is_authenticated or not user.has_perm("training.view_trainingtask"):
        return queryset.none()
    if user.is_superuser:
        return queryset
    from .scheduling import student_compilation_plans, visible_plans
    active_assignment = TaskExecution.objects.filter(training_task_id=OuterRef("pk"), user=user, revoked_at__isnull=True).exclude(status="cancelled")
    queryset = queryset.annotate(_assigned_to_viewer=Exists(active_assignment))
    scheduled = Q(schedule_slot__isnull=False, training_plan__in=visible_plans(user)) & (
        Q(status="published", _assigned_to_viewer=True, training_plan__published_at__isnull=False, schedule_slot__day__schedule_published_at__isnull=False) | Q(schedule_slot__coaches=user)
        | Q(training_plan__schedulers=user) | Q(training_plan__approvers=user)
        | Q(training_plan__created_by=user)
        | Q(training_plan__in=student_compilation_plans(user), status__in=("draft", "published"))
    )
    domains = scoped_domains_for(user, "training.view_trainingtask")
    return queryset.filter(
        scheduled | (Q(schedule_slot__isnull=True) & (Q(executions__user=user) | Q(coach_links__user=user) | Q(domain_links__technical_domain__in=domains) | Q(training_plan__schedulers=user)))
    ).distinct()


def manageable_training_tasks_for(user, queryset=None):
    from .scheduling import ACTIVE_KINDS
    queryset = queryset if queryset is not None else TrainingTask.objects.all()
    if not user.has_perm("training.change_trainingtask"):
        return queryset.none()
    if user.is_superuser:
        return queryset.exclude(status="cancelled")
    role = Q(schedule_slot__coaches=user)
    if user.has_perm("training.schedule_trainingplan"):
        role |= Q(training_plan__schedulers=user)
    scheduled = queryset.filter(role, schedule_slot__isnull=False,
                                schedule_slot__kind__in=ACTIVE_KINDS).exclude(status="cancelled")
    queryset = queryset.filter(schedule_slot__isnull=True)
    domains = scoped_domains_for(user, "training.change_trainingtask")
    single_domain = queryset.annotate(domain_count=Count("domain_links", distinct=True)).filter(
        domain_count=1,
        domain_links__technical_domain__in=domains,
    )
    explicit = queryset.filter(coach_links__user=user)
    return (single_domain | explicit | scheduled).distinct()


def visible_task_executions_for(user, queryset=None):
    queryset = queryset if queryset is not None else TaskExecution.objects.all()
    if user.is_superuser:
        return queryset
    return queryset.filter(
        Q(user=user, training_task__schedule_slot__isnull=True)
        | (Q(user=user, training_task__status="published", revoked_at__isnull=True, training_task__training_plan__published_at__isnull=False, training_task__schedule_slot__day__schedule_published_at__isnull=False) & ~Q(status="cancelled"))
        | Q(training_task__coach_links__user=user)
    ).distinct()


def training_logs_visible_to(user, queryset=None):
    queryset = queryset if queryset is not None else TrainingLog.objects.all()
    if user.has_perm("training.view_all_traininglog") or user.is_superuser:
        return queryset
    return queryset.filter(author=user)


def training_logs_changeable_by(user, queryset=None):
    queryset = queryset if queryset is not None else TrainingLog.objects.all()
    queryset = queryset.filter(online_document={}).exclude(training_plan__logs_locked=True)
    if user.has_perm("training.change_all_traininglog") or user.is_superuser:
        return queryset
    return queryset.filter(author=user)


def training_logs_deletable_by(user, queryset=None):
    queryset = queryset if queryset is not None else TrainingLog.objects.all()
    if not user.has_perm("training.view_traininglog"):
        return queryset.none()
    queryset = queryset.exclude(training_plan__logs_locked=True)
    if user.is_superuser:
        return queryset
    if not user.has_perms(("training.delete_traininglog", "training.delete_all_traininglog", "training.view_all_traininglog")):
        queryset = queryset.filter(author=user)
    else:
        today = timezone.localdate()
        current = log_reporting_plans(today).filter(ongoing_log_plans(today))
        queryset = queryset.filter(Q(author=user) | Q(training_plan__in=current))
    return queryset
