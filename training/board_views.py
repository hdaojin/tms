from collections import Counter, defaultdict
from datetime import date, timedelta
from urllib.parse import urlencode

from django.contrib.auth.decorators import login_not_required
from django.contrib.auth.mixins import PermissionRequiredMixin
from django.db.models import Prefetch, Q
from django.http import Http404
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_safe
from django.views.generic import TemplateView

from core.utils.mixins import TitleMixin

from .board_selectors import public_board_plans
from .checklists import completion_counts
from .daily_progress import displayed_execution_status
from .daily_progress import LOG_COMPLETION_REQUIRED, pending_log_completion_days, training_day_is_available, training_day_url, training_upload_url
from .models import TaskExecution, TrainingLog, TrainingPlan, TrainingPlanStaff, TrainingProgress, TrainingScheduleSlot, TrainingTask
from .process import is_personal_training_day, personal_tasks_for
from .scheduling import visible_plans
from .selectors import log_submission_days_for, plan_priority_order, visible_task_executions_for, visible_training_tasks_for
from .training_return import with_training_return


PERIOD_ORDER = {period: index for index, period in enumerate(TrainingScheduleSlot.Period.values)}
PUBLISHED_SCHEDULE = Q(
    training_plan__published_at__isnull=False,
    schedule_slot__day__schedule_published_at__isnull=False,
)
PUBLISHED_TASK = Q(status=TrainingTask.Status.PUBLISHED) & (
    Q(schedule_slot__isnull=True) | PUBLISHED_SCHEDULE
)


def active_executions():
    return TaskExecution.objects.filter(revoked_at__isnull=True).exclude(status=TaskExecution.Status.CANCELLED)


def task_cards(queryset):
    return queryset.select_related("schedule_slot", "training_plan__training_cycle__skill_project").prefetch_related(
        "domain_links__technical_domain",
        "skill_links", "attachments",
    ).order_by("planned_date", "schedule_slot__starts_at", "order", "pk")


def period_order(task):
    period = task.schedule_slot.period if task.schedule_slot else None
    start = task.schedule_slot.starts_at if task.schedule_slot else None
    end = task.schedule_slot.ends_at if task.schedule_slot else None
    return (task.planned_date, PERIOD_ORDER.get(period, len(PERIOD_ORDER)), str(start), str(end))


class MyTrainingView(TitleMixin, PermissionRequiredMixin, TemplateView):
    template_name = "training/my_training.html"
    title = "我的训练"
    permission_required = "training.view_trainingtask"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user = self.request.user
        today = timezone.localdate()
        scope = self.request.GET.get("scope")
        if scope not in ("week", "all"):
            scope = ""
        raw_date = self.request.GET.get("date")
        try:
            day = date.fromisoformat(raw_date) if raw_date else today
            if scope == "week":
                day = today
            previous_day, next_day = day - timedelta(days=1), day + timedelta(days=1)
        except (ValueError, OverflowError) as exc:
            raise Http404("无效的训练日期") from exc
        show_history = self.request.GET.get("history") == "1"
        week_start = today - timedelta(days=today.weekday())
        week_end = week_start + timedelta(days=6)

        own_executions = active_executions().filter(user=user)
        visible = visible_training_tasks_for(user)
        own_tasks = visible.filter(pk__in=own_executions.values("training_task_id")).filter(
            Q(schedule_slot__isnull=True) | (PUBLISHED_SCHEDULE & Q(status=TrainingTask.Status.PUBLISHED)),
        ).exclude(status=TrainingTask.Status.CANCELLED)
        coach_relation = Q(schedule_slot__coaches=user) | Q(schedule_slot__isnull=True, coach_links__user=user)
        coach_tasks = visible.filter(coach_relation, PUBLISHED_TASK).distinct()

        plans = visible_plans(user)
        own_plans = plans.filter(participants__user=user, participants__is_active=True)
        current_plans = plans.filter(start_date__lte=day, end_date__gte=day)
        eligible_plans = [
            plan for plan in current_plans.filter(participants__user=user)
            if is_personal_training_day(plan, user, day)
        ]
        own_personal = personal_tasks_for(user).filter(user=user)
        coached_personal = personal_tasks_for(user, coach_only=True)
        is_competitor = (
            bool(eligible_plans) or own_tasks.filter(planned_date=day).exists() or own_personal.filter(date=day).exists()
        )
        is_coach = coach_tasks.filter(planned_date=day).exists() or current_plans.filter(
            Q(staff_members__user=user, staff_members__role=TrainingPlanStaff.Role.COACH, staff_members__is_active=True)
            | Q(schedule_days__slots__coaches=user)
        ).exists()
        if not is_competitor and not is_coach:
            is_coach = coached_personal.filter(date=day).exists() or (
                (coach_tasks.exists() or coached_personal.exists()) and not (own_tasks.exists() or own_plans.exists())
            )
        coach_view = is_coach and not is_competitor

        tasks = coach_tasks if coach_view else own_tasks
        personal = coached_personal if coach_view else own_personal
        related_plans = plans.filter(pk__in=tasks.order_by().values("training_plan_id"))
        personal_plan_ids = personal.order_by().values("training_plan_id")
        if coach_view:
            related_plans = TrainingPlan.objects.filter(
                Q(pk__in=related_plans.values("pk")) | Q(pk__in=personal_plan_ids)
                | Q(published_at__isnull=False, schedule_days__schedule_published_at__isnull=False,
                    schedule_days__slots__coaches=user)
            ).distinct()
        else:
            related_plans = plans.filter(
                Q(pk__in=related_plans.values("pk")) | Q(pk__in=own_plans.values("pk"))
                | Q(pk__in=personal_plan_ids) | Q(pk__in=[plan.pk for plan in eligible_plans])
            )
        related_plans = list(related_plans.select_related("training_cycle__skill_project").order_by(
            plan_priority_order(day), "-start_date", "pk",
        ))
        requested_plan = self.request.GET.get("plan")
        plan_choices = [
            plan for plan in related_plans if show_history or plan.end_date >= today
            or plan.start_date <= day <= plan.end_date or str(plan.pk) == requested_plan
        ]
        selected_plan = next((plan for plan in plan_choices if str(plan.pk) == requested_plan), None)
        if selected_plan is None:
            selected_plan = next((plan for plan in plan_choices if plan.start_date <= day <= plan.end_date), None)
        if selected_plan is None and plan_choices:
            selected_plan = plan_choices[0]
        if selected_plan:
            tasks = tasks.filter(training_plan=selected_plan)
            personal = personal.filter(training_plan=selected_plan)
        elif related_plans:
            tasks = tasks.none()
            personal = personal.none()
        origin = {"date": day.isoformat()}
        if scope:
            origin["scope"] = scope
        if show_history:
            origin["history"] = "1"
        plan_query = urlencode(origin)
        if selected_plan:
            origin["plan"] = selected_plan.pk
        history_query = urlencode(
            {key: value for key, value in origin.items() if key != "history"}
            if show_history else {**origin, "history": "1"},
        )
        personal = personal.select_related("domain")
        if scope == "week":
            personal = personal.filter(date__range=(week_start, week_end))
        elif not scope:
            personal = personal.filter(date=day)
        for item in personal:
            item.training_url = with_training_return(reverse("training:personal_detail", args=[item.pk]), origin)
        upcoming_task = None
        if scope == "week":
            tasks = tasks.filter(planned_date__range=(week_start, week_end))
        elif not scope:
            upcoming = tasks.filter(PUBLISHED_TASK, planned_date__gt=day)
            upcoming_date = upcoming.order_by("planned_date").values("planned_date")[:1]
            upcoming_task = min(
                upcoming.filter(planned_date__in=upcoming_date).select_related("schedule_slot").order_by("order", "pk"),
                key=period_order, default=None,
            )
            if upcoming_task:
                upcoming_task.training_url = with_training_return(
                    reverse("training:task_detail", args=[upcoming_task.pk]), origin,
                )
            tasks = tasks.filter(planned_date=day)
        if user.has_perm("training.view_taskexecution"):
            executions = visible_task_executions_for(user, active_executions()) if coach_view else own_executions
        else:
            executions = own_executions.none()
        if user.has_perm("training.view_trainingprogress"):
            executions = executions.prefetch_related(Prefetch(
                "progress_records", queryset=TrainingProgress.objects.filter(checklist__isnull=False),
                to_attr="checklist_records",
            ))
        tasks = sorted(
            task_cards(tasks).prefetch_related(Prefetch("executions", queryset=executions, to_attr="board_executions")),
            key=period_order,
        )
        dated_tasks = defaultdict(list)
        for task in tasks:
            dated_tasks[task.planned_date].append(task)
            task.training_url = with_training_return(reverse("training:task_detail", args=[task.pk]), origin)
            task.period_key = period_order(task)[1:]
            if coach_view:
                task.board_statuses = Counter(
                    displayed_execution_status(item, task.schedule_slot, timezone.now())
                    for item in task.board_executions
                ).items()
            elif task.board_executions:
                task.board_execution = task.board_executions[0]
                records = getattr(task.board_execution, "checklist_records", ())
                record = next((record for record in records if record.training_date == task.planned_date), None)
                counts = completion_counts(record)
                if counts:
                    done, total = counts
                    label = "已完成" if done == total else "部分完成" if done else "未完成"
                    task.completion = f"{label} · {done}/{total} · 已填报"
                else:
                    task.completion = displayed_execution_status(task.board_execution, task.schedule_slot, timezone.now())
                task.board_counts = counts
                task.board_checklist = tuple(item["done"] for item in record.checklist) if counts else None
        members = {member.training_cycle_id: member for member in user.training_cycle_memberships.select_related(
            "training_cycle",
        )}
        can_view_progress = user.has_perms(("training.view_taskexecution", "training.view_trainingprogress"))
        can_add_log = user.has_perm("training.add_traininglog")
        can_view_log = user.has_perm("training.view_traininglog")
        log_days = set()
        pending_days = set()
        submitted = {}
        if not scope:
            dated_tasks.setdefault(day, [])
        if selected_plan:
            start, end = (week_start, week_end) if scope == "week" else (
                (selected_plan.start_date, selected_plan.end_date) if scope else (day, day)
            )
            submitted = dict(TrainingLog.objects.filter(
                training_plan=selected_plan, author=user, training_date__range=(start, end),
            ).values_list("training_date", "pk"))
            if can_view_log:
                for log_day in submitted:
                    dated_tasks.setdefault(log_day, [])
            if can_add_log and selected_plan.published_at and not selected_plan.logs_locked:
                member = members.get(selected_plan.training_cycle_id)
                log_days = {
                    log_day for log_day in log_submission_days_for(user, selected_plan, start, end)
                    if training_day_is_available(member, log_day, today)
                }
                for log_day in log_days:
                    dated_tasks.setdefault(log_day, [])
                pending_days = pending_log_completion_days(user, selected_plan.training_cycle_id, log_days, plan_id=selected_plan.pk)
        date_groups = []
        for current_day, group in sorted(dated_tasks.items()):
            rows = {}
            for task in group:
                domains = tuple(sorted(link.technical_domain.name for link in task.domain_links.all()))
                domain_ids = tuple(sorted(link.technical_domain_id for link in task.domain_links.all()))
                key = (domain_ids, task.title, task.schedule_slot.kind if task.schedule_slot_id else task.pk)
                row = rows.setdefault(key, {"task": task, "domains": domains, "periods": []})
                row["periods"].append(task)
            for row in rows.values():
                periods = row["periods"]
                content = min(periods, key=lambda task: task.pk)
                row["all_day"] = {"morning", "afternoon"} <= {
                    task.schedule_slot.period for task in periods if task.schedule_slot_id
                }
                row["subtask_count"] = len(content.subtasks)
                row["skill_count"] = len(content.skill_links.all())
                row["attachment_count"] = (
                    len(content.attachments.all()) if user.has_perm("training.view_trainingtaskattachment") else 0
                )
                results = []
                for task in periods:
                    if coach_view and user.has_perm("training.view_taskexecution"):
                        result = " · ".join(
                            f"{label} {count} 人" for label, count in sorted(task.board_statuses)
                        ) or "暂无可查看的执行分配"
                    elif getattr(task, "board_execution", None):
                        result = getattr(task, "completion", "") or task.board_execution.get_status_display()
                    else:
                        result = "—"
                    results.append((task.schedule_slot.get_period_display() if task.schedule_slot_id else "", result))
                row["completion"] = results if len({result for _, result in results}) > 1 else [("", results[0][1])]
                if row["all_day"] and coach_view and len(row["completion"]) > 1:
                    row["completion"] = [("", "各时段完成情况不同")]
                if row["all_day"] and not coach_view and all(getattr(task, "board_execution", None) for task in periods):
                    counts = [task.board_counts for task in periods]
                    now = timezone.now()
                    if any(counts):
                        result = results[0][1] if len({task.board_checklist for task in periods}) == 1 else "完成情况待统一"
                    elif all(task.schedule_slot.ends_at and now >= task.schedule_slot.ends_at for task in periods):
                        result = "未完成"
                    elif any(
                        task.board_execution.viewed_at and task.schedule_slot.starts_at and now >= task.schedule_slot.starts_at
                        or task.board_execution.status == TaskExecution.Status.IN_PROGRESS
                        for task in periods
                    ):
                        result = "进行中"
                    else:
                        result = "未开始"
                    row["completion"] = [("", result)]
            actions = []
            scheduled_cycles = {task.training_plan.training_cycle_id for task in group if task.schedule_slot_id}
            log_id = submitted.get(current_day)
            cycle_ids = scheduled_cycles | ({selected_plan.training_cycle_id} if selected_plan and (
                current_day in log_days or (log_id and can_view_log)
            ) else set())
            for cycle_id in sorted(cycle_ids):
                member = members.get(cycle_id)
                available = training_day_is_available(member, current_day, today)
                if not available and not (log_id and can_view_log):
                    continue
                cycle = member.training_cycle
                can_submit = available and not log_id and current_day in log_days
                pending = can_submit and current_day in pending_days
                actions.append({
                    "cycle": cycle.name if len(cycle_ids) > 1 else "",
                    "log_blocked": LOG_COMPLETION_REQUIRED if pending else "",
                    "completion": training_day_url("training:daily_progress", cycle_id, current_day)
                    if available and can_view_progress and (cycle_id in scheduled_cycles or pending)
                    and member.role == member.Role.COMPETITOR and not coach_view else "",
                    "log": training_day_url("training:log_ai_start", cycle_id, current_day, plan_id=selected_plan.pk)
                    if can_submit and can_view_progress else "",
                    "upload": training_upload_url(cycle_id, current_day, plan_id=selected_plan.pk) if can_submit else "",
                    "submitted": reverse("training:log_detail", args=[log_id])
                    if log_id and can_view_log else "",
                })
            for action in actions:
                for key in ("completion", "log", "upload", "submitted"):
                    if action[key]:
                        action[key] = with_training_return(action[key], origin)
            date_groups.append({"day": current_day, "rows": rows.values(), "actions": actions})
        context.update(
            tasks=tasks, date_groups=date_groups, coach_view=coach_view, day=day, today=today,
            previous_day=previous_day, next_day=next_day,
            scope=scope, week_start=week_start, week_end=week_end, upcoming_task=upcoming_task,
            personal_tasks=personal, plan_choices=plan_choices, selected_plan=selected_plan,
            show_history=show_history, plan_query=plan_query, history_query=history_query,
            has_history=any(plan.end_date < today for plan in related_plans),
            can_add_personal=not coach_view and selected_plan in eligible_plans
            and user.has_perm("training.add_personaltrainingtask"),
        )
        return context


@login_not_required
@never_cache
@require_safe
def training_board(request):
    now = timezone.now()
    today = timezone.localdate(now, timezone.get_default_timezone())
    template = "training/training_board.html"
    if request.GET.get("fragment") == "1":
        template += "#screen_content"
    return render(request, template, {
        "today": today, "plans": public_board_plans(today=today, now=now), "title": "今日训练任务",
    })
