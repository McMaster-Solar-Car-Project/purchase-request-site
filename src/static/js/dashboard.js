import { DashboardAutosave } from "./dashboard/autosave.js";
import { request, digest, canUpload } from "./dashboard/api.js";
import { currency, errors, review } from "./dashboard/forms.js";
import { legacyImport } from "./dashboard/import.js";
import { newDraftId } from "./dashboard/draft-storage.js";

const $ = id => document.getElementById(id);
const editor = new DashboardAutosave();
const list = $("purchases");
let token;
const row = () => ({ id: newDraftId() });
const cardFor = id => list.querySelector(`details[data-id="${id}"]`);
const imports = legacyImport(editor);

editor.run(async () => {
    editor.show(await request());
    await imports();
});

function change(path, method, body, open, focus) {
    editor.run(async () => {
        const {id, revision} = editor.state;
        const state = await request(id ? `/${id}${path}` : "", method, body, revision);
        editor.show(state, open);
        if (state.id !== id) await imports();
        return open ? cardFor(open)?.querySelector(focus || "summary") : $("add");
    });
}

$("add").onclick = () => {
    const purchase = { id: newDraftId(), items: [row()] };
    change("/invoices", "POST", editor.state.id ? purchase : { id: newDraftId(), invoices: [purchase] }, purchase.id, '[data-field="vendor_name"]');
};
$("discard").onclick = () => {
    if (confirm("Discard this entire saved draft on all devices? Submitted claims will stay in your history.")) change("", "DELETE");
};

list.addEventListener("focusout", event => {
    // Render messages on save or Done. Inserting them during pointer-down
    // can move the tapped control before the browser dispatches the click.
    if (event.target.dataset.field) event.target.dataset.touched = "true";
});
list.addEventListener("click", event => {
    const button = event.target.closest("[data-action]");
    if (!button) return;
    const card = button.closest("details");
    const id = card.dataset.id;
    const path = `/invoices/${id}`;
    switch (button.dataset.action) {
        case "add-line":
            change(path + "/items", "POST", row(), id, '.purchase-line:last-child [data-field="name"]');
            break;
        case "remove-line":
            if (confirm("Remove this item?")) change(path + "/items/" + button.closest(".purchase-line").dataset.id, "DELETE", null, id);
            break;
        case "remove-file":
            if (confirm("Remove this saved file?")) change(path + "/attachments/" + button.closest(".evidence").dataset.kind, "DELETE", null, id);
            break;
        case "remove":
            if (confirm("Remove this receipt, its items and attached files?")) change(path, "DELETE");
            break;
        case "done":
            editor.run(async () => {
                const first = errors(card, editor.state, true);
                if (!first) card.open = false;
                // On touch screens the native tap can finish moving focus
                // after this click handler. Focus the error on the next frame.
                requestAnimationFrame(() => (first || card.querySelector("summary")).focus());
            });
            break;
    }
});

function upload(area, file) {
    const id = area.closest("details").dataset.id;
    editor.run(async () => {
        canUpload(file);
        $("draft-status").textContent = "Uploading…";
        const body = new FormData();
        body.append("file", file);
        body.append("size", file.size);
        body.append("sha256", await digest(file));
        const draft = editor.state;
        const data = await request(`/${draft.id}/invoices/${id}/attachments/${area.dataset.kind}`, "PUT", body, draft.revision);
        editor.show(data, id);
        return cardFor(id).querySelector(`[data-kind="${area.dataset.kind}"] input`);
    }, "Retry upload");
}

list.addEventListener("change", event => {
    const field = event.target;
    if (field.dataset.field === "currency") currency(field.closest("details"));
    if (field.type === "file" && field.files.length) {
        const file = field.files[0];
        field.value = "";
        upload(field.closest(".evidence"), file);
    }
});
for (const name of ["dragover","dragleave","drop"]) {
    list.addEventListener(name, event => {
        const area = event.target.closest(".evidence");
        if (!area) return;
        event.preventDefault();
        area.querySelector("label").classList.toggle("drag", name === "dragover");
        if (name === "drop") {
            if (event.dataTransfer.files.length === 1) upload(area, event.dataTransfer.files[0]);
            else $("draft-status").textContent = "Choose one file at a time.";
        }
    });
}

function showReview(enabled) {
    $("check").hidden = !enabled;
    $("editor").hidden = enabled;
    $("claim-title").textContent = enabled ? "Review claim" : "Current draft";
    $("claim-title").focus();
    window.scrollTo(0, 0);
}

$("review").onclick = () => editor.run(async () => {
    const draft = editor.state;
    const saved = await request(`/${draft.id}/review`, "POST", null, draft.revision);
    token = saved.token;
    review(saved);
    showReview(true);
});
$("back").onclick = () => showReview(false);
$("submit").onclick = () => editor.run(async () => {
    const {id, revision} = editor.state;
    $("submit").textContent = "Submitting…";
    try {
        await request(`/${id}/submit`, "POST", { token }, revision);
        editor.busy = false;
        location.assign(`/success?submission_id=${id}`);
    } finally {
        $("submit").textContent = "Submit claim";
    }
}, "Confirm submission");
