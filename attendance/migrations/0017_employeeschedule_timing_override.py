from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("attendance", "0016_business_trip_attendance_attribution")]

    operations = [
        migrations.AddField(
            model_name="shift",
            name="deactivated_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AlterModelOptions(
            name="employeeschedule",
            options={
                "ordering": ["work_date", "scheduled_start_at"],
                "permissions": [("correct_schedule_timing", "Can correct saved employee schedule timing")],
            },
        ),
        migrations.AddField(
            model_name="employeeschedule",
            name="timing_override",
            field=models.BooleanField(
                default=None, editable=False, null=True,
                help_text="Whether this schedule's timing was explicitly set independently of its Shift.",
            ),
        ),
    ]
