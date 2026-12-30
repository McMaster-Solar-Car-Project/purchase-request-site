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
const confirmation = document.querySelector("#reset-confirmation");
const confirmationTitle = confirmation.querySelector("h1");
const formTitle = document.title;
const auth = initializeAuth(initializeApp({ projectId: project, apiKey: key }), {
    persistence: inMemoryPersistence,
});
if (emulator) connectAuthEmulator(auth, emulator, { disableWarnings: true });

function busy(value) {
    email.disabled = value;
    form.querySelectorAll("button").forEach(button => { button.disabled = value; });
}

function failure(error) {
    if (error.code === "auth/too-many-requests") return "Too many attempts. Please wait and try again.";
    if (error.code === "auth/network-request-failed") return "Connection lost. Please try again.";
    if (error.code === "auth/weak-password" || error.code === "auth/password-does-not-meet-requirements") {
        return "Choose a stronger password and try again.";
    }
    return "Check your email and password, or request a password reset.";
}

const reset = document.querySelector("#reset");
reset.onclick = async () => {
    if (!email.reportValidity()) return;
    busy(true);
    status.textContent = "Requesting a link…";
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
        if (error.code !== "auth/user-not-found") {
            status.textContent = error instanceof TypeError ? "Connection lost. Please try again." : failure(error);
            return;
        }
    } finally {
        busy(false);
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
    busy(true);
    status.textContent = replacement ? "Updating password…" : "Signing in…";
    try {
        const { user } = await signInWithEmailAndPassword(auth, email.value.trim(), password.value);
        if (replacement) {
            await updatePassword(user, replacement.value);
            await fetch("/logout", { method: "POST", body: new FormData(form) });
            location.replace("/login");
            return;
        }
        const response = await fetch("/login", {
            method: "POST", redirect: "error",
            headers: { Authorization: "Bearer " + await user.getIdToken() },
            body: new FormData(form),
        });
        if (response.status === 204) {
            location.replace("/home");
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
        status.textContent = failure(error);
    } finally {
        password.value = "";
        if (replacement) replacement.value = "";
        await signOut(auth);
        busy(false);
    }
};
busy(false);
