"""计划内日程和任务列表，所有任务内容先经统一 selector 收窄。"""

import django_tables2 as tables
from django.db.models import Q
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from core.tables import BaseTable, BaseDateColumn
from accounts.services.users import get_user_display_name, get_user_full_info
from . import scheduling
from .models import TrainingScheduleSlot
from .process import personal_tasks_for
from .selectors import visible_training_tasks_for


class ScheduleDayTable(BaseTable):
    selection = tables.Column(
        empty_values=(),
        verbose_name=mark_safe(
            '<input type="checkbox" class="checkbox checkbox-sm" aria-label="全选当前页可操作时段" data-select-page>'
        ),
        orderable=False,
    )
    date = BaseDateColumn(verbose_name="日期 / 星期", orderable=False)
    early = tables.Column(empty_values=(), verbose_name="早读", orderable=False)
    morning = tables.Column(empty_values=(), verbose_name="上午", orderable=False)
    afternoon = tables.Column(empty_values=(), verbose_name="下午", orderable=False)
    evening = tables.Column(empty_values=(), verbose_name="晚上", orderable=False)

    class Meta(BaseTable.Meta):
        template_name = "training/day_table.html"
        row_attrs = {"id": lambda record: f"entry-day-{record.pk}", "class": lambda record: "bg-base-200/40" if record.is_past else ""}

    def __init__(self, *args, user, plan, **kwargs):
        self.user, self.plan = user, plan
        super().__init__(*args, **kwargs)
        self.columns.hide("selection")

    def render_selection(self, record):
        return format_html_join("", '<label class="flex items-center gap-1 whitespace-nowrap text-xs"><input class="checkbox checkbox-xs" type="checkbox" name="slots" value="{}" data-row-selection>{}</label>',
            ((slot.pk, slot.get_period_display()) for slot in record.matching_slots if slot.is_configured and (slot.can_schedule or slot.can_fill)))

    def render_date(self, record):
        from django.urls import reverse
        from urllib.parse import urlencode

        label = format_html('<span class="whitespace-nowrap">{} 星期{}</span>', record.date.isoformat(), "一二三四五六日"[record.date.weekday()])
        summary = format_html('<div>{}</div><div class="mt-2 text-sm">值班：{}</div><div class="mt-1 whitespace-pre-wrap text-sm">{}</div>', label, record.duty_label, record.visible_note)
        links = []
        if scheduling.can_schedule(self.user, self.plan) and self.plan.published_at:
            url = reverse("training:schedule_edit", args=[self.plan.pk]) + f"?days={record.pk}&day_only=1{record.editor_suffix}"
            links.append((url, url, "schedule-editor", "编辑全天排班"))
        if record.can_edit_tasks:
            url = reverse("training:day_task_edit", args=[self.plan.pk, record.pk])
            links.append((url, url, "task-editor", "编辑全天任务"))
        publication_action = ""
        if self.plan.published_at and scheduling.can_schedule(self.user, self.plan):
            route, caption = None, None
            if not record.schedule_published_at:
                route, caption = "schedule_day_publish", "发布当天排班"
            elif scheduling.privileged(self.user):
                route, caption = "schedule_day_withdraw", "撤回当天排班"
            if route:
                url = reverse(f"training:{route}", args=[self.plan.pk, record.pk])
                query = self.request.GET.copy()
                query.pop("fragment", None)
                if query:
                    url += "?" + urlencode({"return_query": query.urlencode()})
                publication_action = format_html('<div><a class="link text-xs" href="{}">{}</a></div>', url, caption)
        return format_html("{}{}{}", summary, format_html_join(
            "", '<div><a class="link text-xs" href="{}" hx-get="{}" hx-target="#{}">{}</a></div>', links
        ), publication_action)

    def cell(self, record, period):
        from .schedule_entries import render_slot
        return render_slot(self, record, period)

    def render_early(self, record):
        return self.cell(record, "early")

    def render_morning(self, record):
        return self.cell(record, "morning")

    def render_afternoon(self, record):
        return self.cell(record, "afternoon")

    def render_evening(self, record):
        return self.cell(record, "evening")

    def render_duty(self, record):
        return record.duty_label

    def render_note(self, record):
        return record.visible_note


def plan_context(view, context):
    user, plan = view.request.user, view.object
    tasks = (
        visible_training_tasks_for(user)
        .filter(training_plan=plan)
        .select_related("schedule_slot__primary_domain", "schedule_slot__day")
    )
    filters = view.request.GET
    if query := filters.get("q", "").strip():
        tasks = tasks.filter(title__icontains=query)
    for param, field in (
        ("date", "planned_date"),
        ("period", "schedule_slot__period"),
        ("domain", "schedule_slot__primary_domain_id"),
        ("coach", "schedule_slot__coaches"),
    ):
        value = filters.get(param, "")
        if value:
            if param == "domain" and value in scheduling.SPECIAL_DOMAIN_KINDS:
                tasks = tasks.filter(schedule_slot__kind=scheduling.SPECIAL_DOMAIN_KINDS[value])
            elif param in {"domain", "coach"} and not value.isdecimal():
                tasks = tasks.none()
            elif param == "date":
                from datetime import date

                try:
                    date.fromisoformat(value)
                except ValueError:
                    tasks = tasks.none()
                else:
                    tasks = tasks.filter(**{field: value})
            else:
                tasks = tasks.filter(**{field: value})
    from .schedule_entries import entry_context
    entries = entry_context(view, ScheduleDayTable)
    table, is_tasks = entries["table"], entries["task_tab"]
    staff = scheduling.staff(user, plan)
    from .log_exemptions import ACTIONS as LOG_EXEMPTION_ACTIONS

    history = plan.change_records.exclude(action__in=LOG_EXEMPTION_ACTIONS.values()).select_related("actor__profile", "task")
    if not staff:
        history = history.filter(task__schedule_slot__coaches=user).distinct()
    from .schedule_history import decorate_history

    change_query = plan.schedule_changes.select_related(
        "requested_by__profile", "reviewed_by__profile", "training_plan"
    ).prefetch_related("attachments")
    if not staff:
        change_query = change_query.filter(Q(confirmation_users=user) | Q(requested_by=user)).distinct()
    from django.core.paginator import Paginator

    history_page = Paginator(history, 10).get_page(view.request.GET.get("history_page"))
    history, changes = decorate_history(history_page.object_list, change_query[:50])
    from .change_workflow import can_review, pending_coach_ids
    from django.contrib.auth import get_user_model
    confirmer_ids = {step["user_id"] for change in changes for step in change.confirmations}
    names = {person.pk: get_user_display_name(person) for person in
             get_user_model().objects.filter(pk__in=confirmer_ids).select_related("profile")}
    for change in changes:
        change.training_plan = plan
        change.can_review = can_review(user, change)
        pending = pending_coach_ids(change)
        change.review_stage = "coach" if pending else "final"
        change.waiting_for = "、".join(names.get(pk, "教练") for pk in pending) if pending else "计划审批人员或超级管理员"
        for step in change.confirmations:
            step["display_name"] = names.get(step["user_id"], "教练")
    configured_periods = set(TrainingScheduleSlot.Period.values)
    context.update(
        table=table,
        task_tab=is_tasks,
        can_schedule=scheduling.can_schedule(user, plan),
        can_see_management=staff,
        can_manage=scheduling.plan_manager(user, plan),
        can_approve=scheduling.can_approve(user, plan),
        periods=[(value, label) for value, label in TrainingScheduleSlot.Period.choices if value in configured_periods],
        filter_domains=plan.training_cycle.skill_tree_version_links.select_related("technical_domain"),
        filter_coaches=plan.training_cycle.members.filter(role="coach").select_related("user__profile"),
        history=history,
        history_page=history_page,
        changes=changes,
        legacy_tasks=tasks.filter(schedule_slot__isnull=True),
        can_attach=scheduling.task_manager(user, plan) and user.has_perm("training.change_trainingtask"),
        personal_tasks=personal_tasks_for(user).filter(training_plan=plan),
    )
    from django.urls import reverse
    from core.utils.listing import list_filter_active_items

    filter_url = reverse("training:plan_detail", args=[plan.pk])
    context.update(plan_filter_context(plan, filters))
    tab = "details" if is_tasks else "schedule"
    context.update(
        list_filter_url=filter_url,
        list_filter_target_id="list-results",
        list_filter_hidden_fields=[{"name": "tab", "value": tab}, {"name": "fragment", "value": "results"}],
    )
    filter_names = {control["name"] for control in context["list_filter_controls"]}

    def filter_link(**updates):
        query = filters.copy()
        for name in tuple(query):
            if name not in (filter_names | {"sort"}) or name in updates:
                query.pop(name)
        query["tab"] = tab
        return f"{filter_url}?{query.urlencode()}"

    context.update(
        list_filter_active_items=list_filter_active_items(context["list_filter_controls"], filter_link, date_range_label="训练日期"),
        list_filter_has_search=bool(filters.get("q", "").strip()),
        list_filter_reset_url=filter_link(**dict.fromkeys(filter_names, "")),
    )
    from django import forms

    options = [("", "请选择操作")]
    if scheduling.can_schedule(user, plan):
        options += [("schedule", "批量排班"), ("copy", "复制排班"), ("clear", "清空排班"), ("unused", "设为不安排")]
    if user.has_perm("training.add_trainingtask"):
        options.append(("tasks", "批量填写任务"))
    bulk_form = forms.Form()
    bulk_form.fields["operation"] = forms.ChoiceField(
        label="操作",
        choices=options,
        widget=forms.Select(attrs={"class": "select select-sm", "data-bulk-operation": ""}),
    )
    context["operation_field"] = bulk_form["operation"]
    context.update(entries)
    return context


def plan_filter_context(plan, filters):
    links = plan.training_cycle.skill_tree_version_links.select_related("technical_domain")
    members = plan.training_cycle.members.filter(role="coach").select_related("user__profile")
    domains = [(link.technical_domain_id, link.technical_domain) for link in links] + scheduling.SPECIAL_DOMAIN_CHOICES
    coaches = [(member.user_id, get_user_full_info(member.user)) for member in members]
    specs = [
        ("q", "搜索任务或日备注", "search", [], "搜索任务或日备注"),
        ("date_from", "开始日期", "date", [], "从"),
        ("date_to", "结束日期", "date", [], "至"),
        ("period", "时段", "select", TrainingScheduleSlot.Period.choices, ""),
        ("domain", "领域", "select", domains, ""),
        ("coach", "负责教练", "select", coaches, ""),
        ("state", "排班状态", "select", [("pending", "待排班"), ("scheduled", "已排班")], ""),
        ("mine", "负责范围", "select", [("1", "我负责的时段")], ""),
    ]
    controls = [
        {"name": name, "label": label, "type": kind, "value": filters.get(name, ""),
         "placeholder": placeholder, "empty_label": f"全部{label}",
         "choices": [{"value": str(value), "label": str(choice)} for value, choice in choices]}
        for name, label, kind, choices, placeholder in specs
    ]
    controls.append({"name": "weekday", "label": "星期", "type": "checkboxes", "values": filters.getlist("weekday"),
                     "choices": [{"value": str(index), "label": "星期" + label} for index, label in enumerate("一二三四五六日")]})
    return {"list_filter_controls": controls}
