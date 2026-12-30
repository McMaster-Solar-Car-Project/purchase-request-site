const screenName = document.querySelector("[data-screen]").dataset.screen;
const widget = document.querySelector("#clerk-widget");
const message = document.querySelector("#clerk-status");
const actions = document.querySelector("#auth-actions");
const retry = document.querySelector("#retry");
const switchAccount = document.querySelector("#switch");

function unavailable() {
    message.textContent = "We couldn’t reach the sign-in service. Try again in a moment.";
    actions.hidden = false;
    retry.hidden = false;
}

retry.onclick = () => location.reload();
switchAccount.onclick = async () => {
    try {
        await window.Clerk.signOut({ redirectUrl: "/login" });
    } catch {
        unavailable();
    }
};

async function start() {
    const clerk = window.Clerk;
    await clerk.load({
        ui: { ClerkUI: window.__internal_ClerkUICtor },
        localization: {
            signIn: {
                start: { title: "Sign in", subtitle: "Solar Car Purchase Requests" },
                password: { title: "Sign in", subtitle: "" },
            },
            formFieldInputPlaceholder__emailAddress: "name@example.com",
            formFieldInputPlaceholder__password: "",
        },
        appearance: {
            variables: {
                colorPrimary: "#f2b84b",
                colorPrimaryForeground: "#191a17",
                colorBackground: "#1e211d",
                colorForeground: "#f8f2dc",
            },
        },
    });
    message.textContent = "";
    if (!clerk.isSignedIn) {
        if (screenName !== "login") {
            location.replace("/login");
            return;
        }
        clerk.mountSignIn(widget, {
            routing: "hash",
            forceRedirectUrl: "/login?complete=1",
            appearance: {
                elements: {
                    rootBox: { width: "100%" },
                    cardBox: { width: "100%", maxWidth: "100%" },
                    card: { padding: "clamp(1.5rem, 6vw, 3rem)" },
                    headerTitle: { fontSize: "1.875rem", lineHeight: 1.2 },
                    headerSubtitle: { fontSize: "1rem" },
                    formFieldLabel: { fontSize: "0.9375rem" },
                    formFieldInput: { minHeight: "3rem", fontSize: "1rem" },
                    formButtonPrimary: { minHeight: "3rem", fontSize: "1rem" },
                },
            },
        });
        return;
    }
    if (screenName === "account") {
        if (clerk.session.id === widget.dataset.session) {
            clerk.mountUserProfile(widget, { routing: "hash" });
        } else {
            message.textContent = "Your Clerk session changed. Sign in again to manage your account.";
            actions.hidden = false;
            switchAccount.hidden = false;
        }
        return;
    }
    if (screenName === "logout_failed") {
        actions.hidden = false;
        switchAccount.hidden = false;
        return;
    }

    message.textContent = "Checking club access…";
    const token = await clerk.session.getToken();
    const response = await fetch("/login", {
        method: "POST",
        redirect: "error",
        headers: { Authorization: `Bearer ${token}` },
        body: new URLSearchParams({ csrf_token: document.querySelector("[name=csrf_token]").value }),
    });
    if (response.status === 204) {
        location.replace("/home");
        return;
    }
    switchAccount.hidden = false;
    actions.hidden = false;
    retry.hidden = false;
    const result = await response.json().catch(() => ({}));
    if (result.error === "form_expired") {
        message.textContent = "This sign-in page expired. Try again to refresh it.";
    } else if (response.status === 429) {
        message.textContent = "Too many sign-in attempts. Wait a minute before trying again.";
    } else if (response.status === 403) {
        message.textContent = "This account needs club approval. Ask your club administrator to confirm access, then try again.";
    } else if (response.status === 401) {
        message.textContent = "Your sign-in could not be verified. Sign out of Clerk, then sign in again.";
    } else {
        unavailable();
    }
}

start().catch(unavailable);
