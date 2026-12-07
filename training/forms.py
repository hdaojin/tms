from __future__ import annotations

from datetime import timedelta

from django import forms
from django.utils import timezone
from django.utils.html import format_html
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.urls import reverse

from core.uploads import TRAINING_LOG_UPLOAD_SPEC
from core.utils.forms import StyledFormMixin
from standards.forms import DefaultSkillProjectFormMixin
from standards.models import Skill, SkillProject, SkillTreeVersion, TechnicalDomain

from .models import (
    TaskExecution,
    TrainingCycle,
    TrainingCycleMember,
    TrainingLog,
    TrainingLogTemplate,
    TrainingPlan,
    TrainingTask,
    TrainingTaskCoach,
    TrainingTaskDomain,
    TrainingTaskSkill,
)
from .services import (
    publish_training_task, save_cycle_tree_versions, save_training_log, validate_cycle_tree_versions, validate_new_log,
)
from .log_files import DUPLICATE_LOG_MESSAGE, build_log_filename
from .plan_people import PlanStaffSelect, eligible_staff


User = get_user_model()


class TrainingLogTemplateForm(StyledFormMixin, forms.ModelForm):
    class Meta:
        model = TrainingLogTemplate
        fields = ["name", "training_cycle", "file", "description", "order", "is_active"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["file"].widget.attrs.update(TRAINING_LOG_UPLOAD_SPEC.widget_attrs())
        self.fields["file"].help_text = TRAINING_LOG_UPLOAD_SPEC.help_text("上传日志模板")
        # 替换是可选操作，不允许清空必需文件。
        self.fields["file"].widget = forms.FileInput(attrs=self.fields["file"].widget.attrs)

    def _get_validation_exclusions(self):
        exclusions = super()._get_validation_exclusions()
        if self.instance.pk and not self.files.get("file"):
            exclusions.add("file")
        return exclusions


class TrainingLogStatisticsForm(forms.Form):
    STATUSES = (("missing", "仅看欠交"),)

    plan = forms.ModelChoiceField(label="训练计划", queryset=TrainingPlan.objects.none(), required=False)
    q = forms.CharField(label="搜索人员", max_length=100, required=False)
    date_from = forms.DateField(label="训练日期从", required=False)
    date_to = forms.DateField(label="训练日期至", required=False)
    status = forms.ChoiceField(label="提交状态", choices=STATUSES, required=False)

    def __init__(self, *args, plans, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["plan"].queryset = plans

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get("date_from"), cleaned.get("date_to")
        if start and end and start > end:
            self.add_error("date_to", "结束日期不能早于开始日期。")
        return cleaned


class CycleMemberAddForm(StyledFormMixin, forms.Form):
    users = forms.ModelMultipleChoiceField(label="用户", queryset=User.objects.filter(is_active=True))
    role = forms.ChoiceField(label="周期身份", choices=TrainingCycleMember.Role.choices)
    is_current = forms.BooleanField(label="设为当前周期", required=False,
                                   help_text="将替换所选用户原来的当前周期。")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from accounts.services.users import get_user_display_name
        self.fields["users"].label_from_instance = get_user_display_name


class CycleMemberEditForm(StyledFormMixin, forms.Form):
    role = forms.ChoiceField(label="周期身份", choices=TrainingCycleMember.Role.choices)
    is_current = forms.BooleanField(label="设为当前周期", required=False,
                                   help_text="勾选将替换该用户原来的当前周期；取消则清除本周期的当前标记。")


class TrainingCycleForm(DefaultSkillProjectFormMixin, StyledFormMixin, forms.ModelForm):
    class Meta:
        model = TrainingCycle
        fields = [
            "skill_project",
            "parent",
            "code",
            "name",
            "status",
            "start_date",
            "end_date",
            "description",
        ]
        widgets = {
            "start_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "end_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "description": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        project = None
        if self.is_bound and self.data.get("skill_project"):
            project = SkillProject.objects.filter(pk=self.data.get("skill_project")).first()
        if project is None and self.instance.pk:
            project = self.instance.skill_project
        if project is None:
            project = self.initial.get("skill_project")
            if project and not getattr(project, "pk", None):
                project = SkillProject.objects.filter(pk=project).first()
        if getattr(project, "pk", None):
            self.fields["parent"].queryset = TrainingCycle.objects.filter(skill_project=project).exclude(
                pk=self.instance.pk or None
            )
        else:
            self.fields["parent"].queryset = TrainingCycle.objects.none()
        context_url = reverse("training:cycle_parent_field")
        if self.instance.pk:
            context_url += f"?cycle_id={self.instance.pk}"
        self.fields["skill_project"].widget.attrs.update(
            {
                "hx-get": context_url,
                "hx-target": "#cycle-parent-context",
                "hx-trigger": "change",
                "hx-include": "closest form",
            }
        )

    def clean(self):
        cleaned = super().clean()
        if not self.instance.pk and cleaned.get("status") != TrainingCycle.Status.PLANNING:
            self.add_error("status", "新建周期必须先保存为筹备中，再按顺序推进状态。")
        return cleaned

    @transaction.atomic
    def save(self, commit=True):
        cycle = super().save(commit=False)
        if not commit:
            return cycle
        if cycle.pk:
            TrainingCycle.objects.select_for_update().get(pk=cycle.pk)
        cycle.save()
        self.save_m2m()
        return cycle


class TrainingCycleTreeVersionsForm(StyledFormMixin, forms.Form):
    def __init__(self, *args, cycle, **kwargs):
        super().__init__(*args, **kwargs)
        self.cycle = cycle
        existing_links = {
            link.technical_domain_id: link
            for link in cycle.skill_tree_version_links.select_related("technical_domain", "skill_tree_version")
        }
        if cycle.parent_id:
            domains = TechnicalDomain.objects.filter(
                pk__in=cycle.parent.skill_tree_version_links.values("technical_domain_id")
            )
        else:
            domains = TechnicalDomain.objects.filter(
                models.Q(skill_project=cycle.skill_project, is_active=True) | models.Q(pk__in=existing_links)
            )
        self.version_fields = []
        locked = cycle.skill_tree_bindings_locked
        for domain in domains.order_by("order", "code", "pk"):
            field_name = f"tree_version_{domain.pk}"
            field = forms.ModelChoiceField(
                label=f"{domain.name}技能树版本",
                queryset=SkillTreeVersion.objects.filter(technical_domain=domain).select_related(
                    "technical_domain"
                ).order_by("-is_current", "-created_at", "-pk"),
                required=False,
                empty_label="不纳入当前周期",
                disabled=locked and (domain.pk in existing_links or not cycle.can_add_skill_tree_bindings),
            )
            if domain.pk in existing_links:
                field.initial = existing_links[domain.pk].skill_tree_version
            field.widget.attrs["class"] = "select w-full"
            self.fields[field_name] = field
            self.version_fields.append((field_name, domain))

    def clean(self):
        cleaned = super().clean()
        if self.errors:
            return cleaned
        selected = {
            domain.pk: cleaned.get(field_name)
            for field_name, domain in self.version_fields
            if cleaned.get(field_name) is not None
        }
        validate_cycle_tree_versions(self.cycle, selected)
        cleaned["selected_tree_versions"] = selected
        return cleaned

    def save(self):
        return save_cycle_tree_versions(self.cycle, self.cleaned_data["selected_tree_versions"])


class TrainingPlanCycleSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        if isinstance(value, forms.models.ModelChoiceIteratorValue):
            cycle = value.instance
            option["attrs"].update({"data-cycle-name": cycle.name, "data-skill-project": cycle.skill_project.name})
        return option


class TrainingPlanForm(StyledFormMixin, forms.ModelForm):
    is_priority = forms.BooleanField(
        label="设为优先计划", required=False, show_hidden_initial=True,
        help_text="全站最多一份。勾选后保存会替换原优先计划，计划发布并进入有效日期后优先生效。",
    )
    board_enabled = forms.BooleanField(
        label="加入训练大屏", required=False,
        help_text="计划和当天排班发布后，免登录大屏可查看计划名称、当天时段与领域、负责教练和值班教练姓名、已发布任务标题及选手任务执行的匿名汇总。撤回计划发布会清除此设置。",
    )
    board_show_task_details = forms.BooleanField(
        label="公开任务详细内容", required=False,
        help_text="加入大屏时可额外公开已发布任务的子任务标题、限字的训练内容概述和训练目标。取消加入大屏会同时关闭此项。",
    )
    board_original = forms.ChoiceField(
        choices=(("off", "未加入"), ("summary", "仅公开基本信息"), ("details", "公开任务详细内容")),
        required=False, widget=forms.HiddenInput,
    )

    class Meta:
        model = TrainingPlan
        fields = ["training_cycle", "implementation_audience", "start_date", "end_date", *TrainingPlan.TIME_FIELDS, "objective", "schedulers", "approvers"]
        widgets = {
            "training_cycle": TrainingPlanCycleSelect(attrs={"class": "select w-full"}),
            "start_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "end_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "objective": forms.Textarea(attrs={"rows": 4}),
            "schedulers": PlanStaffSelect(),
            "approvers": PlanStaffSelect(),
        }

    def __init__(self, *args, can_manage_board=False, can_manage_priority=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.replaced_priority_title = ""
        if can_manage_priority:
            self.initial["is_priority"] = self.instance.is_priority
        else:
            del self.fields["is_priority"]
        if can_manage_board:
            listing = getattr(self.instance, "screen_listing", None) if self.instance.pk else None
            show_details = bool(listing and listing.show_task_details)
            self.initial.update(
                board_enabled=listing is not None,
                board_show_task_details=show_details,
                board_original=("details" if show_details else "summary") if listing else "off",
            )
        else:
            for name in ("board_enabled", "board_show_task_details", "board_original"):
                del self.fields[name]
        self.fields["training_cycle"].empty_label = "请选择训练周期"
        self.fields["training_cycle"].queryset = self.fields["training_cycle"].queryset.select_related("skill_project")
        self.fields["implementation_audience"].required = False
        self.fields["implementation_audience"].help_text = "用于训练计划和训练日志的标题。"
        unknown_periods = set()
        if self.instance.pk:
            from .models import TrainingScheduleSlot
            unknown_periods = set(TrainingScheduleSlot.objects.filter(
                day__training_plan=self.instance, is_configured=True, ends_at__isnull=True
            ).values_list("period", flat=True))
        for name in TrainingPlan.TIME_FIELDS:
            self.fields[name].required = name.startswith(("morning_", "afternoon_"))
            self.fields[name].widget = forms.TimeInput(format="%H:%M", attrs={"type": "time", "class": "input w-full"})
            if self.instance.pk and getattr(self.instance, name) is None and name.rsplit("_", 1)[0] in unknown_periods:
                self.fields[name].help_text = "历史时间缺失或不一致。符合结构修改条件时可填写。"
        if not self.instance.pk:
            from .models import TrainingPeriodConfig
            for config in TrainingPeriodConfig.objects.all():
                self.initial.setdefault(f"{config.period}_start", config.start_time)
                self.initial.setdefault(f"{config.period}_end", config.end_time)
        else:
            from .scheduling import check_plan_structure_edit

            self.fields["training_cycle"].disabled = True
            self.fields["training_cycle"].help_text = "首次保存后固定；需要改变请另建计划。"
            try:
                check_plan_structure_edit(self.instance, self.instance.start_date, self.instance.end_date)
            except forms.ValidationError as exc:
                self.structure_locked = exc.messages[0]
                for name in ("start_date", "end_date", *TrainingPlan.TIME_FIELDS):
                    self.fields[name].disabled = True
                    self.fields[name].required = False
        from accounts.services.users import annotate_identity_labels, get_user_full_info
        for name in ("schedulers", "approvers"):
            if name not in self.fields:
                continue
            field = self.fields[name]
            field.widget.plan_id = self.instance.pk
            ids = [str(pk) for pk in (self[name].value() or []) if str(pk).isdecimal()]
            eligible = eligible_staff(name, self.instance)
            eligible_ids = set(eligible.filter(pk__in=ids).values_list("pk", flat=True))
            visible = field.queryset.filter(models.Q(pk__in=eligible.values("pk")) | models.Q(pk__in=ids))
            field.widget.selected = [
                {"id": person.pk, "label": get_user_full_info(person),
                 "unavailable": person.pk not in eligible_ids}
                for person in annotate_identity_labels(visible).filter(pk__in=ids)
                .order_by("last_name", "first_name", "pk")
            ]

    def clean(self):
        cleaned = super().clean()
        for name in ("schedulers", "approvers"):
            if name not in self.fields:
                continue
            previous_ids = set(getattr(self.instance, name).values_list("pk", flat=True)) if self.instance.pk else set()
            selected_ids = {person.pk for person in cleaned.get(name, ())}
            new_ids = selected_ids - previous_ids
            eligible_ids = set(eligible_staff(name, self.instance).filter(pk__in=new_ids).values_list("pk", flat=True))
            if new_ids - eligible_ids:
                self.add_error(name, "新指定的人员必须账号有效且符合该职责的候选条件。")
            elif new_ids:
                from accounts.services.users import require_distinguishable_users
                try:
                    require_distinguishable_users(eligible_staff(name, self.instance), new_ids)
                except forms.ValidationError as exc:
                    self.add_error(name, exc)
        return cleaned

    def clean_implementation_audience(self):
        return self.cleaned_data["implementation_audience"] or self.instance.implementation_audience


class TrainingTaskForm(StyledFormMixin, forms.ModelForm):
    domains = forms.ModelMultipleChoiceField(
        label="技术领域", queryset=TechnicalDomain.objects.none(), widget=forms.CheckboxSelectMultiple
    )
    primary_domain = forms.ModelChoiceField(
        label="主要技术领域", queryset=TechnicalDomain.objects.none(), required=False
    )
    skills = forms.ModelMultipleChoiceField(
        label="技能", queryset=Skill.objects.none(), widget=forms.CheckboxSelectMultiple, required=False
    )
    primary_skill = forms.ModelChoiceField(label="主要技能", queryset=Skill.objects.none(), required=False)
    coaches = forms.ModelMultipleChoiceField(
        label="负责教练", queryset=User.objects.none(), widget=forms.CheckboxSelectMultiple
    )
    competitors = forms.ModelMultipleChoiceField(
        label="分配选手", queryset=User.objects.none(), widget=forms.CheckboxSelectMultiple, required=False
    )

    class Meta:
        model = TrainingTask
        fields = [
            "training_plan",
            "planned_date",
            "title",
            "requirements",
            "overview",
            "estimated_minutes",
            "priority",
            "status",
            "order",
        ]
        widgets = {
            "planned_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "overview": forms.Textarea(attrs={"rows": 3}),
            "requirements": forms.Textarea(attrs={"rows": 5}),
        }

    def __init__(self, *args, **kwargs):
        self.request_user = kwargs.pop("user", None)
        super().__init__(*args, **kwargs)
        from accounts.services.users import get_user_display_name
        self.fields["coaches"].label_from_instance = get_user_display_name
        self.fields["competitors"].label_from_instance = get_user_display_name
        plan = (
            self.instance.training_plan
            if self.instance.pk
            else self.initial.get("training_plan")
        )
        if plan and not getattr(plan, "pk", None):
            plan = (
                TrainingPlan.objects.filter(pk=plan)
                .select_related("training_cycle__skill_project")
                .first()
            )
        if self.is_bound and self.data.get("training_plan"):
            plan = (
                TrainingPlan.objects.filter(pk=self.data.get("training_plan"))
                .select_related("training_cycle__skill_project")
                .first()
            )
        if plan:
            project = plan.training_cycle.skill_project
            bound_domain_ids = plan.training_cycle.skill_tree_version_links.values("technical_domain_id")
            domain_queryset = TechnicalDomain.objects.filter(pk__in=bound_domain_ids, is_active=True)
            if self.instance.pk:
                domain_queryset = TechnicalDomain.objects.filter(
                    models.Q(pk__in=bound_domain_ids, is_active=True)
                    | models.Q(pk__in=self.instance.domain_links.values("technical_domain_id"))
                )
            self.fields["domains"].queryset = domain_queryset.order_by("order", "code", "pk")
            self.fields["primary_domain"].queryset = self.fields["domains"].queryset
            self.fields["skills"].queryset = Skill.objects.filter(skill_project=project, is_active=True)
            self.fields["primary_skill"].queryset = self.fields["skills"].queryset
            coaches = User.objects.filter(
                training_cycle_memberships__training_cycle=plan.training_cycle,
                training_cycle_memberships__role=TrainingCycleMember.Role.COACH,
            ).distinct()
            competitors = User.objects.filter(
                training_cycle_memberships__training_cycle=plan.training_cycle,
                training_cycle_memberships__role=TrainingCycleMember.Role.COMPETITOR,
            ).distinct()
            self.fields["coaches"].queryset = coaches
            self.fields["competitors"].queryset = competitors
        if self.instance.pk:
            self.fields["domains"].initial = self.instance.domain_links.values_list("technical_domain_id", flat=True)
            self.fields["primary_domain"].initial = (
                self.instance.domain_links.filter(role=TrainingTaskDomain.Role.PRIMARY)
                .values_list("technical_domain_id", flat=True)
                .first()
            )
            self.fields["skills"].initial = self.instance.skill_links.values_list("skill_id", flat=True)
            self.fields["primary_skill"].initial = (
                self.instance.skill_links.filter(role=TrainingTaskSkill.Role.PRIMARY)
                .values_list("skill_id", flat=True)
                .first()
            )
            self.fields["coaches"].initial = self.instance.coach_links.values_list("user_id", flat=True)
            self.fields["competitors"].initial = self.instance.executions.values_list("user_id", flat=True)

    def clean(self):
        cleaned = super().clean()
        domains = set(cleaned.get("domains") or [])
        skills = set(cleaned.get("skills") or [])
        coaches = set(cleaned.get("coaches") or [])
        if cleaned.get("primary_domain") and cleaned["primary_domain"] not in domains:
            self.add_error("primary_domain", "主要技术领域必须包含在技术领域中。")
        if cleaned.get("primary_skill") and cleaned["primary_skill"] not in skills:
            self.add_error("primary_skill", "主要技能必须包含在技能中。")
        if cleaned.get("status") == TrainingTask.Status.PUBLISHED:
            if not domains:
                self.add_error("domains", "发布任务前必须至少选择一个技术领域。")
            if not coaches:
                self.add_error("coaches", "发布任务前必须至少选择一位教练。")
        if self.instance.pk and self.instance.is_locked and self.has_changed():
            protected = {
                "training_plan",
                "planned_date",
                "title",
                "overview",
                "requirements",
                "estimated_minutes",
                "domains",
                "primary_domain",
                "skills",
                "primary_skill",
            }
            if protected.intersection(self.changed_data):
                raise forms.ValidationError("已有选手开始执行后，不能修改任务核心内容、领域和技能。")
        return cleaned

    @transaction.atomic
    def save(self, commit=True):
        task = super().save(commit=commit)
        if not commit:
            return task
        domains = list(self.cleaned_data["domains"])
        primary_domain = self.cleaned_data.get("primary_domain")
        skills = list(self.cleaned_data["skills"])
        primary_skill = self.cleaned_data["primary_skill"]
        coaches = list(self.cleaned_data["coaches"])
        if not task.is_locked:
            task.domain_links.all().delete()
            for domain in domains:
                TrainingTaskDomain.objects.create(
                    training_task=task,
                    technical_domain=domain,
                    role=TrainingTaskDomain.Role.PRIMARY
                    if domain == primary_domain
                    else TrainingTaskDomain.Role.RELATED,
                )
            task.skill_links.all().delete()
            for order, skill in enumerate(skills):
                TrainingTaskSkill.objects.create(
                    training_task=task,
                    skill=skill,
                    role=TrainingTaskSkill.Role.PRIMARY if skill == primary_skill else TrainingTaskSkill.Role.RELATED,
                    order=order,
                )
        task.coach_links.all().delete()
        for coach in coaches:
            TrainingTaskCoach.objects.create(
                training_task=task,
                user=coach,
            )
        if task.status == TrainingTask.Status.PUBLISHED:
            publish_training_task(
                task, self.cleaned_data["competitors"].values_list("pk", flat=True), user=self.request_user
            )
        return task


class TrainingLogForm(StyledFormMixin, forms.ModelForm):
    executions = forms.ModelMultipleChoiceField(
        label="关联任务执行", queryset=TaskExecution.objects.none(), required=False, widget=forms.CheckboxSelectMultiple
    )

    class Meta:
        model = TrainingLog
        fields = ["training_cycle", "training_date", "topic", "summary", "document"]
        widgets = {
            "training_date": forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}),
            "summary": forms.Textarea(attrs={"rows": 5}),
        }

    def __init__(self, *args, **kwargs):
        self.author = kwargs.pop("author", None)
        self.backfill = kwargs.pop("backfill", False)
        self.fixed_day = kwargs.pop("fixed_day", None)
        simplified_upload = kwargs.pop("simplified_upload", False)
        super().__init__(*args, **kwargs)
        if simplified_upload:
            for name in ("topic", "summary", "executions"):
                self.fields.pop(name)
        if self.instance.pk:
            self.author = self.instance.author
        elif self.author:
            self.instance.author = self.author
            default_cycle = (
                TrainingCycle.objects.filter(members__user=self.author, members__is_current=True,
                                             status=TrainingCycle.Status.ACTIVE).first()
            )
            if not self.backfill:
                self.current_cycle = default_cycle
                self.initial["training_cycle"] = default_cycle.pk if default_cycle else None
                self.fields["training_cycle"].disabled = True
                self.fields["training_cycle"].widget = forms.HiddenInput()
                self.fields["training_cycle"].label = "当前周期"
                self.fields["training_cycle"].queryset = TrainingCycle.objects.filter(
                    pk=default_cycle.pk if default_cycle else None
                )
                self.fields["training_cycle"].empty_label = "未设置有效的当前周期，请联系管理员"
                self.fields["training_cycle"].help_text = "当前周期由管理员设置；其他周期的日志请使用历史补交入口。"
            else:
                self.fields["training_cycle"].empty_label = "请选择训练周期"
                self.fields["training_cycle"].queryset = TrainingCycle.objects.filter(
                    members__user=self.author,
                    status__in=[TrainingCycle.Status.ACTIVE, TrainingCycle.Status.COMPLETED],
                )
        if self.instance.pk:
            self.fields["training_cycle"].disabled = True
            self.fields["training_cycle"].widget = forms.HiddenInput()
            self.current_cycle = self.instance.training_cycle
        if not self.instance.pk and not self.backfill:
            self.initial["training_date"] = timezone.localdate()
            self.fields["training_date"].disabled = True
            self.fields["training_date"].help_text = format_html(
                '只能提交当天训练日志；历史日志请使用<a class="link link-primary" href="{}">补交入口</a>。',
                reverse("training:log_backfill"),
            )
        elif not self.instance.pk:
            self.initial["training_date"] = timezone.localdate() - timedelta(days=1)
        if self.fixed_day:
            cycle, day = self.fixed_day
            self.current_cycle = cycle
            self.initial.update(training_cycle=cycle.pk, training_date=day)
            self.fields["training_cycle"].queryset = self.fields["training_cycle"].queryset.filter(pk=cycle.pk)
            self.fields["training_cycle"].disabled = True
            self.fields["training_cycle"].widget = forms.HiddenInput()
            self.fields["training_date"].disabled = True
            self.fields["training_date"].help_text = ""
        self.fields["document"].widget.attrs.update(TRAINING_LOG_UPLOAD_SPEC.widget_attrs())
        latest_date = timezone.localdate() - timedelta(days=1) if self.backfill and not self.instance.pk else timezone.localdate()
        self.fields["training_date"].widget.attrs["max"] = latest_date.isoformat()
        self.fields["document"].help_text = TRAINING_LOG_UPLOAD_SPEC.help_text("上传日志文件")
        self.fields["document"].required = not self.instance.pk
        if self.instance.pk and self.instance.document:
            # 不把已有文件再次交给 FileField 校验，避免读取旧文件或触发替换。
            self.fields.pop("document")
            for field in ("training_cycle", "training_date"):
                self.fields[field].disabled = True
                self.fields[field].help_text = "已有日志文件，如需修改请先删除日志后重新上传。"
        if self.author and "executions" in self.fields:
            self.fields["executions"].queryset = TaskExecution.objects.filter(user=self.author).select_related(
                "training_task"
            )
        if self.instance.pk:
            self.fields["executions"].initial = self.instance.executions.all()

    def clean(self):
        cleaned = super().clean()
        cycle = cleaned.get("training_cycle")
        training_date = cleaned.get("training_date")
        if not self.instance.pk and not self.backfill and not cycle:
            self.add_error(None, "未设置有效的当前周期，请联系管理员。")
        if cycle and training_date and self.author:
            if not self.instance.pk:
                try:
                    validate_new_log(TrainingLog(training_cycle=cycle, author=self.author, training_date=training_date),
                                     backfill=self.backfill)
                    from .daily_progress import LOG_COMPLETION_REQUIRED, log_completion_pending

                    if log_completion_pending(self.author, cycle.pk, training_date):
                        raise forms.ValidationError(LOG_COMPLETION_REQUIRED)
                except forms.ValidationError as exc:
                    self.add_error(None, exc)
            others = TrainingLog.objects.filter(training_cycle=cycle).exclude(pk=self.instance.pk)
            if others.filter(author=self.author, training_date=training_date).exists():
                self.add_error(None, DUPLICATE_LOG_MESSAGE)
            document = cleaned.get("document")
            if document and not getattr(document, "_committed", False):
                candidate = TrainingLog(training_cycle=cycle, author=self.author, training_date=training_date)
                try:
                    filename = build_log_filename(candidate, document.name)
                except forms.ValidationError as exc:
                    self.add_error("document", exc)
                else:
                    if others.filter(
                        models.Q(canonical_filename=filename) | models.Q(document__endswith="/" + filename)
                        | models.Q(document__endswith="\\" + filename)
                    ).exists():
                        self.add_error("document", DUPLICATE_LOG_MESSAGE)
        for execution in cleaned.get("executions") or []:
            if self.author and execution.user_id != self.author.pk:
                self.add_error("executions", "训练日志只能关联作者本人的任务执行。")
                break
            if cycle and execution.training_task.training_plan.training_cycle_id != cycle.pk:
                self.add_error("executions", "任务执行必须属于训练日志对应周期。")
                break
            planned = execution.training_task.planned_date
            started = timezone.localtime(execution.started_at).date() if execution.started_at else None
            completed = timezone.localtime(execution.completed_at).date() if execution.completed_at else None
            actual_end = completed or training_date
            if training_date and planned != training_date and not (started and started <= training_date <= actual_end):
                self.add_error("executions", "任务计划日期或实际执行日期必须与训练日志日期合理对应。")
                break
        return cleaned

    def save(self, commit=True):
        log = super().save(commit=False)
        if self.author and not log.author_id:
            log.author = self.author
        if commit:
            save_training_log(log, self.cleaned_data.get("executions", ()), backfill=self.backfill)
        return log
