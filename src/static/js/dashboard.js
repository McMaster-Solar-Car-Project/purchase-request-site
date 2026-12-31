import { DashboardAutosave } from "./dashboard/autosave.js";
import { mutation, request, digest, canUpload } from "./dashboard/api.js";
import { currency, errors, review } from "./dashboard/forms.js";

const $ = id => document.getElementById(id);
const editor = new DashboardAutosave();
const list = $("purchases");
let token;
const row = () => ({ id: crypto.randomUUID() });
const cardFor = id => list.querySelector(`details[data-id="${id}"]`);

editor.run(async () => {
    editor.show(await request());
});

function change(save, open, focus) {
    editor.run(async () => {
        const state = await save(editor.state);
        editor.show(state, open);
        return open ? cardFor(open)?.querySelector(focus || "summary") : $("add");
    });
}

$("add").onclick = () => {
    const purchase = { id: crypto.randomUUID(), items: [row()] };
    const body = editor.state.id ? purchase : { id: crypto.randomUUID(), invoices: [purchase] };
    const add = mutation("/invoices", "POST", body,
        saved => saved.invoices.some(p => p.id === purchase.id));
    change(add, purchase.id, '[data-field="vendor_name"]');
};
$("discard").onclick = () => {
    if (confirm("Discard this entire saved draft? Submitted claims will stay in your history.")) {
        change(mutation("", "DELETE"));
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
    const path = `/invoices/${id}`;
    const lines = saved => saved.invoices.find(p => p.id === id)?.items;
    switch (button.dataset.action) {
        case "add-line": {
            const item = row();
            const add = mutation(path + "/items", "POST", item,
                saved => lines(saved)?.some(line => line.id === item.id));
            change(add, id, '.purchase-line:last-child [data-field="name"]');
            break;
        }
        case "remove-line": {
            if (!confirm("Remove this item?")) return;
            const item = button.closest(".purchase-line").dataset.id;
            const remove = mutation(path + "/items/" + item, "DELETE", null,
                saved => lines(saved)?.every(line => line.id !== item));
            change(remove, id, '[data-action="add-line"]');
            break;
        }
        case "remove-file": {
            if (!confirm("Remove this saved file?")) return;
            const kind = button.closest(".evidence").dataset.kind;
            const focus = kind === "proof" && card.querySelector('[data-field=currency]').value === "CAD" ? "receipt" : kind;
            const remove = mutation(path + "/attachments/" + kind, "DELETE", null,
                saved => !saved.attachments.some(f => f.invoice_id === id && f.kind === kind));
            change(remove, id, `[data-kind="${focus}"] input`);
            break;
        }
        case "remove":
            if (confirm("Remove this receipt, its items and attached files?")) {
                change(mutation(path, "DELETE", null, saved => saved.invoices.every(p => p.id !== id)));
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
            save = mutation(`/invoices/${id}/attachments/${kind}`, "PUT", body, (saved, draft) =>
                saved.attachments.some(doc => doc.invoice_id === id && doc.kind === kind
                    && doc.sha256 === hash && doc.size === file.size && doc.name === file.name
                    && !draft.attachments.some(old => old.id === doc.id)));
        }
        const data = await save(editor.state);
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
$("review-purchases").onclick = event => {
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
        location.assign(`/success?submission_id=${id}`);
    } finally {
        $("submit").textContent = "Submit claim";
    }
}, "Confirm submission");
