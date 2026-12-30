import { request } from "./api.js";
import { render, refresh, values } from "./forms.js";

const $ = id => document.getElementById(id);
const status = text => { $("draft-status").textContent = text; };
const copy = value => structuredClone(value);

export class DashboardAutosave {
    dirty = new Set();
    state = null;
    saving = null;
    busy = false;
    failed = false;

    constructor() {
        $("purchases").addEventListener("input", event => {
            if (!event.target.dataset.field) return;
            this.dirty.add(event.target.closest("details"));
            $("review").disabled = true;
            status("Saving…");
            clearTimeout(this.timer);
            this.timer = setTimeout(() => this.flush().catch(() => this.recover()), 320);
        });
        window.addEventListener("beforeunload", event => {
            if (this.dirty.size || this.saving || this.busy || this.failed) {
                event.preventDefault();
                event.returnValue = true;
            }
        });
        window.addEventListener("pageshow", event => {
            if (event.persisted) location.reload();
        });
        document.addEventListener("visibilitychange", () => {
            if (document.hidden && !this.failed && !this.busy) this.flush().catch(() => this.recover());
        });
        for (const link of document.querySelectorAll('.page-header a, .claim-owner a')) {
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

    show(state, open) {
        this.state = state;
        render(state, open);
        status(state.id ? "Saved to your account" : "Changes save to your account");
    }

    async drain() {
        while (this.dirty.size) {
            const card = this.dirty.values().next().value;
            this.dirty.delete(card);
            try {
                const purchase = values(card);
                const draft = this.state;
                this.state = await request(`/${draft.id}/invoices/${purchase.id}`, "PUT", purchase, draft.revision);
            } catch (error) {
                this.dirty.add(card);
                this.error = error;
                throw error;
            }
        }
        refresh(this.state);
        status("Saved to your account");
    }

    async flush() {
        clearTimeout(this.timer);
        while (this.saving || this.dirty.size) {
            this.saving ??= this.drain().finally(() => { this.saving = null; });
            await this.saving;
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
            $("editor").inert = this.failed;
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

    async recover(action, retryLabel = "Retry save") {
        if (this.failed) return;
        this.failed = true;
        $("editor").inert = true;
        $("check").inert = true;
        status("Save not confirmed");
        const error = this.error;
        $("failure").textContent = error.status ? error.message : "Connection interrupted. Keep this tab open and retry to confirm your changes.";
        $("recovery").hidden = false;
        $("differences").replaceChildren();
        $("failure").focus();
        $("sign-in").hidden = error.status !== 401;
        $("latest").hidden = $("apply-edits").hidden = true;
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
                status(this.dirty.size ? "Unsaved changes" : "Previous version kept");
            };
        } else if ([409,404].includes(error.status) && this.state) {
            try {
                const latest = await request();
                this.conflict(latest);
                if (!this.dirty.size && retryLabel === "Retry upload") {
                    $("failure").textContent = "The draft changed during upload. Load the saved version and check the file before choosing it again.";
                }
            } catch (again) {
                $("failure").textContent = again.message;
                $("sign-in").hidden = again.status !== 401;
            }
        }
    }

    conflict(latest) {
        const merged = copy(latest);
        const changes = [];
        let applicable = latest.id === this.state.id && this.dirty.size > 0;
        for (const card of this.dirty) {
            const mine = values(card);
            const base = this.state.invoices.find(p => p.id === mine.id);
            const saved = merged.invoices.find(p => p.id === mine.id);
            if (!saved) { applicable = false; break; }
            function overlay(original, edited, target) {
                for (const [key, value] of Object.entries(edited)) {
                    if (key === "id" || key === "items" || original[key] === value) continue;
                    if (!target) { applicable = false; continue; }
                    const difference = document.createElement("p");
                    difference.textContent = `${key.replaceAll("_", " ")} · Saved “${target[key]}” · Yours “${value}”`;
                    $("differences").append(difference);
                    target[key] = value;
                }
            }
            overlay(base, mine, saved);
            for (const item of mine.items) overlay(base.items.find(row => row.id === item.id), item, saved.items.find(row => row.id === item.id));
            changes.push(saved);
        }
        $("retry").hidden = true;
        $("latest").hidden = false;
        $("latest").onclick = () => {
            if (this.dirty.size && !confirm("Discard your unsaved edits and use the saved version?")) return;
            this.dirty.clear();
            this.unlock();
            this.show(latest);
            $("back").click();
        };
        $("apply-edits").hidden = !applicable;
        $("apply-edits").onclick = () => {
            this.show(merged, changes[0].id);
            this.state = latest;
            this.dirty = new Set(changes.map(p => document.querySelector(`details[data-id="${p.id}"]`)));
            this.unlock();
            this.run(async () => {});
        };
    }
}
