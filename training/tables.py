from pathlib import Path

import django_tables2 as tables
from django.urls import reverse
from django.utils.html import format_html
from django.utils import timezone
from django.template.loader import render_to_string
from django.utils.safestring import mark_safe

from accounts.services.users import get_user_display_name
from core.tables import ActionsColumn, BaseDateColumn, BaseDateTimeColumn, BaseTable, DetailLinkColumn
from core.templatetags.date_display import keep_date_parts

from .models import TrainingCycle, TrainingCycleMember, TrainingLog, TrainingPlan, TrainingTask
from .models import TrainingLogTemplate
from .training_return import with_log_source


class TrainingLogTemplateTable(BaseTable):
    created_at = BaseDateTimeColumn()
    updated_at = BaseDateTimeColumn()
    actions = ActionsColumn(
        "training:log_template_download", "training:log_template_edit", "training:log_template_delete",
        view_label="下载", view_perm="training.view_traininglogtemplate",
        edit_perm="training.change_traininglogtemplate", delete_perm="training.delete_traininglogtemplate",
        delete_confirm_title="删除日志模板", delete_confirm_message="确认删除此模板及其文件？已提交的训练日志不受影响。",
    )

    class Meta(BaseTable.Meta):
        model = TrainingLogTemplate
        fields = ["name", "training_cycle", "is_active", "order", "created_at", "updated_at", "actions"]


class TrainingCycleTable(BaseTable):
    name = DetailLinkColumn("training:cycle_detail", verbose_name="周期名称")
    start_date = BaseDateColumn()
    end_date = BaseDateColumn()
    actions = ActionsColumn(edit_url="training:cycle_edit", edit_perm="training.change_trainingcycle")

    class Meta(BaseTable.Meta):
        model = TrainingCycle
        fields = ["code", "name", "skill_project", "start_date", "end_date", "status", "actions"]


class TrainingPlanTable(BaseTable):
    def render_title(self, value, record):
        audience = record.implementation_audience
        if not audience:
            return value
        return format_html("<strong>{}</strong> · {}", audience, record.compact_date_title)

    def value_title(self, value):
        return value

    def render_status(self, record):
        return record.display_status

    def render_board_status(self, value):
        return "是" if value else "否"

    title = DetailLinkColumn(
        "training:plan_detail", verbose_name="计划标题", accessor="list_title",
        order_by=("implementation_audience", "start_date", "end_date", "pk"),
    )
    start_date = BaseDateColumn()
    end_date = BaseDateColumn()
    board_status = tables.Column(accessor="is_on_board", verbose_name="是否上屏", orderable=False)
    actions = ActionsColumn(edit_url="training:plan_edit", edit_perm="training.change_trainingplan",
                            edit_allowed_attr="can_edit")

    class Meta(BaseTable.Meta):
        model = TrainingPlan
        fields = ["title", "implementation_audience", "training_cycle", "start_date", "end_date", "status", "board_status", "actions"]


class TrainingTaskTable(BaseTable):
    title = DetailLinkColumn("training:task_detail", verbose_name="任务标题")
    planned_date = BaseDateColumn()
    actions = ActionsColumn(edit_url="training:task_edit", edit_perm="training.change_trainingtask", edit_allowed_attr="can_edit")

    class Meta(BaseTable.Meta):
        model = TrainingTask
        fields = ["planned_date", "title", "training_plan", "priority", "status", "actions"]


class TrainingLogActionsColumn(ActionsColumn):
    def render(self, record, table, **kwargs):
        request = getattr(table, "request", None)
        user = getattr(request, "user", None)
        actions = []
        if user and user.has_perm("training.change_traininglog") and getattr(record, "can_edit", False):
            actions.append({"href": reverse("training:log_edit", args=[record.pk]), "label": "编辑",
                            "variant_class": "btn-soft btn-warning"})
        confirm_actions = []
        if user and getattr(record, "can_delete", False):
            confirm_actions.append({"modal_id": f"delete-log-{record.pk}", "label": "删除", "variant_class": "btn-soft btn-error"})
        return mark_safe(render_to_string("components/table_actions.html", {
            "actions": actions, "confirm_actions": confirm_actions, "defer_confirm_modals": True,
        }, request=request))


class TrainingLogSelectionColumn(tables.CheckBoxColumn):
    def render(self, value, bound_column, record):
        if not record.can_delete:
            return ""
        return super().render(value, bound_column, record)


class TrainingLogTable(BaseTable):
    selection = TrainingLogSelectionColumn(accessor="pk", orderable=False, attrs={
        "th__input": {"class": "checkbox checkbox-sm", "aria-label": "全选当前页", "data-select-page": ""},
        "td__input": {"class": "checkbox checkbox-sm", "name": "logs", "aria-label": "选择日志", "data-row-selection": ""},
    })
    training_date = BaseDateColumn()
    member_role = tables.Column(verbose_name="周期身份", empty_values=())
    created_at = BaseDateTimeColumn(verbose_name="提交时间", format="Y-m-d H:i")

    document = tables.Column(verbose_name="日志附件", empty_values=(), orderable=False)
    actions = TrainingLogActionsColumn()

    def __init__(self, *args, **kwargs):
        self.can_bulk_delete = kwargs.pop("can_bulk_delete", False)
        self.return_query = kwargs.pop("return_query", "")
        super().__init__(*args, **kwargs)
        if not self.can_bulk_delete:
            self.columns.hide("selection")

    def render_member_role(self, value):
        return dict(TrainingCycleMember.Role.choices).get(value, "未关联")

    def render_created_at(self, value, record):
        displayed = timezone.localtime(value).strftime("%Y-%m-%d %H:%M")
        if record.is_backfill:
            return format_html(
                '<span class="text-warning" title="历史补交日志的提交时间" aria-label="历史补交日志，提交时间{}">{}</span>',
                displayed, keep_date_parts(displayed),
            )
        return keep_date_parts(displayed)

    def render_author(self, value):
        return get_user_display_name(value)

    def render_document(self, record):
        label = Path(record.document.name).name if record.document else record.topic or "训练日志"
        link = format_html(
            '<a class="link link-primary break-all" href="{}">{}</a>',
            with_log_source(reverse("training:log_detail", args=[record.pk]), "list", self.return_query), label,
        )
        return link if record.document else format_html('{} <span class="text-base-content/60">（未附文件）</span>', link)

    class Meta(BaseTable.Meta):
        model = TrainingLog
        fields = ["selection", "training_date", "training_cycle", "author", "member_role", "created_at", "document", "actions"]
        order_by = ("-training_date", "-created_at")
