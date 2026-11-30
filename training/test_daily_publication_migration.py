from datetime import date, datetime, timezone

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


class DailyPublicationMigrationTests(TransactionTestCase):
    def test_published_dates_inherit_legacy_timestamp_and_drafts_remain_unpublished(self):
        before = ("training", "0038_dated_participation")
        after = ("training", "0039_daily_schedule_publication")
        executor = MigrationExecutor(connection)
        executor.migrate([before])
        try:
            apps = executor.loader.project_state([before]).apps
            user = apps.get_model("auth", "User").objects.create(username="publication-migration")
            project = apps.get_model("standards", "SkillProject").objects.create(code="PUB", name="训练")
            cycle = apps.get_model("training", "TrainingCycle").objects.create(
                skill_project=project, code="PUB", name="训练周期", start_date=date(2026, 1, 1),
            )
            published = datetime(2026, 1, 1, 2, tzinfo=timezone.utc)
            plans = apps.get_model("training", "TrainingPlan").objects
            days = apps.get_model("training", "TrainingScheduleDay").objects
            day_ids = []
            for stamp in (published, None):
                plan = plans.create(
                    training_cycle=cycle, created_by=user, title="训练计划", published_at=published,
                    schedule_published_at=stamp, start_date=date(2026, 1, 1), end_date=date(2026, 1, 2),
                )
                day_ids.extend(days.create(
                    training_plan=plan, date=date(2026, 1, number), note="保留备注", revision=5,
                ).pk for number in (1, 2))

            executor = MigrationExecutor(connection)
            executor.migrate([after])
            apps = executor.loader.project_state([after]).apps
            days = apps.get_model("training", "TrainingScheduleDay").objects
            self.assertEqual(list(days.filter(pk__in=day_ids).order_by("pk").values_list(
                "schedule_published_at", "note", "revision",
            )), [(published, "保留备注", 5)] * 2 + [(None, "保留备注", 5)] * 2)
        finally:
            executor = MigrationExecutor(connection)
            executor.migrate(executor.loader.graph.leaf_nodes())
