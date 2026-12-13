import { invoiceHasEntries, setFormExpanded } from "./form-ui.js";
import { formatMoneyCents, formatPreciseAmount, parseAmount, parseQuantity, todayIsoDate, unitsPerCent } from "./money.js";

function showFieldError(field, message) {
    setFormExpanded(field.closest(".invoice-card").dataset.form, true);
    field.setCustomValidity(message);
    field.reportValidity();
    field.setCustomValidity("");
    return false;
}

function validateItems(number) {
    const rows = document.querySelectorAll(`#items-container-${number} .item-row`);
    let hasItem = false;
    for (const row of rows) {
        const name = row.querySelector('[name^="item_name_"]');
        const usage = row.querySelector('[name^="item_usage_"]');
        const quantity = row.querySelector('[name^="item_quantity_"]');
        const price = row.querySelector('[name^="item_price_"]');
        if (!name.value.trim() && !usage.value.trim() && !price.value && (!quantity.value || quantity.value === "1")) continue;

        for (const field of [name, usage, quantity, price]) {
            if (!field.value.trim()) return showFieldError(field, "Complete this item or remove its row.");
        }
        if (!parseQuantity(quantity.value)) return showFieldError(quantity, "Enter a positive whole quantity without exponents.");
        hasItem = true;
    }
    return hasItem || showFieldError(rows[0].querySelector("input"), "Add at least one item to this invoice.");
}

export function validateSubmission(maxForms, minimumTotalCents) {
    let hasInvoice = false;
    let total = 0n;
    const today = todayIsoDate();

    for (let number = 1; number <= maxForms; number++) {
        const content = document.getElementById(`form-${number}`);
        if (!invoiceHasEntries(content)) continue;
        const field = name => document.getElementById(`${name}_${number}`);
        const vendor = field("vendor_name");
        if (!vendor.value.trim()) return showFieldError(vendor, "Enter the vendor or clear this invoice.");
        const date = field("purchase_date");
        if (!date.value || date.value > today) return showFieldError(date, "Enter a purchase date on or before today.");
        const invoice = field("invoice_file");
        if (!invoice.files.length) return showFieldError(invoice, "Choose an invoice or receipt.");
        if (!validateItems(number)) return false;
        const reimbursement = field("total_cad_amount");
        if (field("currency").value === "USD") {
            const proof = field("proof_of_payment");
            if (!proof.files.length) return showFieldError(proof, "Choose a proof of payment for this USD purchase.");
            if (!(reimbursement.valueAsNumber > 0)) {
                return showFieldError(reimbursement, "Enter the amount paid in Canadian dollars.");
            }
            const fees = field("us_additional_fees");
            if (!(field("us_subtotal").valueAsNumber > 0 || fees.valueAsNumber > 0)) {
                return showFieldError(content.querySelector('[name^="item_price_"]'), "The USD total must be greater than zero. Check the item prices and fees.");
            }
        }

        total += parseAmount(reimbursement.value);
        hasInvoice = true;
    }
    if (!hasInvoice) {
        setFormExpanded(1, true);
        return showFieldError(document.getElementById("vendor_name_1"), "Complete at least one invoice before submitting.");
    }
    if (total < minimumTotalCents * unitsPerCent) {
        alert(`Total Canadian amount must be at least $${formatMoneyCents(minimumTotalCents)} CAD. Your batch totals $${formatPreciseAmount(total)} CAD.`);
        return false;
    }
    return true;
}
