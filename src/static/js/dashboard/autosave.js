import { mutation, request } from "./api.js";
import { render, refresh, values } from "./forms.js";

const $ = id => document.getElementById(id);

// Compare fields by name. DOM order differs from the server's JSON field order.
function sameValues(sent, saved) {
    if (sent === null || typeof sent !== "object") return sent === saved;
    return saved && Object.keys(sent).length === Object.keys(saved).length
        && Object.entries(sent).every(([key, value]) => sameValues(value, saved[key]));
}

export class DashboardAutosave {
    dirty = new Set();
    state = null;
    saving = null;
    pending = null;
    busy = false;
    failed = false;

    constructor() {
        $("purchases").addEventListener("input", event => {
            if (!event.target.dataset.field) return;
            this.dirty.add(event.target.closest("details"));
            $("review").disabled = true;
            this.status("Saving…");
            clearTimeout(this.timer);
            this.timer = setTimeout(() => this.autosave(), 320);
        });
        window.addEventListener("beforeunload", event => {
            if (this.dirty.size || this.pending || this.saving || this.busy || this.failed) {
                event.preventDefault();
                event.returnValue = true;
            }
        });
        window.addEventListener("pageshow", event => {
            if (event.persisted) location.reload();
        });
        document.addEventListener("visibilitychange", () => {
            if (document.hidden) this.autosave();
        });
        for (const link of document.querySelectorAll('.site-header a, .claim-owner a')) {
            link.addEventListener("click", event => {
                if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                this.run(async () => {
                    this.busy = false;
                    location.assign(link.href);
                });
            });
        }
        document.querySelector('form[action="/logout"]').addEventListener("submit", event => {
            event.preventDefault();
            if (this.failed || this.busy) return;
            this.run(async () => {
                this.busy = false;
                event.target.submit();
            });
        });
    }

    status(text, saved = false) {
        $("draft-status").textContent = text;
        $("draft-status").classList.toggle("saved", saved);
    }

    show(state, open) {
        this.state = state;
        render(state, open);
        this.status(state.id ? "Saved to your account" : "Autosave on", Boolean(state.id));
    }

    async drain() {
        while (this.pending || this.dirty.size) {
            if (!this.pending) {
                const card = this.dirty.values().next().value;
                this.dirty.delete(card);
                const purchase = values(card);
                const save = mutation(`/invoices/${purchase.id}`, "PUT", purchase, (saved, draft) =>
                    sameValues(draft.invoices.map(p => p.id === purchase.id ? purchase : p), saved.invoices)
                    && sameValues(draft.attachments, saved.attachments));
                // Typing during a save queues a separate edit behind this one.
                this.pending = { card, save };
            }
            try {
                this.state = await this.pending.save(this.state);
                this.pending = null;
            } catch (error) {
                if ([400, 422].includes(error.status)) {
                    this.dirty.add(this.pending.card);
                    this.pending = null;
                }
                this.error = error;
                throw error;
            }
        }
        refresh(this.state);
        this.status("Saved to your account", true);
    }

    async flush() {
        clearTimeout(this.timer);
        while (this.saving || this.pending || this.dirty.size) {
            this.saving ??= this.drain().finally(() => { this.saving = null; });
            await this.saving;
        }
    }

    async autosave() {
        if (this.failed || this.busy) return;
        try {
            await this.flush();
        } catch {
            // If an action is waiting for this save, run() owns its retry.
            if (!this.busy) this.recover();
        }
    }

    async run(action, retryLabel = "Retry") {
        if (this.busy || this.failed) return;
        this.busy = true;
        $("editor").inert = true;
        $("check").inert = true;
        let focusTarget;
        try {
            await this.flush();
            focusTarget = await action();
        } catch (error) {
            this.error = error;
            this.recover(action, retryLabel);
        } finally {
            this.busy = false;
            $("editor").inert = this.failed && $("latest").hidden;
            $("check").inert = this.failed;
            // Restore keyboard focus before the next key event can arrive.
            if (!this.failed) focusTarget?.focus();
        }
    }

    unlock() {
        this.failed = false;
        $("editor").inert = false;
        $("check").inert = false;
        $("recovery").hidden = true;
    }

    recover(action, retryLabel = "Retry save") {
        if (this.failed) return;
        clearTimeout(this.timer);
        this.failed = true;
        $("editor").inert = true;
        $("check").inert = true;
        this.status("Save not confirmed");
        const error = this.error;
        $("failure").textContent = error.status ? error.message : "Connection interrupted. Keep this tab open and retry to confirm your changes.";
        $("recovery").hidden = false;
        $("failure").focus();
        $("sign-in").hidden = error.status !== 401;
        $("latest").hidden = true;
        const retry = $("retry");
        retry.hidden = false;
        retry.textContent = retryLabel;
        retry.onclick = async () => {
            if (error.status === 401) {
                try { await request(); } catch (again) { $("failure").textContent = again.message; return; }
            }
            this.unlock();
            await this.run(action || (async () => {}), retryLabel);
        };
        if (error.status === 422 || error.status === 400) {
            retry.textContent = "Continue editing";
            retry.onclick = () => {
                this.unlock();
                $("back").click();
                this.status(this.dirty.size ? "Unsaved changes" : "Previous version kept");
            };
        } else if ([409, 404].includes(error.status) && this.state) {
            retry.hidden = true;
            const edited = this.pending || this.dirty.size;
            $("failure").textContent = edited
                ? "This draft changed. Copy any unsaved text before loading the saved version."
                : "The draft or profile changed. Load the saved version and check your receipts before continuing.";
            $("editor").inert = false;
            for (const input of $("editor").querySelectorAll("input, textarea")) input.readOnly = true;
            for (const control of $("editor").querySelectorAll("button, select, input[type=file]")) control.disabled = true;
            $("latest").hidden = false;
            $("latest").onclick = () => {
                if (edited && !confirm("Discard your unsaved edits and load the saved version?")) return;
                this.pending = null;
                this.dirty.clear();
                this.failed = false;
                location.reload();
            };
        }
    }
}
