from datetime import date, datetime, timezone as utc
from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser
from django.contrib.auth.models import Permission
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from accounts.models import UserProfile
from core.navigation import get_section_items

from . import scheduling
from .models import (
    PersonalTrainingTask, TaskExecution, TrainingBoardPlan, TrainingCycleMember, TrainingLog, TrainingPlan,
    TrainingPlanParticipant, TrainingScheduleSlot, TrainingTask, TrainingTaskAttachment, TrainingTaskCoach, TrainingTaskDomain,
)
from .test_process_refactor import ProcessFixture


class TrainingBoardTests(ProcessFixture, TestCase):
    def test_public_board_keeps_personal_display_notes_private(self):
        UserProfile.objects.update_or_create(user=self.coach, defaults={"name_disambiguation": "网络组标识"})
        TrainingBoardPlan.objects.create(training_plan=self.plan)
        self.task(title="匿名大屏的训练任务")
        board = self.client.get(reverse("training:board"))
        self.assertContains(board, self.coach.first_name)
        self.assertNotContains(board, "网络组标识")

        self.client.force_login(self.admin)
        plan = self.client.get(reverse("training:plan_detail", args=[self.plan.pk]))
        self.assertContains(plan, f"{self.coach.first_name}（网络组标识）")

    def test_task_detail_groups_content_and_separates_publication_expiry_and_execution(self):
        task = self.task(
            title="部署网络服务", subtask_titles=["安装服务", "验证配置"],
            requirements="独立排查故障", overview="部署并验证服务", coach_link="/training-material/",
        )
        attachment = TrainingTaskAttachment.objects.create(
            training_task=task, file="test/training-lab.pdf", original_filename="实验手册.pdf",
            uploaded_by=self.coach,
        )
        download_url = reverse("training:attachment_download", args=["task", attachment.pk])
        task.executions.filter(user=self.student).update(status=TaskExecution.Status.COMPLETED)
        self.client.force_login(self.coach)
        url = reverse("training:task_detail", args=[task.pk])
        published = '<span class="badge badge-outline badge-sm badge-info">已发布</span>'
        expired = '<span class="badge badge-outline badge-sm badge-warning">已过期</span>'
        completed = '<span class="badge badge-outline badge-sm badge-success">已完成</span>'

        response = self.client.get(url)
        self.assertContains(response, published, html=True)
        self.assertNotContains(response, expired, html=True)
        self.assertContains(response, completed, html=True)
        self.assertContains(response, f'href="{download_url}"')
        self.assertContains(response, 'href="/training-material/"')
        content = response.content.decode()
        labels = ("子任务", "训练目标", "训练内容概述", "教练任务附件", "教练任务链接")
        positions = [content.index(f">{label}</dt>") for label in labels]
        self.assertEqual(positions, sorted(positions))
        self.assertLess(content.index("安装服务"), content.index("验证配置"))

        with patch("django.utils.timezone.now", return_value=self.slot.ends_at):
            response = self.client.get(url)
            self.assertContains(response, published, html=True)
            self.assertContains(response, expired, html=True)
            self.assertContains(response, completed, html=True)
            plan = self.client.get(reverse("training:plan_detail", args=[self.plan.pk]))
            task_published = '<span class="badge badge-outline badge-sm badge-info">任务已发布</span>'
            self.assertContains(plan, task_published, count=1, html=True)
            self.assertContains(plan, expired, count=1, html=True)
            self.assertNotContains(plan, "badge-soft")
            self.assertInHTML(
                '<div class="flex flex-wrap items-center gap-1">'
                '<span class="badge badge-outline badge-sm badge-success">已排班</span>'
                '<span class="badge badge-outline badge-sm badge-info">排班已发布</span>'
                f"{task_published}{expired}</div>",
                plan.content.decode(),
            )
            self.assertContains(plan, '<span class="badge badge-outline badge-sm text-base-content/70">暂无任务</span>', html=True)
            details = self.client.get(reverse("training:plan_detail", args=[self.plan.pk]), {"tab": "details"})
            self.assertContains(details, published, count=1, html=True)
            self.assertContains(details, expired, count=1, html=True)

        self.student.user_permissions.remove(Permission.objects.get(
            content_type__app_label="training", codename="view_trainingtaskattachment",
        ))
        self.client.force_login(self.student)
        response = self.client.get(url)
        self.assertNotContains(response, download_url)
        self.assertNotContains(response, "教练任务附件")
        self.assertContains(response, 'href="/training-material/"')

    def test_all_day_task_uses_the_last_slot_end_for_expiry(self):
        task = self.task(title="全天训练")
        afternoon = self.other_slot()
        self.task(slot=afternoon, title=task.title)
        self.client.force_login(self.student)
        url = reverse("training:task_detail", args=[task.pk])
        with patch("django.utils.timezone.now", return_value=self.slot.ends_at):
            response = self.client.get(url)
            self.assertContains(response, "<span>全天</span>", html=True)
            self.assertNotContains(response, "已过期")
        with patch("django.utils.timezone.now", return_value=afternoon.ends_at):
            self.assertContains(self.client.get(url), "已过期")

    def test_task_detail_loads_subtask_editor_for_edit_dialog(self):
        task = self.task()
        self.client.force_login(self.coach)
        edit_url = reverse("training:task_edit", args=[task.pk])

        detail = self.client.get(reverse("training:task_detail", args=[task.pk]))
        self.assertContains(detail, f'hx-get="{edit_url}" hx-target="#schedule-editor"')
        self.assertContains(detail, "js/training-checklist-editor.js")

        dialog = self.client.get(edit_url, HTTP_HX_REQUEST="true", HTTP_HX_TARGET="schedule-editor")
        self.assertContains(dialog, "data-subtask-add")

    def test_task_detail_starts_own_execution_and_preserves_training_origin(self):
        task = self.task()
        execution = task.executions.get(user=self.student)
        self.client.force_login(self.student)
        url = reverse("training:task_detail", args=[task.pk])
        query = {"return_date": "2026-01-02", "return_scope": "all", "return_plan": self.plan.pk}
        self.client.get(url, query, HTTP_SEC_PURPOSE="prefetch")
        execution.refresh_from_db()
        self.assertEqual(execution.status, "assigned")
        response = self.client.get(url, query)
        self.assertEqual(response.context["breadcrumbs"][-2].url,
                         f"{reverse('training:my_training')}?date=2026-01-02&scope=all&plan={self.plan.pk}")
        self.client.get(url)
        execution.refresh_from_db()
        self.assertIsNotNone(execution.viewed_at)
        from .daily_progress import displayed_execution_status
        self.assertEqual(displayed_execution_status(execution, task.schedule_slot, task.schedule_slot.starts_at), "进行中")

    def test_same_day_tasks_share_content_and_one_display_row(self):
        first = self.task(title="统一任务", overview="共享概述", subtask_titles=["共同步骤"])
        second = self.task(slot=self.other_slot(), title=first.title, overview="忽略重复内容")
        self.assertEqual(second.overview, first.overview)
        self.assertEqual([item["title"] for item in second.subtasks], ["共同步骤"])
        self.client.force_login(self.student)
        response = self.client.get(reverse("training:my_training"))
        self.assertContains(response, "统一任务", count=1)
        self.assertContains(response, ">全天</td>")
        self.assertContains(response, "子任务 1 项")
        self.assertContains(response, '<th scope="col">完成情况</th>', html=True)
        rows = list(response.context["date_groups"][0]["rows"])
        self.assertEqual(len(rows[0]["completion"]), 1)
        for task in (first,):
            self.assertContains(response, reverse("training:task_detail", args=[task.pk]))

    def test_public_board_has_a_training_menu_entry(self):
        menu = get_section_items("training", AnonymousUser())
        self.assertIn(reverse("training:board"), [item.resolved_url for group in menu for item in group.children])

    def test_competitors_see_only_own_effective_assignments_and_personal_tasks(self):
        first = self.task(title="选手甲的任务", assign_all=False, competitors=[self.student.pk])
        second = self.task(slot=self.other_slot(), title="选手乙的任务", assign_all=False, competitors=[self.student2.pk])
        first.executions.filter(user=self.student).update(status=TaskExecution.Status.IN_PROGRESS)
        PersonalTrainingTask.objects.create(
            training_plan=self.plan, user=self.student, date=first.planned_date, title="本人自主任务",
        )
        url = reverse("training:my_training")
        self.client.force_login(self.student)
        response = self.client.get(url)
        self.assertContains(response, "选手视图")
        self.assertContains(response, "选手甲的任务")
        self.assertContains(response, "进行中")
        self.assertContains(response, "本人自主任务")
        self.assertNotContains(response, "选手乙的任务")
        self.assertContains(response, reverse("training:task_detail", args=[first.pk]))
        self.assertNotContains(self.client.get(url, {"date": "2026-01-02"}), "选手甲的任务")
        self.assertContains(self.client.get(url, {"date": "2026-01-02", "scope": "all"}), "选手甲的任务")

        self.client.force_login(self.student2)
        response = self.client.get(url)
        self.assertContains(response, second.title)
        self.assertNotContains(response, first.title)
        self.assertNotContains(response, "本人自主任务")
        second.executions.update(revoked_at=timezone.now())
        self.assertNotContains(self.client.get(url), second.title)

    def test_coach_sees_only_historically_assigned_competitors_personal_tasks(self):
        official = self.task(assign_all=False, competitors=[self.student.pk])
        own_date, later_date = official.planned_date, self.plan.end_date
        visible = PersonalTrainingTask.objects.create(
            training_plan=self.plan, user=self.student, date=own_date, title="曾负责选手自练",
        )
        PersonalTrainingTask.objects.create(
            training_plan=self.plan, user=self.student, date=later_date, title="休息日单独自练",
        )
        PersonalTrainingTask.objects.create(
            training_plan=self.plan, user=self.student2, date=own_date, title="未负责选手自练",
        )
        official.schedule_slot.coaches.set([self.other])
        board_url = reverse("training:my_training")
        self.client.force_login(self.coach)
        response = self.client.get(board_url, {"date": own_date})
        self.assertContains(response, "教练视图")
        self.assertContains(response, visible.title)
        self.assertContains(response, f"添加人：{self.student.display_name}")
        self.assertNotContains(response, "未负责选手自练")
        self.assertNotContains(response, "休息日单独自练")
        self.assertContains(self.client.get(board_url, {"date": later_date}), "休息日单独自练")
        self.assertContains(self.client.get(board_url, {"scope": "week"}), "休息日单独自练")
        plan_response = self.client.get(reverse("training:plan_detail", args=[self.plan.pk]))
        self.assertContains(plan_response, f"添加人：{self.student.display_name}")
        self.assertNotContains(plan_response, "未负责选手自练")
        self.client.force_login(self.other)
        self.assertNotContains(self.client.get(board_url, {"date": own_date}), visible.title)

    def test_coach_sees_current_responsibility_and_allowed_execution_summary(self):
        morning = self.task(title="上午负责")
        afternoon = self.plan.schedule_days.get(date=morning.planned_date).slots.get(period="afternoon")
        afternoon.coaches.add(self.other)
        TrainingTask.objects.create(
            training_plan=self.plan, schedule_slot=afternoon, planned_date=morning.planned_date,
            title="下午负责", status="published", created_by=self.other,
        )
        TrainingTask.objects.create(
            training_plan=self.plan, schedule_slot=self.other_slot("evening"), planned_date=morning.planned_date,
            title="草稿任务", created_by=self.coach,
        )
        legacy = TrainingTask.objects.create(
            training_plan=self.plan, planned_date=morning.planned_date,
            title="历史教练任务", status="published", created_by=self.coach,
        )
        TrainingTaskCoach.objects.create(training_task=legacy, user=self.coach)
        url = reverse("training:my_training")
        self.client.force_login(self.coach)
        response = self.client.get(url)
        self.assertContains(response, "教练视图")
        self.assertContains(response, "上午负责")
        self.assertContains(response, "未开始 2 人")
        self.assertContains(response, "未标注时段")
        self.assertContains(response, "历史教练任务")
        self.assertNotContains(response, "下午负责")
        self.assertNotContains(response, "草稿任务")
        self.coach.user_permissions.remove(self.coach.user_permissions.get(codename="view_taskexecution"))
        self.assertNotContains(self.client.get(url), "未开始 2 人")

        self.slot.coaches.set([self.other])
        self.assertNotContains(self.client.get(url), "上午负责")
        self.client.force_login(self.other)
        response = self.client.get(url)
        self.assertContains(response, "上午负责")
        self.assertContains(response, "下午负责")

    def test_single_day_previews_one_next_visible_task_below_an_empty_day(self):
        next_day = self.plan.schedule_days.get(date=date(2026, 1, 2))
        self.slot = next_day.slots.get(period="morning")
        first = self.task(slot=self.other_slot("morning"), title="下次全天训练")
        self.task(slot=self.other_slot(), title=first.title)
        self.task(slot=self.other_slot("evening"), title="当日晚间训练")
        earlier = self.task(
            slot=self.other_slot("early"), title="其他选手的任务", assign_all=False, competitors=[self.student2.pk],
        )
        self.client.force_login(self.student)
        response = self.client.get(reverse("training:my_training"))
        self.assertContains(response, first.title, count=1)
        self.assertContains(response, reverse("training:task_detail", args=[first.pk]))
        self.assertNotContains(response, earlier.title)
        self.assertNotContains(response, "当日晚间训练")
        self.assertLess(response.content.index("当天没有分配给你的官方任务".encode()),
                        response.content.index("下次训练任务".encode()))
        self.assertIsNone(first.executions.get(user=self.student).viewed_at)

    def test_week_scope_limits_official_and_personal_tasks_to_current_week(self):
        url = reverse("training:my_training")
        self.client.force_login(self.student)
        cycle = self.cycle(code="C2", start_date=date(2025, 12, 28))
        TrainingCycleMember.objects.create(training_cycle=cycle, user=self.student, role=TrainingCycleMember.Role.COMPETITOR)
        plan = TrainingPlan.objects.create(
            training_cycle=cycle, title="跨年训练计划", start_date=date(2025, 12, 28),
            end_date=date(2026, 1, 5), published_at=timezone.now(), created_by=self.admin,
        )
        TrainingPlanParticipant.objects.create(training_plan=plan, user=self.student)
        self.task(title="其他计划本周任务")
        for day, label in ((date(2025, 12, 28), "上周日"), (date(2025, 12, 29), "本周一"),
                           (date(2026, 1, 4), "本周日"), (date(2026, 1, 5), "下周一")):
            task = TrainingTask.objects.create(
                training_plan=plan, planned_date=day, title=f"{label}官方任务",
                status=TrainingTask.Status.PUBLISHED, created_by=self.coach,
            )
            TaskExecution.objects.create(training_task=task, user=self.student)
            PersonalTrainingTask.objects.create(training_plan=plan, user=self.student, date=day,
                                                title=f"{label}自主任务")
        response = self.client.get(url, {"scope": "week", "date": "2026-01-05", "plan": plan.pk})
        self.assertContains(response, "2025-12-29 至 2026-01-04")
        self.assertNotContains(response, "下次训练任务")
        self.assertNotContains(response, "其他计划本周任务")
        self.assertLess(response.content.index("本周任务</a>".encode()), response.content.index("全部任务</a>".encode()))
        for category in ("官方任务", "自主任务"):
            for label in ("本周一", "本周日"):
                self.assertContains(response, label + category)
            for label in ("上周日", "下周一"):
                self.assertNotContains(response, label + category)
        task_url = next(iter(response.context["date_groups"][0]["rows"]))["task"].training_url
        detail = self.client.get(task_url)
        self.assertIn("scope=week", detail.context["breadcrumbs"][-2].url)

    def test_personal_only_day_hides_log_submission_and_keeps_submitted_log(self):
        self.client.force_login(self.student)
        day = self.slot.day.date
        PersonalTrainingTask.objects.create(training_plan=self.plan, user=self.student, date=day, title="休息日自练")
        url = reverse("training:my_training")
        response = self.client.get(url)
        self.assertContains(response, "休息日自练")
        self.assertNotContains(response, "编写训练日志")
        self.assertNotContains(response, "上传训练日志")

        log = TrainingLog.objects.create(training_cycle=self.cycle_obj, training_plan=self.plan, author=self.student, training_date=day)
        for scope in ("", "week", "all"):
            with self.subTest(scope=scope):
                response = self.client.get(url, {"scope": scope})
                self.assertContains(response, "查看训练日志")
                self.assertContains(response, reverse("training:log_detail", args=[log.pk]))
                self.assertNotContains(response, "编写训练日志")
                self.assertNotContains(response, "上传训练日志")

    def test_dual_membership_prefers_competitor_view(self):
        task = self.task()
        self.slot.coaches.add(self.student)
        self.client.force_login(self.student)
        response = self.client.get(reverse("training:my_training"))
        self.assertContains(response, "选手视图")
        self.assertContains(response, reverse("training:task_detail", args=[task.pk]))

    def test_my_training_hides_ended_plans_and_keeps_historical_access(self):
        task = self.task(title="历史训练任务")
        current = type(self.plan).objects.create(
            training_cycle=self.cycle_obj, title="当前训练计划",
            start_date=self.plan.end_date.replace(day=3), end_date=self.plan.end_date.replace(day=4),
            published_at=timezone.now(), created_by=self.admin,
        )
        TrainingPlanParticipant.objects.create(training_plan=current, user=self.student)
        self.client.force_login(self.student)
        url = reverse("training:my_training")
        with patch("django.utils.timezone.localdate", return_value=current.start_date):
            response = self.client.get(url)
            self.assertEqual(response.context["plan_choices"], [current])
            self.assertContains(response, "显示历史计划")
            self.assertEqual(self.client.get(url, {"history": 1}).context["plan_choices"], [current, self.plan])
            by_date = self.client.get(url, {"date": task.planned_date.isoformat()})
            self.assertEqual(by_date.context["selected_plan"], self.plan)
            self.assertContains(by_date, task.title)
            explicit = self.client.get(url, {"plan": self.plan.pk, "scope": "all"})
            self.assertEqual(explicit.context["selected_plan"], self.plan)
            self.assertContains(explicit, task.title)

    def test_priority_orders_public_plans_and_defaults_my_training(self):
        other = TrainingPlan.objects.create(
            training_cycle=self.cycle_obj, title="A", start_date=self.plan.start_date,
            end_date=self.plan.end_date, published_at=timezone.now(), created_by=self.admin,
        )
        other.participants.create(user=self.student)
        other.schedule_days.create(date=self.slot.day.date, schedule_published_at=timezone.now())
        for plan in (self.plan, other):
            TrainingBoardPlan.objects.create(training_plan=plan)
        TrainingPlan.objects.filter(pk=other.pk).update(is_priority=True)

        response = self.client.get(reverse("training:board"))
        self.assertEqual([plan["id"] for plan in response.context["plans"]], [other.pk, self.plan.pk])
        TrainingPlan.objects.filter(pk=other.pk).update(is_priority=False)
        TrainingPlan.objects.filter(pk=self.plan.pk).update(is_priority=True)
        response = self.client.get(reverse("training:board"))
        self.assertEqual([plan["id"] for plan in response.context["plans"]], [self.plan.pk, other.pk])

        TrainingPlan.objects.filter(pk=self.plan.pk).update(is_priority=False)
        TrainingPlan.objects.filter(pk=other.pk).update(is_priority=True)
        self.client.force_login(self.student)
        url = reverse("training:my_training")
        response = self.client.get(url, {"date": self.slot.day.date.isoformat()})
        self.assertEqual(response.context["selected_plan"], other)
        response = self.client.get(url, {"plan": self.plan.pk})
        self.assertEqual(response.context["selected_plan"], self.plan)

    def test_public_screen_requires_explicit_listing_and_current_publication(self):
        task = self.task(title="公开任务标题", overview="内部任务正文")
        TrainingTaskAttachment.objects.create(
            training_task=task, title="内部任务附件", file="test/private-board-attachment.pdf", uploaded_by=self.coach,
        )
        self.slot.day.duty_coaches.set([self.other])
        self.coach.username = "private-board-coach-account"
        self.coach.save(update_fields=["username"])
        url = reverse("training:board")
        self.assertContains(self.client.get(url), "今日暂无公开训练任务")
        listing = TrainingBoardPlan.objects.create(training_plan=self.plan)
        other_plan = type(self.plan).objects.create(
            training_cycle=self.cycle_obj, title="另一份上屏计划", start_date=self.plan.start_date,
            end_date=self.plan.end_date, published_at=timezone.now(),
            created_by=self.admin,
        )
        TrainingBoardPlan.objects.create(training_plan=other_plan)
        other_day = other_plan.schedule_days.create(date=task.planned_date, schedule_published_at=timezone.now())
        other_slot = other_day.slots.create(period="afternoon", kind="comprehensive")
        TrainingTask.objects.create(
            training_plan=other_plan, schedule_slot=other_slot, planned_date=task.planned_date,
            status="published", title="第二份计划任务", created_by=self.admin,
        )
        for params in ({}, {"fragment": "1"}):
            response = self.client.get(url, params)
            self.assertContains(response, task.title)
            self.assertContains(response, "第二份计划任务")
            self.assertContains(response, "专业领域")
            self.assertContains(response, self.linux.name)
            self.assertContains(response, "综合")
            self.assertContains(response, "负责教练")
            self.assertContains(response, self.coach.first_name)
            self.assertContains(response, "值班教练")
            self.assertContains(response, self.other.first_name)
            self.assertNotContains(response, self.coach.username)
            self.assertNotContains(response, "内部任务正文")
            self.assertNotContains(response, "内部任务附件")
            self.assertNotContains(response, "private-board-attachment.pdf")
            self.assertNotContains(response, self.student.first_name)
            self.assertNotContains(response, reverse("training:task_detail", args=[task.pk]))
            self.assertIn("no-store", response.headers["Cache-Control"])
            plans = response.context["plans"]
            self.assertEqual([plan["id"] for plan in plans], [other_plan.pk, self.plan.pk])
            self.assertEqual([plan["title"] for plan in plans], [other_plan.compact_title, self.plan.compact_title])
            self.assertEqual([plan["statistics"]["execution_total"] for plan in plans], [0, 2])
            for plan in plans:
                self.assertEqual([slot["period"] for slot in plan["slots"]], ["early", "morning", "afternoon", "evening"])
            self.assertContains(response, "暂无执行数据", count=1)
            self.assertContains(response, f'data-plan-id="{self.plan.pk}" hidden')

        TrainingTask.objects.filter(pk=task.pk).update(status="draft")
        response = self.client.get(url)
        self.assertNotContains(response, task.title)
        self.assertContains(response, self.coach.first_name)
        self.assertContains(response, self.other.first_name)
        self.assertEqual(response.context["plans"][1]["statistics"]["task_total"], 0)
        TrainingTask.objects.filter(pk=task.pk).update(status="published")
        self.plan.schedule_days.update(schedule_published_at=None)
        self.assertNotContains(self.client.get(url), task.title)
        self.plan.schedule_days.update(schedule_published_at=timezone.now())
        type(self.plan).objects.filter(pk=self.plan.pk).update(published_at=None)
        self.assertEqual([plan["id"] for plan in self.client.get(url).context["plans"]], [other_plan.pk])
        type(self.plan).objects.filter(pk=self.plan.pk).update(published_at=timezone.now())
        with patch("django.utils.timezone.now", return_value=datetime(2026, 1, 1, 16, tzinfo=utc.utc)):
            self.assertContains(self.client.get(url, {"fragment": "1"}), "2026年1月2日")
            self.assertNotContains(self.client.get(url), task.title)
        listing.delete()
        self.assertNotContains(self.client.get(url), task.title)

    def test_board_aggregates_only_eligible_tasks_and_effective_executions(self):
        TrainingBoardPlan.objects.create(training_plan=self.plan)
        day = self.slot.day
        statuses = TaskExecution.Status
        published = []
        for index, (first, second) in enumerate([
            (statuses.COMPLETED, statuses.IN_PROGRESS),
            (statuses.ASSIGNED, statuses.PARTIALLY_COMPLETED),
            (statuses.BLOCKED, statuses.UNFINISHED),
            (statuses.COMPLETED, statuses.CANCELLED),
        ]):
            period = ("morning", "early", "afternoon", "evening")[index]
            task = self.task(slot=self.other_slot(period), title=f"公开任务 {index}", order=3 - index)
            published.append(task)
            task.executions.filter(user=self.student).update(status=first, completion_note="保密进度")
            task.executions.filter(user=self.student2).update(status=second, coach_feedback="保密反馈")
        published[-1].executions.filter(user=self.student).update(revoked_at=timezone.now())
        other_domain = self.windows
        self.bind(self.cycle_obj, other_domain, self.windows_tree)
        published[0].domain_links.all().delete()
        TrainingTaskDomain.objects.create(training_task=published[0], technical_domain=other_domain, role="primary")
        TrainingTaskDomain.objects.create(training_task=published[0], technical_domain=self.linux, role="related")

        tomorrow_slot = self.plan.schedule_days.get(date=self.plan.end_date).slots.get(period="morning")
        tomorrow_slot.kind = "technical"
        tomorrow_slot.save(update_fields=["kind", "updated_at"])
        for state, planned_date, slot in [
            ("draft", day.date, None),
            ("cancelled", day.date, self.slot),
            ("published", self.plan.end_date, tomorrow_slot),
            ("published", day.date, None),
        ]:
            hidden = TrainingTask.objects.create(
                training_plan=self.plan, planned_date=planned_date, schedule_slot=slot,
                title="隐藏任务", status=state, created_by=self.admin,
            )
            TaskExecution.objects.create(training_task=hidden, user=self.student, status=statuses.COMPLETED)
        PersonalTrainingTask.objects.create(
            training_plan=self.plan, user=self.student, date=day.date, title="隐藏自主任务",
        )

        response = self.client.get(reverse("training:board"))
        plan = response.context["plans"][0]
        stats = plan["statistics"]
        self.assertEqual(
            [stats[key] for key in ("task_total", "execution_total", "completed", "in_progress", "assigned", "other", "completion_rate")],
            [4, 6, 1, 1, 1, 3, 17],
        )
        self.assertEqual(
            {item["name"]: (item["count"], item["percent"]) for item in stats["distribution"]},
            {self.linux.name: (3, 75), other_domain.name: (1, 25)},
        )
        self.assertEqual([slot["task"]["title"] for slot in plan["slots"]], [published[index].title for index in (1, 0, 2, 3)])
        for value in ("隐藏任务", "隐藏自主任务", "保密进度", "保密反馈", self.student.first_name, self.student2.username):
            self.assertNotContains(response, value)

    def test_board_uses_snapshot_boundaries_and_keeps_empty_slots(self):
        TrainingBoardPlan.objects.create(training_plan=self.plan)
        day = self.slot.day
        day.slots.filter(period="afternoon").update(kind="rest")
        day.slots.filter(period="evening").update(starts_at=None, ends_at=None, is_configured=False)
        for now, state in [(self.slot.starts_at, "active"), (self.slot.ends_at, "completed")]:
            with patch("django.utils.timezone.now", return_value=now):
                response = self.client.get(reverse("training:board"))
            plan = response.context["plans"][0]
            slots = plan["slots"]
            self.assertEqual(slots[1]["state"], state)
            self.assertEqual(slots[1]["empty_label"], "暂无任务")
            self.assertEqual(slots[2]["empty_label"], "休息")
            self.assertEqual(slots[3]["empty_label"], "不安排")
            self.assertEqual(slots[3]["state"], "unknown")
            self.assertIsNone(plan["statistics"]["completion_rate"])
            self.assertContains(response, "暂无执行数据")

    def test_all_coaches_are_displayed_without_expanding_the_roster(self):
        task = self.task(title="全体教练负责的任务")
        self.slot.coaches_all = True
        self.slot.save(update_fields=["coaches_all"])
        day = self.slot.day
        day.duty_all = True
        day.save(update_fields=["duty_all"])
        day.duty_coaches.set([self.other])
        TrainingBoardPlan.objects.create(training_plan=self.plan)

        response = self.client.get(reverse("training:board"), {"fragment": "1"})
        self.assertContains(response, "· <strong>全体</strong>")
        self.assertContains(response, "<dd>全体</dd>")
        self.assertNotContains(response, self.coach.first_name)
        self.assertNotContains(response, self.other.first_name)

        self.client.force_login(self.admin)
        response = self.client.get(reverse("training:plan_detail", args=[self.plan.pk]))
        self.assertContains(response, '<p class="text-sm">全体</p>', html=True)
        response = self.client.get(reverse("training:task_detail", args=[task.pk]))
        self.assertContains(response, '<dt class="font-semibold">教练</dt><dd class="mt-1">全体</dd>', html=True)

    def board_edit_values(self, **overrides):
        return {"objective": self.plan.objective, "schedulers": [self.coach.pk], **overrides}

    def test_create_can_authorize_the_board_before_publication(self):
        self.client.force_login(self.admin)
        create = reverse("training:plan_create")
        form = self.client.get(create).context["form"]
        self.assertFalse(form["board_enabled"].value())
        self.assertFalse(form["board_show_task_details"].value())
        response = self.client.post(create, {
            "training_cycle": self.cycle_obj.pk, "objective": "练习配置",
            "start_date": self.plan.start_date.isoformat(), "end_date": self.plan.start_date.isoformat(),
            "morning_start": "09:00", "morning_end": "12:00", "afternoon_start": "14:00", "afternoon_end": "17:00",
            "board_original": form["board_original"].value(), "board_enabled": "on", "board_show_task_details": "on",
        })
        self.assertEqual(response.status_code, 302)
        plan = TrainingPlan.objects.get(objective="练习配置")
        self.assertEqual(plan.title, "")
        self.assertIsNone(plan.published_at)
        self.assertTrue(plan.screen_listing.show_task_details)
        self.assertContains(self.client.get(response.url), "训练大屏 · 待发布后上屏")
        self.assertContains(self.client.get(reverse("training:plan_delete", args=[plan.pk])), "保留 1 条训练大屏设置记录")
        listing = self.client.get(reverse("training:plan_list"), {"scope": "all"}).context["table"]
        self.assertEqual(list(listing.columns.names())[-3:], ["status", "board_status", "actions"])
        self.assertEqual({row.record.pk: row.get_cell("board_status") for row in listing.rows}, {
            plan.pk: "否", self.plan.pk: "否",
        })

        board = reverse("training:board")
        self.assertNotContains(self.client.get(board), plan.compact_title)
        plan.responsible_coaches.add(self.coach)
        plan.duty_personnel.add(self.coach)
        plan.participants.create(user=self.student)
        self.assertEqual(self.client.post(reverse("training:plan_publish", args=[plan.pk])).status_code, 302)
        self.assertNotContains(self.client.get(board), plan.compact_title)
        TrainingScheduleSlot.objects.filter(day__training_plan=plan, is_configured=True).update(kind="rest")
        scheduling.publish_schedule(plan, self.admin)
        self.client.logout()
        self.assertContains(self.client.get(board), plan.compact_title)

    def test_board_settings_on_edit_are_restricted_to_superusers(self):
        detail = reverse("training:plan_detail", args=[self.plan.pk])
        edit = reverse("training:plan_edit", args=[self.plan.pk])
        self.client.force_login(self.coach)
        self.assertNotContains(self.client.get(edit), 'name="board_enabled"')
        self.assertNotContains(self.client.get(reverse("training:plan_create")), 'name="board_enabled"')
        self.assertEqual(self.client.post(edit, self.board_edit_values(
            board_original="off", board_enabled="on", board_show_task_details="on",
        )).status_code, 302)
        self.assertFalse(TrainingBoardPlan.objects.filter(training_plan=self.plan).exists())
        self.client.force_login(self.admin)
        self.assertRedirects(self.client.post(edit, self.board_edit_values(board_original="off", board_enabled="on")),
                             detail, fetch_redirect_response=False)
        form = self.client.get(edit).context["form"]
        self.assertTrue(form["board_enabled"].value())
        self.assertFalse(form["board_show_task_details"].value())
        response = self.client.get(detail)
        self.assertContains(response, "已发布排班 2/2 天 · 训练大屏 · 已加入")
        self.assertNotContains(response, f'action="/training/plans/{self.plan.pk}/board/"')
        self.assertNotContains(response, 'name="board_enabled"')
        listing = self.client.get(reverse("training:plan_list"), {"scope": "all"}).context["table"]
        self.assertEqual({row.record.pk: row.get_cell("board_status") for row in listing.rows}, {self.plan.pk: "是"})

        self.client.force_login(self.coach)
        self.assertEqual(self.client.post(edit, self.board_edit_values(board_original="summary")).status_code, 302)
        self.assertTrue(TrainingBoardPlan.objects.filter(training_plan=self.plan).exists())
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(edit, self.board_edit_values(
            board_original="summary", board_show_task_details="on",
        )).status_code, 302)
        self.assertFalse(TrainingBoardPlan.objects.filter(training_plan=self.plan).exists())

    def test_stale_form_preserves_board_changes_and_rolls_back_conflicting_edits(self):
        self.client.force_login(self.admin)
        edit = reverse("training:plan_edit", args=[self.plan.pk])
        TrainingBoardPlan.objects.create(training_plan=self.plan, show_task_details=True)
        self.assertEqual(self.client.post(edit, self.board_edit_values(board_original="off", objective="仅修改训练目标")).status_code, 302)
        self.assertTrue(TrainingBoardPlan.objects.get(training_plan=self.plan).show_task_details)
        response = self.client.post(edit, self.board_edit_values(
            board_original="off", board_enabled="on", objective="此修改应回滚",
        ))
        self.assertContains(response, "训练大屏设置已经变化")
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.objective, "仅修改训练目标")
        self.assertTrue(TrainingBoardPlan.objects.get(training_plan=self.plan).show_task_details)

    def test_public_board_details_require_separate_authorization(self):
        task = self.task(
            subtask_titles=["先做第一步", "再做第二步"], overview="公开概述" + "文" * 80 + "概述尾部",
            requirements="公开目标" + "目" * 60 + "目标尾部", coach_link="/private-training-material/",
        )
        TrainingBoardPlan.objects.create(training_plan=self.plan)
        board = reverse("training:board")
        setting = reverse("training:plan_edit", args=[self.plan.pk])
        self.assertContains(self.client.get(board), task.title)
        self.assertNotContains(self.client.get(board), "先做第一步")
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(setting, self.board_edit_values(
            board_original="summary", board_enabled="on", board_show_task_details="on",
        )).status_code, 302)
        self.client.logout()
        for params in ({}, {"fragment": 1}):
            response = self.client.get(board, params)
            self.assertContains(response, "先做第一步")
            self.assertLess(response.content.index("先做第一步".encode()), response.content.index("再做第二步".encode()))
            for label in ("公开概述", "公开目标"):
                self.assertContains(response, label)
            for hidden in ("概述尾部", "目标尾部", task.coach_link):
                self.assertNotContains(response, hidden)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(setting, self.board_edit_values(
            board_original="details", board_enabled="on",
        )).status_code, 302)
        self.client.logout()
        self.assertNotContains(self.client.get(board, {"fragment": 1}), "先做第一步")

    def test_withdrawing_plan_removes_listing_until_explicitly_added_again(self):
        self.plan.schedule_days.update(schedule_published_at=None)
        TrainingBoardPlan.objects.create(training_plan=self.plan)
        self.client.force_login(self.admin)
        url = reverse("training:withdraw_publication", args=[self.plan.pk, "plan"])
        response = self.client.post(url, {"reason": "调整训练计划"})
        self.assertTrue(response.context["token"])
        self.assertEqual(self.client.post(url, {"token": response.context["token"]}).status_code, 302)
        self.assertFalse(TrainingBoardPlan.objects.filter(training_plan=self.plan).exists())

        url = reverse("training:plan_publish", args=[self.plan.pk])
        self.assertEqual(self.client.post(url).status_code, 302)
        self.plan.refresh_from_db()
        self.assertIsNotNone(self.plan.published_at)
        self.assertFalse(TrainingBoardPlan.objects.filter(training_plan=self.plan).exists())
