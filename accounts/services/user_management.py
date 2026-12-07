"""前端账号管理：固定目标预览、现状校验与原子写入。"""

import hashlib
import json
from datetime import date

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Q

from accounts.models import GroupProfile, UserProfile
from accounts.selectors import permission_display_name
from accounts.services.password_reset import revoke_password_reset_grants
from accounts.services.roles import _user_roles_state
from accounts.services.users import (
    annotate_identity_labels, get_user_display_name, require_distinguishable_users, user_name_search_ids,
)
from accounts.user_management_forms import UserManagementForm

User = get_user_model()
SALT = "accounts.user-management"
PARAMETER_SALT = "accounts.user-management-parameters"
PARAMETER_OPERATIONS = {"add_roles", "remove_roles", "set_leave_date"}


def prepare_user_action(*, actor, ids, operation, return_query=""):
    """在进入参数页时固定目标，后续不再重新解析筛选结果。"""
    require_manager(actor)
    if operation not in PARAMETER_OPERATIONS:
        raise ValidationError("此操作不需要填写额外参数。")
    ids = normalize_ids(ids)
    users = _users(ids)
    protected = [get_user_display_name(user) for user in users if user.is_superuser]
    if operation in ("add_roles", "remove_roles") and protected:
        raise ValidationError(f"{'、'.join(protected)}：超级管理员账号受保护，不能执行此操作。")
    token = signing.dumps(
        {"actor": actor.pk, "ids": ids, "operation": operation, "return_query": return_query},
        salt=PARAMETER_SALT,
        compress=True,
    )
    return {"token": token, "users": users, "operation": operation, "return_query": return_query}


def load_user_action(*, actor, token):
    require_manager(actor)
    try:
        data = signing.loads(token, salt=PARAMETER_SALT, max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError("操作名单已失效，请返回列表重新选择。") from exc
    if data["actor"] != actor.pk:
        raise ValidationError("操作所属管理员已变化，请重新选择。")
    return {**data, "token": token, "users": _users(data["ids"])}


def filter_users(queryset, filters, *, annotate_identity=True):
    if annotate_identity:
        queryset = annotate_identity_labels(queryset)
    query = filters.get("q", "")
    if query:
        queryset = queryset.filter(
            Q(pk__in=user_name_search_ids(queryset, query)) | Q(profile__student_id__icontains=query)
        )
    if filters.get("active"):
        queryset = queryset.filter(is_active=filters["active"] == "1")
    role = filters.get("role")
    if role == "none":
        queryset = queryset.filter(groups__isnull=True)
    elif role:
        queryset = queryset.filter(groups__pk=role)
    return queryset.distinct()


def require_manager(actor):
    # 不信任调用方缓存的 User 标志，确认时再次检查数据库状态。
    if not User.objects.filter(pk=actor.pk, is_active=True, is_superuser=True).exists():
        raise PermissionDenied


def normalize_ids(values):
    try:
        ids = sorted({int(value) for value in values})
    except (TypeError, ValueError) as exc:
        raise ValidationError("所选用户编号无效。") from exc
    if not ids or ids[0] <= 0:
        raise ValidationError("请至少选择一位用户。")
    return ids


def _users(ids):
    require_distinguishable_users(User.objects.all(), ids)
    users = list(
        User.objects.filter(pk__in=ids)
        .select_related("profile")
        .prefetch_related("groups", "user_permissions")
        .order_by("pk")
    )
    if len(users) != len(ids):
        raise ValidationError("部分用户已不存在，请重新选择并预览。")
    return users


def _state(users, payload):
    operation = payload["operation"]
    rows = []
    role_ids = set(payload["roles"])
    for user in users:
        profile = getattr(user, "profile", None)
        row = {
            "id": user.pk,
            "username": user.username,
            "name": get_user_display_name(user),
            "active": user.is_active,
            "superuser": user.is_superuser,
        }
        if operation in ("add_roles", "remove_roles"):
            row["groups"] = sorted(group.pk for group in user.groups.all())
            row["direct"] = sorted(permission.pk for permission in user.user_permissions.all())
            role_ids.update(row["groups"])
        if operation in ("set_leave_date", "clear_leave_date"):
            row["profile"] = profile.pk if profile else None
            row["join_date"] = str(profile.join_date) if profile and profile.join_date else None
            row["leave_date"] = str(profile.leave_date) if profile and profile.leave_date else None
        rows.append(row)
    roles = _user_roles_state(users[0], role_ids)["roles"] if operation in ("add_roles", "remove_roles") else []
    return {"users": rows, "roles": roles}


def _digest(state):
    return hashlib.sha256(json.dumps(state, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _validate_payload(payload):
    form = UserManagementForm(
        {
            "operation": payload.get("operation"),
            "roles": payload.get("roles", []),
            "leave_date": payload.get("leave_date"),
        }
    )
    if not form.is_valid():
        raise ValidationError([message for errors in form.errors.values() for message in errors])
    return form.payload()


def _changes(users, payload):
    operation = payload["operation"]
    role_names = dict(Group.objects.filter(pk__in=payload["roles"]).values_list("pk", "name"))
    rows, errors = [], []
    for user in users:
        name = get_user_display_name(user)
        if user.is_superuser and operation in ("deactivate", "add_roles", "remove_roles"):
            errors.append(f"{name}：超级管理员账号受保护，不能执行此操作。")
            continue
        profile = getattr(user, "profile", None)
        if operation in ("activate", "deactivate"):
            before = "已激活" if user.is_active else "未激活"
            after = "已激活" if operation == "activate" else "未激活"
        elif operation in ("add_roles", "remove_roles"):
            current = {group.pk: group.name for group in user.groups.all()}
            after_ids = set(current) | set(role_names) if operation == "add_roles" else set(current) - set(role_names)
            before = "、".join(current[pk] for pk in sorted(current)) or "无"
            names = current | role_names
            after = "、".join(names[pk] for pk in sorted(after_ids)) or "无"
        else:
            before = profile.leave_date.isoformat() if profile and profile.leave_date else "未填写"
            after = payload["leave_date"] or "未填写"
            if (
                payload["leave_date"]
                and profile
                and profile.join_date
                and date.fromisoformat(payload["leave_date"]) < profile.join_date
            ):
                errors.append(f"{name}：离开日期不能早于入读日期（{profile.join_date}）。")
        rows.append(
            {
                "name": get_user_display_name(user),
                "before": before,
                "after": after,
                "changed": before != after,
            }
        )
    if errors:
        raise ValidationError(errors)
    return rows


def _departure_changes(users, rows, payload, *, lock=False):
    from django.utils import timezone
    from training.models import TrainingCompetitorDeparture
    from training.participation import departure_impact

    if payload["operation"] not in ("set_leave_date", "clear_leave_date"):
        return {}, [], None
    new_date = date.fromisoformat(payload["leave_date"]) if payload["leave_date"] else None
    dates = {}
    for user, row in zip(users, rows, strict=True):
        previous = getattr(getattr(user, "profile", None), "leave_date", None)
        if not row["changed"] and previous and previous < timezone.localdate():
            # 上线前的日期可原值确认，以显式更正早于上线日的统计。
            requires_confirmation = not TrainingCompetitorDeparture.objects.filter(
                user=user, applies_from__lte=previous,
            ).exists()
            row["changed"] = requires_confirmation
            row["historical_confirmation"] = requires_confirmation
        if row["changed"]:
            dates[user.pk] = previous
    return dates, departure_impact(dates, new_date, lock=lock), new_date


def _departure_state(impacts):
    return [
        [plan.pk, plan.title, log_dates, [
            [task.pk, task.title, task.updated_at.isoformat(), user_id, entry.pk if entry else None]
            for task, user_id, entry in added + removed
        ]]
        for plan, added, removed, log_dates in impacts
    ]


def preview_users(*, actor, ids, payload):
    require_manager(actor)
    ids = normalize_ids(ids)
    payload = _validate_payload(payload)
    users = _users(ids)
    rows = _changes(users, payload)
    state = _state(users, payload)
    dates, impacts, _ = _departure_changes(users, rows, payload)
    if dates:
        state["training"] = _departure_state(impacts)
    names = {user.pk: get_user_display_name(user) for user in users}
    training = [{
        "plan": plan.compact_title,
        "added": [(task, names[user_id]) for task, user_id, _ in added],
        "removed": [(task, names[user_id]) for task, user_id, _ in removed],
        "log_dates": [(names[user_id], days) for user_id, days in log_dates],
    } for plan, added, removed, log_dates in impacts]
    role_operation = payload["operation"] in ("add_roles", "remove_roles")
    if role_operation:
        permissions = {role["pk"]: set(role["permissions"]) for role in state["roles"]}
        differences = set()
        for row, user_state in zip(rows, state["users"], strict=True):
            current, selected = set(user_state["groups"]), set(payload["roles"])
            after_roles = current | selected if payload["operation"] == "add_roles" else current - selected
            before = set(user_state["direct"]).union(*(permissions[pk] for pk in current))
            after = set(user_state["direct"]).union(*(permissions[pk] for pk in after_roles))
            row["granted"], row["revoked"] = sorted(after - before), sorted(before - after)
            differences.update(before ^ after)
        labels = {
            permission.pk: permission_display_name(permission)
            for permission in Permission.objects.filter(pk__in=differences).select_related("content_type")
        }
        for row in rows:
            row["granted"] = [labels[pk] for pk in row["granted"]]
            row["revoked"] = [labels[pk] for pk in row["revoked"]]
    token = signing.dumps(
        {"actor": actor.pk, "ids": ids, "payload": payload, "digest": _digest(state)}, salt=SALT, compress=True
    )
    return {
        "token": token,
        "rows": rows,
        "count": len(rows),
        "unchanged": sum(not row["changed"] for row in rows),
        "operation": dict(UserManagementForm.base_fields["operation"].choices)[payload["operation"]],
        "role_operation": role_operation,
        "training": training,
    }


@transaction.atomic
def save_users(*, actor, token, target_id=None):
    require_manager(actor)
    try:
        preview = signing.loads(token, salt=SALT, max_age=1800)
    except signing.BadSignature as exc:
        raise ValidationError("预览已失效，请重新预览。") from exc
    if preview["actor"] != actor.pk:
        raise ValidationError("预览所属管理员已变化，请重新预览。")
    ids, payload = preview["ids"], preview["payload"]
    if target_id is not None and (ids != [target_id] or payload["operation"] in ("add_roles", "remove_roles")):
        raise ValidationError("预览与当前用户管理页面不一致，请重新预览。")
    role_ids = set(payload["roles"])
    if payload["operation"] in ("add_roles", "remove_roles"):
        role_ids.update(Group.objects.filter(user__pk__in=ids).values_list("pk", flat=True))
        list(Group.objects.select_for_update().filter(pk__in=role_ids).order_by("pk"))
        list(GroupProfile.objects.select_for_update().filter(group_id__in=role_ids).order_by("group_id"))
    list(User.objects.select_for_update(no_key=True).filter(pk__in=set(ids) | {actor.pk}).order_by("pk"))
    list(UserProfile.objects.select_for_update().filter(user_id__in=ids).order_by("user_id"))
    require_manager(actor)
    payload = _validate_payload(payload)
    users = _users(ids)
    rows = _changes(users, payload)
    dates, impacts, new_date = _departure_changes(users, rows, payload, lock=True)
    state = _state(users, payload)
    if dates:
        state["training"] = _departure_state(impacts)
    if preview["digest"] != _digest(state):
        raise ValidationError("用户状态、日期、角色授权或受影响的训练任务在预览后发生变化，请重新预览。")
    if dates:
        from django.utils import timezone
        from training.models import TrainingCompetitorDeparture
        from training.participation import apply_assignment_changes
        from training.scheduling import audit

        TrainingCompetitorDeparture.objects.bulk_create([
            TrainingCompetitorDeparture(user_id=user_id, actor=actor, leave_date=new_date,
                                        applies_from=min(day for day in (previous, new_date) if day is not None))
            for user_id, previous in dates.items()
        ])
        now = timezone.now()
        for plan, added, removed, log_dates in impacts:
            apply_assignment_changes(plan, actor, removed, add=False, reason="确认离开精英班日期", now=now)
            apply_assignment_changes(plan, actor, added, add=True, reason="更正离开精英班日期", now=now)
            if log_dates:
                audit(
                    plan, actor, "按离班日期更正日志应交",
                    before={"离开精英班日期": [[user_id, dates[user_id].isoformat() if dates[user_id] else None]
                                             for user_id, _ in log_dates]},
                    after={"离开精英班日期": new_date.isoformat() if new_date else None,
                           "日志应交受影响日期": log_dates},
                )
    for user, row in zip(users, rows, strict=True):
        if not row["changed"]:
            continue
        operation = payload["operation"]
        if operation in ("activate", "deactivate"):
            user.is_active = operation == "activate"
            user.save(update_fields=["is_active"])
            if not user.is_active:
                revoke_password_reset_grants(user.pk)
        elif operation == "add_roles":
            user.groups.add(*payload["roles"])
        elif operation == "remove_roles":
            user.groups.remove(*payload["roles"])
        else:
            profile, _ = UserProfile.objects.get_or_create(user=user)
            profile.leave_date = new_date
            profile.save(update_fields=["leave_date"])
    return {"count": len(rows), "changed": sum(row["changed"] for row in rows)}
