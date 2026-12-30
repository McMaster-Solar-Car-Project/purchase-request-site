"""Remote operations. A write is exactly one HTTP attempt, even on 401 or 307."""

import json
import mimetypes
from dataclasses import dataclass
from urllib.parse import quote
from uuid import uuid4

import requests
from google.auth.transport.requests import Request
from google.oauth2.service_account import Credentials
from requests.adapters import HTTPAdapter

from src.core.settings import get_settings
from src.db.models import Document

FOLDER_MIME = "application/vnd.google-apps.folder"
SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
]
DRIVE = "https://www.googleapis.com/drive/v3/files"
UPLOAD = "https://www.googleapis.com/upload/drive/v3/files"
SHEETS = "https://sheets.googleapis.com/v4/spreadsheets"


def _escape_drive_query_literal(value: str) -> str:
    """Escape a value embedded in a Google Drive query string literal."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


class ReviewError(Exception):
    """Neither a safe first write nor a unique verified remote result."""


@dataclass(frozen=True)
class DriveEntry:
    parent: str
    name: str
    document: Document | None = None


@dataclass(frozen=True)
class SheetRow:
    sheet_id: str
    tab: str
    values: list[str]

    @property
    def url(self) -> str:
        cell_range = quote(f"'{self.tab}'!A:H", safe="")
        return f"{SHEETS}/{quote(self.sheet_id, safe='')}/values/{cell_range}"


type Target = DriveEntry | SheetRow


def _verify_entry(entry: DriveEntry, result: dict) -> str:
    if not result.get("id") or result.get("name") != entry.name:
        raise ReviewError("invalid Drive result")
    if entry.document is None:
        if result.get("mimeType") != FOLDER_MIME:
            raise ReviewError("expected a folder")
    elif result.get("sha256Checksum") != entry.document.sha256:
        raise ReviewError("Drive checksum mismatch")
    return result["id"]


class Finance:
    def __init__(self) -> None:
        settings = get_settings()
        self.credentials = Credentials.from_service_account_info(
            settings.google_service_account_info, scopes=SCOPES
        )
        self.http = requests.Session()
        self.http.trust_env = False
        self.http.mount("https://", HTTPAdapter(max_retries=0))

    def close(self) -> None:
        self.http.close()

    def _request(self, method: str, url: str, **kwargs) -> dict:
        headers = kwargs.pop("headers", {})
        # Authorize before sending. AuthorizedSession and discovery transports
        # can replay a mutation internally after a connection or auth error.
        self.credentials.before_request(
            Request(session=self.http), method, url, headers
        )
        with self.http.request(
            method,
            url,
            headers=headers,
            timeout=(5, 35),
            allow_redirects=False,
            **kwargs,
        ) as response:
            if not 200 <= response.status_code < 300:
                raise OSError(f"Finance HTTP {response.status_code}")
            return response.json()

    def lookup(self, target: Target) -> str | None:
        if isinstance(target, SheetRow):
            result = self._request(
                "GET", target.url, params={"valueRenderOption": "UNFORMATTED_VALUE"}
            )
            if not result.get("range"):
                raise ReviewError("missing Sheets range")
            matches = [
                (i, row)
                for i, row in enumerate(result.get("values", []), 1)
                if len(row) >= 8 and row[7] == target.values[7]
            ]
            if not matches:
                return None
            if len(matches) != 1 or matches[0][1][:8] != target.values:
                raise ReviewError("duplicate or changed Sheets row")
            row_number = matches[0][0]
            return f"'{target.tab}'!A{row_number}:H{row_number}"

        name = _escape_drive_query_literal(target.name)
        parent = _escape_drive_query_literal(target.parent)
        result = self._request(
            "GET",
            DRIVE,
            params={
                "q": f"name='{name}' and '{parent}' in parents and trashed=false",
                "fields": "nextPageToken,incompleteSearch,files(id,name,mimeType,sha256Checksum)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            },
        )
        matches = result.get("files")
        if (
            not isinstance(matches, list)
            or result.get("nextPageToken")
            or result.get("incompleteSearch")
            or len(matches) > 1
        ):
            raise ReviewError("incomplete or ambiguous Drive lookup")
        return _verify_entry(target, matches[0]) if matches else None

    def write(self, target: Target, content: bytes | None) -> str:
        if isinstance(target, SheetRow):
            result = self._request(
                "POST",
                target.url + ":append",
                params={"valueInputOption": "RAW"},
                json={"values": [target.values]},
            )
            update = result.get("updates", {})
            if (
                update.get("updatedRows") != 1
                or update.get("updatedColumns") != 8
                or not update.get("updatedRange")
            ):
                raise ReviewError("unconfirmed Sheets append")
            return update["updatedRange"]

        metadata = {"name": target.name, "parents": [target.parent]}
        params = {
            "supportsAllDrives": "true",
            "fields": "id,name,mimeType,sha256Checksum",
        }
        if target.document is None:
            result = self._request(
                "POST", DRIVE, params=params, json={**metadata, "mimeType": FOLDER_MIME}
            )
        else:
            if content is None:
                raise ReviewError("missing file")
            boundary = uuid4().hex
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            body = (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
                f"{json.dumps(metadata)}\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n"
            ).encode()
            body += content + f"\r\n--{boundary}--\r\n".encode()
            result = self._request(
                "POST",
                UPLOAD,
                params={**params, "uploadType": "multipart"},
                headers={"Content-Type": f"multipart/related; boundary={boundary}"},
                data=body,
            )
        return _verify_entry(target, result)
