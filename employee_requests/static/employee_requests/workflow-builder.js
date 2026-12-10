(() => {
    const steps = document.getElementById("workflow-steps");
    if (!steps) return;

    const total = document.getElementById("id_steps-TOTAL_FORMS");
    const add = document.getElementById("workflow-add");
    const announcement = document.getElementById("workflow-order-status");
    const roles = JSON.parse(document.getElementById("workflow-roles").textContent);
    const activeSteps = () => Array.from(steps.children).filter(row => !row.hidden);

    function showScope(row) {
        const role = roles[row.querySelector('[name$="-reviewer_group"]').value];
        const scope = row.querySelector("[data-role-scope]");
        const settings = row.querySelector("[data-role-settings]");
        scope.textContent = role
            ? role.scope || "This role needs a department or branch workflow access profile."
            : "Select a responsible role to see its routing scope.";
        scope.classList.toggle("text-danger", Boolean(role && !role.scope));
        if (settings) {
            settings.hidden = !role || Boolean(role.scope);
            if (role && role.settings) settings.href = role.settings;
        }
    }

    function updateOrder() {
        const rows = activeSteps();
        rows.forEach((row, index) => {
            row.querySelector("legend").textContent = "Step " + (index + 1);
            row.querySelector('[name$="-ORDER"]').value = index + 1;
            row.querySelector('[data-move="-1"]').disabled = index === 0;
            row.querySelector('[data-move="1"]').disabled = index === rows.length - 1;
        });
    }

    function initialize(row) {
        row.querySelector("[data-fallback-order]").hidden = true;
        row.hidden = row.querySelector('[name$="-DELETE"]').checked;
        showScope(row);
    }

    Array.from(steps.children).forEach(initialize);
    updateOrder();
    steps.addEventListener("change", event => {
        if (event.target.name.endsWith("-reviewer_group")) showScope(event.target.closest("[data-step]"));
    });
    add.addEventListener("click", () => {
        if (activeSteps().length >= 30 || Number(total.value) >= 1000) {
            announcement.textContent = "Save the draft before adding more steps. A workflow supports up to 30 steps.";
            return;
        }
        const template = document.getElementById("workflow-step-template");
        steps.insertAdjacentHTML("beforeend", template.innerHTML.replaceAll("__prefix__", total.value));
        total.value = Number(total.value) + 1;
        initialize(steps.lastElementChild);
        updateOrder();
        steps.lastElementChild.querySelector("select").focus();
        announcement.textContent = "Step added.";
    });
    steps.addEventListener("click", event => {
        const button = event.target.closest("[data-move], [data-remove]");
        if (!button) return;
        const row = button.closest("[data-step]");
        if (button.hasAttribute("data-remove")) {
            row.querySelector('[name$="-DELETE"]').checked = true;
            row.hidden = true;
            updateOrder();
            add.focus();
            announcement.textContent = "Step removed.";
            return;
        }
        const visible = activeSteps();
        const direction = Number(button.dataset.move);
        const neighbor = visible[visible.indexOf(row) + direction];
        if (!neighbor) return;
        if (direction < 0) steps.insertBefore(row, neighbor);
        else steps.insertBefore(neighbor, row);
        updateOrder();
        (button.disabled ? row.querySelector('[data-move="' + -direction + '"]') : button).focus();
        announcement.textContent = "Moved to " + row.querySelector("legend").textContent.toLowerCase() + ".";
    });
})();
