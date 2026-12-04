from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("employee_requests", "0007_leavetype_category_choices")]

    operations = [
        migrations.AddField(
            model_name="employeerequest",
            name="travel_destination",
            field=models.CharField(blank=True, max_length=255),
        ),
    ]
