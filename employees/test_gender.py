from django.core.exceptions import ValidationError
from django.test import TestCase

from .admin import EmployeeAdminForm
from .forms import EmployeeForm, EmployeeSelfServiceForm
from .models import Employee


class EmployeeGenderTests(TestCase):
    def test_forms_only_offer_supported_values_and_optional_blank(self):
        for form_class in (EmployeeForm, EmployeeSelfServiceForm, EmployeeAdminForm):
            with self.subTest(form=form_class):
                field = form_class().fields["gender"]
                self.assertFalse(field.required)
                self.assertEqual([value for value, _ in field.choices], ["", "male", "female"])
                for value in ("other", "prefer_not_to_say", "forged"):
                    form = form_class(data={"full_name": "Synthetic Employee", "gender": value})
                    self.assertIn("gender", form.errors)

    def test_legacy_value_survives_edit_and_requires_valid_replacement(self):
        employee = Employee.objects.create(full_name="Synthetic Employee")
        Employee.objects.filter(pk=employee.pk).update(gender="prefer_not_to_say")
        employee.refresh_from_db()
        self.assertEqual(employee.get_gender_display(), "Prefer not to say")
        for value, expected in (("", "prefer_not_to_say"), ("female", "female")):
            form = EmployeeSelfServiceForm({"full_name": "Edited Employee", "gender": value}, instance=employee)
            self.assertTrue(form.is_valid(), form.errors)
            form.save()
            employee.refresh_from_db()
            self.assertEqual(employee.gender, expected)

    def test_model_create_and_save_reject_new_legacy_values(self):
        with self.assertRaises(ValidationError):
            Employee.objects.create(full_name="Synthetic Employee", gender="other")
        employee = Employee.objects.create(full_name="Synthetic Employee", gender="male")
        employee.gender = "prefer_not_to_say"
        with self.assertRaises(ValidationError):
            employee.save(update_fields=["gender"])
        employee.refresh_from_db()
        self.assertEqual(employee.gender, "male")
