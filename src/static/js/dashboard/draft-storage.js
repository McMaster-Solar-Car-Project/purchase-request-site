const DATABASE = "purchase-request-drafts";
const VERSION = 1;
const STORAGE_TIMEOUT_MS = 15000;
let connection;

export class DraftConflict extends Error {
    constructor() {
        super("This draft changed in another tab. Reload to continue.");
    }
}
export class DraftIncompatible extends Error {}

export const newDraftId = () => crypto.randomUUID();

// Older versions kept a submission key here if IndexedDB was unavailable.
export function manualKey(ownerId) {
    try { return localStorage.getItem(`manual-submission-${ownerId}`); }
    catch { return null; }
}

export function forgetManualKey(ownerId, key) {
    if (manualKey(ownerId) === key) localStorage.removeItem(`manual-submission-${ownerId}`);
}

function openDatabase() {
    if (connection) return connection;
    connection = new Promise((resolve, reject) => {
        const request = indexedDB.open(DATABASE, VERSION);
        let blocked = false;
        const timeout = setTimeout(() => {
            blocked = true;
            reject(new Error("Draft storage did not respond"));
        }, STORAGE_TIMEOUT_MS);
        request.onupgradeneeded = () => {
            if (blocked) { request.transaction.abort(); return; }
            const db = request.result;
            db.createObjectStore("drafts", { keyPath: "ownerId" });
            const files = db.createObjectStore("attachments", { keyPath: ["ownerId", "draftId", "name"] });
            files.createIndex("draft", ["ownerId", "draftId"]);
        };
        request.onerror = () => {
            clearTimeout(timeout);
            reject(request.error);
        };
        request.onblocked = () => {
            clearTimeout(timeout);
            blocked = true;
            reject(new Error("Close other tabs to enable autosave"));
        };
        request.onsuccess = () => {
            clearTimeout(timeout);
            const db = request.result;
            if (blocked) { db.close(); return; }
            db.onversionchange = () => {
                db.close();
                connection = undefined;
            };
            resolve(db);
        };
    }).catch(error => {
        connection = undefined;
        throw error;
    });
    return connection;
}

// Read and compare the revision in the same transaction as any writes.
async function withDraft(ownerId, mode, work) {
    const db = await openDatabase();
    return new Promise((resolve, reject) => {
        const tx = db.transaction(["drafts", "attachments"], mode);
        let result;
        let failure;
        const timeout = setTimeout(() => {
            failure = new Error("Draft storage did not respond");
            // Abort queued writes before allowing manual entry. A late result
            // must never restore old fields over what the user has just typed.
            try { tx.abort(); } catch { /* The transaction already finished. */ }
            reject(failure);
        }, STORAGE_TIMEOUT_MS);
        tx.oncomplete = () => { clearTimeout(timeout); resolve(result); };
        tx.onabort = () => {
            clearTimeout(timeout);
            reject(failure || tx.error || new Error("Draft save interrupted"));
        };
        const drafts = tx.objectStore("drafts");
        const request = drafts.get(ownerId);
        request.onsuccess = () => {
            try {
                result = work(request.result, drafts, tx.objectStore("attachments"));
            } catch (error) {
                failure = error;
                tx.abort();
            }
        };
    });
}

function assertCompatible(draft) {
    if (draft && (draft.schemaVersion !== VERSION || !Array.isArray(draft.forms) ||
        typeof draft.ownerId !== "string" || typeof draft.draftId !== "string" ||
        !Number.isSafeInteger(draft.revision) || draft.revision < 0 ||
        !["active", "submitting", "cleared"].includes(draft.state))) {
        throw new DraftIncompatible("This saved draft cannot be opened by this version of the site");
    }
}

// Read a consistent local snapshot without creating an empty draft.
export function readLegacy(ownerId) {
    return withDraft(ownerId, "readonly", (draft, _, attachments) => {
        assertCompatible(draft);
        if (!draft || draft.ownerId !== ownerId || draft.state === "cleared") return null;
        const files = new Map();
        const request = attachments.index("draft").getAll([ownerId, draft.draftId]);
        request.onsuccess = () => {
            for (const { name, file } of request.result) files.set(name, file);
        };
        return { draft, files };
    });
}

// Keep a cleared record so a queued save in another tab cannot revive the draft.
export function clearDraft(ownerId, draftId, expectedRevision) {
    return withDraft(ownerId, "readwrite", (current, drafts, attachments) => {
        assertCompatible(current);
        if (!current || current.draftId !== draftId || current.state === "cleared" ||
            current.revision !== expectedRevision) throw new DraftConflict();
        drafts.put({ ...current, revision: current.revision + 1, state: "cleared", forms: [], updatedAt: Date.now() });
        const request = attachments.index("draft").openCursor([ownerId, draftId]);
        request.onsuccess = () => {
            const cursor = request.result;
            if (cursor) {
                cursor.delete();
                cursor.continue();
            }
        };
        return true;
    });
}

export async function getSubmissionStatus(ownerId, draftId) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 15000);
    const unavailable = "Could not check submission status. Your draft has been kept. Reload to try again.";
    let response;
    let result;
    try {
        response = await fetch(`/draft-submissions/${encodeURIComponent(draftId)}`, {
            cache: "no-store", headers: { Accept: "application/json" }, signal: controller.signal,
        });
        if (response.ok) result = await response.json();
    } catch {
        throw new Error(unavailable);
    } finally {
        clearTimeout(timeout);
    }
    if (response.status === 401) throw new Error("Please log in again to check your saved draft.");
    if (!response.ok || !result) throw new Error(unavailable);
    if (String(result.user_id) !== ownerId) throw new Error("The signed-in account changed. Reload before continuing.");
    if (!["not_submitted", "processing", "succeeded", "rejected", "needs_review", "received", "delivering", "delivered"].includes(result.status)) throw new Error("Unknown submission status. Your draft has been kept.");
    return result;
}

export function notifyDraftChange(channel, draft) {
    channel?.postMessage({ ownerId: draft.ownerId, draftId: draft.draftId, revision: draft.revision });
}
