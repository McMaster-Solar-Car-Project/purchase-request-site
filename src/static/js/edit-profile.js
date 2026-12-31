function updateFileName(input, displayId) {
    const display = document.getElementById(displayId);
    if (!display) return;
    const file = input.files[0];
    const error = file && file.size > Number(input.dataset.maxBytes)
        ? `${file.name} exceeds the limit of ${input.dataset.limit}. Choose a smaller file.`
        : "";
    input.setCustomValidity(error);
    display.classList.toggle("upload-error", Boolean(error));
    display.textContent = error || file?.name || "";
}

const form = document.getElementById("profile-form");
function warnBeforeLeaving(event) {
    event.preventDefault();
    event.returnValue = true;
}
form.addEventListener("input", () => window.addEventListener("beforeunload", warnBeforeLeaving));
form.addEventListener("submit", event => {
    let message;
    if (form.elements.name.value === "default_name") message = "Enter your name.";
    else if (form.elements.etransfer_email.value === "default_email@gmail.com") message = "Enter your e-transfer email.";
    if (message) {
        event.preventDefault();
        event.stopPropagation();
        alert(message);
    } else {
        window.removeEventListener("beforeunload", warnBeforeLeaving);
    }
});

for (const input of form.querySelectorAll('input[type="file"][data-filename-id]')) {
    input.addEventListener("change", () => updateFileName(input, input.dataset.filenameId));
}
