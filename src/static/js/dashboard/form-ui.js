import { displaySelection, initializeUploads, resetFileInput, validateSavedUploads } from "./uploads.js";
import { formatMoney, formatPreciseAmount, parseAmount, parseQuantity, todayIsoDate } from "./money.js";

let maxItems = 50;

function draftChanged(immediate = false) {
    document.dispatchEvent(new CustomEvent("draftchange", { detail: { immediate } }));
}

export function setFormExpanded(formNumber, expanded) {
    const content = document.getElementById(`form-${formNumber}`);
    if (expanded) ensureInvoiceFields(content, formNumber);
    const toggle = content.previousElementSibling.querySelector('[data-role="accordion-toggle"]');
    content.hidden = !expanded;
    toggle.textContent = expanded ? "-" : "+";
    toggle.setAttribute("aria-expanded", String(expanded));
}

function field(formNumber, name) {
    return document.getElementById(`${name}_${formNumber}`);
}

function getItemRows(formNumber) {
    return document.querySelectorAll(`#items-container-${formNumber} .item-row`);
}

function cloneFields(templateId, formNumber, itemNumber) {
    const fragment = document.getElementById(templateId).content.cloneNode(true);
    for (const element of fragment.querySelectorAll("*")) {
        for (const attr of element.attributes) {
            if (attr.value.includes("__")) {
                attr.value = attr.value.replaceAll("__FORM__", formNumber).replaceAll("__ITEM__", itemNumber);
            }
        }
    }
    return fragment.firstElementChild;
}

function appendItem(formNumber, itemNumber, currency) {
    const row = cloneFields("item-row-template", formNumber, itemNumber);
    row.querySelector("[data-item-currency]").textContent = currency;
    document.getElementById(`items-container-${formNumber}`).append(row);
}

function ensureInvoiceFields(content, formNumber) {
    if (content.firstElementChild) return;
    content.appendChild(cloneFields("invoice-fields-template", formNumber));
    field(formNumber, "purchase_date").max = todayIsoDate();
    initializeUploads(content);
}

function addItem(formNumber) {
    const itemCount = getItemRows(formNumber).length;
    if (itemCount >= maxItems) {
        alert(`Maximum of ${maxItems} items allowed per form.`);
        return;
    }

    appendItem(formNumber, itemCount + 1, field(formNumber, "currency").value);
    draftChanged();
}

function removeItem(button, formNumber) {
    if (getItemRows(formNumber).length === 1) return;
    button.closest(".item-row").remove();
    getItemRows(formNumber).forEach((row, index) => {
        for (const input of row.querySelectorAll("[name]")) {
            input.name = input.name.replace(/_\d+$/, `_${index + 1}`);
        }
    });
    calculateSubtotal(formNumber);
    draftChanged();
}

function calculateItemTotal(row) {
    const quantity = parseQuantity(row.querySelector('[name^="item_quantity_"]').value);
    const price = parseAmount(row.querySelector('[name^="item_price_"]').value);
    row.querySelector('[name^="item_total_"]').value = formatPreciseAmount(quantity * price);
}

function calculateSubtotal(formNumber) {
    const content = document.getElementById(`form-${formNumber}`);
    let subtotal = 0n;
    for (const input of content.querySelectorAll('[name^="item_total_"]')) {
        subtotal += parseAmount(input.value);
    }
    const formatted = formatMoney(subtotal);
    field(formNumber, "subtotal_amount").value = formatted;
    field(formNumber, "us_subtotal").value = formatted;
    if (field(formNumber, "currency").value === "CAD") {
        const taxRequired = subtotal > 0n;
        field(formNumber, "hst_gst_amount").required = taxRequired;
        content.querySelector("[data-tax-required]").hidden = !taxRequired;
        content.querySelector("[data-tax-required-help]").hidden = !taxRequired;
        calculateFinalTotal(formNumber);
    }
}

function calculateFinalTotal(formNumber) {
    if (field(formNumber, "currency").value !== "CAD") return;
    const amount = name => parseAmount(field(formNumber, name).value);
    const total = amount("subtotal_amount") - amount("discount_amount") + amount("hst_gst_amount") + amount("shipping_amount");
    field(formNumber, "total_cad_amount").value = formatMoney(total > 0n ? total : 0n);
}

function updateCurrency(formNumber) {
    const content = document.getElementById(`form-${formNumber}`);
    const currency = field(formNumber, "currency").value;
    const isUsd = currency === "USD";
    for (const label of content.querySelectorAll("[data-item-currency]")) label.textContent = currency;
    for (const section of content.querySelectorAll("[data-currency-section]")) {
        section.hidden = section.dataset.currencySection !== currency;
    }

    const total = field(formNumber, "total_cad_amount");
    const proof = field(formNumber, "proof_of_payment");
    total.readOnly = !isUsd;
    total.required = isUsd;
    proof.required = isUsd;
    if (isUsd) {
        field(formNumber, "hst_gst_amount").required = false;
        total.value = "";
    } else {
        resetFileInput(proof);
        calculateSubtotal(formNumber);
    }
}

function clearForm(formNumber) {
    if (!confirm(`Are you sure you want to clear all data in Purchase Request #${formNumber}? This action cannot be undone.`)) {
        return;
    }

    const content = document.getElementById(`form-${formNumber}`);
    content.replaceChildren();
    if (!content.hidden) ensureInvoiceFields(content, formNumber);
    validateSavedUploads(content.closest("form"));
    draftChanged(true);
}

export function initializeDashboardUi(form, maxItemsPerForm) {
    maxItems = maxItemsPerForm;
    // Let the page scroll without changing focused numbers, including newly added items.
    document.addEventListener("wheel", event => {
        const input = event.target;
        if (input instanceof HTMLInputElement && input.type === "number" && input === document.activeElement) {
            input.blur();
        }
    }, { capture: true, passive: true });

    form.addEventListener("click", event => {
        const control = event.target.closest("[data-action]");
        if (!control) return;
        const number = control.closest(".invoice-card").dataset.form;
        switch (control.dataset.action) {
            case "toggle-form":
                setFormExpanded(number, document.getElementById(`form-${number}`).hidden);
                break;
            case "clear-form":
                clearForm(number);
                break;
            case "add-item":
                addItem(number);
                break;
            case "remove-item":
                removeItem(control, number);
                break;
        }
    });
    form.addEventListener("change", event => {
        const input = event.target;
        if (input.dataset.action === "currency-select") updateCurrency(input.closest(".invoice-card").dataset.form);
    });
    form.addEventListener("input", event => {
        const input = event.target;
        const number = input.closest(".invoice-card")?.dataset.form;
        if (input.dataset.action === "calc-item") {
            calculateItemTotal(input.closest(".item-row"));
            calculateSubtotal(number);
        } else if (input.dataset.action === "recalc-total") {
            calculateFinalTotal(number);
        }
    });
    form.addEventListener("invalid", event => {
        const invoice = event.target.closest(".invoice-card");
        if (invoice) setFormExpanded(invoice.dataset.form, true);
    }, true);
}

export function captureDashboardDraft(maxForms) {
    const forms = [];
    const files = new Map();
    for (let number = 1; number <= maxForms; number++) {
        const content = document.getElementById(`form-${number}`);
        if (!content.firstElementChild) continue;
        const fields = {};
        for (const input of content.querySelectorAll("[name]")) {
            if (input.type === "file") {
                if (input.files[0]) files.set(input.name, input.files[0]);
            } else if (!input.readOnly) {
                fields[input.name] = input.value;
            }
        }
        forms.push({ number, itemCount: getItemRows(number).length, fields });
    }
    return { forms, files };
}

export function invoiceHasEntries(content) {
    return Array.from(content.querySelectorAll("input[name]:not([readonly]), select[name]")).some(input => {
        if (input.type === "file") return input.files.length > 0;
        if (input.name.startsWith("currency_")) return input.value !== "CAD";
        if (input.name.startsWith("item_quantity_") && input.value === "1") return false;
        return Boolean(input.value.trim());
    });
}

function savedInvoiceHasFields(saved, files) {
    // Older drafts include one default row for every unopened invoice.
    const number = saved.number;
    if (saved.itemCount > 1 || files.has(`invoice_file_${number}`) || files.has(`proof_of_payment_${number}`)) return true;
    return Object.entries(saved.fields).some(([name, value]) => {
        if (name === `currency_${number}`) return value !== "CAD";
        if (name === `item_quantity_${number}_1`) return value !== "1";
        return value !== "";
    });
}

function restoreInvoice(saved, files) {
    const number = saved.number;
    const content = document.getElementById(`form-${number}`);
    ensureInvoiceFields(content, number);
    const currency = field(number, "currency");
    currency.value = saved.fields[currency.name] || "CAD";
    if (!["CAD", "USD"].includes(currency.value)) throw new Error("Invalid saved currency");
    if (currency.value === "USD") updateCurrency(number);
    for (let item = 2; item <= saved.itemCount; item++) {
        appendItem(number, item, currency.value);
    }
    for (const input of content.querySelectorAll("[name]")) {
        if (input.type === "file") {
            const file = files.get(input.name);
            if (!file) continue;
            const transfer = new DataTransfer();
            transfer.items.add(file);
            input.files = transfer.files;
            displaySelection(input);
        } else if (!input.readOnly && Object.hasOwn(saved.fields, input.name)) {
            input.value = saved.fields[input.name];
        }
    }
    getItemRows(number).forEach(calculateItemTotal);
    calculateSubtotal(number);
    setFormExpanded(number, invoiceHasEntries(content));
}

function isValidCount(value, max) {
    return Number.isInteger(value) && value >= 1 && value <= max;
}

export function restoreDashboardDraft(forms, files, maxForms) {
    const numbers = new Set();
    for (const saved of forms) {
        const validNumber = isValidCount(saved?.number, maxForms) && !numbers.has(saved.number);
        // The template supplies a blank row for drafts saved after removing the last item.
        const validRows = saved?.itemCount === 0 || isValidCount(saved?.itemCount, maxItems);
        const validFields = saved?.fields && Object.values(saved.fields).every(value => typeof value === "string");
        if (!validNumber || !validRows || !validFields) {
            throw new Error("This saved draft cannot be restored by this version of the site.");
        }
        numbers.add(saved.number);
    }
    for (const fields of document.querySelectorAll(".invoice-content > .reimbursement-form")) {
        const content = fields.parentElement;
        setFormExpanded(content.closest(".invoice-card").dataset.form, false);
        fields.remove();
    }
    for (const saved of forms) {
        if (savedInvoiceHasFields(saved, files)) restoreInvoice(saved, files);
    }
    validateSavedUploads(document.querySelector('form[action="/submit-all-requests"]'));
}
