from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("employees", "0008_employee_file_cleanup")]

    operations = [
        migrations.AlterField(
            model_name="employee",
            name="gender",
            field=models.CharField(blank=True, choices=[("male", "Male"), ("female", "Female")], max_length=20),
        ),
    ]
