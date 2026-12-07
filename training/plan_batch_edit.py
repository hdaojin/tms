"""计划表内批量修改的预览与原子确认。"""

import json
from secrets import token_urlsafe
from types import SimpleNamespace

from django.contrib import messages
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.http import Http404, JsonResponse, QueryDict
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_POST

from . import scheduling
from .entry_navigation import plan_query
from .models import TrainingPlan, TrainingScheduleChange, TrainingScheduleSlot
from .plan_week import BATCH_KINDS, CellEdit, _get_target, week_context
from .schedule_history import decorate_history


TOKEN_SALT = "training.plan-grid-batch"
AUDIT_ACTION = "批量编辑训练计划"


def _apply(plan, user, position, items, reason, consultation):
    scope = plan_query(QueryDict(position))
    scope.pop("editing", None)
    projection = week_context(SimpleNamespace(GET=scope, user=user), plan)
    if not projection["week_editing"]:
        raise PermissionDenied
    allowed = set()
    for day in projection["days"]:
        if projection["may_schedule_week"]:
            allowed.add(("day", day.pk))
        for slot in day.matching_slots:
            if slot.can_schedule:
                allowed.add(("slot", slot.pk))
            if slot.can_fill or any(task.can_edit for task in slot.visible_tasks):
                allowed.add(("task", slot.pk))

    changes = []
    used = set()
    for item in items:
        kind, pk, fields = item["kind"], item["id"], item["fields"]
        key = kind, pk
        if key not in allowed:
            raise ValidationError("部分目标已不在可编辑范围内，请重新载入计划。")
        if key in used:
            raise ValidationError("同一个项目只能提交一次。")
        used.add(key)
        data = QueryDict(mutable=True)
        for name, value in fields:
            data.appendlist(name, value)
        data["reason"] = reason
        data["consultation_confirmed"] = "1" if consultation else ""
        editor = CellEdit(plan, user, kind, _get_target(plan, kind, pk), data)
        label = editor.day.date.isoformat() + (" · 值班与备注" if kind == "day" else
                                              f" · {editor.target.get_period_display()} · {'任务' if kind == 'task' else '排班'}")
        try:
            values = editor.prepare()
        except ValidationError as exc:
            raise ValidationError([f"{label}：{message}" for message in exc.messages]) from exc
        if values is None:
            continue
        if kind == "task":
            before = {"title": editor.task.title if editor.task else ""}
            after = {"title": values["title"]}
        else:
            before, after = values["before"], values["after"]
            before = {key: value for key, value in before.items() if value != after[key]}
            after = {key: after[key] for key in before}
        changes.append((editor, values, SimpleNamespace(label=label, before=before, after=after)))

    if not changes:
        raise ValidationError("没有需要保存的修改。")

    schedule = [change for change in changes if change[0].kind != "task"]
    directly_changed_days = {
        editor.day.pk for editor, _, _ in schedule if editor.kind == "day" and not editor.requires_reason
    }
    for approval_required in (False, True):
        group = [change for change in schedule if change[0].requires_reason == approval_required]
        if group:
            if approval_required and directly_changed_days:
                changed_slots = {
                    editor.target.pk: values for editor, values, _ in group
                    if editor.kind == "slot" and editor.day.pk in directly_changed_days
                }
                for pk, revision in TrainingScheduleSlot.objects.filter(pk__in=changed_slots).values_list("pk", "revision"):
                    # 同一批直接保存的值班会递增当天时段版本，录入版本已在加锁后统一验证。
                    changed_slots[pk]["revision"] = revision
            result = scheduling.save_schedule(
                plan, user, [values for _, values, _ in group], reason, consultation_confirmed=consultation,
            )
            for _, _, record in group:
                record.approval = isinstance(result, TrainingScheduleChange)
    for editor, values, record in changes:
        if editor.kind != "task":
            continue
        try:
            result = editor.save(values)
        except ValidationError as exc:
            raise ValidationError([f"{record.label}：{message}" for message in exc.messages]) from exc
        record.approval = isinstance(result, TrainingScheduleChange)
    rows = [record for _, _, record in changes]
    decorate_history(rows)
    return [{"label": row.label, "approval": row.approval, "diff": row.display_diff} for row in rows]


def _validated_items(items, limit, allowed_kinds):
    field_names = {"object_id", "revision", "duty_all", "duty_coaches", "note",
                   "domain_choice", "coaches_all", "coaches", "title"}
    if not isinstance(items, list) or not items or len(items) > limit:
        raise ValidationError("请选择有效的批量修改。")
    for item in items:
        if not isinstance(item, dict) or item.get("kind") not in ("day", "slot", "task") or type(item.get("id")) is not int:
            raise ValidationError("批量修改包含无效目标。")
        if item["kind"] not in allowed_kinds:
            raise ValidationError("本次批量保存只能提交当前编辑类型的内容。")
        fields = item.get("fields")
        if not isinstance(fields, list) or any(
            not isinstance(field, list) or len(field) != 2 or not all(isinstance(value, str) for value in field)
            or field[0] not in field_names for field in fields
        ):
            raise ValidationError("批量修改包含无效字段。")
    return items


@require_POST
def edit_batch(request, pk):
    plan = get_object_or_404(scheduling.visible_plans(request.user), pk=pk)
    try:
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValidationError("批量修改数据格式无效。")
        confirm = "token" in data
        if confirm:
            data = signing.loads(data["token"], salt=TOKEN_SALT, max_age=900)
            if data["user"] != request.user.pk or data["plan"] != plan.pk:
                raise PermissionDenied
        else:
            reason = data.get("reason", "")
            position = data.get("position", "")
            if not isinstance(reason, str) or not isinstance(position, str):
                raise ValidationError("调整原因或页面范围无效。")
            data = {
                "user": request.user.pk, "plan": plan.pk, "batch_key": token_urlsafe(16),
                "reason": reason.strip(), "consultation": data.get("consultation") is True, "position": position,
                "items": data.get("items"),
            }
        allowed_kinds = BATCH_KINDS.get(QueryDict(data["position"]).get("editing"))
        if allowed_kinds is None:
            raise ValidationError("请选择要批量编辑的类型。")
        items = _validated_items(data["items"], ((plan.end_date - plan.start_date).days + 1) * 5, allowed_kinds)
        with transaction.atomic():
            plan = TrainingPlan.objects.select_for_update().get(pk=plan.pk)
            scheduling.require_plan_unarchived(plan)
            if confirm and plan.change_records.filter(action=AUDIT_ACTION, after__batch_key=data["batch_key"]).exists():
                return JsonResponse({"saved": True})
            rows = _apply(plan, request.user, data["position"], items, data["reason"], data["consultation"])
            if not confirm:
                data["rows"] = rows
                transaction.set_rollback(True)
                return JsonResponse({"rows": rows, "token": signing.dumps(data, salt=TOKEN_SALT, compress=True)})
            if rows != data["rows"]:
                raise ValidationError("本次修改的内容或审批要求已变化，请重新预览。")
            approvals = sum(row["approval"] for row in rows)
            scheduling.audit(plan, request.user, AUDIT_ACTION, reason=data["reason"], after={
                "batch_key": data["batch_key"], "修改项目": len(rows), "提交审批": approvals,
            })
            messages.success(request, f"批量编辑已完成。{len(rows) - approvals} 项已保存，{approvals} 项已提交审批。")
            return JsonResponse({"saved": True})
    except IntegrityError:
        return JsonResponse({"errors": ["安排已发生冲突，整批未保存。请重新载入并预览。"]}, status=409)
    except (signing.BadSignature, Http404, ValueError, TypeError):
        return JsonResponse({"errors": ["批量预览已失效，请核对输入后重新预览。"]}, status=400)
    except ValidationError as exc:
        return JsonResponse({"errors": exc.messages}, status=400)
