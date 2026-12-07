from datetime import date, datetime, timezone as dt_timezone
from unittest.mock import patch
from io import BytesIO

from django.contrib.auth.models import Permission
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from standards.models import Skill
from .models import (
    TaskExecution,
    TrainingChangeRecord,
    TrainingCycleMember,
    TrainingPlan,
    TrainingScheduleChange,
    TrainingScheduleDay,
    TrainingScheduleSlot,
    TrainingTask,
)
from . import scheduling as service
from .schedule_export import build_plan_workbook
from .selectors import manageable_training_tasks_for, visible_training_tasks_for
from .services import update_execution_facts
from .tests import TrainingFixtureMixin, User, configure_test_periods


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ScheduleTests(TrainingFixtureMixin, TestCase):
    def setUp(self):
        super().setUp()
        configure_test_periods()
        self.clock = patch("django.utils.timezone.now", return_value=datetime(2026, 1, 1, 0, tzinfo=dt_timezone.utc))
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.cycle_obj = self.cycle()
        self.bind(self.cycle_obj)
        self.admin = User.objects.create_superuser("schedule-admin", password="test")
        self.coach = self.person("coach", "coach", ["add_trainingtask", "change_trainingtask"])
        self.collaborator = self.person("collaborator", "coach", ["add_trainingtask", "change_trainingtask"])
        self.student = self.person("student", "competitor")
        self.student2 = self.person("student2", "competitor")
        self.scheduler = self.person(
            "scheduler", "coach", ["schedule_trainingplan", "add_trainingtask", "change_trainingtask"]
        )
        self.approver = self.person("approver", "coach", ["approve_trainingplan"])
        self.plan = TrainingPlan.objects.create(
            training_cycle=self.cycle_obj,
            title="一月训练计划",
            start_date=date(2026, 1, 1),
            end_date=date(2026, 1, 2),
            objective="训练",
            created_by=self.admin,
        )
        self.plan.schedulers.add(self.scheduler)
        self.plan.approvers.add(self.approver)
        people = [self.coach, self.collaborator, self.scheduler, self.approver]
        self.plan.responsible_coaches.add(*people)
        self.plan.duty_personnel.add(*people)
        from .models import TrainingPlanParticipant
        for student in (self.student, self.student2):
            TrainingPlanParticipant.objects.create(training_plan=self.plan, user=student, was_initial=True)
        service.initialize_schedule(self.plan)
        self.plan.refresh_from_db()
        self.day = self.plan.schedule_days.get(date=date(2026, 1, 1))
        self.slot = self.day.slots.get(period="morning")

    def person(self, username, role, permissions=()):
        user = User.objects.create_user(username, password="test", first_name=username)
        user.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="training",
                codename__in=["view_trainingplan", "view_trainingtask", "view_taskexecution", "change_taskexecution", *permissions],
            )
        )
        TrainingCycleMember.objects.create(training_cycle=self.cycle_obj, user=user, role=role)
        return user

    def ready(self, *, publish=True, all_coaches=False, general=False):
        self.plan.published_at = timezone.now()
        self.plan.save()
        for day in self.plan.schedule_days.all():
            day.duty_coaches.add(self.coach)
        TrainingScheduleSlot.objects.filter(day__training_plan=self.plan).update(kind="unused")
        self.slot.kind = "general" if general else "technical"
        self.slot.coaches_all = all_coaches
        self.slot.primary_domain = None if general else self.linux
        self.slot.save()
        self.slot.coaches.set([] if all_coaches else [self.coach, self.collaborator])
        if not general:
            self.slot.domains.add(self.linux)
        self.day.duty_all = True
        self.day.duty_coaches.clear()
        self.day.save()
        if publish:
            service.publish_schedule(self.plan, self.scheduler)
            self.plan.refresh_from_db()
            self.plan.published_at = timezone.now()
            self.plan.save()
            self.day.refresh_from_db()
            self.slot = TrainingScheduleSlot.objects.select_related("day__training_plan").get(pk=self.slot.pk)

    def new_task(self, **values):
        return service.save_slot_task(
            self.slot, self.coach, {"title": "部署服务", "skills": [], "competitors": [], **values}, publish=True
        )

    def change_slot(self, slot=None, **values):
        slot = slot or self.slot
        slot.refresh_from_db()
        before = service.slot_snapshot(slot)
        return {"type": "slot", "id": slot.pk, "revision": slot.revision, "before": before, "after": before | values}

    def test_task_editor_overview_and_assignment(self):
        self.ready()
        self.client.force_login(self.coach)
        create_url = reverse("training:slot_task_create", args=[self.slot.pk])
        response = self.client.get(create_url)
        self.assertEqual(list(response.context["form"].fields), [
            "title", "subtask_titles", "requirements", "overview", "attachments", "coach_link", "skills",
            "order", "full_task_form",
        ])
        self.assertNotContains(response, "指定选手")

        response = self.client.post(create_url, {
            "title": "新任务", "overview": "仅填写概述", "full_task_form": "True",
        })
        self.assertEqual(response.status_code, 302)
        draft = self.slot.tasks.get(title="新任务")
        self.assertEqual(draft.overview, "仅填写概述")
        self.assertEqual(draft.subtasks, [])
        self.assertTrue(draft.assign_all)

        task = service.save_slot_task(self.slot, self.coach, {
            "subtask_titles": ["核对配置"],
        }, task=draft, publish=True)
        edit_url = reverse("training:task_edit", args=[task.pk])
        response = self.client.get(edit_url)
        self.assertNotIn("competitors", response.context["form"].fields)

        response = self.client.post(edit_url, {"title": task.title, "overview": "部署后验证网络连通性"})
        self.assertEqual(response.status_code, 302)
        task.refresh_from_db()
        self.assertEqual(task.overview, "部署后验证网络连通性")
        self.assertEqual([item["title"] for item in task.subtasks], ["核对配置"])
        self.assertEqual(set(task.selected_competitors.all()), {self.student, self.student2})
        detail = self.client.get(reverse("training:task_detail", args=[task.pk]))
        self.assertContains(detail, "训练内容概述")
        self.assertContains(detail, task.overview)

    def test_framework_idempotent_unique_and_defaults(self):
        service.initialize_schedule(self.plan)
        self.assertEqual(self.plan.schedule_days.count(), 2)
        self.assertEqual(TrainingScheduleSlot.objects.filter(day__training_plan=self.plan).count(), 8)
        self.assertEqual(self.day.slots.get(period="early").kind, "pending")
        self.assertEqual(self.slot.kind, "pending")
        with self.assertRaises(IntegrityError), transaction.atomic():
            TrainingScheduleSlot.objects.create(day=self.day, period="morning")
        with self.assertRaises(ValidationError):
            TrainingScheduleDay(training_plan=self.plan, date=date(2026, 2, 1)).full_clean()

    def test_publish_accepts_multiple_equal_coaches(self):
        self.ready(publish=False)
        service.publish_schedule(self.plan, self.scheduler)
        self.assertEqual(self.slot.coaches.count(), 2)

    def test_all_coaches_and_duty_snapshot_at_publish(self):
        self.ready(all_coaches=True)
        expected = service.coach_ids(self.plan)
        self.assertSetEqual(set(self.slot.coaches.values_list("pk", flat=True)), expected)
        self.day.refresh_from_db()
        self.assertSetEqual(set(self.day.duty_coaches.values_list("pk", flat=True)), expected)
        later = self.person("later-coach", "coach")
        self.assertNotIn(later.pk, self.slot.coaches.values_list("pk", flat=True))
        self.assertTrue(service.can_fill(self.scheduler, self.slot, create=True))
        self.assertTrue(service.can_fill(self.coach, self.slot, create=True))

    def test_plain_title_and_no_skill_publishes_to_all_snapshot(self):
        self.ready()
        task = self.new_task()
        self.assertEqual(task.requirements, "")
        self.assertFalse(task.skill_links.exists())
        service.publish_slot_task(task, self.coach)
        self.assertSetEqual(set(task.executions.values_list("user_id", flat=True)), {self.student.pk, self.student2.pk})
        later = self.person("later-student", "competitor")
        task.refresh_from_db()
        service.save_slot_task(
            self.slot,
            self.coach,
            {
                "title": "更新标题",
                "competitors": list(task.selected_competitors.values_list("pk", flat=True)),
                "skills": [],
            },
            task=task,
        )
        self.assertFalse(task.executions.filter(user=later).exists())

    def test_general_activity_has_execution_without_domains(self):
        self.ready(general=True)
        task = self.new_task()
        service.publish_slot_task(task, self.coach)
        self.assertEqual(task.executions.count(), 2)
        self.assertFalse(task.domain_links.exists())

    def test_collaborator_can_edit_and_publish_assigned_slot(self):
        self.ready()
        task = self.new_task()
        self.assertTrue(manageable_training_tasks_for(self.collaborator).filter(pk=task.pk).exists())
        service.save_slot_task(self.slot, self.collaborator, {"title": "协作任务"}, task=task)
        service.publish_slot_task(task, self.collaborator)
        self.slot.coaches.remove(self.collaborator)
        with self.assertRaises(PermissionDenied):
            service.publish_slot_task(task, self.collaborator)

    def test_plan_members_see_published_tasks_not_drafts(self):
        self.ready()
        task = self.new_task()
        self.assertTrue(visible_training_tasks_for(self.student).filter(pk=task.pk).exists())
        self.assertTrue(visible_training_tasks_for(self.collaborator).filter(pk=task.pk).exists())
        service.publish_slot_task(task, self.coach)
        self.assertTrue(visible_training_tasks_for(self.student).filter(pk=task.pk).exists())
        outsider = User.objects.create_user("outsider")
        outsider.user_permissions.add(
            *Permission.objects.filter(
                content_type__app_label="training", codename__in=["view_trainingplan", "view_trainingtask"]
            )
        )
        self.assertFalse(service.visible_plans(outsider).exists())
        self.assertFalse(visible_training_tasks_for(outsider).exists())

    def test_permission_without_plan_role_cannot_schedule_or_approve(self):
        self.ready()
        outsider = self.person("unassigned", "coach", ["schedule_trainingplan", "approve_trainingplan"])
        with self.assertRaises(PermissionDenied):
            service.save_schedule(
                self.plan,
                outsider,
                [self.change_slot(coaches=[self.collaborator.pk])],
                "调班",
            )
        change = service.save_schedule(
            self.plan,
            self.scheduler,
            [self.change_slot(coaches=[self.collaborator.pk])],
            "调班",
            consultation_confirmed=True,
        )
        with self.assertRaises(PermissionDenied):
            service.review_change(change, outsider, approve=True)

    def test_approval_handoff_preserves_author_and_history(self):
        self.ready()
        task = self.new_task()
        change = service.save_schedule(
            self.plan,
            self.scheduler,
            [self.change_slot(coaches=[self.collaborator.pk])],
            "人员交接",
            consultation_confirmed=True,
        )
        self.slot.refresh_from_db()
        self.assertIn(self.coach.pk, self.slot.coaches.values_list("pk", flat=True))
        self.assertEqual(change.confirmations, [])
        self.assertFalse(change.confirmation_users.exists())
        self.assertIsNotNone(change.consultation_confirmed_at)
        submitted = self.plan.change_records.get(action="提交调整申请")
        self.assertEqual(submitted.after["线下沟通确认时间"], change.consultation_confirmed_at.isoformat())
        service.review_change(change, self.approver, approve=True)
        self.slot.refresh_from_db()
        self.assertIn(self.collaborator.pk, self.slot.coaches.values_list("pk", flat=True))
        self.assertFalse(service.can_fill(self.coach, self.slot))
        self.assertTrue(service.can_fill(self.collaborator, self.slot))
        task.refresh_from_db()
        self.assertEqual(task.created_by_id, self.coach.pk)
        self.assertEqual(task.coach_links.get().user_id, self.collaborator.pk)
        self.assertTrue(self.plan.change_records.filter(action="批准调整").exists())
        with self.assertRaisesMessage(ValidationError, "重复"):
            service.review_change(change, self.approver, approve=True)

    def test_unchecked_schedule_change_allows_parallel_confirmation_then_separate_final_review(self):
        self.ready()
        change = service.save_schedule(
            self.plan, self.scheduler, [self.change_slot(coaches=[self.approver.pk])], "换负责教练",
        )
        self.assertIsNone(change.consultation_confirmed_at)
        self.assertSetEqual(
            set(change.confirmation_users.values_list("pk", flat=True)),
            {self.coach.pk, self.collaborator.pk, self.approver.pk},
        )
        with self.assertRaises(PermissionDenied):
            service.review_change(change, self.admin, approve=True, stage="final")
        self.client.force_login(self.collaborator)
        detail = reverse("training:plan_detail", args=[self.plan.pk]) + "?section=requests"
        self.assertContains(self.client.get(detail), "待教练确认")
        url = reverse("training:schedule_review", args=[change.pk])
        self.assertEqual(self.client.post(url, {"stage": "coach", "decision": "approve"}).status_code, 302)
        service.review_change(change, self.coach, approve=True, stage="coach")
        with self.assertRaisesMessage(ValidationError, "下一审批阶段"):
            service.review_change(change, self.approver, approve=True, stage="final")
        service.review_change(change, self.approver, approve=True, stage="coach")
        with self.assertRaisesMessage(ValidationError, "下一审批阶段"):
            service.review_change(change, self.approver, approve=True, stage="coach")
        self.slot.refresh_from_db()
        self.assertIn(self.coach.pk, self.slot.coaches.values_list("pk", flat=True))
        self.client.force_login(self.approver)
        self.assertContains(self.client.get(detail), "待终审")
        self.assertEqual(self.client.post(url, {"stage": "final", "decision": "approve"}).status_code, 302)
        self.assertEqual(list(self.slot.coaches.values_list("pk", flat=True)), [self.approver.pk])

    def test_unchecked_duty_change_can_be_rejected_by_any_affected_coach(self):
        self.ready()
        before = service.day_snapshot(self.day)
        change = service.save_schedule(self.plan, self.scheduler, [{
            "type": "day", "id": self.day.pk, "revision": self.day.revision, "before": before,
            "after": before | {"duty_all": False, "duty_coaches": [self.scheduler.pk]},
        }], "调整值班")
        self.assertSetEqual(
            set(change.confirmation_users.values_list("pk", flat=True)),
            set(before["duty_coaches"]) - {self.scheduler.pk},
        )
        service.review_change(change, self.approver, approve=False, stage="coach", note="无法到岗")
        change.refresh_from_db()
        self.day.refresh_from_db()
        self.assertEqual(change.status, "rejected")
        self.assertEqual(change.review_note, "无法到岗")
        self.assertEqual(service.day_snapshot(self.day), before)

    def test_unchecked_expired_shared_task_change_covers_all_affected_slots(self):
        self.ready(general=True)
        later_slot = self.day.slots.get(period="afternoon")
        later_slot.kind = "general"
        later_slot.save()
        later_slot.coaches.set([self.approver])
        task = service.save_slot_task(self.slot, self.scheduler, {"title": "共同任务", "overview": "原内容"}, publish=True)
        later_task = service.save_slot_task(later_slot, self.admin, {"title": task.title}, publish=True)
        with patch("django.utils.timezone.now", return_value=later_slot.ends_at):
            self.assertTrue(service.task_edit_requires_approval(self.scheduler, task))
            service.save_slot_task(self.slot, self.scheduler, {"estimated_minutes": 20}, task=task)
            change = service.save_slot_task(
                self.slot, self.scheduler, {"overview": "补记", "reason": "补充实际训练内容"}, task=task,
            )
            self.assertSetEqual(
                set(change.confirmation_users.values_list("pk", flat=True)),
                {self.coach.pk, self.collaborator.pk, self.approver.pk},
            )
            for coach in (self.approver, self.collaborator, self.coach):
                service.review_change(change, coach, approve=True, stage="coach")
            service.save_schedule(
                self.plan, self.admin, [self.change_slot(later_slot, coaches=[self.coach.pk])],
            )
            with self.assertRaisesMessage(ValidationError, "关联时段的任务或排班已经变化"):
                service.review_change(change, self.approver, approve=True, stage="final")
        later_task.refresh_from_db()
        self.assertEqual(later_task.overview, "原内容")

    def test_publisher_can_edit_expired_shared_content_when_all_tasks_are_theirs(self):
        self.ready(general=True)
        later_slot = self.day.slots.get(period="afternoon")
        later_slot.kind = "general"
        later_slot.save()
        later_slot.coaches.set([self.coach])
        task = self.new_task(overview="原内容")
        later_task = service.save_slot_task(later_slot, self.coach, {"title": task.title}, publish=True)
        with patch("django.utils.timezone.now", return_value=later_slot.ends_at):
            self.assertFalse(service.task_edit_requires_approval(self.coach, task))
            service.save_slot_task(self.slot, self.coach, {"overview": "补记"}, task=task)
        later_task.refresh_from_db()
        self.assertEqual(later_task.overview, "补记")
        self.assertFalse(self.plan.schedule_changes.exists())

    def test_expired_task_without_publication_audit_still_requires_approval(self):
        self.ready()
        task = service.save_slot_task(self.slot, self.coach, {"title": "旧任务"})
        type(task).objects.filter(pk=task.pk).update(status="published")
        task.refresh_from_db()
        with patch("django.utils.timezone.now", return_value=self.slot.ends_at):
            self.assertTrue(service.task_edit_requires_approval(self.coach, task))
            with self.assertRaisesMessage(ValidationError, "请填写调整原因和实际执行情况"):
                service.save_slot_task(self.slot, self.coach, {"title": "补改旧任务"}, task=task)

    def test_rejection_and_stale_approval_never_apply(self):
        self.ready()
        payload = [self.change_slot(coaches=[self.collaborator.pk])]
        rejected = service.save_schedule(self.plan, self.scheduler, payload, "申请一", consultation_confirmed=True)
        stale = service.save_schedule(self.plan, self.scheduler, payload, "申请二", consultation_confirmed=True)
        service.review_change(rejected, self.approver, approve=False, note="不调整")
        self.slot.refresh_from_db()
        self.assertIn(self.coach.pk, self.slot.coaches.values_list("pk", flat=True))
        actual = service.save_schedule(self.plan, self.scheduler, payload, "申请三", consultation_confirmed=True)
        service.review_change(actual, self.approver, approve=True)
        with self.assertRaisesMessage(ValidationError, "已经变化"):
            service.review_change(stale, self.approver, approve=True)
        stale.refresh_from_db()
        self.assertEqual(stale.status, "pending")

    def test_superuser_adjusts_published_schedule_directly_and_stale_request_cannot_overwrite(self):
        self.ready()
        change = service.save_schedule(
            self.plan, self.scheduler, [self.change_slot(coaches=[self.collaborator.pk])], "待审交接",
            consultation_confirmed=True,
        )
        self.assertIsNone(service.save_schedule(
            self.plan, self.admin, [self.change_slot(coaches=[self.coach.pk])],
        ))
        with self.assertRaisesMessage(ValidationError, "已经变化"):
            service.review_change(change, self.approver, approve=True)
        self.assertEqual(list(self.slot.coaches.values_list("pk", flat=True)), [self.coach.pk])
        change.refresh_from_db()
        self.assertEqual(change.status, "pending")
        self.assertEqual(self.plan.schedule_changes.count(), 1)

    def test_superuser_saves_expired_published_task_without_approval(self):
        self.ready()
        task = self.new_task(assign_all=True)
        with patch("django.utils.timezone.now", return_value=datetime(2026, 1, 4, tzinfo=dt_timezone.utc)):
            url = reverse("training:task_edit", args=[task.pk])
            self.client.force_login(self.admin)
            self.assertNotContains(self.client.get(url), "提交修改审批")
            response = self.client.post(url, {"title": "直接补正"})
            self.assertEqual(response.status_code, 302)
            response = self.client.post(url, {"title": "再次补正", "reason": "补充说明"})
            self.assertEqual(response.status_code, 302)
            service.assign_competitors(task, self.admin, selected=[self.student.pk])
        task.refresh_from_db()
        self.assertEqual(task.title, "再次补正")
        record = TrainingChangeRecord.objects.get(task=task, actor=self.admin, action="保存任务", reason="补充说明")
        self.assertEqual(record.before["title"], "直接补正")
        self.assertEqual(record.after["title"], "再次补正")
        self.assertIsNotNone(task.executions.get(user=self.student2).revoked_at)
        self.assertFalse(self.plan.schedule_changes.exists())

    def test_requester_permission_revocation_is_rechecked(self):
        self.ready()
        change = service.save_schedule(
            self.plan,
            self.scheduler,
            [self.change_slot(coaches=[self.collaborator.pk])],
            "待审交接",
            consultation_confirmed=True,
        )
        self.plan.schedulers.remove(self.scheduler)
        with self.assertRaisesMessage(ValidationError, "申请人已无"):
            service.review_change(change, self.approver, approve=True)
        self.slot.refresh_from_db()
        self.assertIn(self.coach.pk, self.slot.coaches.values_list("pk", flat=True))

    def test_draft_and_cancelled_tasks_cannot_allocate_executions(self):
        self.ready()
        task = TrainingTask.objects.create(training_plan=self.plan, schedule_slot=self.slot, planned_date=self.day.date, title="历史草稿", created_by=self.coach)
        with self.assertRaisesMessage(ValidationError, "已发布任务"):
            service.assign_competitors(task, self.coach, reason="调整名单", selected=[self.student.pk])
        self.assertFalse(task.executions.exists())
        service.publish_slot_task(task, self.coach)
        task.status = "draft"
        task.save(update_fields=["status", "updated_at"])
        service.cancel_task(task, self.coach, "取消")
        with self.assertRaisesMessage(ValidationError, "已发布任务"):
            service.assign_competitors(task, self.coach, reason="调整名单", selected=[self.student.pk])

    def test_self_approval_is_allowed_with_scope_and_permission(self):
        self.ready()
        self.plan.approvers.add(self.scheduler)
        self.scheduler.user_permissions.add(
            Permission.objects.get(content_type__app_label="training", codename="approve_trainingplan")
        )
        self.scheduler = User.objects.get(pk=self.scheduler.pk)
        change = service.save_schedule(
            self.plan,
            self.scheduler,
            [self.change_slot(coaches=[self.collaborator.pk])],
            "本人申请并审批",
            consultation_confirmed=True,
        )
        service.review_change(change, self.scheduler, approve=True)
        change.refresh_from_db()
        self.assertEqual(change.requested_by_id, change.reviewed_by_id)

    def test_started_execution_rechecked_at_approval(self):
        self.ready()
        task = self.new_task()
        service.publish_slot_task(task, self.coach)
        change = service.save_schedule(
            self.plan, self.scheduler, [self.change_slot(kind="general")], "改活动", consultation_confirmed=True,
        )
        execution = task.executions.get(user=self.student)
        update_execution_facts(execution, user=self.student, status="in_progress")
        with patch("django.utils.timezone.now", return_value=self.slot.ends_at):
            service.review_change(change, self.approver, approve=True)
        handoff = service.save_schedule(
            self.plan, self.scheduler, [self.change_slot(coaches=[self.collaborator.pk])], "结束前换教练",
            consultation_confirmed=True,
        )
        service.review_change(handoff, self.approver, approve=True)
        task.refresh_from_db()
        self.assertEqual(task.title, "部署服务")


    def test_cancel_unstarted_does_not_start_or_lock_and_started_cannot_remove(self):
        self.ready()
        task = self.new_task()
        service.publish_slot_task(task, self.coach)
        service.assign_competitors(task, self.coach, reason="调整名单", selected=[self.student.pk])
        removed = task.executions.get(user=self.student2)
        self.assertEqual(removed.status, "assigned")
        self.assertIsNotNone(removed.revoked_at)
        self.assertEqual(removed.revoke_reason, "调整名单")
        self.assertIsNone(removed.started_at)
        self.assertFalse(task.is_locked)
        service.assign_competitors(task, self.coach, reason="调整名单", selected=[self.student.pk, self.student2.pk])
        self.assertEqual(task.executions.count(), 2)
        started = task.executions.get(user=self.student)
        update_execution_facts(started, user=self.student, status="in_progress")
        with self.assertRaisesMessage(ValidationError, "已经开始"):
            service.assign_competitors(task, self.coach, reason="调整名单", selected=[self.student2.pk])
        service.save_slot_task(self.slot, self.coach, {"title": "结束前允许修改"}, task=task)

    def test_archive_freezes_skill_correction_and_other_official_task_writes(self):
        self.ready()
        task = self.new_task()
        service.publish_slot_task(task, self.coach)
        update_execution_facts(task.executions.get(user=self.student), user=self.student, status="in_progress")
        skill = Skill.objects.create(skill_project=self.project, primary_domain=self.linux, name="LDAP")
        service.set_task_skills(task, self.coach, [skill.pk])
        self.assertEqual(task.skill_links.get().skill_id, skill.pk)
        self.assertTrue(task.change_records.filter(action="修正技能关联").exists())
        self.enterContext(patch("django.utils.timezone.now", return_value=datetime(2026, 1, 3, tzinfo=dt_timezone.utc)))
        service.set_plan_archive(self.plan, self.admin, archived=True)
        for actor in (self.coach, self.admin):
            with self.assertRaises(PermissionDenied):
                service.set_task_skills(task, actor, [])
            with self.assertRaises(PermissionDenied):
                service.save_slot_task(self.slot, actor, {"title": "改归档任务"}, task=task)
            with self.assertRaises(PermissionDenied):
                service.assign_competitors(task, actor, reason="调整名单", selected=[self.student.pk])
        task.refresh_from_db()
        self.assertEqual(task.title, "部署服务")
        self.assertEqual(task.executions.filter(revoked_at__isnull=True).count(), 2)

    def test_archive_confirmation_permissions_pending_changes_and_unlock(self):
        from . import entry_operations, plan_members
        from .log_management import set_plan_log_lock

        self.ready()
        url = reverse("training:plan_archive", args=[self.plan.pk])
        detail = reverse("training:plan_detail", args=[self.plan.pk])
        self.client.force_login(self.scheduler)
        self.assertEqual(self.client.post(url, {"action": "archive"}).status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(url), "只能归档已发布且已结束")
        self.enterContext(patch("django.utils.timezone.now", return_value=datetime(2026, 1, 3, tzinfo=dt_timezone.utc)))
        self.assertContains(self.client.get(url), "确认归档锁定")
        change = TrainingScheduleChange.objects.create(training_plan=self.plan, requested_by=self.coach, reason="复核", payload=[])
        self.assertEqual(self.client.post(url, {"action": "archive"}).status_code, 302)
        self.plan.refresh_from_db()
        self.assertFalse(self.plan.is_archived)
        self.assertContains(self.client.get(url), "先处理该计划待审的调整申请")
        service.review_change(change, self.admin, approve=False)
        TrainingPlan.objects.filter(pk=self.plan.pk).update(is_priority=True)
        set_plan_log_lock(actor=self.admin, plan_id=self.plan.pk, locked=True)
        self.assertEqual(self.client.post(url, {"action": "archive"}).status_code, 302)
        self.plan.refresh_from_db()
        self.assertTrue(self.plan.is_archived)
        self.assertTrue(self.plan.logs_locked)
        self.assertFalse(self.plan.is_priority)
        self.assertContains(self.client.get(detail), "已归档")
        self.assertContains(self.client.get(detail), "解除计划归档")
        self.assertNotContains(self.client.get(detail), "编辑计划")
        archive_list = self.client.get(reverse("training:plan_list"), {"scope": "all", "status": "archived"})
        self.assertContains(archive_list, self.plan.compact_date_title)
        self.assertFalse(next(row.record.can_edit for row in archive_list.context["table"].rows if row.record.pk == self.plan.pk))
        self.assertEqual(self.client.post(reverse("training:plan_edit", args=[self.plan.pk])).status_code, 403)
        with self.assertRaises(PermissionDenied):
            plan_members.save_roster(self.admin, self.plan, "responsible_coaches", {self.coach.pk})
        with self.assertRaisesMessage(ValidationError, "已归档"):
            entry_operations.withdrawal_state(self.plan, self.admin, "plan")
        self.assertEqual(self.client.post(url, {"action": "unlock"}).status_code, 302)
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.status, TrainingPlan.Status.COMPLETED)
        self.assertTrue(self.plan.logs_locked)
        self.assertIn("编辑计划", self.client.get(detail).content.decode())
        self.assertEqual(set(self.plan.change_records.filter(action__in=["归档训练计划", "解除训练计划归档"])
                             .values_list("actor_id", flat=True)), {self.admin.pk})

    def test_cancel_task_keeps_started_facts_and_blocks_updates(self):
        self.ready()
        task = self.new_task()
        service.publish_slot_task(task, self.coach)
        execution = task.executions.get(user=self.student)
        update_execution_facts(execution, user=self.student, status="in_progress")
        with self.assertRaisesMessage(ValidationError, "撤回"):
            service.cancel_task(task, self.coach, "调整任务")
        execution.refresh_from_db()
        self.assertIsNotNone(execution.started_at)
        self.assertEqual(task.executions.count(), 2)
        update_execution_facts(execution, user=self.student, status="completed")

    def test_audit_records_cannot_be_overwritten(self):
        record = service.audit(self.plan, self.admin, "测试记录")
        with self.assertRaises(ValidationError):
            record.save()
        with self.assertRaises(ValidationError):
            record.delete()

    def test_export_layout_and_only_published_effective_content(self):
        self.ready()
        first = self.new_task(title="第一任务" * 15)
        afternoon = self.day.slots.get(period="afternoon")
        afternoon.kind = "general"
        afternoon.save()
        afternoon.coaches.add(self.coach)
        service.save_slot_task(afternoon, self.coach, {"title": "机密草稿"})
        service.publish_slot_task(first, self.coach)
        rest = self.day.slots.get(period="evening")
        change = service.save_schedule(
            self.plan, self.scheduler, [self.change_slot(rest, kind="rest")], "晚间休息", consultation_confirmed=True,
        )
        service.review_change(change, self.approver, approve=True)
        service.save_schedule(
            self.plan, self.scheduler, [self.change_slot(coaches=[self.collaborator.pk])], "待审批改主教练",
            consultation_confirmed=True,
        )
        sheet = load_workbook(BytesIO(build_plan_workbook(self.plan)))["训练计划"]
        self.assertEqual(
            [sheet.cell(2, col).value for col in range(1, 9)],
            ["日期", "星期", "时间", "领域", "训练任务", "负责教练", "值班人员", "备注"],
        )
        self.assertIn("第一任务", sheet["E4"].value)
        self.assertNotIn("机密草稿", str(list(sheet.values)))
        self.assertEqual(sheet["D6"].value, "休息")
        self.assertIn("A3:A6", str(sheet.merged_cells))
        self.assertIn("coach", sheet["F4"].value)
        self.assertNotIn("（主）", sheet["F4"].value)
        self.assertTrue(sheet["E4"].alignment.wrap_text)

    def test_export_preserves_formula_like_titles_and_notes_as_text(self):
        self.ready()
        self.plan.implementation_audience = "=1+1"
        self.plan.save()
        self.day.note = "=HYPERLINK(\"https://example.invalid\")"
        self.day.save()
        sheet = load_workbook(BytesIO(build_plan_workbook(self.plan)))["训练计划"]
        self.assertEqual(sheet["A1"].value, self.plan.full_title)
        self.assertEqual(sheet["A1"].data_type, "s")
        self.assertEqual(sheet["H3"].data_type, "s")
        self.assertEqual(sheet["A1"].font.name, "仿宋")
        self.assertEqual(sheet["A1"].font.sz, 18)

    def test_http_modal_title_only_and_unauthorized_edit_denied(self):
        self.ready()
        self.client.force_login(self.coach)
        url = reverse("training:slot_task_create", args=[self.slot.pk])
        response = self.client.post(url, {"title": "只填标题"}, HTTP_HX_REQUEST="true")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "任务已保存；只有已发布任务对选手可见。")
        self.assertContains(response, f"<strong>{self.plan.implementation_audience}</strong> · {self.plan.compact_title_tail}")
        self.assertContains(response, 'hx-swap-oob="beforeend"')
        self.assertNotContains(response, "<html")
        self.assertEqual(response.headers["HX-Trigger"], "scheduleChanged")
        self.assertEqual(TrainingTask.objects.get(title="只填标题").assign_all, True)
        self.client.force_login(self.student)
        self.assertEqual(self.client.post(url, {"title": "越权"}).status_code, 403)

    def test_plan_task_detail_dialog_returns_to_grid_on_save(self):
        self.ready()
        self.client.force_login(self.coach)
        url = reverse("training:slot_task_create", args=[self.slot.pk])
        headers = {"HTTP_HX_REQUEST": "true", "HTTP_HX_TARGET": "plan-task-editor"}
        self.assertContains(self.client.get(url, **headers), 'hx-target="#plan-task-editor"')
        response = self.client.post(url, {"title": "详细编辑", "overview": "详细说明"}, **headers)
        self.assertEqual(response["HX-Trigger"], "planTaskSaved")
        grid = self.client.get(reverse("training:plan_detail", args=[self.plan.pk]), {"fragment": "plan-grid"}, HTTP_HX_REQUEST="true")
        self.assertContains(grid, "详细编辑")
        self.assertNotContains(grid, "<html")
        self.assertEqual(self.slot.tasks.get().overview, "详细说明")

    def test_htmx_saves_only_related_row_and_filter_changes_refresh_results(self):
        self.ready()
        self.client.force_login(self.coach)
        url = reverse("training:slot_task_create", args=[self.slot.pk])
        current = "http://testserver" + reverse("training:plan_detail", args=[self.plan.pk])
        response = self.client.post(url, {"title": "局部新增"}, HTTP_HX_REQUEST="true", HTTP_HX_CURRENT_URL=current)
        self.assertIn('"rowsUpdated": true', response.headers["HX-Trigger"])
        self.assertNotContains(response, "<html")
        self.assertContains(response, "局部新增")
        unrelated = self.day.slots.get(period="evening")
        self.assertNotContains(response, f'id="schedule-slot-{unrelated.pk}"')
        task = self.slot.tasks.get()
        response = self.client.post(
            reverse("training:task_edit", args=[task.pk]), {"title": "筛选中修改"},
            HTTP_HX_REQUEST="true", HTTP_HX_CURRENT_URL=current + "?q=LDAP",
        )
        self.assertEqual(response.headers["HX-Trigger"], "scheduleChanged")
        self.assertNotContains(response, 'hx-swap-oob="outerHTML"')

    def test_http_filter_and_private_execution_visibility(self):
        self.ready()
        task = self.new_task(title="LDAP训练")
        service.publish_slot_task(task, self.coach)
        self.client.force_login(self.student)
        response = self.client.get(reverse("training:plan_detail", args=[self.plan.pk]), {"q": "LDAP", "tab": "tasks"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context["table"].data), 1)
        self.assertEqual(self.client.get(reverse("training:my_training")).status_code, 200)
        detail = self.client.get(reverse("training:task_detail", args=[task.pk]))
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(
            list(detail.context["visible_executions"].values_list("user_id", flat=True)), [self.student.pk]
        )

    def test_plan_detail_task_filters_and_fragment(self):
        self.ready()
        task = self.new_task(title="LDAP训练")
        service.publish_slot_task(task, self.coach)
        self.client.force_login(self.scheduler)
        url = reverse("training:plan_detail", args=[self.plan.pk])
        schedule = self.client.get(url)
        self.assertContains(schedule, 'name="q"')
        self.assertNotContains(schedule, 'data-training-clear-selection')
        self.assertNotContains(schedule, '官方已到执行时间的任务分配')
        page = self.client.get(url, {"tab": "tasks"})
        self.assertContains(page, 'name="q"')
        self.assertEqual(
            {row.day.date for row in page.context["table"].data},
            set(self.plan.schedule_days.values_list("date", flat=True)),
        )
        self.assertContains(page, 'tab tab-active')
        self.assertNotContains(page, "data-list-filter-reset")
        response = self.client.get(url, {"tab": "tasks", "fragment": "results", "q": "LDAP"}, HTTP_HX_REQUEST="true")
        self.assertContains(response, f'data-list-filter-reset href="{url}?tab=details"')
        self.assertContains(response, "LDAP训练")
        self.assertNotContains(response, "<html")
        self.assertEqual(len(response.context["table"].data), 1)

    def test_week_cell_duty_save_and_stale_revision(self):
        self.ready(publish=False)
        self.client.force_login(self.scheduler)
        url = reverse("training:plan_cell_edit", args=[self.plan.pk, "day", self.day.pk])
        form = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertContains(form, "值班与备注")
        self.assertContains(form, '<details class="min-w-0">\n          <summary class="cursor-pointer text-xs">备注</summary>')
        data = {"object_id": self.day.pk, "revision": form.context["form"].initial["revision"],
                "duty_all": "on", "note": "新值班备注", "position": "q=新值班"}
        saved = self.client.post(url, data, HTTP_HX_REQUEST="true")
        self.assertEqual(saved["HX-Retarget"], "#plan-week")
        self.assertContains(saved, "新值班备注")
        self.day.refresh_from_db()
        self.assertEqual(self.day.note, "新值班备注")
        self.assertTrue(self.day.duty_all)
        stale = self.client.post(url, data | {"note": "别人的改动"}, HTTP_HX_REQUEST="true")
        self.assertContains(stale, "记录已被更新")
        self.assertContains(stale, "别人的改动")
        self.assertContains(stale, '<details class="min-w-0" open>\n          <summary class="cursor-pointer text-xs">备注</summary>')
        self.day.refresh_from_db()
        self.assertEqual(self.day.note, "新值班备注")

    def test_student_compiler_edits_and_publishes_the_shared_plan(self):
        self.ready(publish=False)
        self.client.force_login(self.admin)
        members = reverse("training:plan_members", args=[self.plan.pk])
        self.assertContains(self.client.get(members), "选手编排人")
        settings = {"stage": "student_compiler", "expected_compiler": ""}
        self.client.post(members, settings | {"student_compiler": self.coach.pk})
        self.plan.refresh_from_db()
        self.assertIsNone(self.plan.student_compiler_id)
        self.client.post(members, settings | {"student_compiler": self.student.pk})
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.student_compiler_id, self.student.pk)
        self.assertFalse(self.student.has_perm("training.schedule_trainingplan"))
        self.assertFalse(self.student.has_perm("training.add_trainingtask"))

        self.client.force_login(self.student)
        detail = reverse("training:plan_detail", args=[self.plan.pk])
        self.assertContains(self.client.get(detail), "编辑排班")
        self.assertContains(self.client.get(detail, {"editing": "schedule"}), "批量保存排班")
        self.assertEqual(self.client.get(members).status_code, 403)
        self.assertEqual(self.client.get(reverse("training:plan_clear", args=[self.plan.pk, "clear_schedule"])).status_code, 403)
        self.assertEqual(self.client.get(reverse("training:schedule_publish", args=[self.plan.pk])).status_code, 200)
        day_url = reverse("training:plan_cell_edit", args=[self.plan.pk, "day", self.day.pk])
        day_form = self.client.get(day_url, HTTP_HX_REQUEST="true").context["form"]
        saved = self.client.post(day_url, {"object_id": self.day.pk, "revision": day_form.initial["revision"],
                                         "duty_all": "on", "note": "选手安排"}, HTTP_HX_REQUEST="true")
        self.assertEqual(saved["HX-Retarget"], "#plan-week")

        schedule_url = reverse("training:schedule_publish", args=[self.plan.pk])
        preview = self.client.get(schedule_url)
        self.assertTrue(preview.context["token"])
        self.assertEqual(self.client.post(schedule_url, {"token": preview.context["token"]}).status_code, 302)
        task_url = reverse("training:plan_cell_edit", args=[self.plan.pk, "task", self.slot.pk])
        task_form = self.client.get(task_url, HTTP_HX_REQUEST="true").context["form"]
        self.assertEqual(self.client.post(task_url, {"revision": task_form.initial["revision"], "title": "共用训练任务"},
                                          HTTP_HX_REQUEST="true")["HX-Retarget"], "#plan-week")
        task = self.slot.tasks.get()
        self.assertContains(self.client.get(detail, {"editing": "task"}), "共用训练任务")
        self.assertNotIn(task, visible_training_tasks_for(self.student2))
        self.assertEqual(self.client.post(reverse("training:task_action", args=[task.pk]), {
            "action": "cancel", "reason": "校验权限",
        }).status_code, 403)
        publish_url = reverse("training:publish_all_tasks", args=[self.plan.pk])
        preview = self.client.get(publish_url)
        self.assertTrue(preview.context["token"])
        self.assertEqual(self.client.post(publish_url, {"token": preview.context["token"]}).status_code, 302)
        self.assertSetEqual(set(task.executions.values_list("user_id", flat=True)), {self.student.pk, self.student2.pk})

        slot_url = reverse("training:plan_cell_edit", args=[self.plan.pk, "slot", self.slot.pk])
        slot_form = self.client.get(slot_url, HTTP_HX_REQUEST="true").context["form"]
        changed = self.client.post(slot_url, {"object_id": self.slot.pk, "revision": slot_form.initial["revision"],
                                            "domain_choice": str(self.linux.pk), "coaches": self.coach.pk,
                                            "reason": "调整教练", "consultation_confirmed": "1"}, HTTP_HX_REQUEST="true")
        self.assertContains(changed, "已提交审批")
        service.review_change(self.plan.schedule_changes.get(), self.approver, approve=True)
        self.assertFalse(self.slot.coaches.filter(pk=self.collaborator.pk).exists())

    def test_student_compiler_does_not_carry_to_another_plan_or_after_member_removal(self):
        from .plan_members import confirm_members, preview_members, save_student_compiler

        self.ready(publish=False)
        save_student_compiler(self.admin, self.plan, self.student.pk, None)
        other_plan = TrainingPlan.objects.create(
            training_cycle=self.cycle_obj, start_date=self.plan.start_date, end_date=self.plan.end_date,
            created_by=self.admin, published_at=timezone.now(), objective="另一份计划",
        )
        other_plan.participants.create(user=self.student)
        self.client.force_login(self.student)
        self.assertNotContains(self.client.get(reverse("training:plan_detail", args=[other_plan.pk])), "编辑排班")
        self.assertEqual(self.client.get(reverse("training:schedule_publish", args=[other_plan.pk])).status_code, 403)

        schedule_url = reverse("training:schedule_publish", args=[self.plan.pk])
        pending = self.client.get(schedule_url).context["token"]
        removal = preview_members(actor=self.admin, plan=self.plan, ids=[self.student.pk], operation="remove")
        confirm_members(actor=self.admin, plan=self.plan, token=removal["token"])
        self.plan.refresh_from_db()
        self.assertIsNone(self.plan.student_compiler_id)
        self.assertEqual(self.client.post(schedule_url, {"token": pending}).status_code, 403)
        self.assertFalse(self.plan.schedule_days.filter(schedule_published_at__isnull=False).exists())

    def test_plan_domain_coaches_prefill_is_scoped_to_plan_and_keeps_saved_slot(self):
        import json
        from .plan_members import domain_coach_defaults, save_roster

        self.ready(publish=False)
        self.client.force_login(self.admin)
        link = self.cycle_obj.skill_tree_version_links.get(technical_domain=self.linux)
        url = reverse("training:plan_domain_coaches", args=[self.plan.pk, link.pk])
        self.assertEqual(self.client.post(url, {"coaches": [self.student.pk]}).status_code, 302)
        self.assertFalse(self.plan.domain_coaches.exists())
        self.assertEqual(self.client.post(url, {"coaches": [self.scheduler.pk]}).status_code, 302)
        self.assertEqual(domain_coach_defaults(self.plan), {str(self.linux.pk): [str(self.scheduler.pk)]})
        self.assertEqual(set(self.slot.coaches.values_list("pk", flat=True)), {self.coach.pk, self.collaborator.pk})
        cell = self.client.get(reverse("training:plan_cell_edit", args=[self.plan.pk, "slot", self.slot.pk]), HTTP_HX_REQUEST="true")
        self.assertEqual(json.loads(cell.context["form"].fields["domain_choice"].widget.attrs["data-domain-coach-defaults"]),
                         {str(self.linux.pk): [str(self.scheduler.pk)]})
        self.assertContains(cell, "data-coach-adjustment")
        self.assertEqual(self.client.post(url, {"coaches": [self.collaborator.pk]}).status_code, 302)
        self.assertEqual(domain_coach_defaults(self.plan), {str(self.linux.pk): [str(self.scheduler.pk)]})
        self.client.force_login(self.student)
        self.assertEqual(self.client.post(url, {"coaches": [self.scheduler.pk]}).status_code, 403)
        save_roster(self.admin, self.plan, "responsible_coaches", {self.coach.pk, self.collaborator.pk, self.approver.pk})
        self.assertFalse(self.plan.domain_coaches.exists())

    def test_week_cell_task_save_preserves_details_and_respects_visibility(self):
        self.ready()
        self.client.force_login(self.coach)
        url = reverse("training:plan_cell_edit", args=[self.plan.pk, "task", self.slot.pk])
        page = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertNotContains(page, 'name="overview"')
        data = {"revision": page.context["form"].initial["revision"], "title": "周表任务"}
        saved = self.client.post(url, data, HTTP_HX_REQUEST="true")
        self.assertEqual(saved["HX-Retarget"], "#plan-week")
        task = self.slot.tasks.get()
        self.assertEqual(task.status, "draft")
        TrainingTask.objects.filter(pk=task.pk).update(requirements="完整编辑页的目标", overview="完整编辑页的概要")
        updated_form = self.client.get(url, HTTP_HX_REQUEST="true")
        data.update(revision=updated_form.context["form"].initial["revision"], title="新标题", overview="新的概要")
        self.assertContains(self.client.post(url, data, HTTP_HX_REQUEST="true"), "任务已保存")
        task.refresh_from_db()
        self.assertEqual(task.title, "新标题")
        self.assertEqual(task.overview, "完整编辑页的概要")
        self.assertEqual(task.requirements, "完整编辑页的目标")
        self.client.force_login(self.student)
        plan_url = reverse("training:plan_detail", args=[self.plan.pk])
        self.assertNotContains(self.client.get(plan_url, {"editing": 1}), task.title)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        service.publish_slot_task(task, self.coach)
        self.assertContains(self.client.get(plan_url), task.title)

    def test_week_cell_published_schedule_submits_approval(self):
        self.ready()
        self.client.force_login(self.scheduler)
        url = reverse("training:plan_cell_edit", args=[self.plan.pk, "slot", self.slot.pk])
        form = self.client.get(url, HTTP_HX_REQUEST="true")
        self.assertContains(form, "提交审批")
        result = self.client.post(url, {
            "object_id": self.slot.pk, "revision": form.context["form"].initial["revision"],
            "domain_choice": str(self.linux.pk), "coaches": [self.coach.pk],
            "reason": "调整负责教练", "consultation_confirmed": "1",
        }, HTTP_HX_REQUEST="true")
        self.assertContains(result, "已提交审批")
        self.assertIn(self.collaborator, self.slot.coaches.all())
        self.assertTrue(self.plan.schedule_changes.filter(requested_by=self.scheduler, status="pending").exists())

    def test_plan_batch_previews_schedule_and_tasks_separately(self):
        self.ready()
        self.client.force_login(self.scheduler)
        detail = reverse("training:plan_detail", args=[self.plan.pk])
        default_page = self.client.get(detail)
        self.assertContains(default_page, "批量编辑排班")
        self.assertContains(default_page, "批量编辑任务")
        self.assertNotContains(default_page, "按时段编辑")
        self.assertNotContains(default_page, "data-batch-cell")
        schedule_page = self.client.get(detail, {"editing": "schedule"})
        self.assertContains(schedule_page, "批量保存排班")
        self.assertContains(schedule_page, 'data-kind="day" data-batch-cell')
        self.assertContains(schedule_page, 'data-kind="slot" data-batch-cell')
        self.assertNotContains(schedule_page, 'data-kind="task" data-batch-cell')
        task_page = self.client.get(detail, {"editing": "task"})
        self.assertContains(task_page, "批量保存任务")
        self.assertContains(task_page, 'data-kind="task" data-batch-cell')
        self.assertNotContains(task_page, 'data-kind="day" data-batch-cell')
        self.assertNotContains(task_page, 'data-kind="slot" data-batch-cell')
        endpoint = reverse("training:plan_cells_batch", args=[self.plan.pk])
        items = [
            {"kind": "day", "id": self.day.pk, "fields": [
                ["object_id", str(self.day.pk)], ["revision", str(self.day.revision)], ["duty_all", "on"],
                ["note", "调整值班备注"],
            ]},
            {"kind": "task", "id": self.slot.pk, "fields": [
                ["revision", f"{self.slot.revision}:new"], ["title", "批量任务"],
            ]},
        ]
        payload = {"items": items, "position": "editing=schedule", "reason": "补充值班说明", "consultation": True}
        invalid = self.client.post(endpoint, payload, content_type="application/json")
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("当前编辑类型", invalid.json()["errors"][0])
        self.assertFalse(self.plan.schedule_changes.exists())
        preview = self.client.post(endpoint, payload | {"items": items[:1]}, content_type="application/json")
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertEqual([row["approval"] for row in preview.json()["rows"]], [True])
        self.assertFalse(self.plan.schedule_changes.exists())
        self.assertFalse(self.plan.tasks.exists())
        token = {"token": preview.json()["token"]}
        applied = self.client.post(endpoint, token, content_type="application/json")
        self.assertEqual(applied.status_code, 200, applied.content)
        self.assertEqual(self.plan.schedule_changes.count(), 1)
        self.assertEqual(self.client.post(endpoint, token, content_type="application/json").status_code, 200)
        self.assertEqual(self.plan.schedule_changes.count(), 1)
        preview = self.client.post(endpoint, {"items": items[1:], "position": "editing=task"}, content_type="application/json")
        self.assertEqual(preview.status_code, 200, preview.content)
        self.assertEqual([row["approval"] for row in preview.json()["rows"]], [False])
        self.assertFalse(self.plan.tasks.exists())
        applied = self.client.post(endpoint, {"token": preview.json()["token"]}, content_type="application/json")
        self.assertEqual(applied.status_code, 200, applied.content)
        self.assertEqual(self.plan.tasks.get().status, "draft")

    def test_plan_batch_stale_confirmation_saves_neither_slot_nor_day(self):
        self.ready()
        self.client.force_login(self.admin)
        endpoint = reverse("training:plan_cells_batch", args=[self.plan.pk])
        items = [
            {"kind": "slot", "id": self.slot.pk, "fields": [
                ["object_id", str(self.slot.pk)], ["revision", str(self.slot.revision)],
                ["domain_choice", str(self.linux.pk)], ["coaches", str(self.coach.pk)],
            ]},
            {"kind": "day", "id": self.day.pk, "fields": [
                ["object_id", str(self.day.pk)], ["revision", str(self.day.revision)], ["duty_all", "on"],
                ["note", "批量备注"],
            ]},
        ]
        preview = self.client.post(endpoint, {"items": items, "position": "editing=schedule"}, content_type="application/json")
        self.assertEqual(preview.status_code, 200, preview.content)
        TrainingScheduleDay.objects.filter(pk=self.day.pk).update(revision=self.day.revision + 1, note="其他人已编辑")
        response = self.client.post(endpoint, {"token": preview.json()["token"]}, content_type="application/json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("记录已被更新", response.json()["errors"][0])
        self.assertIn(self.collaborator, self.slot.coaches.all())
        self.day.refresh_from_db()
        self.assertEqual(self.day.note, "其他人已编辑")

    def test_all_assigned_coaches_can_fill_slot_tasks(self):
        self.ready()
        self.assertTrue(service.can_fill(self.collaborator, self.slot, create=True))
        self.slot.coaches.remove(self.collaborator)
        self.assertFalse(service.can_fill(self.collaborator, self.slot, create=True))

    def test_http_invalid_form_retains_inputs_and_cannot_spoof_selected_days(self):
        self.ready()
        self.client.force_login(self.scheduler)
        url = reverse("training:schedule_edit", args=[self.plan.pk])
        response = self.client.get(url, {"days": [self.day.pk], "day_only": "1"}, HTTP_HX_REQUEST="true")
        self.assertContains(response, "编辑全天排班")
        self.assertContains(response, f"<strong>{self.plan.implementation_audience}</strong> · {self.plan.compact_title_tail}")
        self.assertNotContains(response, "<html")
        response = self.client.post(
            url,
            {
                "days": [self.day.pk],
                "day_only": "1",
                "day-TOTAL_FORMS": 0,
                "day-INITIAL_FORMS": 0,
                "slot-TOTAL_FORMS": 0,
                "slot-INITIAL_FORMS": 0,
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["day_forms"].non_form_errors())

    def test_http_schedule_save_uses_local_fragment_and_next_day(self):
        self.ready(publish=False)
        self.client.force_login(self.scheduler)
        url = reverse("training:schedule_edit", args=[self.plan.pk])
        response = self.client.get(url, {"days": self.day.pk, "day_only": "1"}, HTTP_HX_REQUEST="true")
        self.assertNotContains(response, 'name="consultation_confirmed"')
        data = {"days": self.day.pk, "day_only": "1", "reason": "更新备注"}
        for key in ("day", "slot"):
            formset = response.context[f"{key}_forms"]
            data[f"{key}-TOTAL_FORMS"] = len(formset)
            data[f"{key}-INITIAL_FORMS"] = len(formset)
            for form in formset:
                for name, value in form.initial.items():
                    if name in form.fields and value is not None and value is not False:
                        data[f"{form.prefix}-{name}"] = "on" if value is True else value
        data["day-0-note"] = "测试备注保留"
        response = self.client.post(url, data, HTTP_HX_REQUEST="true")
        self.assertContains(response, "继续下一天")
        self.assertEqual(response.headers["HX-Trigger"], "scheduleChanged")
        self.assertNotContains(response, "<html")
        self.day.refresh_from_db()
        self.assertEqual(self.day.note, "测试备注保留")
        self.assertFalse(self.plan.schedule_changes.exists())

        service.publish_schedule(self.plan, self.scheduler)
        response = self.client.get(url, {"days": self.day.pk, "day_only": "1"}, HTTP_HX_REQUEST="true")
        self.assertContains(response, 'name="consultation_confirmed"')
        for key in ("day", "slot"):
            for form in response.context[f"{key}_forms"]:
                data[f"{form.prefix}-revision"] = form.initial["revision"]
        data["day-0-note"] = "已发布排班调整"
        response = self.client.post(url, data, HTTP_HX_REQUEST="true")
        self.assertContains(response, "调整申请已提交")
        change = self.plan.schedule_changes.get()
        self.assertEqual(change.confirmations, [])
        self.assertIsNone(change.consultation_confirmed_at)
        self.day.refresh_from_db()
        self.assertEqual(self.day.note, "测试备注保留")
        service.review_change(change, self.approver, approve=True)
        self.day.refresh_from_db()
        self.assertEqual(self.day.note, "已发布排班调整")

    def test_snapshot_does_not_refresh_on_unrelated_day_edit(self):
        self.ready(all_coaches=True)
        original = set(self.day.duty_coaches.values_list("pk", flat=True))
        self.person("new-coach-after-publish", "coach")
        before = service.day_snapshot(self.day)
        payload = [
            {
                "type": "day",
                "id": self.day.pk,
                "revision": self.day.revision,
                "before": before,
                "after": before | {"note": "只改备注"},
            }
        ]
        change = service.save_schedule(self.plan, self.scheduler, payload, "修改备注", consultation_confirmed=True)
        service.review_change(change, self.approver, approve=True)
        self.assertSetEqual(set(self.day.duty_coaches.values_list("pk", flat=True)), original)

    def test_title_only_edit_does_not_change_published_assignment_snapshot(self):
        self.ready()
        task = self.new_task()
        service.publish_slot_task(task, self.coach)
        later = self.person("new-student-after-publish", "competitor")
        self.client.force_login(self.coach)
        response = self.client.post(
            reverse("training:task_edit", args=[task.pk]), {"title": "仅修改标题"}, HTTP_HX_REQUEST="true"
        )
        self.assertEqual(response.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.title, "仅修改标题")
        self.assertFalse(task.executions.filter(user=later).exists())

    def test_permission_only_cannot_export_task_titles(self):
        self.ready()
        self.student.user_permissions.remove(
            Permission.objects.get(content_type__app_label="training", codename="view_trainingtask")
        )
        self.client.force_login(self.student)
        self.assertEqual(self.client.get(reverse("training:plan_export", args=[self.plan.pk])).status_code, 403)

    def test_admin_workflow_is_read_only_and_audit_bulk_updates_denied(self):
        from django.contrib import admin

        self.client.force_login(self.admin)
        response = self.client.get(reverse("admin:training_trainingplan_change", args=[self.plan.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, 'name="_save"')
        record = service.audit(self.plan, self.admin, "测试审计不可覆盖")
        with self.assertRaises(ValidationError):
            self.plan.change_records.filter(pk=record.pk).update(action="覆盖")
        with self.assertRaises(ValidationError):
            self.plan.change_records.filter(pk=record.pk).delete()
        self.assertIn(TrainingScheduleSlot, admin.site._registry)

    def test_legacy_attach_keeps_ids_and_started_legacy_is_rejected(self):
        self.ready()
        legacy = TrainingTask.objects.create(
            training_plan=self.plan, planned_date=self.day.date, title="旧任务", created_by=self.admin
        )
        pk = legacy.pk
        service.attach_legacy_task(legacy, self.slot, self.admin)
        legacy.refresh_from_db()
        self.assertEqual(legacy.pk, pk)
        self.assertEqual(legacy.schedule_slot_id, self.slot.pk)
        historical = TrainingTask.objects.create(
            training_plan=self.plan, planned_date=self.day.date, title="历史执行", created_by=self.admin
        )
        TaskExecution.objects.create(training_task=historical, user=self.student, status="in_progress")
        with self.assertRaises(ValidationError):
            service.attach_legacy_task(historical, self.slot, self.admin)



    def test_entries_two_views_preserve_empty_and_disabled_slots(self):
        self.client.force_login(self.scheduler)
        url = reverse("training:plan_detail", args=[self.plan.pk])
        day = self.client.get(url)
        detail = self.client.get(url, {"tab": "details"})
        self.assertEqual(len(day.context["days"]), 2)
        self.assertEqual(len(detail.context["table"].data), 8)
        self.assertContains(detail, "明细视图")
        self.assertContains(day, 'data-toggle-plan-week')
        self.assertNotContains(day, 'id="task-dialog"')

    def test_entries_both_views_paginate_by_dates_and_filter_slots(self):
        from datetime import timedelta
        type(self.cycle_obj).objects.filter(pk=self.cycle_obj.pk).update(end_date=self.plan.start_date + timedelta(days=40))
        self.cycle_obj.refresh_from_db()
        plan = TrainingPlan.objects.create(training_cycle=self.cycle_obj, title="长计划",
            start_date=self.plan.start_date, end_date=self.plan.start_date + timedelta(days=35), objective="训练", created_by=self.admin)
        service.initialize_schedule(plan)
        self.client.force_login(self.admin)
        url = reverse("training:plan_detail", args=[plan.pk])
        first = self.client.get(url, {"tab": "details"})
        complete = self.client.get(url)
        self.assertEqual(len(complete.context["days"]), 36)
        self.assertEqual(len(complete.context["months"]), 2)
        self.assertEqual(len(first.context["table"].data), 124)
        second = self.client.get(url, {"tab": "details", "page": "2", "sort": "-date"})
        self.assertEqual(len(second.context["table"].data), 20)
        filtered = self.client.get(url, {"week": plan.end_date, "period": "morning", "date_from": plan.end_date})
        self.assertEqual(len(filtered.context["days"]), 1)
        self.assertContains(filtered, "不符合筛选")
        invalid = self.client.get(url, {"domain": "invalid", "tab": "details"})
        self.assertEqual(len(invalid.context["table"].data), 0)






    def test_entries_withdraw_republish_preserves_assignments(self):
        from django.core import signing
        from .entry_operations import withdrawal_state, withdraw
        self.ready()
        task = self.new_task()
        ids = list(task.executions.values_list("pk", flat=True))
        _, guard = withdrawal_state(self.plan, self.admin, "task", task.pk)
        token = signing.dumps({"user": self.admin.pk, "plan": self.plan.pk, "level": "task", "task": task.pk,
            "reason": "修订", "guard": guard}, salt="training.withdraw")
        withdraw(self.plan, self.admin, token)
        task.refresh_from_db()
        self.assertEqual(task.status, "draft")
        task = service.publish_slot_task(task, self.collaborator)
        self.assertEqual(ids, list(task.executions.values_list("pk", flat=True)))
        with patch("django.utils.timezone.now", return_value=self.slot.ends_at):
            self.assertTrue(service.task_edit_requires_approval(self.coach, task))
            self.assertFalse(service.task_edit_requires_approval(self.collaborator, task))
            service.set_task_skills(task, self.collaborator, [])
        _, guard = withdrawal_state(self.plan, self.admin, "task", task.pk)
        withdraw(self.plan, self.admin, signing.dumps({"user": self.admin.pk, "plan": self.plan.pk, "level": "task", "task": task.pk, "reason": "修订", "guard": guard}, salt="training.withdraw"))
        _, guard = withdrawal_state(self.plan, self.admin, "schedule")
        token = signing.dumps({"user": self.admin.pk, "plan": self.plan.pk, "level": "schedule",
            "reason": "修订", "guard": guard}, salt="training.withdraw")
        withdraw(self.plan, self.admin, token)
        self.plan.refresh_from_db()
        task.refresh_from_db()
        self.assertFalse(self.plan.schedule_days.filter(schedule_published_at__isnull=False).exists())
        self.assertIsNotNone(self.plan.published_at)
        self.assertEqual(task.status, "draft")

    def test_entries_withdraw_forbidden_after_progress(self):
        from .entry_operations import withdrawal_state
        self.ready()
        task = self.new_task()
        execution = task.executions.get(user=self.student)
        from .models import TrainingProgress
        TrainingProgress.objects.create(execution=execution, author=self.student, completed="已学习")
        for user, level, task_id in [(self.admin, "plan", None), (self.admin, "schedule", None), (self.admin, "task", task.pk)]:
            with self.assertRaises(ValidationError):
                withdrawal_state(self.plan, user, level, task_id)


    def test_entries_special_active_domains_and_secondary_coach_form(self):
        from .schedule_forms import SlotScheduleForm
        for choice, kind in (("other", "general"), ("comprehensive", "comprehensive")):
            with self.subTest(choice=choice):
                form = SlotScheduleForm(
                    {"object_id": self.slot.pk, "revision": self.slot.revision,
                     "domain_choice": choice, "coaches": [self.coach.pk, self.collaborator.pk]},
                    plan=self.plan, initial={"period": "morning", "kind": kind},
                )
                self.assertEqual(form.initial["domain_choice"], choice)
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.cleaned_data["kind"], kind)
                self.assertFalse(form.cleaned_data["domains"].exists())
                self.assertIsNone(form.cleaned_data["primary_domain"])




    def test_entries_withdraw_plan_and_return_conditions(self):
        from .models import TrainingPlanParticipant
        from .entry_operations import withdrawal_state
        self.ready()
        task = self.new_task()
        from . import plan_clear
        state = plan_clear.state(self.plan, self.admin, "withdraw_tasks")
        plan_clear.execute(self.plan, self.admin, "withdraw_tasks", "修订", state["digest"])
        from django.core import signing
        from .entry_operations import withdraw
        _, guard = withdrawal_state(self.plan, self.admin, "schedule")
        withdraw(self.plan, self.admin, signing.dumps({"user": self.admin.pk, "plan": self.plan.pk, "level": "schedule", "reason": "修订", "guard": guard}, salt="training.withdraw"))
        self.plan.refresh_from_db()
        self.client.force_login(self.admin)
        url = reverse("training:withdraw_publication", args=[self.plan.pk, "plan"])
        response = self.client.post(url, {"reason": "修订", "return_query": "tab=details&period=morning&page=9&next=https://invalid.example"})
        self.assertTrue(response.context["token"])
        response = self.client.post(url, {"token": response.context["token"]})
        self.assertEqual(response.status_code, 302)
        self.assertIn("tab=details", response.url)
        self.assertNotIn("invalid.example", response.url)
        self.plan.refresh_from_db()
        self.assertIsNone(self.plan.published_at)
        self.assertFalse(self.plan.schedule_days.filter(schedule_published_at__isnull=False).exists())
        task.refresh_from_db()
        self.assertEqual(task.status, "draft")
        later = self.person("late-member", "competitor")
        TrainingPlanParticipant.objects.create(training_plan=self.plan, user=later)
        self.plan.published_at = timezone.now()
        self.plan.save()
        self.plan.schedule_days.update(schedule_published_at=timezone.now())
        service.publish_slot_task(task, self.coach)
        self.assertFalse(task.executions.filter(user=later).exists())

    def test_day_task_editor_checks_scope_and_overwrites_in_place(self):
        self.ready(general=True)
        slots = list(self.day.slots.exclude(period="early"))
        for slot in slots:
            slot.kind = "general"
            slot.save()
            slot.coaches.set([self.coach])
        self.slot.refresh_from_db()
        task = self.new_task(subtask_titles=["原子任务"])
        execution_ids = list(task.executions.values_list("pk", flat=True))
        url = reverse("training:day_task_edit", args=[self.plan.pk, self.day.pk])
        self.client.force_login(self.collaborator)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.coach)
        response = self.client.get(url)
        self.assertContains(response, "编辑全天任务")
        self.assertContains(response, f"<strong>{self.plan.implementation_audience}</strong> · {self.plan.compact_title_tail}")
        self.assertContains(response, 'name="targets"', count=3)
        self.assertNotContains(response, 'name="consultation_confirmed"')
        data = {
            "version": response.context["version"], "action": "apply",
            "targets": [slot.pk for slot in slots],
            "common-title": "统一训练", "common-subtask_titles": ["步骤一", "步骤二"],
            "common-full_task_form": "True",
        }
        self.assertContains(self.client.post(url, data), "请确认覆盖")
        response = self.client.post(url, data | {"overwrite": "on"})
        self.assertRedirects(response, url)
        task.refresh_from_db()
        self.assertEqual(task.title, "统一训练")
        self.assertEqual(task.status, "published")
        self.assertEqual(list(task.executions.values_list("pk", flat=True)), execution_ids)
        self.assertEqual([item["title"] for item in task.subtasks], ["步骤一", "步骤二"])
        self.assertEqual(self.plan.tasks.filter(status="draft").count(), 2)
        self.assertContains(self.client.post(url, data | {"overwrite": "on"}), "已经变化")
        response = self.client.get(url)
        prefix = f"slot-{self.slot.pk}"
        response = self.client.post(url, {
            "version": response.context["version"], "slot": self.slot.pk,
            f"{prefix}-title": "仅修改上午", f"{prefix}-assign_all": "on",
            f"{prefix}-full_task_form": "True",
            f"{prefix}-subtask_titles": ["步骤一", "步骤二"],
        }, HTTP_HX_REQUEST="true")
        self.assertContains(response, "仅修改上午")
        task.refresh_from_db()
        self.assertEqual(task.title, "仅修改上午")
        self.assertEqual(self.plan.tasks.filter(title="统一训练").count(), 2)

        with patch("django.utils.timezone.now", return_value=self.slot.ends_at):
            response = self.client.get(url)
            self.assertNotContains(response, 'name="consultation_confirmed"')
            data = {
                "version": response.context["version"], "action": "apply", "targets": [self.slot.pk],
                "overwrite": "on", "common-title": "补改上午",
                "common-full_task_form": "True",
            }
            self.assertRedirects(self.client.post(url, data), url)
            task.refresh_from_db()
            self.assertEqual(task.title, "补改上午")
            self.assertFalse(self.plan.schedule_changes.exists())

    def test_day_task_editor_requires_common_coach_and_checks_early_separately(self):
        self.ready(general=True)
        slots = {slot.period: slot for slot in self.day.slots.all()}
        for slot in slots.values():
            slot.kind = "general"
            slot.save()
        slots["morning"].coaches.set([self.coach, self.collaborator])
        slots["afternoon"].coaches.set([self.collaborator])
        slots["evening"].coaches.set([self.coach])
        slots["early"].coaches.set([self.coach])
        self.client.force_login(self.admin)
        plan_url = reverse("training:plan_detail", args=[self.plan.pk])
        url = reverse("training:day_task_edit", args=[self.plan.pk, self.day.pk])
        self.assertNotContains(self.client.get(plan_url), "编辑全天任务")
        self.assertEqual(self.client.get(url).status_code, 403)

        slots["evening"].coaches_all = True
        slots["evening"].save()
        slots["evening"].coaches.set([self.coach, self.collaborator])
        self.assertNotContains(self.client.get(plan_url), "编辑全天任务")
        response = self.client.get(url)
        self.assertContains(response, 'name="targets"', count=3)
        self.client.force_login(self.coach)
        self.assertNotContains(self.client.get(plan_url), "编辑全天任务")
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.collaborator)
        self.assertNotContains(self.client.get(plan_url), "编辑全天任务")
        response = self.client.get(url)
        self.assertContains(response, 'name="targets"', count=3)
        self.assertEqual(self.client.post(url, {
            "action": "apply", "targets": [slots["early"].pk], "version": response.context["version"],
        }).status_code, 403)
        slots["early"].coaches.add(self.collaborator)
        self.assertContains(self.client.get(url), 'name="targets"', count=4)

        slots["afternoon"].coaches.set([self.coach])
        slots["evening"].coaches.set([self.collaborator])
        self.assertEqual(self.client.post(url, {
            "action": "apply", "targets": [slots["morning"].pk], "version": response.context["version"],
        }).status_code, 403)

    def test_day_task_apply_ignores_old_assignment_parameters(self):
        self.ready(general=True)
        afternoon = self.day.slots.get(period="afternoon")
        afternoon.kind = "general"
        afternoon.save()
        afternoon.coaches.set([self.coach])
        evening = self.day.slots.get(period="evening")
        evening.kind = "general"
        evening.save()
        evening.coaches.set([self.coach])
        task = self.new_task()
        execution = task.executions.get(user=self.student2)
        execution.started_at = timezone.now()
        execution.save()
        self.client.force_login(self.admin)
        url = reverse("training:day_task_edit", args=[self.plan.pk, self.day.pk])
        response = self.client.get(url)
        response = self.client.post(url, {
            "version": response.context["version"], "action": "apply", "overwrite": "on",
            "targets": [afternoon.pk, self.slot.pk],
            "common-title": "不能覆盖", "common-competitors": [self.student.pk],
            "common-assignment_configured": "True",
        })
        self.assertEqual(response.status_code, 302)
        task.refresh_from_db()
        execution.refresh_from_db()
        self.assertEqual(task.title, "不能覆盖")
        self.assertIsNone(execution.revoked_at)
        self.assertTrue(afternoon.tasks.filter(title="不能覆盖").exists())

    def test_entries_allow_only_one_active_task_and_keep_editor_targets(self):
        self.ready()
        task = self.new_task(title="唯一任务")
        with self.assertRaisesMessage(ValidationError, "该时段已有任务"):
            self.new_task(title="重复任务")
        with self.assertRaises(IntegrityError), transaction.atomic():
            TrainingTask.objects.create(
                training_plan=self.plan, schedule_slot=self.slot, planned_date=self.day.date,
                title="直接写入重复任务", created_by=self.coach,
            )
        self.client.force_login(self.coach)
        url = reverse("training:plan_detail", args=[self.plan.pk])
        response = self.client.get(url, {"editing": 1})
        self.assertContains(response, f'hx-target="#plan-cell-slot-{self.slot.pk}"')
        self.assertContains(response, "唯一任务")
        self.assertNotContains(response, reverse("training:slot_task_create", args=[self.slot.pk]))
        editor = self.client.get(reverse("training:task_edit", args=[task.pk]), HTTP_HX_REQUEST="true", HTTP_HX_TARGET="task-editor")
        self.assertContains(editor, 'hx-target="#task-editor"')
        self.assertNotContains(editor, '<html')
        self.client.force_login(self.scheduler)
        other = self.client.get(reverse("training:schedule_edit", args=[self.plan.pk]), {"days": self.day.pk, "slot": self.slot.pk}, HTTP_HX_REQUEST="true")
        self.assertNotContains(other, '>类型<')
        self.assertContains(other, 'name="slot-0-domain_choice"')
