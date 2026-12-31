const owner = document.querySelector("#claims").dataset.owner;
let csrf;

export async function request(path = "/current", method = "GET", body, revision) {
    const headers = { Accept: "application/json" };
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

// Keep one operation across retries, including its original IDs and file bytes.
// Only the immediate successor can confirm it. Never rebase onto another edit.
export function mutation(path, method, body, matches) {
    let attempted = false;
    return async draft => {
        const confirmed = async () => {
            const saved = await request();
            if (saved.id === draft.id && saved.revision === draft.revision) return null;
            if (!draft.id && saved.id === body.id && saved.revision === 1) return saved;
            if (path === "" && method === "DELETE" && !saved.id) return saved;
            if (path && draft.id && saved.id === draft.id && saved.revision === draft.revision + 1
                && matches(saved, draft)) return saved;
            throw Object.assign(new Error("This draft changed."), { status: 409 });
        };
        const retry = attempted;
        if (retry) {
            const saved = await confirmed();
            if (saved) return saved;
        }
        attempted = true;
        try {
            return await request(draft.id ? `/${draft.id}${path}` : "", method, body, draft.revision);
        } catch (error) {
            // The first request could have committed between the GET and retry.
            if (retry && error.status === 409) {
                const saved = await confirmed();
                if (saved) return saved;
            }
            throw error;
        }
    };
}

export async function digest(file) {
    const bytes = await crypto.subtle.digest("SHA-256", await file.arrayBuffer());
    return Array.from(new Uint8Array(bytes), n => n.toString(16).padStart(2, "0")).join("");
}

export function canUpload(file) {
    const limit = Number(document.querySelector("#claims").dataset.maxFileBytes);
    if (!file.size || file.size > limit) throw Object.assign(new Error("Choose a nonempty file within the displayed size limit."), { status: 422 });
}
