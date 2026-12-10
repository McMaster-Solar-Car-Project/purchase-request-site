import { initializeDashboardUi } from "./dashboard/form-ui.js";
import { validateSubmission } from "./dashboard/validation.js";
import { DashboardAutosave } from "./dashboard/autosave.js";

const form = document.querySelector('form[action="/submit-all-requests"]');
const maxForms = Number(form.dataset.maxForms);
const minimumTotalCents = BigInt(form.dataset.minimumTotalCents);
const autosave = new DashboardAutosave(form, maxForms);

initializeDashboardUi(form, Number(form.dataset.maxItems));
form.addEventListener("submit", async event => {
    event.preventDefault();
    if (autosave.suspended || !validateSubmission(maxForms, minimumTotalCents)) return;
    const draftId = await autosave.prepareSubmission();
    if (!draftId) return;
    document.getElementById("draft-id").value = draftId;
    document.getElementById("submit-all-btn").textContent = "Submitting… (This may take a few minutes)";
    form.submit();
});
await autosave.initialize();
autosave.bindEvents();
