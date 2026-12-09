(() => {
    const card = document.getElementById("employee-id-card");
    const body = card?.querySelector(".employee-id-card-body");
    if (!body) return;

    const scaleProperty = "--eid-print-body-scale";
    const sizingClass = "employee-id-card-print-sizing";
    const measuringClass = "employee-id-card-print-measuring";

    window.addEventListener("beforeprint", () => {
        card.style.removeProperty(scaleProperty);
        card.classList.add(sizingClass);
        const printHeight = card.getBoundingClientRect().height;

        card.classList.add(measuringClass);
        try {
            const cardHeight = card.getBoundingClientRect().height;
            const bodyHeight = body.getBoundingClientRect().height;
            const availableHeight = printHeight - (cardHeight - bodyHeight);
            if (![printHeight, cardHeight, bodyHeight, availableHeight].every(
                height => Number.isFinite(height) && height > 0
            ) || bodyHeight <= availableHeight) return;

            // As the body shrinks, its text can wrap onto fewer lines.
            // Find the largest fitting scale while leaving the header and QR alone.
            let fitting = availableHeight / bodyHeight;
            let tooLarge = 1;
            for (let step = 0; step < 8; step++) {
                const scale = (fitting + tooLarge) / 2;
                card.style.setProperty(scaleProperty, scale);
                if (card.getBoundingClientRect().height <= printHeight) {
                    fitting = scale;
                } else {
                    tooLarge = scale;
                }
            }
            card.style.setProperty(scaleProperty, fitting);
        } finally {
            card.classList.remove(measuringClass);
        }
    });

    window.addEventListener("afterprint", () => {
        card.classList.remove(sizingClass);
        card.style.removeProperty(scaleProperty);
    });
})();
