from io import BytesIO

from django import forms
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_GET, require_http_methods

from core.uploads import SCORING_WORKBOOK_UPLOAD_SPEC
from core.utils.forms import StyledFormMixin
from . import scheduling
from .plan_workbooks import build_plan_workbook, confirm_import, import_rosters, plan_workbook_filename, preview_import, ROUNDTRIP_NOTICE
from .schedule_views import get_plan, render, _success


class PlanWorkbookForm(StyledFormMixin, forms.Form):
    file = forms.FileField(
        label="训练计划 Excel",
        validators=SCORING_WORKBOOK_UPLOAD_SPEC.validators(),
        widget=forms.ClearableFileInput(attrs=SCORING_WORKBOOK_UPLOAD_SPEC.widget_attrs()),
    )


@require_GET
def import_template(request, pk):
    plan = get_plan(request.user, pk)
    if not scheduling.can_schedule(request.user, plan) or not request.user.has_perm("training.add_trainingtask"):
        raise PermissionDenied
    response = HttpResponse(
        build_plan_workbook(plan, request.user, import_template=True),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = content_disposition_header(True, plan_workbook_filename(plan, import_template=True))
    return response


@require_http_methods(["GET", "POST"])
def import_plan(request, pk):
    plan = get_plan(request.user, pk)
    if not scheduling.can_schedule(request.user, plan) or not request.user.has_perm("training.add_trainingtask"):
        raise PermissionDenied
    form = PlanWorkbookForm(request.POST or None, request.FILES or None)
    records, token, error = [], "", ""
    if request.method == "POST":
        try:
            if request.POST.get("token"):
                data = signing.loads(request.POST["token"], salt="training.import", max_age=600)
                if data["user"] != request.user.pk or data["plan"] != plan.pk:
                    raise PermissionDenied
                confirm_import(plan, request.user, data["payload"], rosters=data.get("rosters", []))
                return _success(request, plan, "排班和任务草稿已导入，请分别发布。")
            if form.is_valid():
                file = form.cleaned_data["file"]
                SCORING_WORKBOOK_UPLOAD_SPEC.validate_file(file)
                rosters = import_rosters(plan)
                records, payload = preview_import(plan, request.user, BytesIO(file.read()))
                accounts = {username: (last + first).strip() or "未填写姓名" for username, last, first in
                            get_user_model().objects.values_list("username", "last_name", "first_name")}

                for record in records:
                    if record["status"] != "错误":
                        continue
                    for index in (5, 6):
                        cell = record["values"][index]
                        if cell is not None:
                            lines = str(cell).splitlines()
                            sanitized = []
                            for line in lines:
                                raw = line.strip()
                                suffix = "（主）" if raw.endswith("（主）") else "(主)" if raw.endswith("(主)") else ""
                                key = raw.removesuffix(suffix).strip() if suffix else raw
                                if raw in accounts:
                                    sanitized.append(accounts[raw])
                                elif key in accounts:
                                    sanitized.append(accounts[key] + suffix)
                                else:
                                    sanitized.append(line)
                            record["values"][index] = "\n".join(sanitized)
                if payload:
                    token = signing.dumps(
                        {
                            "user": request.user.pk,
                            "plan": plan.pk,
                            "payload": payload,
                            "rosters": rosters,
                        },
                        salt="training.import",
                        compress=True,
                    )
        except (signing.BadSignature, ValidationError) as exc:
            error = (
                "；".join(exc.messages) if isinstance(exc, ValidationError) else "导入预览已过期或被修改，请重新上传。"
            )
    return render(
        request,
        "training/workbook_import.html",
        {
            "plan": plan,
            "form": form,
            "records": records,
            "token": token,
            "error": error,
            "notice": ROUNDTRIP_NOTICE,
        },
    )
