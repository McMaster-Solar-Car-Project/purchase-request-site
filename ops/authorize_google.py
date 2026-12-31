"""Authorize one club Google service locally. Never run this from a web request."""

import argparse
import json
import logging
import os
from pathlib import Path

from google_auth_oauthlib.flow import InstalledAppFlow

from src.models.google_auth import DriveGrant, GmailGrant, GoogleGrant
from src.services.google_http import drive_email, google_session, request


def authorize(
    client: Path,
    project: str,
    email: str,
    service: str = "drive",
    *,
    pick_folders: bool = False,
) -> GoogleGrant:
    if pick_folders and service != "drive":
        raise SystemExit("--pick-folders is only available for Drive.")
    model = {"drive": DriveGrant, "gmail": GmailGrant}[service]
    config = json.loads(client.read_bytes())["installed"]
    if config["project_id"] != project:
        raise SystemExit("The desktop client belongs to a different Google project.")
    flow = InstalledAppFlow.from_client_config(
        {
            "installed": {
                "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
                "client_id": config["client_id"],
                "client_secret": config["client_secret"],
            }
        },
        scopes=list(model.scopes),
        autogenerate_code_verifier=True,
    )
    # Google's desktop picker grants drive.file access to selected existing
    # folders without requesting access to the rest of the club's Drive.
    picker = {}
    if pick_folders:
        picker = {
            "trigger_onepick": "true",
            "allow_folder_selection": "true",
            "allow_multiple": "true",
            "mimetypes": "application/vnd.google-apps.folder",
        }
    consent = flow.run_local_server(
        host="127.0.0.1",
        port=0,
        prompt="consent",
        login_hint=email,
        access_type="offline",
        authorization_prompt_message=None,
        success_message="Return to the terminal to check the authorized account.",
        timeout_seconds=600,
        **picker,
    )
    if not consent.refresh_token or set(consent.granted_scopes or []) != set(
        model.scopes
    ):
        raise SystemExit("Expected offline access only to the requested permissions.")
    grant = model(
        email=email,
        client_id=config["client_id"],
        client_secret=config["client_secret"],
        refresh_token=consent.refresh_token,
    )
    # Exercise a real refresh before saving. A login hint alone cannot pin the user.
    with google_session(grant.credentials()) as http:
        if service == "gmail":
            info = request(
                http, "GET", "https://www.googleapis.com/oauth2/v2/userinfo"
            ).json()
            selected = info["email"] if info.get("verified_email") else ""
        else:
            selected = drive_email(http)
    if selected.casefold() != email.casefold():
        raise SystemExit("Wrong Google account. No credentials saved.")
    return grant


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--service", choices=["drive", "gmail"], required=True)
    parser.add_argument(
        "--pick-folders",
        action="store_true",
        help="Select existing Drive folders during consent",
    )
    parser.add_argument("--client", required=True, type=Path)
    parser.add_argument("--project", required=True)
    parser.add_argument("--email", required=True)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    # The SDK's local callback logger can include the authorization code.
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    if args.output.exists() or args.output.is_symlink():
        raise SystemExit(
            "Choose a new output path. Existing grants are never overwritten."
        )
    try:
        grant = authorize(
            args.client,
            args.project,
            args.email,
            args.service,
            pick_folders=args.pick_folders,
        )
        with args.output.open("x", encoding="utf-8") as output:
            output.write(grant.model_dump_json())
    except Exception as error:
        raise SystemExit(
            f"Google authorization failed ({type(error).__name__})."
        ) from None
    print(
        f"Verified {args.service} account and offline refresh. Saved private credentials."
    )


if __name__ == "__main__":
    main()
