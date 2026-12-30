"""Offline Clerk fixture. Verify synthetic session JWTs with the real SDK."""

import time
from types import SimpleNamespace
from uuid import uuid4

import jwt
from clerk_backend_api.security import authenticate_request
from clerk_backend_api.security.types import TokenCategory
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa


class FakeClerk:
    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.users = SimpleNamespace(get=self.user)
        self.sessions = SimpleNamespace(get=self.session, revoke=self.revoke)
        self.revoked = set()

    def token(self, number=1, **changes):
        now = int(time.time())
        payload = {
            "sub": f"user_{number}",
            "sid": f"sess_{number}_{uuid4().hex}",
            "iat": now,
            "nbf": now,
            "exp": now + 60,
            "iss": "https://test.clerk.invalid",
            "azp": "https://localhost",
        }
        payload.update(changes)
        return jwt.encode(
            payload,
            self.key,
            algorithm="RS256",
            headers={"cat": TokenCategory.SESSION_TOKEN.value, "kid": "offline"},
        )

    def authenticate_request(self, request, options):
        options.jwt_key = (
            self.key.public_key()
            .public_bytes(
                serialization.Encoding.PEM,
                serialization.PublicFormat.SubjectPublicKeyInfo,
            )
            .decode()
        )
        return authenticate_request(request, options)

    def session(self, session_id):
        expires = (int(time.time()) + 100) * 1000
        return SimpleNamespace(
            id=session_id,
            user_id="user_" + session_id.split("_")[1],
            status="revoked" if session_id in self.revoked else "active",
            expire_at=expires,
            abandon_at=expires,
            actor=None,
            tasks=[],
        )

    def revoke(self, session_id):
        self.revoked.add(session_id)

    def user(self, user_id):
        number = int(user_id.split("_")[1])
        return SimpleNamespace(
            id=user_id,
            external_id=None,
            banned=False,
            locked=False,
            primary_email_address_id="primary",
            email_addresses=[
                SimpleNamespace(
                    id="primary",
                    email_address=f"user{number}@example.com",
                    verification=SimpleNamespace(status="verified"),
                )
            ],
            private_metadata={"purchase_member": number} if 1 <= number <= 4 else {},
            public_metadata={"purchase_member": "new"} if number == 5 else {},
        )
