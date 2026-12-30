import { readLegacy, clearDraft, getSubmissionStatus, notifyDraftChange, manualKey } from "./draft-storage.js";
import { request, digest, canUpload } from "./api.js";

const $ = id => document.getElementById(id);
const owner = $("claims").dataset.owner;
const supported = ["vendor_name","purchase_date","currency","discount_amount","hst_gst_amount","shipping_amount","us_additional_fees","total_cad_amount"];

function check(ok) {
    if (!ok) {
        throw Object.assign(new Error("The draft could not be verified. Your local copy has been kept."), { status: 422 });
    }
}

async function stableId(source) {
    const hex = await digest(new Blob([source]));
    return [hex.slice(0,8),hex.slice(8,12),hex.slice(12,16),hex.slice(16,20),hex.slice(20,32)].join("-");
}

async function prepare({draft, files}) {
    const manifest = { owner_id: Number(owner), id: draft.draftId, invoices: [], files: [] };
    const body = new FormData();
    const numbers = new Set();
    for (const {number, itemCount, fields} of [...draft.forms].sort((a,b) => a.number - b.number)) {
        check(Number.isInteger(number) && number > 0 && number <= Number($("claims").dataset.maxForms) && !numbers.has(number));
        numbers.add(number);
        check(Number.isInteger(itemCount) && itemCount >= 0 && itemCount <= Number($("claims").dataset.maxItems));
        check(fields && Object.values(fields).every(value => typeof value === "string"));
        const source = `${draft.draftId}/${number}`;
        const purchase = { id: await stableId(source), items: [] };
        const names = new Set();
        function take(name, fallback = "") {
            names.add(name);
            return fields[name] ?? fallback;
        }
        for (const key of supported) purchase[key] = take(`${key}_${number}`, key === "currency" ? "CAD" : "");
        for (let pos = 1; pos <= Math.max(1, itemCount); pos++) {
            const item = { id: await stableId(source + "/" + pos) };
            for (const key of ["name","usage","quantity","price"]) item[key] = take(`item_${key}_${number}_${pos}`, key === "quantity" ? "1" : "");
            purchase.items.push(item);
        }
        check(Object.keys(fields).every(name => names.has(name)));
        let used = itemCount > 1 || Object.entries(fields).some(([key,value]) =>
            key === `currency_${number}` ? value !== "CAD" :
            key.startsWith("item_quantity_") ? value !== "1" : Boolean(value));
        for (const [kind, prefix] of [["receipt","invoice_file"],["proof","proof_of_payment"]]) {
            const file = files.get(`${prefix}_${number}`);
            if (!file) continue;
            used = true;
            canUpload(file);
            const mime = { pdf:"application/pdf",jpg:"image/jpeg",jpeg:"image/jpeg",png:"image/png",gif:"image/gif" }[file.name.split(".").pop().toLowerCase()];
            const upload = file.type ? file : new File([file], file.name, { type: mime });
            manifest.files.push({ invoice_id: purchase.id, kind, size: file.size, sha256: await digest(file) });
            body.append("file", upload);
        }
        if (used) manifest.invoices.push(purchase);
    }
    check(files.size === manifest.files.length);
    body.append("manifest", JSON.stringify(manifest));
    return { body, manifest };
}

function identical(a, b) {
    if (typeof a !== "object" || a === null || !b) return a === b;
    return Object.keys(a).length === Object.keys(b).length && Object.keys(a).every(k => identical(a[k], b[k]));
}

export function legacyImport(editor) {
    async function offer() {
        const panel = $("legacy");
        const button = $("import");
        const message = $("legacy-info");
        panel.hidden = true;
        button.hidden = true;
        try {
            const pending = manualKey(owner);
            if (pending) {
                const status = await getSubmissionStatus(owner,pending);
                if (status.accepted || status.status === "succeeded") {
                    editor.busy = false;
                    location.replace("/success?submission_id=" + encodeURIComponent(pending));
                    return;
                }
                if (!["not_submitted","rejected"].includes(status.status)) {
                    panel.hidden = false;
                    message.textContent = "An earlier submission is unresolved. Check with Finance before entering those purchases again.";
                    return;
                }
            }
            const local = await readLegacy(owner);
            if (!local || (!local.draft.forms.length && !local.files.size)) return;
            const key = local.draft.draftId;
            const prior = await getSubmissionStatus(owner,key);
            if (!["rejected","not_submitted"].includes(prior.status)) {
                panel.hidden = false;
                message.textContent = prior.accepted || prior.status === "succeeded" ?
                    "This device has a submitted draft. Do not resubmit it." : "The previous submission is unresolved. Check with Finance before continuing.";
                return;
            }
            if (editor.state.id && editor.state.id !== key) {
                panel.hidden = false;
                message.textContent = "Your current draft is separate. Submit or discard it before importing. Your local copy will stay on this device.";
                return;
            }
            panel.hidden = false;
            message.textContent = `Found a local draft with ${local.files.size} attached files. Import to continue on another device.`;
            button.hidden = false;
            button.onclick = () => editor.run(async () => {
                button.disabled = true;
                try {
                    message.textContent = "Checking saved files…";
                    const { body, manifest } = await prepare(local);
                    check(manifest.invoices.length);
                    await request("/import", "POST", body);
                    const saved = await request();
                    check(saved.id === key && saved.revision === 1 && identical(saved.invoices, manifest.invoices));
                    check(saved.attachments.length === manifest.files.length);
                    for (const file of manifest.files) {
                        const doc = saved.attachments.find(d => d.invoice_id === file.invoice_id && d.kind === file.kind);
                        check(doc && file.sha256 === doc.sha256 && file.size === doc.size);
                        const response = await fetch(`/api/drafts/${key}/files/${doc.id}`, {cache:"no-store"});
                        check(response.ok && await digest(await response.blob()) === file.sha256);
                    }
                    editor.show(saved);
                    await clearDraft(owner, key, local.draft.revision);
                    const channel = typeof BroadcastChannel === "function" ? new BroadcastChannel("reimbursement-drafts") : null;
                    notifyDraftChange(channel, local.draft);
                    channel?.close();
                    panel.hidden = true;
                    $("draft-status").textContent = "Imported and verified. Saved to your account.";
                } catch (error) {
                    message.textContent = "Import incomplete. Your local copy has been kept. Retry to verify the saved version.";
                    throw error;
                } finally { button.disabled = false; }
            }, "Retry import");
        } catch {
            panel.hidden = false;
            message.textContent = "Unable to check this device for an older draft. No local files were removed.";
        }
    }
    return offer;
}
