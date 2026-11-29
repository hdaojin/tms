from datetime import timedelta
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.test import TestCase
from django.urls import reverse

from accounts.services.user_management import preview_users, save_users

from .daily_progress import daily_executions, day_fingerprint, log_completion_pending, save_day
from .models import TrainingLog
from .participation import competitors_for_date
from .participation_ranges import ACTION, adjustment_history, confirm_adjustment, preview_adjustment, range_rosters
from .plan_members import confirm_members, preview_members
from .scheduling import audit, my_plans, visible_plans
from .selectors import training_log_submission_statistics
from .test_process_refactor import ProcessFixture


class ParticipationRangeTests(ProcessFixture, TestCase):
    def preview(self, user, start, end=None, *, operation="add"):
        end = end or start
        selected = set().union(*(roster for roster, _ in range_rosters(self.plan, start, end).values()))
        if operation == "add":
            selected.add(user.pk)
        else:
            selected.discard(user.pk)
        return preview_adjustment(
            self.admin, self.plan, start=start, end=end, ids=selected,
            reason="核对训练记录", empty=not selected,
        )

    def apply(self, user, start, end=None, *, operation="add"):
        snapshot, token = self.preview(user, start, end, operation=operation)
        self.assertTrue(token, snapshot)
        confirm_adjustment(self.admin, self.plan, token)
        return snapshot

    def next_slot(self):
        slot = self.plan.schedule_days.get(date=self.plan.end_date).slots.get(period="morning")
        slot.kind = "general"
        slot.save()
        slot.coaches.add(self.coach)
        return slot

    def test_plans_manager_backfills_and_learner_can_fill_added_task(self):
        user = self.person("temporary", "competitor")
        self.cycle_obj.status = self.cycle_obj.Status.ACTIVE
        self.cycle_obj.save(update_fields=["status"])
        task = self.task()
        day = self.slot.day.date
        url = reverse("training:participation_ranges", args=[self.plan.pk])
        self.client.force_login(self.coach)
        with patch("django.utils.timezone.now", return_value=self.slot.ends_at + timedelta(days=1)):
            preview = self.client.post(url, {
                "start": day, "end": day, "users": [user.pk, self.student.pk, self.student2.pk],
                "roster_range": f"{day}/{day}", "reason": "查阅当天训练登记",
            })
            self.assertContains(preview, "补分配")
            self.assertContains(preview, "新增欠交")
            self.assertFalse(task.executions.filter(user=user).exists())
            response = self.client.post(url, {"stage": "confirm", "token": preview.context["token"]})
            self.assertRedirects(response, url + "#participation-history")
            execution = daily_executions(user, self.cycle_obj, day).get()
            self.assertEqual(execution.training_task, task)
            self.assertIsNone(execution.completed_at)
            self.assertTrue(log_completion_pending(user, self.cycle_obj.pk, day))
            stats = training_log_submission_statistics(self.admin, plan=self.plan, date_from=day, date_to=day)
            self.assertIn(user.first_name, stats["rows"][0]["unsubmitted_competitors"])
            save_day(user, self.cycle_obj, day, day_fingerprint([execution]), {execution.pk: []},
                     problems="只完成了准备工作", images=[])
            self.assertFalse(log_completion_pending(user, self.cycle_obj.pk, day))
        self.assertFalse(self.plan.participants.get(user=user).is_active)
        record = adjustment_history(self.plan).get()
        self.assertEqual(record.actor, self.coach)
        self.assertIn([day.isoformat(), user.pk, 1, 1], record.after["log_changes"])

    def test_overlapping_decisions_win_over_later_ordinary_membership(self):
        user = self.person("one-day", "competitor")
        task = self.task()
        later = self.next_slot()
        later_task = self.task(slot=later)
        first, last = self.slot.day.date, later.day.date
        self.apply(user, first, last)
        self.assertTrue(my_plans(visible_plans(user), user).filter(pk=self.plan.pk).exists())
        removal = self.apply(user, last, operation="remove")
        self.assertTrue(removal["rows"][0]["overrides"])
        preview = preview_members(actor=self.admin, plan=self.plan, ids=[user.pk], operation="add")
        confirm_members(actor=self.admin, plan=self.plan, token=preview["token"])
        self.assertIn(user.pk, competitors_for_date(self.plan, first))
        self.assertNotIn(user.pk, competitors_for_date(self.plan, last))
        self.assertIsNone(task.executions.get(user=user).revoked_at)
        self.assertIsNotNone(later_task.executions.get(user=user).revoked_at)
        self.assertTrue(self.task(slot=self.other_slot()).executions.filter(user=user, revoked_at__isnull=True).exists())
        next_day_draft = later.day.slots.get(period="afternoon")
        next_day_draft.kind = "general"
        next_day_draft.save()
        next_day_draft.coaches.add(self.coach)
        self.assertFalse(self.task(slot=next_day_draft).executions.filter(user=user).exists())

    def test_enrollment_without_published_tasks_still_adds_log_requirement(self):
        user = self.person("no-task-on-day", "competitor")
        day = self.slot.day.date
        preview = self.apply(user, day)
        row = next(row for row in preview["rows"] if row["user_id"] == user.pk)
        self.assertEqual((row["tasks"], row["required_delta"], row["missing_delta"]), ([], 1, 1))
        self.assertFalse(log_completion_pending(user, self.cycle_obj.pk, day))
        stats = training_log_submission_statistics(self.admin, plan=self.plan, date_from=day, date_to=day)
        self.assertIn(user.first_name, stats["rows"][0]["unsubmitted_competitors"])

    def test_removal_conflicts_block_whole_range_and_safe_past_removal_is_allowed(self):
        first_task = self.task()
        second_task = self.task(slot=self.next_slot())
        first, last = first_task.planned_date, second_task.planned_date
        execution = first_task.executions.get(user=self.student)
        execution.status = "completed"
        execution.save()
        with patch("django.utils.timezone.now", return_value=self.slot.ends_at + timedelta(days=2)):
            preview, token = self.preview(self.student, first, last, operation="remove")
            self.assertEqual(token, "")
            self.assertTrue(any("已有执行记录" in reason for row in preview["rows"] for reason in row["conflicts"]))
            self.assertIsNone(second_task.executions.get(user=self.student).revoked_at)
            self.assertFalse(adjustment_history(self.plan).exists())
            self.apply(self.student, last, operation="remove")
        self.assertIsNotNone(second_task.executions.get(user=self.student).revoked_at)
        self.assertIsNone(first_task.executions.get(user=self.student).revoked_at)

    def test_departure_protects_temporary_members_and_interval_conflicts(self):
        user = self.person("departing-temporary", "competitor")
        last = self.plan.end_date
        task = self.task(slot=self.next_slot())
        self.apply(user, last)
        preview = preview_users(actor=self.admin, ids=[user.pk], payload={
            "operation": "set_leave_date", "roles": [], "leave_date": last.isoformat(),
        })
        save_users(actor=self.admin, token=preview["token"])
        self.assertNotIn(user.pk, competitors_for_date(self.plan, last))
        self.assertIsNotNone(task.executions.get(user=user).revoked_at)
        with self.assertRaisesMessage(ValidationError, "离开精英班"):
            self.preview(user, self.plan.start_date, last)

    def test_submitted_log_stays_counted_after_add_then_remove(self):
        user = self.person("already-submitted", "competitor")
        day = self.slot.day.date
        task = self.task()
        log = TrainingLog.objects.create(training_cycle=self.cycle_obj, author=user, training_date=day)
        with patch("django.utils.timezone.now", return_value=self.slot.ends_at + timedelta(days=1)):
            added = self.apply(user, day)
            row = next(row for row in added["rows"] if row["user_id"] == user.pk)
            self.assertTrue(row["submitted"])
            self.assertEqual(row["missing_delta"], 0)
            self.apply(user, day, operation="remove")
            stats = training_log_submission_statistics(self.admin, plan=self.plan, date_from=day, date_to=day)
        self.assertIsNotNone(task.executions.get(user=user).revoked_at)
        person = next(row for row in stats["people"] if row["user_id"] == user.pk)
        self.assertEqual((person["count"], person["expected"]), (1, 0))
        self.assertTrue(TrainingLog.objects.filter(pk=log.pk).exists())

    def test_confirmation_revalidates_affected_tasks_and_actor(self):
        user = self.person("stale-candidate", "competitor")
        _, token = self.preview(user, self.plan.start_date)
        task = self.task()
        with self.assertRaisesMessage(ValidationError, "重新预览"):
            confirm_adjustment(self.admin, self.plan, token)
        with self.assertRaises(PermissionDenied):
            confirm_adjustment(self.coach, self.plan, token)
        self.assertFalse(task.executions.filter(user=user).exists())
        self.assertFalse(adjustment_history(self.plan).exists())

    def test_page_defaults_and_refreshes_mixed_rosters_and_departure_eligibility(self):
        user = self.person("part-time", "competitor")
        first, last = self.plan.start_date, self.plan.end_date
        url = reverse("training:participation_ranges", args=[self.plan.pk])
        self.client.force_login(self.admin)
        page = self.client.get(url)
        form = page.context["form"]
        self.assertEqual((form.initial["start"], form.initial["end"]), (first, last))
        self.assertEqual(set(form.initial["users"]), {self.student.pk, self.student2.pk})
        self.assertNotContains(page, "调整方式")
        self.assertContains(page, "取消全选")
        for now, expected in (
            (self.slot.starts_at - timedelta(days=1), (first, last)),
            (self.slot.starts_at + timedelta(days=2), (last, last)),
        ):
            with patch("django.utils.timezone.now", return_value=now):
                initial = self.client.get(url).context["form"].initial
                self.assertEqual((initial["start"], initial["end"]), expected)
        self.apply(user, first)
        preview = preview_users(actor=self.admin, ids=[user.pk], payload={
            "operation": "set_leave_date", "roles": [], "leave_date": last.isoformat(),
        })
        save_users(actor=self.admin, token=preview["token"])
        response = self.client.get(url, {"stage": "choices", "start": first, "end": last}, HTTP_HX_REQUEST="true")
        self.assertContains(response, "名单随日期变化")
        self.assertContains(response, "离开精英班日期")
        self.assertNotIn(user.pk, {pk for pk, _ in response.context["form"].fields["users"].choices})
        response = self.client.get(url, {"stage": "choices", "start": first, "end": first}, HTTP_HX_REQUEST="true")
        self.assertIn(user.pk, response.context["form"].initial["users"])

    def test_replacement_adds_and_removes_in_one_confirmation(self):
        newcomer = self.person("replacement", "competitor")
        later = self.person("later-join", "competitor")
        task = self.task()
        day = task.planned_date
        selected = {self.student.pk, newcomer.pk}
        snapshot, token = preview_adjustment(self.admin, self.plan, start=day, end=day, ids=selected, reason="")
        self.assertSetEqual({row["participates"] for row in snapshot["rows"]}, {True, False})
        confirm_adjustment(self.admin, self.plan, token)
        self.assertSetEqual(set(task.executions.filter(revoked_at__isnull=True).values_list("user_id", flat=True)), selected)
        preview = preview_members(actor=self.admin, plan=self.plan, ids=[later.pk], operation="add")
        confirm_members(actor=self.admin, plan=self.plan, token=preview["token"])
        self.assertSetEqual(competitors_for_date(self.plan, day), selected)
        self.assertIn(later.pk, competitors_for_date(self.plan, self.plan.end_date))

    def test_replacement_only_overrides_legacy_events_on_selected_days(self):
        user = self.person("legacy-temporary", "competitor")
        self.plan.participants.create(user=user, is_active=False)
        first, last = self.plan.start_date, self.plan.end_date
        audit(self.plan, self.admin, ACTION, after={
            "start": first.isoformat(), "end": last.isoformat(), "user_ids": [user.pk], "participates": True,
        })
        self.assertIn(user.pk, competitors_for_date(self.plan, first))
        self.apply(user, first, operation="remove")
        self.assertNotIn(user.pk, competitors_for_date(self.plan, first))
        self.assertIn(user.pk, competitors_for_date(self.plan, last))

    def test_clear_requires_explicit_confirmation_and_rejects_stale_date_selection(self):
        task = self.task()
        day = task.planned_date
        url = reverse("training:participation_ranges", args=[self.plan.pk])
        self.client.force_login(self.admin)
        data = {"start": day, "end": day, "roster_range": f"{day}/{day}"}
        self.assertContains(self.client.post(url, data), "或勾选确认本区间无人参加")
        stale = self.client.post(url, data | {"end": self.plan.end_date, "empty": "on"})
        self.assertContains(stale, "日期已变化")
        self.assertFalse(adjustment_history(self.plan).exists())
        preview = self.client.post(url, data | {"empty": "on"})
        self.assertContains(preview, "无人参加")
        self.client.post(url, {"stage": "confirm", "token": preview.context["token"]})
        self.assertFalse(task.executions.filter(revoked_at__isnull=True).exists())
        self.assertEqual(competitors_for_date(self.plan, day), set())
