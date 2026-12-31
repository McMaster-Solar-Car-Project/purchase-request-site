const root = document.getElementById("claims");
const list = document.getElementById("receipts");
const template = name => document.getElementById(name + "-template").content.firstElementChild.cloneNode(true);
const write = (parent, selector, value) => { parent.querySelector(selector).textContent = value; };

export function currency(card) {
    const code = card.querySelector('[data-field="currency"]').value;
    for (const section of card.querySelectorAll("[data-currency]")) {
        section.hidden = section.dataset.currency !== code;
    }
    const proof = card.querySelector('[data-kind="proof"]');
    const retained = code === "CAD" && !proof.querySelector(".saved-file").hidden;
    if (retained) proof.hidden = false;
    proof.querySelector("label").hidden = retained;
    proof.querySelector(".unused-proof").hidden = !retained;
}

function fieldKey(input) {
    const row = input.closest(".line-item");
    return row ? row.dataset.id + "." + input.dataset.field : input.dataset.field || input.closest(".evidence").dataset.kind;
}

export function render(state, open) {
    const expanded = new Set([...list.querySelectorAll("details[open]")].map(card => card.dataset.id));
    const touched = new Set([...list.querySelectorAll("[data-touched]")].map(input => input.id));
    list.replaceChildren();
    state.receipts.forEach((receipt, i) => {
        const card = template("receipt");
        card.dataset.id = receipt.id;
        card.open = receipt.id === open || expanded.has(receipt.id);
        write(card, ".ordinal", String(i + 1).padStart(2, "0"));
        for (const item of receipt.line_items) {
            const line = template("line");
            line.dataset.id = item.id;
            card.querySelector(".lines").append(line);
        }
        for (const input of card.querySelectorAll("input,select")) {
            const key = fieldKey(input);
            input.id = `entry-${receipt.id}-${key}`;
            if (touched.has(input.id)) input.dataset.touched = "true";
            if (input.type === "date") input.max = root.dataset.today;
            const error = input.closest("label").querySelector(".field-error");
            if (error) {
                error.id = input.id + "-error";
                input.setAttribute("aria-describedby", error.id);
            }
            if (input.type !== "file") {
                const item = input.closest(".line-item");
                const data = item ? receipt.line_items.find(row => row.id === item.dataset.id) : receipt;
                input.value = data[input.dataset.field];
            }
        }
        for (const file of state.attachments.filter(f => f.receipt_id === receipt.id)) {
            const area = card.querySelector(`[data-kind="${file.kind}"]`);
            area.querySelector(".saved-file").hidden = false;
            const link = area.querySelector("a");
            link.href = `/api/drafts/${state.id}/files/${file.id}`;
            link.textContent = file.name;
            write(area, ".choose-file", "Replace file");
        }
        card.querySelector('[data-action="add-line"]').disabled = receipt.line_items.length >= Number(root.dataset.maxLineItems);
        currency(card);
        list.append(card);
    });
    refresh(state);
}

export function values(card) {
    const receipt = { id: card.dataset.id, line_items: [] };
    for (const line of card.querySelectorAll(".line-item")) receipt.line_items.push({ id: line.dataset.id });
    for (const input of card.querySelectorAll("[data-field]")) {
        const line = input.closest(".line-item");
        const target = line ? receipt.line_items.find(item => item.id === line.dataset.id) : receipt;
        target[input.dataset.field] = input.value;
    }
    return receipt;
}

export function errors(card, state, all = false) {
    const issues = state.previews[card.dataset.id].errors;
    for (const input of card.querySelectorAll("input")) {
        const message = issues[fieldKey(input)];
        const label = input.closest("label").querySelector(".field-error");
        const show = message && (all || input.dataset.touched);
        label.textContent = show ? message : "";
        input.setAttribute("aria-invalid", String(Boolean(show)));
        if (all) input.dataset.touched = "true";
    }
    return card.querySelector('[aria-invalid="true"]');
}

export function refresh(state) {
    const count = state.receipts.length;
    write(root, "#count", count);
    write(root, "#total", state.total);
    root.querySelector("#progress").value = state.total;
    const below = Number(state.remaining) > 0;
    write(root, "#remaining", below ? `$${state.remaining} CAD to go` : "Minimum reached");
    root.querySelector(".claim-total").classList.toggle("reached", !below);
    const incomplete = state.receipts.filter(p => Object.keys(state.previews[p.id].errors).length);
    write(root, "#readiness", count ? `${count - incomplete.length} of ${count} ${count === 1 ? "receipt" : "receipts"} complete` : "");
    const finish = root.querySelector("#finish");
    finish.hidden = !incomplete.length;
    if (incomplete.length) {
        finish.dataset.target = incomplete[0].id;
        finish.textContent = `Finish receipt ${state.receipts.indexOf(incomplete[0]) + 1}`;
    }
    root.querySelector("#review").hidden = !finish.hidden;
    root.querySelector("#review").disabled = !state.ready;
    root.querySelector("#add").disabled = count >= Number(root.dataset.maxReceipts);
    root.querySelector(".ledger-footer").hidden = !state.id;
    root.querySelector("#empty").hidden = count !== 0;
    for (const card of list.children) {
        const receipt = state.receipts.find(p => p.id === card.dataset.id);
        const summary = state.previews[receipt.id];
        write(card, ".vendor", receipt.vendor_name.trim() || "New receipt");
        write(card, ".when", [receipt.purchase_date, receipt.currency === "USD" && "USD"].filter(Boolean).join(" · "));
        write(card, ".amount", summary.amount ? `$${summary.amount} CAD` : "");
        write(card, ".line-sum", summary.subtotal ? `Item subtotal  $${summary.subtotal} ${receipt.currency}` : "");
        const issue = summary.errors;
        const complete = !Object.keys(issue).length;
        const evidence = [issue.receipt, issue.proof].filter(Boolean).join(" ");
        const started = receipt.vendor_name.trim() || receipt.purchase_date || summary.amount || !issue.receipt;
        write(card, ".completion", complete ? "Complete" : started ? evidence || Object.values(issue)[0] : "In progress");
        card.classList.toggle("complete", complete);
        errors(card, state);
    }
}

export function review(state) {
    const section = root.querySelector("#review-receipts");
    section.replaceChildren();
    const append = (parent, tag, text) => {
        const el = document.createElement(tag);
        el.textContent = text;
        parent.append(el);
        return el;
    };
    state.receipts.forEach((p, i) => {
        const article = append(section, "article", "");
        article.className = "review-line";
        const heading = append(article, "div", "");
        heading.className = "claim-tools";
        append(heading, "h2", `${i+1}. ${p.vendor_name} · $${state.previews[p.id].amount} CAD`);
        const edit = append(heading, "button", "Edit");
        edit.className = "text-button";
        edit.dataset.receipt = p.id;
        edit.setAttribute("aria-label", `Edit receipt ${i+1} from ${p.vendor_name}`);
        append(article, "p", `${p.purchase_date} · ${p.currency}`);
        const items = append(article, "ul", "");
        for (const line of p.line_items) append(items, "li", `${line.name} · ${line.usage} · ${line.quantity} × $${line.price} ${p.currency}`);
        append(article, "p", p.currency === "USD" ?
            `Fees $${p.us_additional_fees || 0} USD · Actual charge $${p.total_cad_amount} CAD` :
            `Discount $${p.discount_amount || 0} · HST/GST $${p.hst_gst_amount || 0} · Shipping $${p.shipping_amount || 0}`);
        for (const doc of state.attachments.filter(f => f.receipt_id === p.id && (f.kind === "receipt" || p.currency === "USD"))) {
            const link = append(article, "a", (doc.kind === "receipt" ? "Receipt · " : "Proof of payment · ") + doc.name);
            link.href = `/api/drafts/${state.id}/files/${doc.id}`;
        }
    });
    const profile = root.querySelector("#review-profile");
    profile.replaceChildren();
    const member = state.profile;
    append(profile, "h2", member.name + " · " + member.team);
    append(profile, "p", member.address);
    append(profile, "p", "McMaster Email · " + member.contact_email);
    append(profile, "p", "E-transfer · " + member.etransfer_email);
    append(profile, "p", "Your saved signature and void cheque will be included.");
    write(root, "#review-total", `$${state.total} CAD`);
}
