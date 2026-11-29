from datetime import timedelta
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from accounts.services.user_management import preview_users, save_users

from . import scheduling
from .models import TrainingLog, TrainingPlan, TrainingPlanParticipant
from .plan_members import confirm_members, preview_members
from .selectors import _daily_competitors, training_log_submission_statistics
from .test_process_refactor import ProcessFixture


class DatedParticipationTests(ProcessFixture, TestCase):
    def set_plan_membership(self, user, operation):
        preview = preview_members(actor=self.admin, plan=self.plan, ids=[user.pk], operation=operation)
        confirm_members(actor=self.admin, plan=self.plan, token=preview["token"])

    def confirm_departure(self, user, day):
        preview = preview_users(actor=self.admin, ids=[user.pk], payload={
            "operation": "set_leave_date" if day else "clear_leave_date",
            "roles": [], "leave_date": day.isoformat() if day else None,
        })
        save_users(actor=self.admin, token=preview["token"], target_id=user.pk)
        return preview

    def next_day_task(self):
        day = self.plan.schedule_days.exclude(pk=self.slot.day_id).get()
        slot = day.slots.get(period="morning")
        slot.kind = "general"
        slot.save()
        slot.coaches.add(self.coach)
        return self.task(slot=slot)

    def test_member_management_updates_all_upcoming_tasks_and_preserves_started_slot(self):
        morning = self.task()
        afternoon = self.task(slot=self.other_slot())
        tomorrow = self.next_day_task()
        joined = self.person("new-participant", "competitor")
        now = self.slot.starts_at + timedelta(minutes=1)
        with patch("django.utils.timezone.now", return_value=now):
            self.set_plan_membership(joined, "add")
            self.assertFalse(morning.executions.filter(user=joined).exists())
            self.assertTrue(afternoon.executions.filter(user=joined, revoked_at=None).exists())
            self.assertTrue(tomorrow.executions.filter(user=joined, revoked_at=None).exists())
            self.assertIn(joined.pk, _daily_competitors(self.plan, [self.slot.day.date])[self.slot.day.date][0])
            self.set_plan_membership(self.student, "remove")
            self.assertIsNone(morning.executions.get(user=self.student).revoked_at)
            self.assertIsNotNone(afternoon.executions.get(user=self.student).revoked_at)
            self.assertIsNotNone(tomorrow.executions.get(user=self.student).revoked_at)
            self.assertNotIn(self.student.pk, _daily_competitors(self.plan, [self.slot.day.date])[self.slot.day.date][0])

    def test_departure_clear_restores_only_upcoming_tasks_in_active_plans(self):
        first = self.task()
        second = self.next_day_task()
        day = second.planned_date
        other_plan = TrainingPlan.objects.create(
            training_cycle=self.cycle_obj, created_by=self.admin,
            title="同周期第二个计划", objective="跨计划训练", start_date=day, end_date=day,
        )
        TrainingPlanParticipant.objects.create(training_plan=other_plan, user=self.student, was_initial=True)
        other_plan.responsible_coaches.add(self.coach)
        other_plan.duty_personnel.add(self.coach)
        scheduling.initialize_schedule(other_plan)
        scheduling.publish_plan(other_plan, self.admin)
        other_day = other_plan.schedule_days.get()
        other_day.duty_coaches.add(self.coach)
        other_slot = other_day.slots.get(period="morning")
        other_day.slots.exclude(pk=other_slot.pk).update(kind="unused")
        other_slot.kind = "general"
        other_slot.save()
        other_slot.coaches.add(self.coach)
        scheduling.publish_schedule(other_plan, self.admin)
        third = scheduling.save_slot_task(other_slot, self.admin, {"title": "第二个计划的任务"}, publish=True)
        preview = self.confirm_departure(self.student, day)
        self.assertEqual([len(impact["removed"]) for impact in preview["training"]], [1, 1])
        self.assertIsNone(first.executions.get(user=self.student).revoked_at)
        original = second.executions.get(user=self.student)
        self.assertTrue(original.revoked_by_roster)
        self.assertIsNotNone(third.executions.get(user=self.student).revoked_at)
        self.assertNotIn(self.student.pk, _daily_competitors(self.plan, [day])[day][0])
        self.confirm_departure(self.student, None)
        self.assertIsNone(second.executions.get(pk=original.pk).revoked_at)
        self.assertIsNone(third.executions.get(user=self.student).revoked_at)
        self.assertIn(self.student.pk, _daily_competitors(self.plan, [day])[day][0])

        self.confirm_departure(self.student, day)
        self.set_plan_membership(self.student, "remove")
        self.confirm_departure(self.student, None)
        self.assertIsNotNone(second.executions.get(pk=original.pk).revoked_at)
        self.assertIsNone(third.executions.get(user=self.student).revoked_at)
        self.assertFalse(TrainingPlanParticipant.objects.get(training_plan=self.plan, user=self.student).is_active)

    def test_backdated_departure_preserves_completed_execution_and_corrects_expected_logs(self):
        first = self.task()
        original = first.executions.get(user=self.student)
        original.status = "completed"
        original.save()
        day = first.planned_date
        log = TrainingLog.objects.create(training_cycle=self.cycle_obj, author=self.student, training_date=day)
        with patch("django.utils.timezone.now", return_value=self.slot.ends_at + timedelta(days=1)):
            self.confirm_departure(self.student, day)
            statistics = training_log_submission_statistics(self.admin, plan=self.plan, date_from=day, date_to=day)
        original.refresh_from_db()
        self.assertEqual(original.status, "completed")
        self.assertIsNone(original.revoked_at)
        self.assertNotIn(self.student.pk, _daily_competitors(self.plan, [day])[day][0])
        row = statistics["rows"][0]
        person = next(person for person in statistics["people"] if person["user_id"] == self.student.pk)
        self.assertEqual([entry["log_id"] for entry in row["submitted_competitors"]], [log.pk])
        self.assertEqual((person["count"], person["expected"]), (1, 0))
        audit = self.plan.change_records.get(action="按离班日期更正日志应交")
        self.assertEqual(audit.after["日志应交受影响日期"], [[self.student.pk, [day.isoformat()]]])

    def test_existing_leave_dates_apply_at_upgrade_and_allow_confirmed_history_correction(self):
        first, second = self.task(), self.next_day_task()
        day = first.planned_date
        UserProfile.objects.update_or_create(user=self.student, defaults={"leave_date": day})
        with patch("django.utils.timezone.now", return_value=self.slot.starts_at + timedelta(hours=23)):
            migration = import_module("training.migrations.0038_dated_participation")
            migration.seed_existing_departures(apps, SimpleNamespace(connection=connection))
            self.assertIn(self.student.pk, _daily_competitors(self.plan, [day])[day][0])
            self.assertTrue(second.executions.get(user=self.student).revoked_by_roster)
            self.assertIsNone(first.executions.get(user=self.student).revoked_at)
            self.confirm_departure(self.student, day)
            self.assertNotIn(self.student.pk, _daily_competitors(self.plan, [day])[day][0])

    def test_single_task_preview_is_revalidated_against_departure_date(self):
        draft = scheduling.save_slot_task(self.slot, self.coach, {"title": "待发布"})
        url = reverse("training:publish_single_task", args=[self.plan.pk, draft.pk])
        self.client.force_login(self.coach)
        preview = self.client.get(url)
        self.assertContains(preview, self.student.first_name)
        self.confirm_departure(self.student, timezone.localdate())
        self.assertContains(self.client.post(url, {"token": preview.context["token"]}), "重新预览")
        self.assertFalse(draft.executions.exists())
        preview = self.client.get(url)
        self.assertNotContains(preview, self.student.first_name)
        self.client.post(url, {"token": preview.context["token"]})
        self.assertEqual(set(draft.executions.values_list("user_id", flat=True)), {self.student2.pk})

    def test_departure_confirmation_requires_review_of_newly_published_task(self):
        day = timezone.localdate()
        preview = preview_users(actor=self.admin, ids=[self.student.pk], payload={
            "operation": "set_leave_date", "roles": [], "leave_date": day.isoformat(),
        })
        published = self.task()
        with self.assertRaisesMessage(ValidationError, "重新预览"):
            save_users(actor=self.admin, token=preview["token"], target_id=self.student.pk)
        self.assertIsNone(published.executions.get(user=self.student).revoked_at)
        self.assertFalse(UserProfile.objects.filter(user=self.student, leave_date=day).exists())

    def test_moving_future_task_across_departure_date_updates_assignment(self):
        task = self.task()
        first = self.slot.day
        second = self.plan.schedule_days.exclude(pk=first.pk).get()
        self.confirm_departure(self.student, second.date)
        payload = []
        for day, destination in ((first, second), (second, first)):
            before = scheduling.day_snapshot(day)
            payload.append({
                "type": "day", "id": day.pk, "revision": day.revision,
                "before": before, "after": before | {"date": destination.date.isoformat()},
            })
        scheduling.save_schedule(self.plan, self.admin, payload)
        task.refresh_from_db()
        self.assertEqual(task.planned_date, second.date)
        self.assertIsNotNone(task.executions.get(user=self.student).revoked_at)
        self.assertIsNone(task.executions.get(user=self.student2).revoked_at)
