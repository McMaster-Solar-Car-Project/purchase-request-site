import { DashboardAutosave } from "./dashboard/autosave.js";
import { mutation, request, saveDraft, digest, canUpload } from "./dashboard/api.js";
import { currency, errors, review } from "./dashboard/forms.js";

const $ = id => document.getElementById(id);
const editor = new DashboardAutosave();
const list = $("receipts");
let token;
const row = () => ({ id: crypto.randomUUID() });
const cardFor = id => list.querySelector(`details[data-id="${id}"]`);

editor.run(async () => {
    editor.show(await request());
});

function change(prepare, open, focus) {
    let save;
    editor.run(async () => {
        // Build the edit after any outstanding autosave has finished.
        save ??= prepare(editor.state);
        const state = await save();
        editor.show(state, open);
        return open ? cardFor(open)?.querySelector(focus || "summary") : $("add");
    });
}

function editReceipts(update, open, focus) {
    change(draft => saveDraft(draft, update(draft.receipts)), open, focus);
}

$("add").onclick = () => {
    const receipt = { id: crypto.randomUUID(), line_items: [row()] };
    editReceipts(receipts => [...receipts, receipt], receipt.id, '[data-field="vendor_name"]');
};
$("discard").onclick = () => {
    if (confirm("Discard this entire saved draft? Submitted claims will stay in your history.")) {
        change(draft => mutation(draft, "", "DELETE"));
    }
};

$("finish").onclick = () => editor.run(async () => {
    // A pending save may have completed this receipt or the entire draft.
    if ($("finish").hidden) return $("review").disabled ? $("add") : $("review");
    const card = cardFor($("finish").dataset.target);
    card.open = true;
    return errors(card, editor.state, true) || card.querySelector("summary");
});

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
    function editLineItems(update, focus) {
        editReceipts(receipts => receipts.map(p =>
            p.id === id ? { ...p, line_items: update(p.line_items) } : p), id, focus);
    }
    switch (button.dataset.action) {
        case "add-line": {
            editLineItems(items => [...items, row()], '.line-item:last-child [data-field="name"]');
            break;
        }
        case "remove-line": {
            if (!confirm("Remove this item?")) return;
            const item = button.closest(".line-item").dataset.id;
            editLineItems(items => items.filter(line => line.id !== item), '[data-action="add-line"]');
            break;
        }
        case "remove-file": {
            if (!confirm("Remove this saved file?")) return;
            const kind = button.closest(".evidence").dataset.kind;
            const focus = kind === "proof" && card.querySelector('[data-field=currency]').value === "CAD" ? "receipt" : kind;
            change(draft => mutation(draft, `/receipts/${id}/attachments/${kind}`, "DELETE"),
                id, `[data-kind="${focus}"] input`);
            break;
        }
        case "remove":
            if (confirm("Remove this receipt, its items and attached files?")) {
                editReceipts(receipts => receipts.filter(p => p.id !== id));
            }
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
    const kind = area.dataset.kind;
    let save;
    editor.run(async () => {
        canUpload(file);
        editor.status("Uploading…");
        if (!save) {
            const hash = await digest(file);
            const body = new FormData();
            body.append("file", file);
            body.append("size", file.size);
            body.append("sha256", hash);
            save = mutation(editor.state, `/receipts/${id}/attachments/${kind}`, "PUT", body);
        }
        const data = await save();
        editor.show(data, id);
        return cardFor(id).querySelector(`[data-kind="${kind}"] input`);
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
            else editor.status("Choose one file at a time.");
        }
    });
}

function showReview(enabled) {
    $("check").hidden = !enabled;
    $("editor").hidden = enabled;
    $("back").hidden = !enabled;
    $("draft-status").hidden = enabled;
    $("claim-title").textContent = enabled ? "Review claim" : "Current draft";
    document.title = $("claim-title").textContent + " | Purchase requests";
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
$("back").onclick = () => {
    if (!editor.busy && !editor.failed) showReview(false);
};
$("review-receipts").onclick = event => {
    const edit = event.target.closest("[data-receipt]");
    if (!edit || editor.busy || editor.failed) return;
    showReview(false);
    const card = cardFor(edit.dataset.receipt);
    card.open = true;
    card.querySelector('[data-field="vendor_name"]').focus();
};
$("submit").onclick = () => editor.run(async () => {
    const {id, revision} = editor.state;
    $("submit").textContent = "Submitting…";
    try {
        await request(`/${id}/submit`, "POST", { token }, revision);
        editor.busy = false;
        location.assign(`/success?draft_id=${id}`);
    } finally {
        $("submit").textContent = "Submit claim";
    }
}, "Confirm submission");
