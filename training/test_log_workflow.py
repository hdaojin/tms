from datetime import date, datetime, timedelta, timezone as datetime_timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from bs4 import BeautifulSoup
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .daily_progress import training_upload_url
from .forms import TrainingLogForm
from .log_files import DUPLICATE_LOG_MESSAGE
from .models import TrainingCycle, TrainingCycleMember, TrainingLog, TrainingPlan
from .services import save_training_log
from .tables import TrainingLogTable
from .tests import TrainingFixtureMixin, User


class TrainingLogWorkflowTests(TrainingFixtureMixin, TestCase):
    def test_record_times_survive_edits_and_refresh_on_unchanged_save(self):
        created = datetime(2026, 10, 20, 1, 2, 3, tzinfo=datetime_timezone.utc)
        with patch("django.utils.timezone.now", return_value=created):
            log = self.create_log()
        self.assertEqual(log.created_at, created)
        self.assertEqual(log.updated_at, created)
        for index, summary in enumerate(["更新摘要", "更新摘要"], start=1):
            saved = created + timedelta(hours=index)
            form = TrainingLogForm(self.data(summary=summary), instance=log, author=self.user)
            self.assertTrue(form.is_valid(), form.errors)
            with patch("django.utils.timezone.now", return_value=saved):
                form.save()
            log.refresh_from_db()
            self.assertEqual(log.created_at, created)
            self.assertEqual(log.updated_at, saved)

    def test_list_and_detail_show_record_times_and_author_name(self):
        created = datetime(2026, 10, 20, 1, 2, 3, tzinfo=datetime_timezone.utc)
        changed = created + timedelta(hours=1)
        with patch("django.utils.timezone.now", return_value=created):
            log = self.create_log()
        with patch("django.utils.timezone.now", return_value=changed):
            save_training_log(log, [])
        table = TrainingLogTable([log])
        self.assertEqual(table.rows[0].get_cell("author"), "夏国金")
        response = self.client.get(reverse("training:log_list"), {"plan": "all"})
        self.assertContains(response, "夏国金")
        self.assertNotContains(response, "创建时间")
        self.assertNotContains(response, "修改时间")
        response = self.client.get(reverse("training:log_detail", args=[log.pk]))
        detail_text = BeautifulSoup(response.content, "html.parser").get_text(" ", strip=True)
        for text in ["创建时间", "修改时间", "2026-10-20 09:02:03", "2026-10-20 10:02:03", "夏国金"]:
            self.assertIn(text, detail_text)
        self.assertNotContains(response, "上传时间")
        self.user.first_name = self.user.last_name = ""
        self.assertEqual(TrainingLogTable([log]).rows[0].get_cell("author"), "未填写姓名")

    def test_list_shows_content_and_attachment_without_summary_links_or_task_count(self):
        log = self.create_log(summary="<script>不执行</script>训练摘要")
        TrainingLog.objects.create(
            training_cycle=self.period, author=self.user, training_date=date(2026, 3, 3), topic="文字日志"
        )
        with patch.object(log.document.storage, "open", side_effect=AssertionError("列表不应读取文件")):
            response = self.client.get(reverse("training:log_list"), {"plan": "all"})
        for text in ["提交时间", "日志附件", "未附文件", log.canonical_filename]:
            self.assertContains(response, text)
        for text in ["训练内容", "关联任务数", "暂无摘要", "训练摘要"]:
            self.assertNotContains(response, text)
        records = list(response.context["table"].data)
        with self.assertNumQueries(0):
            table = TrainingLogTable(records)
            for row in table.rows:
                row.get_cell("author")
                row.get_cell("training_cycle")
                row.get_cell("document")
                self.assertNotIn("topic", table.columns.names())
            self.assertNotIn("execution_count", table.columns.names())

    def test_admin_displays_readonly_record_times_and_name(self):
        log = self.create_log()
        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        response = self.client.get(reverse("admin:training_traininglog_changelist"))
        self.assertEqual(response.status_code, 200)
        for text in ["创建时间", "更新时间", "夏国金", "有附件"]:
            self.assertContains(response, text)
        response = self.client.get(reverse("admin:training_traininglog_change", args=[log.pk]))
        self.assertEqual(response.status_code, 200)
        form = response.context["adminform"]
        self.assertIn("created_at", form.readonly_fields)
        self.assertIn("updated_at", form.readonly_fields)
        self.assertNotIn("created_at", form.form.fields)
        self.assertNotIn("updated_at", form.form.fields)
        self.assertContains(response, "创建时间")
        self.assertContains(response, "更新时间")

    def setUp(self):
        super().setUp()
        self.media = TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        self.settings_override = override_settings(PRIVATE_MEDIA_ROOT=self.media.name)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.project.name = "网络系统管理项目"
        self.project.save()
        self.user = User.objects.create_user("competitor", last_name="夏", first_name="国金")
        self.coach = User.objects.create_user("coach", last_name="肖", first_name="威")
        self.period = self.active_cycle(end_date=None)
        for user, role in [(self.user, "competitor"), (self.coach, "coach")]:
            TrainingCycleMember.objects.create(training_cycle=self.period, user=user, role=role, is_current=True)
        self.grant(self.user, "view_traininglog", "add_traininglog", "change_traininglog")
        self.client.force_login(self.user)

    def grant(self, user, *codenames):
        user.user_permissions.add(*Permission.objects.filter(content_type__app_label="training", codename__in=codenames))
        for name in ("_perm_cache", "_user_perm_cache", "_group_perm_cache"):
            user.__dict__.pop(name, None)

    def publish_log_plan(self):
        self.enterContext(patch("django.utils.timezone.localdate", return_value=date(2026, 3, 3)))
        return self.plan_for(self.period, date(2026, 3, 2))

    def plan_for(self, cycle, day):
        plan, _ = TrainingPlan.objects.get_or_create(
            training_cycle=cycle, start_date=day, end_date=day + timedelta(days=1),
            defaults={"title": "训练计划", "created_by": self.user, "published_at": timezone.now()},
        )
        for member in cycle.members.filter(role="competitor"):
            plan.participants.get_or_create(user=member.user, defaults={"was_initial": True})
        schedule, _ = plan.schedule_days.get_or_create(date=day, defaults={"schedule_published_at": timezone.now()})
        slot, _ = schedule.slots.get_or_create(period="morning", defaults={"kind": "general"})
        slot.coaches.set(cycle.members.filter(role="coach").values_list("user_id", flat=True))
        return plan

    def upload_url(self, day):
        return training_upload_url(self.period.pk, day, plan_id=self.plan_for(self.period, day).pk)

    def active_cycle(self, code="C1", **kwargs):
        cycle = self.cycle(code, **kwargs)
        self.bind(cycle)
        cycle.status = TrainingCycle.Status.ACTIVE
        cycle.save()
        return cycle

    def data(self, **kwargs):
        return {"training_cycle": self.period.pk, "training_date": "2026-03-02", "topic": "训练日志", **kwargs}

    def upload(self, filename="original.pdf"):
        return SimpleUploadedFile(filename, b"%PDF-1.4\n%%EOF", content_type="application/pdf")

    def test_future_dates_rejected_in_daily_backfill_admin_and_service(self):
        from .admin import TrainingLogAdminForm

        # UTC is still yesterday, but the business date is already tomorrow in Shanghai.
        now = datetime(2026, 10, 28, 16, 30, tzinfo=datetime_timezone.utc)
        with timezone.override("Asia/Shanghai"), patch("django.utils.timezone.now", return_value=now):
            today = date(2026, 10, 29)
            tomorrow = today + timedelta(days=1)
            daily = TrainingLogForm(self.data(training_date=tomorrow.isoformat()),
                                    {"document": self.upload()}, author=self.user, plan=self.plan_for(self.period, today))
            self.assertTrue(daily.is_valid(), daily.errors)
            self.assertEqual(daily.cleaned_data["training_date"], today)
            self.assertTrue(daily.fields["training_date"].disabled)
            response = self.client.post(self.upload_url(tomorrow), {"document": self.upload()})
            self.assertEqual(response.status_code, 404)
            for rejected in (today, tomorrow):
                log = TrainingLog(training_cycle=self.period, author=self.user, training_date=rejected,
                                  topic="补交日志", document=self.upload())
                with self.assertRaises(ValidationError):
                    save_training_log(log, [], backfill=True)
            yesterday = today - timedelta(days=1)
            valid = TrainingLogForm(self.data(training_date=yesterday.isoformat()),
                                    {"document": self.upload()}, author=self.user, fixed_day=(self.period, yesterday),
                                    plan=self.plan_for(self.period, yesterday))
            self.assertTrue(valid.is_valid(), valid.errors)
            self.assertEqual(valid.cleaned_data["training_date"], yesterday)
            admin_form = TrainingLogAdminForm(
                self.data(author=self.user.pk, training_date=tomorrow.isoformat(),
                          training_plan=self.plan_for(self.period, tomorrow).pk),
                {"document": self.upload()},
            )
            self.assertFalse(admin_form.is_valid())
            self.assertIn("训练日期必须为今天", str(admin_form.errors["training_date"]))
        self.assertFalse(TrainingLog.objects.exists())
        self.assertEqual(list(Path(self.media.name).rglob("*.pdf")), [])

    def test_existing_text_log_cannot_change_date_to_future(self):
        log = TrainingLog.objects.create(training_cycle=self.period, author=self.user,
                                         training_date=date(2026, 3, 2), topic="旧日志")
        future = timezone.localdate() + timedelta(days=1)
        form = TrainingLogForm(self.data(training_date=future.isoformat()), instance=log, author=self.user)
        self.assertFalse(form.is_valid())
        self.assertIn("训练日期不能晚于今天", str(form.errors["training_date"]))
        log.training_date = future
        with self.assertRaisesMessage(ValidationError, "训练日期不能晚于今天"):
            save_training_log(log, [])
        log.refresh_from_db()
        self.assertEqual(log.training_date, date(2026, 3, 2))

    def create_log(self, user=None, **kwargs):
        data = self.data(**kwargs)
        cycle = TrainingCycle.objects.get(pk=data["training_cycle"])
        day = date.fromisoformat(data["training_date"])
        form = TrainingLogForm(data, {"document": self.upload()}, author=user or self.user,
                               fixed_day=(cycle, day), plan=self.plan_for(cycle, day))
        self.assertTrue(form.is_valid(), form.errors)
        return form.save()

    def test_defaults_use_explicit_current_membership_and_iso_today(self):
        today = timezone.localdate()
        recent = self.active_cycle("RECENT", start_date=today - timedelta(days=1), end_date=None)
        TrainingCycleMember.objects.create(training_cycle=recent, user=self.user, role="competitor")
        self.active_cycle("UNJOINED", start_date=today, end_date=None)
        self.assertEqual(self.client.get(reverse("training:log_create")).status_code, 404)
        response = self.client.get(self.upload_url(today))
        form = response.context["form"]
        self.assertEqual(form["training_cycle"].value(), self.period.pk)
        self.assertNotContains(response, '<select name="training_cycle"')
        self.assertContains(response, f'value="{today:%Y-%m-%d}"')
        self.assertContains(response, "上传训练日志")
        self.assertNotContains(response, "补交入口")
        self.assertNotContains(self.client.get(reverse("training:log_list")), "补交历史训练日志")
        self.assertEqual(self.client.get("/training/logs/backfill/").status_code, 404)
        recent.status = "completed"
        recent.save()
        self.period.status = "completed"
        self.period.save()
        self.assertIsNone(TrainingLogForm(author=self.user)["training_cycle"].value())

    def test_names_roles_original_extension_and_training_month(self):
        for user, label in [(self.user, "选手日志-夏国金"), (self.coach, "教练日志-肖威")]:
            day = date(2026, 3, 2)
            plan = self.plan_for(self.period, day)
            form = TrainingLogForm(self.data(), {"document": self.upload("original.PDF")}, author=user,
                                   fixed_day=(self.period, day), plan=plan)
            self.assertTrue(form.is_valid(), form.errors)
            log = form.save()
            expected = f"网络系统管理项目2026年03月02日{label}.PDF"
            self.assertEqual(log.canonical_filename, expected)
            self.assertEqual(log.document.name, f"logs/C1/{plan.pk}/2026/03/{expected}")
            self.assertTrue(log.document.storage.exists(log.document.name))

    def test_duplicate_author_day_and_same_name_different_author(self):
        self.create_log()
        fixed_day = (self.period, date(2026, 3, 2))
        form = TrainingLogForm(self.data(), {"document": SimpleUploadedFile("different.txt", b"text")},
                               author=self.user, fixed_day=fixed_day, plan=self.plan_for(*fixed_day))
        self.assertFalse(form.is_valid())
        self.assertIn(DUPLICATE_LOG_MESSAGE, str(form.errors))
        other = User.objects.create_user("same_name", last_name="夏", first_name="国金")
        TrainingCycleMember.objects.create(training_cycle=self.period, user=other, role="competitor", is_current=True)
        form = TrainingLogForm(self.data(), {"document": self.upload()}, author=other, fixed_day=fixed_day,
                               plan=self.plan_for(*fixed_day))
        self.assertFalse(form.is_valid())
        self.assertIn(DUPLICATE_LOG_MESSAGE, str(form.errors))

    def test_same_name_allowed_in_different_cycle(self):
        self.create_log()
        other = self.active_cycle("OTHER", end_date=None)
        TrainingCycleMember.objects.create(training_cycle=other, user=self.user, role="competitor")
        log = self.create_log(training_cycle=other.pk)
        self.assertIn(f"logs/OTHER/{log.training_plan_id}/2026/03/", log.document.name)

    def test_upload_same_author_and_date_to_two_overlapping_plans(self):
        day = timezone.localdate()
        first = self.plan_for(self.period, day)
        second = self.plan_for(self.period, day - timedelta(days=1))
        schedule = second.schedule_days.create(date=day, schedule_published_at=timezone.now())
        schedule.slots.create(period="morning", kind="general")
        for plan in (first, second):
            result = self.client.post(training_upload_url(self.period.pk, day, plan_id=plan.pk), {"document": self.upload()})
            self.assertEqual(result.status_code, 302, getattr(result, "context", {}))
        logs = list(TrainingLog.objects.filter(author=self.user, training_date=day))
        self.assertEqual({log.training_plan_id for log in logs}, {first.pk, second.pk})
        self.assertEqual(len({log.document.name for log in logs}), 2)
        self.assertEqual(len({log.canonical_filename for log in logs}), 1)

    def test_membership_always_required_and_real_name_required_only_for_file(self):
        outsider = User.objects.create_user("outsider", last_name="张", first_name="三")
        form = TrainingLogForm(self.data(), {"document": self.upload()}, author=outsider)
        self.assertFalse(form.is_valid())
        self.assertIn("当前周期", str(form.errors))
        self.assertFalse(TrainingLogForm(self.data(), author=outsider).is_valid())
        self.user.first_name = self.user.last_name = ""
        self.user.save()
        form = TrainingLogForm(self.data(), {"document": self.upload()}, author=self.user,
                               plan=self.plan_for(self.period, timezone.localdate()))
        self.assertFalse(form.is_valid())
        self.assertIn("真实姓名", str(form.errors))
        form = TrainingLogForm(self.data(), author=self.user)
        self.assertFalse(form.is_valid())
        self.assertIn("document", form.errors)
        log = TrainingLog.objects.create(training_cycle=self.period, author=self.user,
                                         training_date=date(2026, 3, 2), topic="旧文字日志")
        response = self.client.get(reverse("training:log_detail", args=[log.pk]))
        self.assertContains(response, "这是一条文字日志")
        self.assertNotContains(response, "下载文件")

    def test_file_required_on_both_creation_pages_and_in_service(self):
        from core.uploads import TRAINING_LOG_UPLOAD_SPEC

        past_day = date(2026, 3, 2)
        for fixed_day in (None, (self.period, past_day)):
            form = TrainingLogForm(self.data(), author=self.user, fixed_day=fixed_day)
            self.assertFalse(form.is_valid())
            self.assertIn("document", form.errors)
            log = TrainingLog(training_cycle=self.period, author=self.user,
                              training_date=date(2026, 3, 2), topic="无文件")
            with self.assertRaisesMessage(ValidationError, "请上传日志文件"):
                save_training_log(log, [], backfill=fixed_day is not None)
        self.assertFalse(TrainingLog.objects.exists())
        for url in (self.upload_url(timezone.localdate()), self.upload_url(past_day)):
            response = self.client.get(url)
            self.assertTemplateUsed(response, "common/form.html")
            self.assertTemplateUsed(response, "components/file_upload.html")
            self.assertContains(response, "日志文件")
            self.assertContains(response, TRAINING_LOG_UPLOAD_SPEC.help_text("上传日志文件"))
            self.assertEqual(response.context["form"].fields["document"].widget.attrs["accept"], ".pdf")
            self.assertTrue(response.context["form"].fields["document"].required)

    def test_daily_and_backfill_uploads_require_pdf_extension_and_signature(self):
        self.enterContext(patch("django.utils.timezone.localdate", return_value=date(2026, 3, 3)))
        for day, backfill in ((date(2026, 3, 3), False), (date(2026, 3, 2), True)):
            upload_page = self.client.get(self.upload_url(day))
            form = BeautifulSoup(upload_page.content, "html.parser").select_one('form[enctype="multipart/form-data"]')
            url = form["action"]
            for filename, content, message in (
                ("log.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "仅支持以下格式的文件：pdf"),
                ("log.docx", b"PK\x03\x04document", "仅支持以下格式的文件：pdf"),
                ("log.pdf", b"PK\x03\x04document", "文件扩展名与实际文件类型不一致"),
            ):
                with self.subTest(day=day, filename=filename):
                    response = self.client.post(url, self.data(
                        training_date=day.isoformat(), document=SimpleUploadedFile(filename, content),
                    ))
                    self.assertContains(response, message)
                    self.assertFalse(TrainingLog.objects.filter(training_date=day).exists())
            response = self.client.post(url, self.data(training_date=day.isoformat(), document=self.upload()))
            log = TrainingLog.objects.get(training_date=day)
            self.assertRedirects(response, reverse("training:log_detail", args=[log.pk]))
            self.assertEqual(log.is_backfill, backfill)

    def test_legacy_word_log_can_edit_metadata_and_download_original(self):
        content = b"PK\x03\x04document"
        log = TrainingLog(training_cycle=self.period, author=self.user, training_date=date(2026, 3, 2))
        log.document.save("old.docx", SimpleUploadedFile("old.docx", content))
        original = log.document.name
        form = TrainingLogForm(self.data(summary="前台更新"), instance=log, author=self.user)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.save().summary, "前台更新")

        self.user.is_staff = self.user.is_superuser = True
        self.user.save()
        response = self.client.post(reverse("admin:training_traininglog_change", args=[log.pk]),
                                    self.data(author=self.user.pk, summary="后台更新"))
        self.assertRedirects(response, reverse("admin:training_traininglog_changelist"))
        log.refresh_from_db()
        self.assertEqual(log.summary, "后台更新")
        self.assertEqual(log.document.name, original)
        response = self.client.get(reverse("training:log_download", args=[log.pk]))
        self.addCleanup(response.close)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), content)

    def test_old_text_log_can_edit_without_upload(self):
        log = TrainingLog.objects.create(training_cycle=self.period, author=self.user,
                                         training_date=date(2026, 3, 2), topic="旧日志")
        form = TrainingLogForm(self.data(summary="补充说明"), instance=log, author=self.user)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        log.refresh_from_db()
        self.assertFalse(log.document)
        self.assertEqual(log.summary, "补充说明")

    def test_locked_fields_ignore_tampered_post_and_replacement(self):
        log = self.create_log()
        original = log.document.name
        other = self.cycle("OTHER")
        form = TrainingLogForm(
            self.data(training_cycle=other.pk, training_date="2026-04-01", summary="更新摘要"),
            {"document": self.upload("replacement.pdf")}, instance=log, author=self.coach,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        log.refresh_from_db()
        self.assertEqual(log.document.name, original)
        self.assertEqual(log.training_cycle, self.period)
        self.assertEqual(log.training_date, date(2026, 3, 2))
        self.assertEqual(log.author, self.user)
        self.assertEqual(log.summary, "更新摘要")

    def test_preview_download_detail_and_object_scope(self):
        log = self.create_log()
        response = self.client.get(reverse("training:log_detail", args=[log.pk]))
        self.assertTemplateUsed(response, "common/file_preview_detail.html")
        preview_url = reverse("training:log_preview", args=[log.pk])
        self.assertContains(response, f'data-pdf-url="{preview_url}"')
        self.assertContains(response, reverse("training:log_download", args=[log.pk]))
        for route in ("log_preview", "log_download"):
            response = self.client.get(reverse(f"training:{route}", args=[log.pk]))
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response["Content-Disposition"].startswith("inline;" if route == "log_preview" else "attachment;"))
            response.close()
        self.grant(self.coach, "view_traininglog")
        self.client.force_login(self.coach)
        for route in ("log_detail", "log_preview", "log_download"):
            self.assertEqual(self.client.get(reverse(f"training:{route}", args=[log.pk])).status_code, 404)

    def test_pdf_signature_mismatch_has_download_but_no_preview(self):
        log = self.create_log()
        with log.document.storage.open(log.document.name, "wb") as file:
            file.write(b"not a PDF")
        detail = self.client.get(reverse("training:log_detail", args=[log.pk]))
        self.assertNotContains(detail, "data-pdf-url")
        self.assertEqual(self.client.get(reverse("training:log_preview", args=[log.pk])).status_code, 404)
        download = self.client.get(reverse("training:log_download", args=[log.pk]))
        self.addCleanup(download.close)
        self.assertEqual(download.status_code, 200)
        self.assertTrue(download["Content-Disposition"].startswith("attachment;"))

    def test_owner_can_confirm_delete_with_view_permission_and_cleans_file(self):
        self.publish_log_plan()
        log = self.create_log()
        url = reverse("training:log_delete", args=[log.pk])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertTrue(TrainingLog.objects.filter(pk=log.pk).exists())
        name, storage = log.document.name, log.document.storage
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(url).status_code, 302)
        self.assertFalse(TrainingLog.objects.filter(pk=log.pk).exists())
        self.assertFalse(storage.exists(name))
        self.create_log()

    def test_edit_all_does_not_grant_delete_all(self):
        self.publish_log_plan()
        log = self.create_log()
        self.grant(self.coach, "view_traininglog", "delete_traininglog", "change_all_traininglog", "view_all_traininglog")
        self.client.force_login(self.coach)
        url = reverse("training:log_delete", args=[log.pk])
        self.assertEqual(self.client.post(url).status_code, 404)
        self.grant(self.coach, "delete_all_traininglog")
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(url).status_code, 302)

    def test_delete_rollback_preserves_file(self):
        log = self.create_log()
        pk, name, storage = log.pk, log.document.name, log.document.storage
        with self.assertRaises(RuntimeError), transaction.atomic():
            log.delete()
            raise RuntimeError("rollback")
        self.assertTrue(TrainingLog.objects.filter(pk=pk).exists())
        self.assertTrue(storage.exists(name))

    def test_database_unique_filename_and_storage_no_random_suffix(self):
        log = self.create_log()
        with self.assertRaises(IntegrityError), transaction.atomic():
            TrainingLog.objects.create(training_cycle=self.period, training_plan=log.training_plan, author=self.coach, training_date=date(2026, 3, 2),
                                       topic="重复", canonical_filename=log.canonical_filename)
        with self.assertRaises(ValidationError):
            log.document.storage.save(log.document.name, self.upload())
        self.assertEqual(len(list(Path(self.media.name).rglob("*.pdf"))), 1)

    def test_failed_save_cleans_new_file_and_record(self):
        form = TrainingLogForm(self.data(), {"document": self.upload()}, author=self.user,
                               fixed_day=(self.period, date(2026, 3, 2)), plan=self.plan_for(self.period, date(2026, 3, 2)))
        self.assertTrue(form.is_valid(), form.errors)
        original_save = TrainingLog.save

        def fail_file_update(instance, *args, **kwargs):
            if "document" in (kwargs.get("update_fields") or []):
                raise RuntimeError("database failure")
            return original_save(instance, *args, **kwargs)

        with patch.object(TrainingLog, "save", fail_file_update), self.assertRaises(RuntimeError):
            form.save()
        self.assertFalse(TrainingLog.objects.exists())
        self.assertEqual(list(Path(self.media.name).rglob("*.pdf")), [])

    def test_text_log_can_add_file_and_historical_file_stays_untouched(self):
        log = TrainingLog.objects.create(training_cycle=self.period, author=self.user, training_date=date(2026, 3, 2),
                                         topic="文字日志")
        form = TrainingLogForm(self.data(), {"document": self.upload()}, instance=log, author=self.user)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        legacy = TrainingLog.objects.create(training_cycle=self.period, author=self.coach, training_date=date(2026, 3, 2),
                                            topic="历史", document="logs/C1/2/old.pdf")
        form = TrainingLogForm(self.data(summary="说明"), instance=legacy, author=self.coach)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        legacy.refresh_from_db()
        self.assertEqual(legacy.document.name, "logs/C1/2/old.pdf")
        self.assertIsNone(legacy.canonical_filename)

    def test_service_rejects_duplicate_day_before_writing_file(self):
        self.create_log()
        log = TrainingLog(training_cycle=self.period, training_plan=self.plan_for(self.period, date(2026, 3, 2)),
                          author=self.user, training_date=date(2026, 3, 2),
                          topic="并发重复", document=self.upload())
        with self.assertRaisesMessage(ValidationError, DUPLICATE_LOG_MESSAGE):
            save_training_log(log, [], backfill=True)
        self.assertEqual(len(list(Path(self.media.name).rglob("*.pdf"))), 1)

    def test_http_upload_duplicate_and_delete_return_to_list(self):
        self.publish_log_plan()
        url = self.upload_url(date(2026, 3, 2))
        response = self.client.post(url, self.data(document=self.upload()))
        log = TrainingLog.objects.get(author=self.user)
        self.assertRedirects(response, reverse("training:log_detail", args=[log.pk]))
        response = self.client.post(url, self.data(document=self.upload()))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, DUPLICATE_LOG_MESSAGE)
        self.assertEqual(TrainingLog.objects.count(), 1)
        self.grant(self.user, "delete_traininglog")
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("training:log_delete", args=[log.pk]), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "上传训练日志")
        self.assertContains(response, "已删除训练日志及其附件")

    def test_orphaned_storage_collision_returns_form_error_without_new_record(self):
        plan = self.plan_for(self.period, date(2026, 3, 2))
        filename = f"logs/C1/{plan.pk}/2026/03/网络系统管理项目2026年03月02日选手日志-夏国金.pdf"
        storage = TrainingLog._meta.get_field("document").storage
        storage.save(filename, self.upload())
        url = self.upload_url(date(2026, 3, 2))
        response = self.client.post(url, self.data(document=self.upload()))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, DUPLICATE_LOG_MESSAGE)
        self.assertFalse(TrainingLog.objects.exists())
        self.assertTrue(storage.exists(filename))

    def test_optional_content_and_backfill_submission_time(self):
        log = self.create_log(topic="", summary="")
        self.assertTrue(log.is_backfill)
        submitted = log.created_at
        cell = TrainingLogTable([log]).rows[0].get_cell("created_at")
        self.assertIn("text-warning", cell)
        self.assertIn("历史补交日志的提交时间", cell)
        self.assertIn(timezone.localtime(submitted).strftime("%Y-%m-%d %H:%M"), cell)
        form = TrainingLogForm(self.data(topic="", summary="更新"), instance=log, author=self.user)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        log.refresh_from_db()
        self.assertTrue(log.is_backfill)
        self.assertEqual(log.created_at, submitted)

    def test_daily_submission_ignores_posted_date_and_backfill_flag(self):
        form = TrainingLogForm(self.data(training_date="2026-03-02", topic="", summary="", is_backfill=True),
                               {"document": self.upload()}, author=self.user,
                               plan=self.plan_for(self.period, timezone.localdate()))
        self.assertTrue(form.is_valid(), form.errors)
        log = form.save()
        self.assertEqual(log.training_date, timezone.localdate())
        self.assertFalse(log.is_backfill)
        self.assertNotIn("text-warning", TrainingLogTable([log]).rows[0].get_cell("created_at"))

    def test_cycle_edit_renders_iso_dates(self):
        from .forms import TrainingCycleForm

        self.period.end_date = date(2026, 12, 31)
        self.period.save()
        form = TrainingCycleForm(instance=self.period)
        self.assertIn(f'value="{self.period.start_date:%Y-%m-%d}"', str(form["start_date"]))
        self.assertIn('value="2026-12-31"', str(form["end_date"]))
        self.grant(self.user, "change_trainingcycle")
        response = self.client.get(reverse("training:cycle_edit", args=[self.period.pk]))
        self.assertEqual(response.context["form"].instance.pk, self.period.pk)
        self.assertContains(response, f'value="{self.period.start_date:%Y-%m-%d}"')
        self.assertContains(response, 'value="2026-12-31"')

    def test_daily_service_rejects_historical_date(self):
        log = TrainingLog(training_cycle=self.period, author=self.user,
                          training_date=timezone.localdate() - timedelta(days=1),
                          topic="", document=self.upload())
        with self.assertRaisesMessage(ValidationError, "训练日期必须为今天"):
            save_training_log(log, [])
        self.assertFalse(TrainingLog.objects.exists())
