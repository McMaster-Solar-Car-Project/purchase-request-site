"""Mounted exclusively by the disposable browser and crash rehearsals."""

import os
from unittest.mock import patch

from clerk_stub import FakeClerk

from src.main import app
from src.services import accounts

assert os.environ["ENVIRONMENT"] == "testing"
assert os.environ["DATABASE_URL"] == "postgresql://postgres@postgres/postgres"
assert os.environ["CLERK_SECRET_KEY"] == "sk_test_fixture"
fixture = FakeClerk()
patch.object(accounts, "clerk", return_value=fixture).start()


@app.get("/fixture/token/{number}")
def token(number: int):
    return {"token": fixture.token(number)}
