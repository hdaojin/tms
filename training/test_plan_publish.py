from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse

from . import plan_publish, scheduling
from .models import TrainingTask
from .test_process_refactor import ProcessFixture


class PlanPublishTests(ProcessFixture, TestCase):
    def draft(self, title, *, slot=None, **values):
        return scheduling.save_slot_task(slot or self.slot, self.coach, {"title": title, **values})

    def test_preview_and_publish_use_training_date_and_skip_other_states(self):
        first = self.draft("全体训练")
        second = self.draft("另一时段", slot=self.other_slot())
        published = self.task(slot=self.other_slot("early"), title="已经发布")
        removed = self.draft("已经取消", slot=self.other_slot("evening"))
        scheduling.cancel_task(removed, self.coach, "不再需要")
        before = self.plan.change_records.count()
        result = plan_publish.preview(self.plan, self.admin)
        self.assertEqual(self.plan.change_records.count(), before)
        self.assertFalse(first.executions.exists())
        self.assertEqual({row["task"].pk for row in result["rows"]}, {first.pk, second.pk})
        self.assertEqual({person[0] for person in result["rows"][0]["people"]}, {self.student.pk, self.student2.pk})
        self.assertTrue(result["can_confirm"])
        plan_publish.publish(self.plan, self.admin, result["digest"])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.status, "published")
        self.assertEqual(second.status, "published")
        self.assertEqual(set(second.executions.values_list("user_id", flat=True)), {self.student.pk, self.student2.pk})
        self.assertEqual(published.status, "published")
        self.assertTrue(first.change_records.filter(action="发布任务").exists())

    def test_invalid_task_blocks_all_and_legacy_task_is_reported(self):
        valid = self.draft("可发布")
        legacy = TrainingTask.objects.create(training_plan=self.plan, planned_date=self.plan.start_date,
                                             title="历史草稿", created_by=self.admin)
        result = plan_publish.preview(self.plan, self.admin)
        self.assertFalse(result["can_confirm"])
        self.assertIn("没有所属时段", next(row["error"] for row in result["rows"] if row["task"].pk == legacy.pk))
        with self.assertRaises(ValidationError):
            plan_publish.publish(self.plan, self.admin, result["digest"])
        valid.refresh_from_db()
        self.assertEqual(valid.status, "draft")
        self.assertFalse(valid.executions.exists())

    def test_membership_changes_invalidate_preview(self):
        self.draft("任务")
        result = plan_publish.preview(self.plan, self.admin)
        self.plan.participants.filter(user=self.student).update(is_active=False)
        with self.assertRaisesMessage(ValidationError, "重新预览"):
            plan_publish.publish(self.plan, self.admin, result["digest"])
        self.assertFalse(self.plan.tasks.filter(status="published").exists())

    def test_confirmation_rechecks_actor_and_schedule_publication(self):
        task = self.draft("待确认任务")
        result = plan_publish.preview(self.plan, self.admin)
        history_count = self.plan.change_records.count()
        cases = (
            ("没有排班权限", self.other, self.plan.published_at, self.plan.schedule_published_at, PermissionDenied),
            ("训练计划未发布", self.admin, None, None, ValidationError),
            ("整份排班未发布", self.admin, self.plan.published_at, None, ValidationError),
        )
        for label, actor, plan_published, schedule_published, expected in cases:
            with self.subTest(label=label):
                type(self.plan).objects.filter(pk=self.plan.pk).update(
                    published_at=plan_published, schedule_published_at=schedule_published,
                )
                with self.assertRaises(expected):
                    plan_publish.publish(self.plan, actor, result["digest"])
                task.refresh_from_db()
                self.assertEqual(task.status, "draft")
                self.assertFalse(task.executions.exists())
                self.assertEqual(self.plan.change_records.count(), history_count)

    def test_failed_commit_rolls_back_every_task(self):
        first = self.draft("第一项")
        second = self.draft("第二项", slot=self.other_slot())
        result = plan_publish.preview(self.plan, self.admin)
        original = scheduling.publish_slot_task
        calls = 0

        def fail_second(task, user, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 4:
                raise ValidationError("写入失败")
            return original(task, user, **kwargs)

        with patch("training.plan_publish.scheduling.publish_slot_task", side_effect=fail_second):
            with self.assertRaisesMessage(ValidationError, "写入失败"):
                plan_publish.publish(self.plan, self.admin, result["digest"])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("draft", "draft"))
        self.assertFalse(first.executions.exists())
        self.assertFalse(second.executions.exists())

    def test_permissions_and_page_confirmation(self):
        self.draft("待发布任务")
        self.slot.coaches.add(self.other)
        with self.assertRaises(PermissionDenied):
            plan_publish.preview(self.plan, self.other)
        self.client.force_login(self.admin)
        url = reverse("training:publish_all_tasks", args=[self.plan.pk])
        preview = self.client.get(url)
        self.assertContains(preview, "待发布任务")
        self.assertContains(preview, "确认发布全部任务")
        response = self.client.post(url, {"token": preview.context["token"]})
        self.assertRedirects(response, reverse("training:plan_detail", args=[self.plan.pk]))
        self.assertTrue(self.plan.tasks.filter(status="published", title="待发布任务").exists())

    def test_scheduler_can_publish_and_preview_reports_empty_assignment(self):
        self.draft("草稿任务")
        result = plan_publish.preview(self.plan, self.coach)
        self.assertTrue(result["can_confirm"])
        self.plan.participants.update(is_active=False)
        result = plan_publish.preview(self.plan, self.coach)
        self.assertFalse(result["can_confirm"])
        self.assertIn("参与选手", result["rows"][0]["error"])

    def test_new_draft_invalidates_preview(self):
        self.draft("原任务")
        result = plan_publish.preview(self.plan, self.admin)
        self.draft("后来新增", slot=self.other_slot())
        with self.assertRaisesMessage(ValidationError, "重新预览"):
            plan_publish.publish(self.plan, self.admin, result["digest"])
        self.assertFalse(self.plan.tasks.filter(status="published").exists())

    def test_late_publication_uses_training_day_roster(self):
        from datetime import timedelta
        from .plan_members import confirm_members, preview_members

        task = self.draft("补发布历史任务")
        later = self.slot.ends_at + timedelta(days=1)
        with patch("django.utils.timezone.now", return_value=later):
            change = preview_members(actor=self.admin, plan=self.plan, ids=[self.student.pk], operation="remove")
            confirm_members(actor=self.admin, plan=self.plan, token=change["token"])
            result = plan_publish.preview(self.plan, self.admin)
            self.assertEqual({person[0] for person in result["rows"][0]["people"]}, {self.student.pk, self.student2.pk})
            plan_publish.publish(self.plan, self.admin, result["digest"])
        task.refresh_from_db()
        self.assertEqual(task.status, "published")
        self.assertEqual(set(task.executions.values_list("user_id", flat=True)), {self.student.pk, self.student2.pk})
