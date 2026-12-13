// Item prices have eight decimal places. Keep their integer units until rounding to cents.
export const unitsPerCent = 1_000_000n;

export function parseAmount(value) {
    // Accept exponent notation from number inputs. Use the original digits for all math.
    const match = String(value).trim().match(/^(\d*)(?:\.(\d*))?(?:e([+-]?\d+))?$/i);
    const amount = Number(value);
    if (!match || !Number.isFinite(amount) || amount <= 0) return 0n;
    const [, whole, fraction = "", exponent = "0"] = match;
    const digits = whole + fraction;
    const end = whole.length + Number(exponent) + 8;
    if (end < 0) return 0n;
    const units = BigInt(digits.padEnd(end, "0").slice(0, end));
    return digits[end] >= "5" ? units + 1n : units;
}

export function parseQuantity(value) {
    const match = String(value).trim().match(/^(\d+)(?:\.0+)?$/);
    return match ? BigInt(match[1]) : 0n;
}

function formatDecimal(units, places) {
    const digits = String(units < 0n ? -units : units).padStart(places + 1, "0");
    const whole = digits.slice(0, -places);
    const fraction = digits.slice(-places).replace(/0+$/, "");
    return (units < 0n ? "-" : "") + whole + (fraction ? "." + fraction : "");
}

export function formatPreciseAmount(units) {
    return formatDecimal(units, 8);
}

export function formatMoneyCents(cents) {
    return formatDecimal(cents, 2);
}

export function formatMoney(units) {
    const halfCent = unitsPerCent / 2n;
    return formatMoneyCents((units + (units < 0n ? -halfCent : halfCent)) / unitsPerCent);
}

export function todayIsoDate() {
    const today = new Date();
    const year = today.getFullYear();
    const month = String(today.getMonth() + 1).padStart(2, "0");
    const day = String(today.getDate()).padStart(2, "0");
    return `${year}-${month}-${day}`;
}
