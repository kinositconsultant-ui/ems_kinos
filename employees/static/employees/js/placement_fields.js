(function () {
    "use strict";

    var office = document.getElementById("id_office");
    var department = document.getElementById("id_department");
    var position = document.getElementById("id_position");
    if (!office || !department || !position) { return; }

    var matchesOffice = function (option) {
        return option.dataset.officeId === office.value;
    };
    var matchesDepartment = function (option) {
        return (option.dataset.departmentId || "") === department.value;
    };

    var refresh = function (clearInvalid) {
        Array.prototype.forEach.call(department.options, function (option) {
            if (!option.value) { return; }
            var matches = matchesOffice(option);
            if (clearInvalid && option.selected && !matches) { department.value = ""; }
            option.hidden = !matches && !option.selected;
        });

        Array.prototype.forEach.call(position.options, function (option) {
            if (!option.value) { return; }
            var matches = matchesOffice(option) && matchesDepartment(option);
            if (clearInvalid && option.selected && !matches) { position.value = ""; }
            option.hidden = !matches && !option.selected;
        });
    };

    office.addEventListener("change", function () { refresh(true); });
    department.addEventListener("change", function () { refresh(true); });
    refresh(false);
})();
