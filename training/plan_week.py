"""周表只读投影及单格编辑入口，共用训练排班和任务写入规则。"""

from datetime import date, timedelta
from itertools import groupby
import re
from types import SimpleNamespace
from urllib.parse import urlencode

from django import forms
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.http import QueryDict
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from core.utils.forms import StyledFormMixin

from . import scheduling
from .entry_navigation import FILTER_KEYS, plan_query
from .models import TrainingPlan, TrainingScheduleChange, TrainingScheduleSlot, TrainingTask
from .schedule_entries import entry_context
from .schedule_forms import DayScheduleForm, SlotScheduleForm
from .selectors import visible_training_tasks_for


DOMAIN_ACCENTS = ("#1677C2", "#1C9D58", "#893ED5", "#CA540F", "#B63273", "#00858B", "#946200", "#545ECA")
COLOR_PATTERN = re.compile(r"#[0-9A-Fa-f]{6}")
BATCH_KINDS = {"schedule": {"day", "slot"}, "task": {"task"}}


def _monday(day):
    return day - timedelta(days=day.weekday())


def _date(value, default):
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        return default


def week_context(request, plan, params=None):
    from .schedule_display import plan_filter_context

    params = plan_query(request.GET if params is None else params)
    params.pop("tab", None)
    today = timezone.localdate()
    first, last = plan.start_date, plan.end_date
    default = min(max(today, first), last)
    selected = min(max(_date(params.get("day") or params.get("date") or params.get("week"), default), first), last)
    params.pop("week", None)
    url = reverse("training:plan_detail", args=[plan.pk])
    is_scheduler = bool(plan.published_at and scheduling.can_schedule(request.user, plan))
    requested_mode = params.get("editing")
    params.pop("editing", None)
    params["day"] = selected.isoformat()

    def link(**updates):
        query = params.copy()
        for key, value in updates.items():
            if value is None:
                query.pop(key, None)
            else:
                query[key] = str(value)
        return f"{url}?{query.urlencode()}"

    view = SimpleNamespace(request=SimpleNamespace(user=request.user, GET=params), object=plan)
    days = entry_context(view, None, matching_only=True)
    may_edit_tasks = any(
        slot.can_fill or any(task.can_edit for task in slot.visible_tasks)
        for day in days for slot in day.matching_slots
    )
    batch_modes = {"schedule": is_scheduler and bool(days), "task": may_edit_tasks}
    batch = requested_mode if batch_modes.get(requested_mode) else None
    if batch:
        params["editing"] = batch
    for day in days:
        day.week_slots = {slot.period: slot for slot in day.slots.all()}
        for slot in day.week_slots.values():
            domain = slot.primary_domain
            if domain:
                slot.week_color = domain.color if COLOR_PATTERN.fullmatch(domain.color) else DOMAIN_ACCENTS[domain.pk % len(DOMAIN_ACCENTS)]
            elif slot.kind in scheduling.ACTIVE_KINDS:
                slot.week_color = "#637486"
    months = []
    for month, month_days in groupby(days, lambda day: day.date.replace(day=1)):
        weeks = []
        for _start, week_days in groupby(month_days, lambda day: _monday(day.date)):
            rows = list(week_days)
            weeks.append({"days": rows, "first": rows[0].date, "last": rows[-1].date, "number": _start.isocalendar().week})
        months.append({"date": month, "weeks": weeks})
    position = params.urlencode()
    context = {
        "plan": plan, "days": days, "today": today, "selected_day": selected, "months": months,
        "week_begin": first, "week_end": last, "week_position": position,
        "week_url": link(), "week_editing": is_scheduler or may_edit_tasks, "may_schedule_week": is_scheduler,
        "batch_editing": batch, "batch_modes": batch_modes, "week_exit_batch_url": link(editing=None),
        "batch_schedule_url": link(editing="schedule"), "batch_task_url": link(editing="task"),
        "today_url": link(day=default) + f"#plan-day-{default.isoformat()}",
        "week_reset_url": link(**dict.fromkeys(FILTER_KEYS)),
        "week_return_query": urlencode({"return_query": position}),
        "week_editor_query": urlencode({"entry_filters": position}),
        "week_published_days": plan.schedule_days.filter(schedule_published_at__isnull=False).count(),
        "week_plan_length": (last - first).days + 1,
    }
    context.update(plan_filter_context(plan, params))
    labels = []
    for control in context["list_filter_controls"]:
        values = params.getlist(control["name"])
        if any(values):
            choices = [choice["label"] for choice in control["choices"] if choice["value"] in values]
            labels.append(f"{control['label']} · {'、'.join(choices or values)}")
    context.update(week_has_filters=bool(labels), week_filter_labels=labels)
    if batch:
        _populate_batch_forms(context, request.user)
    return context


class WeekTaskForm(StyledFormMixin, forms.Form):
    revision = forms.CharField(widget=forms.HiddenInput)
    title = forms.CharField(label="任务标题", max_length=TrainingTask._meta.get_field("title").max_length)


def _slot_values(before, cleaned):
    return before | {
        "kind": cleaned["kind"],
        "domains": sorted(cleaned["domains"].values_list("pk", flat=True)),
        "primary_domain": cleaned["primary_domain"].pk if cleaned["primary_domain"] else None,
        "coaches_all": cleaned["coaches_all"],
        "coaches": before["coaches"] if before["coaches_all"] and cleaned["coaches_all"] else
        sorted(cleaned["coaches"].values_list("pk", flat=True)),
    }


def _day_values(before, cleaned):
    return before | {
        "duty_all": cleaned["duty_all"],
        "duty_coaches": before["duty_coaches"] if before["duty_all"] and cleaned["duty_all"] else
        sorted(cleaned["duty_coaches"].values_list("pk", flat=True)),
        "note": cleaned["note"],
    }


class CellEdit:
    def __init__(self, plan, user, kind, target, data=None, *, use_projection=False):
        self.plan, self.user, self.kind, self.target = plan, user, kind, target
        self.day = target if kind == "day" else target.day
        self.task = None
        self.revision = target.revision
        self.reason = (data.get("reason") or "").strip() if data is not None else ""
        self.consultation = data is not None and data.get("consultation_confirmed") == "1"
        self.conflict = False
        options = {"auto_id": f"cell-{kind}-{target.pk}-%s"}
        if kind == "task":
            task = (next(iter(target.visible_tasks), None) if use_projection else
                    target.tasks.exclude(status="cancelled").first())
            if not use_projection and task and not visible_training_tasks_for(user).filter(pk=task.pk).exists():
                raise PermissionDenied
            if not scheduling.can_fill(user, target, create=task is None):
                raise PermissionDenied
            self.task = task
            self.revision = f"{target.revision}:{task.pk}:{task.updated_at.isoformat()}" if task else f"{target.revision}:new"
            self.form = WeekTaskForm(data, initial={"revision": self.revision, "title": task.title if task else ""}, **options)
            self.requires_reason = not use_projection and scheduling.task_edit_requires_approval(
                user, task, title=data.get("title") if data else None,
            )
            return
        if not plan.published_at or not scheduling.can_schedule(user, plan):
            raise PermissionDenied
        self.requires_reason = bool(self.day.schedule_published_at and scheduling.was_filled(target) and not scheduling.privileged(user))
        if kind == "day":
            self.before = scheduling.day_snapshot(target)
            people = "duty_coaches"
            form_class = DayScheduleForm
            all_people = target.duty_all
        else:
            self.before = scheduling.slot_snapshot(target)
            people = "coaches"
            form_class = SlotScheduleForm
            all_people = target.coaches_all
        self.form = form_class(data, plan=plan, initial=self.before | {
            "object_id": target.pk, "revision": target.revision, people: [] if all_people else self.before[people],
        }, **options)
        people_field = self.form.fields[people]
        people_field.widget = forms.CheckboxSelectMultiple(
            attrs={"class": "checkbox checkbox-xs shrink-0 rounded-sm"}, choices=people_field.choices,
        )

    def prepare(self):
        if not self.form.is_valid():
            raise ValidationError([str(error) for errors in self.form.errors.values() for error in errors])
        data = self.form.cleaned_data
        if self.kind != "task" and data["object_id"] != self.target.pk:
            raise PermissionDenied
        self.conflict = data["revision"] != self.revision
        if self.conflict:
            raise ValidationError("记录已被更新，请重新载入后核对。")
        if self.kind == "task":
            if self.task and data["title"] == self.task.title:
                return None
            return {"title": data["title"], "reason": self.reason}
        after = _day_values(self.before, data) if self.kind == "day" else _slot_values(self.before, data)
        if after == self.before:
            return None
        return {"type": self.kind, "id": self.target.pk, "revision": self.revision, "before": self.before, "after": after}

    def save(self, values):
        if self.kind == "task":
            return scheduling.save_slot_task(self.target, self.user, values, task=self.task, consultation_confirmed=self.consultation)
        return scheduling.save_schedule(self.plan, self.user, [values], self.reason, consultation_confirmed=self.consultation)

    def context(self, position):
        path = reverse("training:plan_cell_edit", args=[self.plan.pk, self.kind, self.target.pk])
        full_editor = ""
        if self.kind == "task":
            route = "task_edit" if self.task else "slot_task_create"
            full_editor = reverse(f"training:{route}", args=[self.task.pk if self.task else self.target.pk])
            full_editor += "?" + urlencode({"entry_filters": position})
        url = reverse("training:plan_detail", args=[self.plan.pk])
        return {"plan": self.plan, "form": self.form, "kind": self.kind, "target": self.target, "day": self.day,
                "position": position, "editor_url": path, "editor_get_url": path + "?" + urlencode({"position": position}),
                "cancel_url": f"{url}?{position}", "full_editor": full_editor, "conflict": self.conflict,
                "requires_reason": self.requires_reason, "reason": self.reason, "consultation": self.consultation}


def _get_target(plan, kind, object_id):
    if kind == "day":
        return get_object_or_404(plan.schedule_days, pk=object_id)
    return get_object_or_404(TrainingScheduleSlot.objects.select_related("day__training_plan"),
                             day__training_plan=plan, pk=object_id, is_configured=True)


def _populate_batch_forms(context, user):
    plan, position = context["plan"], context["week_position"]
    choices_by_kind = {}

    def cell(kind, target):
        editor = CellEdit(plan, user, kind, target, use_projection=True)
        if kind != "task":
            fields = ("duty_coaches",) if kind == "day" else ("coaches",)
            if kind not in choices_by_kind:
                choices_by_kind[kind] = {name: list(editor.form.fields[name].choices) for name in fields}
            for name, choices in choices_by_kind[kind].items():
                editor.form.fields[name].choices = choices
        return editor.context(position)

    for day in context["days"]:
        if context["batch_editing"] == "schedule":
            day.batch_day = cell("day", day)
        for slot in day.matching_slots:
            if context["batch_editing"] == "schedule" and slot.can_schedule:
                slot.batch_schedule = cell("slot", slot)
            if context["batch_editing"] == "task" and (slot.can_fill or any(task.can_edit for task in slot.visible_tasks)):
                slot.batch_task = cell("task", slot)


@require_http_methods(["GET", "POST"])
def edit_cell(request, pk, kind, object_id):
    from django.contrib import messages

    if kind not in {"day", "slot", "task"}:
        raise PermissionDenied
    bound = request.method == "POST"
    original = request.POST if bound else request.GET
    params = plan_query(QueryDict(original.get("position", "")))
    params.pop("editing", None)
    plan = get_object_or_404(scheduling.visible_plans(request.user), pk=pk)
    with transaction.atomic():
        if bound:
            plan = get_object_or_404(TrainingPlan.objects.select_for_update(), pk=pk)
        editor = CellEdit(plan, request.user, kind, _get_target(plan, kind, object_id), request.POST if bound else None)
        saved = False
        if bound:
            try:
                values = editor.prepare()
                result = editor.save(values) if values else None
            except ValidationError as exc:
                if not editor.form.errors:
                    editor.form.add_error(None, exc.messages)
                if any("原因" in message or "线下沟通" in message for message in exc.messages):
                    editor.requires_reason = True
            else:
                saved = True
    params["day"] = editor.day.date.isoformat()
    position = params.urlencode()
    if saved:
        message = ("已提交审批，批准前原安排继续有效。" if isinstance(result, TrainingScheduleChange) else
                   ("任务已保存。" if kind == "task" else "排班已保存。"))
        if not request.htmx:
            messages.success(request, message)
            return redirect(editor.context(position)["cancel_url"])
        context = week_context(request, plan, params) | {"week_message": message}
        response = render(request, "training/plan_week_grid.html", context)
        response["HX-Retarget"] = "#plan-week"
        response["HX-Reswap"] = "outerHTML"
        response["HX-Trigger-After-Swap"] = "planCellSaved"
        return response
    return render(request, "training/plan_cell_form.html" if request.htmx else "training/plan_cell_page.html",
                  editor.context(position) | {"inline_request": bool(request.htmx)})
