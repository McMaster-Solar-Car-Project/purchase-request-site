const owner = document.querySelector("#claims").dataset.owner;
let csrf;

export async function request(path = "/current", method = "GET", body, revision, operationId) {
    const headers = { Accept: "application/json" };
    if (operationId) headers["Idempotency-Key"] = operationId;
    if (csrf) headers["X-CSRF-Token"] = csrf;
    if (revision !== undefined) headers["If-Match"] = `"${revision}"`;
    if (body && !(body instanceof FormData)) {
        headers["Content-Type"] = "application/json";
        body = JSON.stringify(body);
    }
    const response = await fetch("/api/drafts" + path, {
        method, headers, body, cache: "no-store", signal: AbortSignal.timeout(120000),
    });
    const result = await response.json().catch(() => null);
    if ([401,403].includes(response.status) || response.redirected) {
        throw Object.assign(new Error("Your session ended. Sign in to the same account in another tab, then retry here."), { status: 401 });
    }
    if (!response.ok || !result) {
        throw Object.assign(new Error(result?.detail || "Could not confirm the save. Keep this tab open and retry."), { status: response.status });
    }
    if (path === "/current") {
        if (String(result.owner) !== owner) throw Object.assign(new Error("The account changed. Sign in to the original account before retrying."), { status: 401 });
        csrf = result.csrf;
    }
    return result;
}

// Capture the revision and payload once, even if the member keeps typing.
export function mutation(draft, path, method, body) {
    const id = draft.id ?? crypto.randomUUID();
    const operationId = crypto.randomUUID();
    let attempted = false;
    return async () => {
        if (attempted && (path || method === "PUT")) {
            // Confirm a committed save without retransmitting the file or form.
            const saved = await request();
            if (saved.id === id && saved.revision === draft.revision + 1
                && saved.last_operation_id === operationId) return saved;
            if (saved.id !== draft.id || saved.revision !== draft.revision) {
                throw Object.assign(new Error("This draft changed."), { status: 409 });
            }
        }
        attempted = true;
        return request(`/${id}${path}`, method, body, draft.revision, operationId);
    };
}

export function saveDraft(draft, invoices) {
    return mutation(draft, "", "PUT", { invoices });
}

export async function digest(file) {
    const bytes = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
    return Array.from(new Uint8Array(bytes), n => n.toString(16).padStart(2, "0")).join("");
}

export function canUpload(file) {
    const limit = Number(document.querySelector("#claims").dataset.maxFileBytes);
    if (!file.size || file.size > limit) throw Object.assign(new Error("Choose a nonempty file within the displayed size limit."), { status: 422 });
}
