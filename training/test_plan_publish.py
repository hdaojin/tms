from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from . import plan_publish, scheduling
from .models import TrainingBoardPlan, TrainingTask
from .selectors import training_log_stat_slots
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

    def test_legacy_task_is_reported_without_blocking_ready_task(self):
        valid = self.draft("可发布")
        legacy = TrainingTask.objects.create(training_plan=self.plan, planned_date=self.plan.start_date,
                                             title="历史草稿", created_by=self.admin)
        result = plan_publish.preview(self.plan, self.admin)
        self.assertTrue(result["can_confirm"])
        self.assertIn("没有所属时段", next(row["error"] for row in result["rows"] if row["task"].pk == legacy.pk))
        plan_publish.publish(self.plan, self.admin, result["digest"], target_ids=result["target_ids"])
        valid.refresh_from_db()
        legacy.refresh_from_db()
        self.assertEqual(valid.status, "published")
        self.assertEqual(legacy.status, "draft")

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
            ("没有排班权限", self.other, self.plan.published_at, self.slot.day.schedule_published_at, PermissionDenied),
            ("训练计划未发布", self.admin, None, None, ValidationError),
            ("当天排班未发布", self.admin, self.plan.published_at, None, ValidationError),
        )
        for label, actor, plan_published, schedule_published, expected in cases:
            with self.subTest(label=label):
                type(self.plan).objects.filter(pk=self.plan.pk).update(
                    published_at=plan_published,
                )
                self.plan.schedule_days.update(schedule_published_at=schedule_published)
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
        with self.assertRaises(PermissionDenied):
            plan_publish.preview(self.plan, self.other)
        self.slot.coaches.add(self.other)
        with self.assertRaisesMessage(ValidationError, "没有待发布的任务草稿"):
            plan_publish.preview(self.plan, self.other)
        self.client.force_login(self.admin)
        url = reverse("training:publish_all_tasks", args=[self.plan.pk])
        preview = self.client.get(url)
        self.assertContains(preview, f"<strong>{self.plan.implementation_audience}</strong> · {self.plan.full_title_tail}")
        self.assertContains(preview, "待发布任务")
        self.assertContains(preview, "确认发布任务")
        response = self.client.post(url, {"token": preview.context["token"]})
        self.assertRedirects(response, reverse("training:plan_detail", args=[self.plan.pk]))
        self.assertTrue(self.plan.tasks.filter(status="published", title="待发布任务").exists())

    def test_assigned_coach_bulk_publishes_only_own_drafts_and_rechecks_scope(self):
        second_slot = self.other_slot()
        another_coach_slot = self.other_slot("evening")
        for slot in (self.slot, second_slot, another_coach_slot):
            slot.coaches.add(self.other)
        first = scheduling.save_slot_task(self.slot, self.other, {"title": "本人上午任务"})
        second = scheduling.save_slot_task(second_slot, self.other, {"title": "本人下午任务"})
        another = self.draft("他人创建任务", slot=another_coach_slot)
        scheduling.save_slot_task(another_coach_slot, self.other, {"overview": "后来编辑"}, task=another)
        self.client.force_login(self.other)
        url = reverse("training:publish_all_tasks", args=[self.plan.pk])
        self.assertContains(self.client.get(reverse("training:plan_detail", args=[self.plan.pk])), url)
        preview = self.client.get(url)
        self.assertEqual(preview.context["result"]["target_ids"], [first.pk, second.pk])
        self.assertNotContains(preview, another.title)

        second_slot.coaches.remove(self.other)
        self.assertContains(self.client.post(url, {"token": preview.context["token"]}), "重新预览")
        self.assertFalse(self.plan.tasks.filter(status="published").exists())

        second_slot.coaches.add(self.other)
        preview = self.client.get(url)
        response = self.client.post(url, {"token": preview.context["token"]})
        self.assertRedirects(response, reverse("training:plan_detail", args=[self.plan.pk]))
        self.assertCountEqual(self.plan.tasks.filter(status="published").values_list("pk", flat=True), [first.pk, second.pk])

    def test_scheduler_can_publish_and_preview_reports_empty_assignment(self):
        self.draft("草稿任务")
        result = plan_publish.preview(self.plan, self.coach)
        self.assertTrue(result["can_confirm"])
        self.plan.participants.update(is_active=False)
        result = plan_publish.preview(self.plan, self.coach)
        self.assertFalse(result["can_confirm"])
        self.assertIn("参与选手", result["rows"][0]["error"])

    def test_new_draft_waits_for_next_batch(self):
        first = self.draft("原任务")
        slot = self.other_slot()
        result = plan_publish.preview(self.plan, self.admin)
        later = self.draft("后来新增", slot=slot)
        plan_publish.publish(self.plan, self.admin, result["digest"], target_ids=result["target_ids"])
        first.refresh_from_db()
        later.refresh_from_db()
        self.assertEqual((first.status, later.status), ("published", "draft"))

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


class DailySchedulePublicationTests(ProcessFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.plan.schedule_days.update(schedule_published_at=None)
        self.first = self.plan.schedule_days.get(pk=self.slot.day_id)
        self.second = self.plan.schedule_days.exclude(pk=self.first.pk).get()
        self.second_slot = self.second.slots.get(period="morning")
        self.second_slot.kind = "general"
        self.second_slot.save()
        self.second_slot.coaches.set([self.coach])
        self.client.force_login(self.admin)

    def publish_day(self, day):
        url = reverse("training:schedule_day_publish", args=[self.plan.pk, day.pk])
        preview = self.client.get(url)
        self.assertContains(preview, f"<strong>{self.plan.implementation_audience}</strong> · {self.plan.full_title_tail}")
        self.assertContains(preview, day.date.isoformat())
        self.assertTrue(preview.context["token"])
        day.refresh_from_db()
        self.assertIsNone(day.schedule_published_at)
        self.assertEqual(self.client.post(url, {"token": preview.context["token"]}).status_code, 302)
        day.refresh_from_db()
        self.assertIsNotNone(day.schedule_published_at)

    def test_single_day_unlocks_its_tasks_and_only_exports_published_dates(self):
        self.first.note = "已发布日备注"
        self.first.save()
        self.second.note = "未发布日备注"
        self.second.save()
        self.publish_day(self.first)
        task = self.task(title="第一天公开任务")
        with self.assertRaises(PermissionDenied):
            self.task(slot=self.second_slot, title="尚不能填写")
        export = self.client.get(reverse("training:plan_export", args=[self.plan.pk]))
        sheet = load_workbook(BytesIO(export.content))["训练计划"]
        values = [cell.value for row in sheet.iter_rows() for cell in row]
        self.assertIn("第一天公开任务", values)
        self.assertIn("已发布日备注", values)
        self.assertNotIn("未发布日备注", values)
        self.assertEqual(set(training_log_stat_slots(
            self.plan, self.first.date, self.second.date,
        ).values_list("day__date", flat=True)), {self.first.date})

        TrainingBoardPlan.objects.create(training_plan=self.plan)
        board = reverse("training:board")
        self.assertContains(self.client.get(board), task.title)
        with patch("django.utils.timezone.now", return_value=timezone.now() + timedelta(days=1)):
            self.assertContains(self.client.get(board), "今日暂无公开训练任务")
        self.client.force_login(self.student)
        detail = self.client.get(reverse("training:plan_detail", args=[self.plan.pk]))
        self.assertContains(detail, "已发布排班 1/2 天")
        self.assertContains(detail, task.title)
        self.assertNotContains(detail, "未发布日备注")
        self.assertNotContains(detail, "发布当天排班")

    def test_batch_leaves_newly_ready_day_for_next_preview(self):
        self.second_slot.kind = "pending"
        self.second_slot.save()
        url = reverse("training:schedule_publish", args=[self.plan.pk])
        preview = self.client.get(url)
        self.assertEqual(preview.context["result"]["target_ids"], [self.first.pk])
        self.assertContains(preview, "待排班时段")
        self.second_slot.kind = "rest"
        self.second_slot.save()
        self.assertEqual(self.client.post(url, {"token": preview.context["token"]}).status_code, 302)
        self.assertEqual(
            list(self.plan.schedule_days.filter(schedule_published_at__isnull=False).values_list("pk", flat=True)),
            [self.first.pk],
        )
        preview = self.client.get(url)
        self.assertEqual(preview.context["result"]["target_ids"], [self.second.pk])

    def test_batch_rechecks_all_fixed_dates_before_writing(self):
        result = plan_publish.preview_schedule(self.plan, self.admin)
        self.assertEqual(result["target_ids"], [self.first.pk, self.second.pk])
        self.second.note = "预览后修改"
        self.second.save()
        with self.assertRaisesMessage(ValidationError, "重新预览"):
            plan_publish.publish_schedule(
                self.plan, self.admin, result["digest"], target_ids=result["target_ids"],
            )
        self.assertFalse(self.plan.schedule_days.filter(schedule_published_at__isnull=False).exists())

    def test_schedule_withdrawal_only_checks_target_date(self):
        from . import entry_operations, process

        self.publish_day(self.first)
        self.publish_day(self.second)
        active = self.task(title="第一天有执行事实")
        process.change_state(active.executions.get(user=self.student), self.student, "in_progress")
        self.task(slot=self.second_slot, title="第二天尚未执行")
        url = reverse("training:schedule_day_withdraw", args=[self.plan.pk, self.second.pk])
        self.assertContains(
            self.client.get(url), "请先撤回当天任务发布", status_code=400,
        )
        task = self.plan.tasks.get(title="第二天尚未执行")
        task_url = reverse("training:withdraw_task", args=[self.plan.pk, task.pk])
        task_preview = self.client.post(task_url, {"reason": "第二天改期"})
        self.assertEqual(self.client.post(task_url, {"token": task_preview.context["token"]}).status_code, 302)
        preview = self.client.post(url, {"reason": "第二天改期"})
        self.assertEqual(self.client.post(url, {"token": preview.context["token"]}).status_code, 302)
        self.first.refresh_from_db()
        self.second.refresh_from_db()
        self.assertIsNotNone(self.first.schedule_published_at)
        self.assertIsNone(self.second.schedule_published_at)
        with self.assertRaises(ValidationError):
            entry_operations.withdrawal_state(self.plan, self.admin, "plan")
        self.publish_day(self.second)
        task.refresh_from_db()
        self.assertEqual(task.status, "draft")
        self.assertEqual(task.executions.count(), 2)

    def test_non_coach_staff_can_publish_and_approve_with_separate_permissions(self):
        from django.contrib.auth import get_user_model
        from django.contrib.auth.models import Permission

        from .plan_people import eligible_staff

        user = get_user_model().objects.create_user("plan-scheduler", first_name="排班人员")
        user.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="training", codename__in=["view_trainingplan", "schedule_trainingplan"],
        ))
        self.assertTrue(eligible_staff("schedulers", self.plan).filter(pk=user.pk).exists())
        self.assertFalse(scheduling.can_schedule(user, self.plan))
        self.plan.schedulers.add(user)
        self.plan.approvers.add(user)
        self.client.force_login(user)
        self.publish_day(self.first)
        self.assertFalse(scheduling.can_approve(user, self.plan))

        approver = get_user_model().objects.create_user("plan-approver", first_name="审批人员")
        approver.user_permissions.add(*Permission.objects.filter(
            content_type__app_label="training", codename__in=["view_trainingplan", "approve_trainingplan"],
        ))
        self.assertTrue(eligible_staff("approvers", self.plan).filter(pk=approver.pk).exists())
        self.plan.approvers.add(approver)
        before = scheduling.day_snapshot(self.first)
        change = scheduling.save_schedule(self.plan, user, [{
            "type": "day", "id": self.first.pk, "revision": self.first.revision,
            "before": before, "after": before | {"note": "经审批的备注"},
        }], "更新正式排班")
        with self.assertRaises(PermissionDenied):
            scheduling.review_change(change, user, approve=True)
        self.client.force_login(approver)
        response = self.client.post(reverse("training:schedule_review", args=[change.pk]), {
            "decision": "approve", "stage": "final",
        })
        self.assertEqual(response.status_code, 302)
        self.first.refresh_from_db()
        self.assertEqual(self.first.note, "经审批的备注")
