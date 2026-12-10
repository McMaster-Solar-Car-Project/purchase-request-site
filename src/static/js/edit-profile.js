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

const form = document.querySelector("form");
form.addEventListener("submit", event => {
    let message;
    if (form.elements.name.value === "default_name") message = "User is still using default name.";
    else if (form.elements.personal_email.value === "default_email@gmail.com") message = "User is still using default personal email.";
    if (message) {
        event.preventDefault();
        event.stopPropagation();
        alert(message);
    }
});

for (const input of form.querySelectorAll('input[type="file"][data-filename-id]')) {
    input.addEventListener("change", () => updateFileName(input, input.dataset.filenameId));
}

const error = new URLSearchParams(location.search).get("error");
if (error === "default_values") {
    alert("⚠️ Default values must be changed before saving your profile.");
} else if (error === "update_failed") {
    alert("⚠️ Could not update profile. Ensure signature is a valid image and void cheque is a valid PDF.");
}
