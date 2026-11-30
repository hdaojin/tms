from django.db import migrations, models
from django.db.models import Count, Max, OuterRef, Q, Subquery


def backfill_publication(apps, schema_editor):
    plan = apps.get_model("training", "TrainingPlan")
    day = apps.get_model("training", "TrainingScheduleDay")
    alias = schema_editor.connection.alias
    published = plan.objects.using(alias).filter(
        published_at__isnull=False, schedule_published_at__isnull=False,
    )
    day.objects.using(alias).filter(training_plan_id__in=published.values("pk")).update(
        schedule_published_at=Subquery(
            published.filter(pk=OuterRef("training_plan_id")).values("schedule_published_at")[:1]
        )
    )


def restore_plan_publication(apps, schema_editor):
    plan = apps.get_model("training", "TrainingPlan")
    day = apps.get_model("training", "TrainingScheduleDay")
    alias = schema_editor.connection.alias
    groups = day.objects.using(alias).order_by().values("training_plan_id").annotate(
        days=Count("pk"),
        published_days=Count("pk", filter=Q(schedule_published_at__isnull=False)),
        published_at=Max("schedule_published_at"),
    ).filter(published_days__gt=0)
    for group in groups.iterator():
        if group["days"] != group["published_days"]:
            raise RuntimeError("已有部分发布的训练计划，不能直接回退至整份排班发布。")
        plan.objects.using(alias).filter(pk=group["training_plan_id"]).update(
            schedule_published_at=group["published_at"],
        )


class Migration(migrations.Migration):
    dependencies = [("training", "0038_dated_participation")]

    operations = [
        migrations.AddField(
            model_name="trainingscheduleday",
            name="schedule_published_at",
            field=models.DateTimeField(blank=True, null=True, verbose_name="排班发布时间"),
        ),
        migrations.RunPython(backfill_publication, restore_plan_publication),
        migrations.RemoveField(model_name="trainingplan", name="schedule_published_at"),
    ]
