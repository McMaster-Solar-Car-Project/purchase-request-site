import { initializeApp } from "firebase/app";
import {
    connectAuthEmulator, initializeAuth, inMemoryPersistence, sendPasswordResetEmail,
    signInWithEmailAndPassword, signOut, updatePassword,
} from "firebase/auth";

const { project, key, emulator } = document.querySelector(".auth-card").dataset;
const form = document.querySelector("#authentication");
const email = document.querySelector("#email");
const password = document.querySelector("#password");
const replacement = document.querySelector("#replacement");
const status = document.querySelector("#auth-status");
const submit = form.querySelector('button[type="submit"]');
const reset = document.querySelector("#reset");
const submitLabel = submit.textContent;
const submitProgress = replacement ? "Updating password…" : "Signing in…";
const resetLabel = reset.textContent;
const confirmation = document.querySelector("#reset-confirmation");
const confirmationTitle = confirmation.querySelector("h1");
const formTitle = document.title;
const auth = initializeAuth(initializeApp({ projectId: project, apiKey: key }), {
    persistence: inMemoryPersistence,
});
if (emulator) connectAuthEmulator(auth, emulator, { disableWarnings: true });

function busy(action = null) {
    const pending = action !== null;
    email.disabled = pending;
    password.readOnly = pending;
    if (replacement) replacement.readOnly = pending;
    submit.disabled = pending;
    reset.disabled = pending;
    submit.textContent = action === submit ? submitProgress : submitLabel;
    reset.textContent = action === reset ? "Requesting a link…" : resetLabel;
    if (pending) status.textContent = "";
}

form.addEventListener("input", () => { status.textContent = ""; });

function failure(error) {
    if (error.code === "auth/too-many-requests") return "Too many attempts. Please wait and try again.";
    if (error.code === "auth/network-request-failed" || error instanceof TypeError) return "Connection lost. Please try again.";
    if (error.code === "auth/weak-password" || error.code === "auth/password-does-not-meet-requirements") {
        return "Choose a stronger password and try again.";
    }
    return "Something went wrong. Please try again.";
}

reset.onclick = async () => {
    if (!email.reportValidity()) return;
    busy(reset);
    try {
        if (reset.hasAttribute("data-club-email")) {
            const body = new URLSearchParams({
                email: email.value.trim(),
                csrf_token: form.elements.namedItem("csrf_token").value,
            });
            const response = await fetch("/password-reset", { method: "POST", redirect: "error", body });
            if (response.status !== 202) {
                if (response.status === 403) status.textContent = "This page expired. Reload it and try again.";
                else if (response.status === 429) status.textContent = "Too many requests. Please try again later.";
                else status.textContent = "Couldn’t request a link. Please try again.";
                return;
            }
        } else {
            await sendPasswordResetEmail(auth, email.value.trim());
        }
    } catch (error) {
        if (!["auth/user-not-found", "auth/user-disabled"].includes(error.code)) {
            status.textContent = failure(error);
            return;
        }
    } finally {
        busy();
    }
    status.textContent = "";
    password.value = "";
    if (replacement) replacement.value = "";
    document.querySelector("#reset-email").textContent = email.value.trim();
    form.hidden = true;
    confirmation.hidden = false;
    document.title = confirmationTitle.textContent + " | Purchase requests";
    confirmationTitle.focus();
};

confirmation.querySelector("button").onclick = () => {
    confirmation.hidden = true;
    form.hidden = false;
    document.title = formTitle;
    (replacement ? password : email).focus();
};

form.onsubmit = async event => {
    event.preventDefault();
    busy(submit);
    let retryPassword = false;
    let redirecting = false;
    try {
        const { user } = await signInWithEmailAndPassword(auth, email.value.trim(), password.value);
        if (replacement) {
            await updatePassword(user, replacement.value);
            await fetch("/logout", { method: "POST", body: new FormData(form) });
            location.replace("/login");
            redirecting = true;
            return;
        }
        const response = await fetch("/login", {
            method: "POST", redirect: "error",
            headers: { Authorization: "Bearer " + await user.getIdToken() },
            body: new FormData(form),
        });
        if (response.status === 204) {
            location.replace("/home");
            redirecting = true;
            return;
        }
        const result = await response.json().catch(() => ({}));
        if (result.error === "form_expired") {
            status.textContent = "This page expired. Reload it and sign in again.";
        } else if (response.status === 403) {
            status.textContent = "This account needs club approval.";
        } else if (response.status === 401) {
            status.textContent = "Verify your email using the password reset link, then sign in again.";
        } else if (response.status === 429) {
            status.textContent = "Too many attempts. Please wait and try again.";
        } else {
            status.textContent = "Sign-in unavailable. Please try again.";
        }
    } catch (error) {
        if (error.code === "auth/user-disabled") {
            status.textContent = "Sign-in is disabled. Contact the club for help.";
        } else if ([
            "auth/invalid-credential",
            "auth/invalid-login-credentials",
            "auth/wrong-password",
            "auth/user-not-found",
            "auth/invalid-email",
        ].includes(error.code)) {
            status.textContent = replacement ? "Incorrect current password." : "Incorrect email or password.";
            retryPassword = true;
        } else {
            status.textContent = failure(error);
        }
    } finally {
        password.value = "";
        if (replacement) replacement.value = "";
        await signOut(auth);
        if (!redirecting) busy();
        if (retryPassword) password.focus();
    }
};
busy();
