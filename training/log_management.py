"""训练日志列表筛选与固定名单删除。"""

import hashlib
import json
from pathlib import Path

from django import forms
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Q, Subquery
from django.urls import reverse
from django.utils import timezone

from accounts.services.user_management import normalize_ids
from accounts.services.users import get_user_display_name
from core.utils.forms import StyledFormMixin

from .models import TrainingChangeRecord, TrainingCycleMember, TrainingLog, TrainingLogDraft, TrainingPlan
from .selectors import (
    log_plan_choices, log_plan_is_ongoing, log_reporting_plans, plan_priority_order, training_log_list_plans_for,
    training_logs_deletable_by, training_logs_visible_to,
)
from .training_return import log_filter_query

SALT = "training.log-deletion"


class LogFilterForm(StyledFormMixin, forms.Form):
    q = forms.CharField(label="搜索日志", required=False, widget=forms.TextInput(attrs={
        "type": "search", "placeholder": "姓名、拼音、学号、主题、摘要或文件名",
    }))
    plan = forms.ChoiceField(label="训练计划", required=False)
    date_from = forms.DateField(label="训练日期从", required=False,
                                widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    date_to = forms.DateField(label="训练日期至", required=False,
                              widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    member_role = forms.ChoiceField(label="周期身份", required=False,
                                    choices=[("", "全部周期身份"), *TrainingCycleMember.Role.choices])

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone.localdate()
        plans = training_log_list_plans_for(user, today).order_by(plan_priority_order(today), "-start_date", "-pk")
        self.plans = {str(plan.pk): plan for plan in plans}
        reportable = set(log_reporting_plans(today).values_list("pk", flat=True)) if user.is_superuser else None
        self.default_plan = next((plan for plan in self.plans.values() if log_plan_is_ongoing(plan, today)
                                  and (reportable is None or plan.pk in reportable)), None)
        self.fields["plan"].choices = [
            ("", "自动选择进行中的计划"), *log_plan_choices(self.plans.values(), today), ("all", "全部日志"),
        ]
        if user.is_superuser:
            self.fields["plan"].choices.append(("unassigned", "待确认所属计划"))

    def selected_plan(self):
        chosen = self.cleaned_data.get("plan")
        return self.plans.get(chosen) if chosen else self.default_plan

    def clean(self):
        data = super().clean()
        if data.get("date_from") and data.get("date_to") and data["date_from"] > data["date_to"]:
            self.add_error("date_to", "结束日期不能早于开始日期。")
        return data


class LogDeleteActionForm(StyledFormMixin, forms.Form):
    operation = forms.ChoiceField(label="操作", choices=[("", "请选择操作"), ("delete", "删除所选日志")],
                                   widget=forms.Select(attrs={"data-bulk-operation": ""}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["operation"].widget.attrs["class"] = "select select-sm w-auto"


def filter_training_logs(actor, data, *, form=None):
    if form is None:
        form = LogFilterForm(data, user=actor)
    if not form.is_valid():
        raise ValidationError([error for errors in form.errors.values() for error in errors])
    queryset = training_logs_visible_to(actor)
    if not actor.is_active or not actor.has_perm("training.view_traininglog"):
        queryset = queryset.none()
    membership = TrainingCycleMember.objects.filter(
        user_id=OuterRef("author_id"), training_cycle_id=OuterRef("training_cycle_id"),
    )
    queryset = queryset.annotate(member_role=Subquery(membership.values("role")[:1]))
    values = form.cleaned_data
    if values["plan"] == "unassigned":
        queryset = queryset.filter(training_plan__isnull=True)
    elif values["plan"] != "all":
        plan = form.selected_plan()
        if plan is None:
            return queryset.none()
        queryset = queryset.filter(training_plan=plan)
    if values["q"]:
        from accounts.services.users import user_name_search_ids
        from django.contrib.auth import get_user_model

        query = values["q"]
        authors = get_user_model().objects.filter(pk__in=queryset.values("author_id"))
        queryset = queryset.filter(
            Q(author_id__in=user_name_search_ids(authors, query))
            | Q(author__profile__student_id__icontains=query) | Q(topic__icontains=query)
            | Q(summary__icontains=query) | Q(document__icontains=query)
        )
    if values["date_from"]:
        queryset = queryset.filter(training_date__gte=values["date_from"])
    if values["date_to"]:
        queryset = queryset.filter(training_date__lte=values["date_to"])
    if values["member_role"]:
        queryset = queryset.filter(member_role=values["member_role"])
    return queryset


def can_manage_log_deletions(actor):
    return actor.is_active and actor.has_perms([
        "training.view_traininglog", "training.delete_traininglog", "training.delete_all_traininglog",
    ])


def _require_manager(actor):
    actor = get_user_model().objects.get(pk=actor.pk)
    if not can_manage_log_deletions(actor):
        raise PermissionDenied
    return actor


def log_list_return_url(query):
    url = reverse("training:log_list")
    filters = log_filter_query("list", query)
    return f"{url}?{filters}" if filters else url


def _logs(actor, ids, *, lock=False):
    targets = TrainingLog.objects.filter(pk__in=ids)
    if lock:
        lock_log_plans(targets)
    logs = list(training_logs_deletable_by(actor, targets).select_related("author__profile", "training_cycle").order_by("pk"))
    if len(logs) != len(ids):
        raise ValidationError("部分日志已删除或无权访问，请返回列表重新选择。")
    return logs


def lock_log_plans(logs):
    list(logs.order_by("pk").select_for_update().values_list("pk", flat=True))
    plan_ids = logs.exclude(training_plan__isnull=True).values("training_plan_id")
    return list(TrainingPlan.objects.filter(pk__in=plan_ids).order_by("pk").select_for_update())


@transaction.atomic
def delete_training_logs(*, actor, ids):
    actor = get_user_model().objects.get(pk=actor.pk)
    for log in _logs(actor, ids, lock=True):
        log.delete()


@transaction.atomic
def set_plan_log_lock(*, actor, plan_id, locked):
    if not actor.is_active or not actor.is_superuser:
        raise PermissionDenied
    plan = TrainingPlan.objects.select_for_update().get(pk=plan_id)
    if locked and not plan.published_at:
        raise ValidationError("只能归档锁定已发布计划的日志。")
    if plan.logs_locked == locked:
        return
    plan.logs_locked = locked
    plan.save(update_fields=["logs_locked", "updated_at"])
    TrainingChangeRecord.objects.create(
        training_plan=plan, actor=actor, action="锁定训练日志" if locked else "解锁训练日志",
        before={"训练日志已归档锁定": not locked}, after={"训练日志已归档锁定": locked},
    )


def legacy_log_plan_choices(log):
    return TrainingPlan.objects.filter(
        training_cycle_id=log.training_cycle_id, start_date__lte=log.training_date, end_date__gte=log.training_date,
    ).select_related("training_cycle__skill_project").order_by("-start_date", "pk")


class LegacyLogPlanForm(StyledFormMixin, forms.Form):
    plan = forms.ModelChoiceField(queryset=TrainingPlan.objects.none(), label="训练计划")

    def __init__(self, *args, log, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["plan"].queryset = legacy_log_plan_choices(log).filter(logs_locked=False)


def bind_legacy_log(*, actor, log_id, plan_id):
    if not actor.is_active or not actor.is_superuser:
        raise PermissionDenied
    try:
        with transaction.atomic():
            log = TrainingLog.objects.select_for_update().get(pk=log_id)
            if log.training_plan_id:
                raise ValidationError("这份日志已经绑定训练计划。")
            plan = legacy_log_plan_choices(log).select_related(None).select_for_update().filter(pk=plan_id).first()
            if not plan or plan.logs_locked:
                raise ValidationError("请选择同周期、覆盖训练日期且未锁定的计划。")
            log.training_plan = plan
            log.save(update_fields=["training_plan", "updated_at"])
            # 已提交草稿可能与新建草稿同日同计划，保留原稿和正式日志的链接。
            if not TrainingLogDraft.objects.filter(author_id=log.author_id, training_plan=plan, training_date=log.training_date).exists():
                TrainingLogDraft.objects.filter(submitted_log=log).update(training_plan=plan)
            TrainingChangeRecord.objects.create(
                training_plan=plan, actor=actor, action="确认历史训练日志所属计划", after={"训练日志编号": log.pk},
            )
    except IntegrityError as exc:
        raise ValidationError("该作者在此计划同一天已有日志，或有同名日志文件。") from exc


def _digest(logs):
    state = [[log.pk, log.author_id, get_user_display_name(log.author), log.author.username,
              log.training_cycle_id, log.training_cycle.name, str(log.training_date),
              log.topic, log.summary, log.document.name, log.updated_at.isoformat()]
             for log in logs]
    return hashlib.sha256(json.dumps(state, ensure_ascii=False).encode()).hexdigest()


def preview_log_deletion(*, actor, ids, return_query=""):
    actor = _require_manager(actor)
    ids = normalize_ids(ids)
    logs = _logs(actor, ids)
    token = signing.dumps({"actor": actor.pk, "ids": ids, "digest": _digest(logs),
                           "return_query": return_query}, salt=SALT, compress=True)
    return {"token": token, "count": len(logs), "return_query": return_query,
            "rows": [{"author": get_user_display_name(log.author),
                      "date": log.training_date, "cycle": log.training_cycle.name,
                      "filename": Path(log.document.name).name if log.document else "未附文件"}
                     for log in logs]}


@transaction.atomic
def confirm_log_deletion(*, actor, token):
    actor = _require_manager(actor)
    try:
        data = signing.loads(token, salt=SALT, max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError("删除预览已失效，请返回列表重新选择。") from exc
    if data["actor"] != actor.pk:
        raise ValidationError("操作所属用户已变化，请重新预览。")
    logs = _logs(actor, data["ids"], lock=True)
    if _digest(logs) != data["digest"]:
        raise ValidationError("所选日志已变化，请重新预览后确认删除。")
    for log in logs:
        log.delete()
    return data["return_query"]
