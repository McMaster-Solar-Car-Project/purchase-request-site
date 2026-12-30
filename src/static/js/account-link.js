// Mail scanners can open the page. Only an explicit form submission redeems it.
const token = location.hash.slice(1);
history.replaceState(null, "", location.pathname);
if (/^[A-Za-z0-9_-]{43}$/.test(token)) {
    document.getElementById("link-token").value = token;
    document.getElementById("confirm-link").disabled = false;
    document.getElementById("missing-link").hidden = true;
}
