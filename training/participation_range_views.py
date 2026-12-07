from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from accounts.services.users import get_user_display_name
from core.utils.breadcrumbs import breadcrumb_link, build_breadcrumbs
from core.utils.forms import StyledFormMixin

from .participation_ranges import adjustment_history, confirm_adjustment, preview_adjustment, range_rosters, roster_candidates
from .plan_members import require_manager
from .scheduling import visible_plans


class ParticipationRangeForm(StyledFormMixin, forms.Form):
    start = forms.DateField(label="开始日期", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    end = forms.DateField(label="结束日期", widget=forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"}))
    users = forms.TypedMultipleChoiceField(
        label="参与选手", choices=(), coerce=int, required=False,
        widget=forms.CheckboxSelectMultiple(attrs={"class": "checkbox checkbox-primary"}),
    )
    empty = forms.BooleanField(label="确认本区间无人参加", required=False)
    reason = forms.CharField(
        label="调整依据", help_text="涉及过去日期时须填写。", max_length=2000, required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, plan, **kwargs):
        super().__init__(*args, **kwargs)
        day = min(max(timezone.localdate(), plan.start_date), plan.end_date)
        self.initial.setdefault("start", day)
        self.initial.setdefault("end", plan.end_date)
        choices_url = reverse("training:participation_ranges", args=[plan.pk]) + "?stage=choices"
        for field in ("start", "end"):
            self.fields[field].widget.attrs.update({
                "min": plan.start_date.isoformat(), "max": plan.end_date.isoformat(),
                "hx-get": choices_url, "hx-trigger": "change", "hx-include": "[name=start], [name=end]",
                "hx-target": "#participation-choices", "hx-swap": "outerHTML", "hx-sync": "closest form:replace",
            })
        self.range_key = ""
        self.mixed_rosters = False
        self.incomplete_rosters = False
        self.blocked_users = []
        try:
            values = self.data if self.is_bound else self.initial
            start, end = (self.fields[name].clean(values.get(name)) for name in ("start", "end"))
            rosters = range_rosters(plan, start, end)
        except ValidationError as exc:
            self.range_error = exc.messages[0]
            return
        self.range_key = f"{start.isoformat()}/{end.isoformat()}"
        users, blocked = roster_candidates(plan, start, end)
        self.blocked_users = [(get_user_display_name(user), blocked[user.pk]) for user in users if user.pk in blocked]
        self.fields["users"].choices = [
            (user.pk, get_user_display_name(user)) for user in users if user.pk not in blocked
        ]
        existing = {frozenset(roster) for roster, _ in rosters.values()}
        self.mixed_rosters = len(existing) > 1
        self.incomplete_rosters = any(not complete for _, complete in rosters.values())
        if not self.is_bound and not self.mixed_rosters and not self.incomplete_rosters:
            eligible = {pk for pk, _ in self.fields["users"].choices}
            self.initial["users"] = sorted(next(iter(existing)) & eligible)

    def clean(self):
        data = super().clean()
        if not self.range_key:
            raise ValidationError(self.range_error)
        if self.data.get("roster_range") != self.range_key:
            raise ValidationError("日期已变化，请按新日期重新选择参与名单。")
        if "users" in data and bool(data["users"]) == data.get("empty"):
            self.add_error("users", "请选择参与选手，或勾选确认本区间无人参加。")
        return data


def _range_initial(request_data):
    return {key: request_data[key] for key in ("start", "end", "reason") if key in request_data}


@require_http_methods(["GET", "POST"])
def participation_ranges(request, pk):
    plan = get_object_or_404(visible_plans(request.user), pk=pk)
    actor = require_manager(request.user, plan)
    title = "按日期调整参与选手"
    form = None
    context = {
        "title": title, "plan": plan,
        "breadcrumbs": build_breadcrumbs(request, title, parents=[
            breadcrumb_link(plan.compact_title, "training:plan_detail", args=[pk]),
            breadcrumb_link("计划人员管理", "training:plan_members", args=[pk]),
        ]),
    }
    if request.method == "GET":
        form = ParticipationRangeForm(plan=plan, initial=_range_initial(request.GET))
        if request.GET.get("stage") == "choices":
            return render(request, "training/participation_ranges.html#participant_choices", {"form": form})
    if request.method == "POST":
        try:
            stage = request.POST.get("stage", "preview")
            if stage == "confirm":
                confirm_adjustment(actor, plan, request.POST.get("token", ""))
                messages.success(request, "参与名单、任务分配和日志应交已更新。")
                return redirect(reverse("training:participation_ranges", args=[pk]) + "#participation-history")
            if stage == "choices":
                form = ParticipationRangeForm(plan=plan, initial=_range_initial(request.POST))
            elif stage == "preview":
                form = ParticipationRangeForm(request.POST, plan=plan)
                if form.is_valid():
                    params = dict(form.cleaned_data)
                    params["ids"] = params.pop("users")
                    snapshot, token = preview_adjustment(actor, plan, **params)
                    context.update(snapshot=snapshot, token=token)
                elif form.range_key and request.POST.get("roster_range") != form.range_key:
                    context["errors"] = form.non_field_errors()
                    form = ParticipationRangeForm(plan=plan, initial=_range_initial(request.POST))
            else:
                raise ValidationError("操作无效。")
        except ValidationError as exc:
            context["errors"] = exc.messages
    return render(request, "training/participation_ranges.html", {
        **context, "form": form if form is not None else ParticipationRangeForm(plan=plan),
        "history": adjustment_history(plan).select_related("actor"),
    })
