const selections = new WeakMap();

function fileInputs(container) {
    return Array.from(container.querySelectorAll('input[type="file"]'));
}

function totalBytes(inputs) {
    return inputs.reduce((sum, input) => sum + (input.files[0]?.size || 0), 0);
}

function fileError(input, file) {
    if (!file) return "";
    if (file.size > Number(input.form.dataset.maxFileBytes)) {
        return `${file.name} exceeds the limit of ${input.form.dataset.fileLimit} per file. Choose a smaller file.`;
    }
    if (!input.accept.split(",").some(suffix => file.name.toLowerCase().endsWith(suffix))) {
        return `${file.name} has an unsupported file type. Choose a PDF, JPG, PNG, or GIF.`;
    }
    return "";
}

function showMessage(input, message) {
    document.getElementById(`${input.id}-error`).textContent = message;
}

// Drafts can outlive a change to the configured limits.
export function validateSavedUploads(form) {
    const inputs = fileInputs(form);
    const overBudget = totalBytes(inputs) > Number(form.dataset.maxBatchBytes);
    for (const input of inputs) {
        const file = input.files[0];
        const message = fileError(input, file) || (file && overBudget
            ? `These files exceed the batch limit of ${form.dataset.batchLimit}. Choose a smaller file.`
            : "");
        if (message || input.validity.customError) {
            input.setCustomValidity(message);
            showMessage(input, message);
        }
    }
}

export function displaySelection(input) {
    const name = input.files[0]?.name;
    if (name) selections.set(input, input.files);
    else selections.delete(input);

    document.getElementById(input.dataset.filenameId).textContent = name || "No file chosen";
    const prompt = input.closest(".upload-zone").querySelector('[data-role="file-upload-text"]');
    prompt.textContent = name ? "Replace file or drag another here" : "Choose a file or drag it here";
    showMessage(input, "");
}

export function resetFileInput(input) {
    const hadFile = Boolean(input.files[0]);
    input.value = "";
    displaySelection(input);
    if (hadFile) validateSavedUploads(input.form);
}

function selectFiles(input, files) {
    const form = input.form;
    const previous = selections.get(input);
    const file = files[0];
    const otherBytes = totalBytes(fileInputs(form).filter(other => other !== input));
    let message = files.length > 1 ? "Choose one file for this field." : fileError(input, file);
    // A restored batch may need several smaller replacements to fit the new limit.
    if (!message && file && otherBytes + file.size > Number(form.dataset.maxBatchBytes)
        && (!previous || file.size >= previous[0].size)) {
        message = `Adding ${file.name} would put this batch over ${form.dataset.batchLimit}. Choose a smaller file.`;
    }

    if (message) {
        if (previous) input.files = previous;
        else input.value = "";
        showMessage(input, previous ? `${message} Kept ${previous[0].name}.` : message);
        return;
    }

    input.files = files;
    displaySelection(input);
    validateSavedUploads(form);
    document.dispatchEvent(new CustomEvent("draftchange", { detail: { immediate: true } }));
}

export function initializeUploads(container) {
    for (const input of fileInputs(container)) {
        const area = input.closest(".upload-zone");
        input.addEventListener("change", () => selectFiles(input, input.files));
        area.addEventListener("dragover", event => {
            event.preventDefault();
            area.classList.add("is-dragging");
        });
        area.addEventListener("dragleave", () => area.classList.remove("is-dragging"));
        area.addEventListener("drop", event => {
            event.preventDefault();
            area.classList.remove("is-dragging");
            if (event.dataTransfer.files.length) selectFiles(input, event.dataTransfer.files);
        });
    }
}
