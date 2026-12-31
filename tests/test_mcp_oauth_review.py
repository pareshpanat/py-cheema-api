"""Cases from the internal review of the built-in sign-in."""

import asyncio

from test_mcp_oauth import Agent, accounts, make

from cheema.mcp import MemoryOAuthStore
from cheema.testing import TestClient


def test_a_failed_account_lookup_does_not_end_the_sign_in():
    users = accounts()
    down = []

    def lookup(name):
        if down:
            raise ConnectionError("the user database is away")
        return {"sub": name, **users[name]}

    app, _, _ = make(users, load_user=lookup)
    agent = Agent(app)
    token = agent.sign_in()["refresh_token"]
    down.append(True)
    assert agent.refresh(token).status_code == 500
    down.clear()
    again = agent.refresh(token)
    assert again.status_code == 200, again.text
    # and a token that really was used twice still ends the sign-in
    assert agent.refresh(token).json()["error"] == "invalid_grant"
    assert agent.refresh(again.json()["refresh_token"]).json()["error"] == "invalid_grant"


def test_a_full_store_does_not_forget_what_was_revoked():
    async def scenario():
        store = MemoryOAuthStore(max_entries=4)
        await store.put("revoked:family", {}, 60)
        for n in range(20):
            await store.put(f"rotated:{n}", {"family": "x"}, 60)
        assert await store.get("revoked:family") == {}
        assert await store.get("rotated:19") is not None and len(store._data) <= 4

    asyncio.run(scenario())


def test_a_store_holding_only_revocations_still_has_a_limit():
    async def scenario():
        store = MemoryOAuthStore(max_entries=4)
        for n in range(20):
            await store.put(f"revoked:{n}", {}, 60)
        assert len(store._data) <= 4 and await store.get("revoked:19") == {}

    asyncio.run(scenario())


def test_very_deeply_nested_json_is_refused_and_is_not_a_server_error():
    app, _, _ = make()
    web = TestClient(app)
    deep = b"[" * 19_000
    assert web.post("/mcp/oauth/register", content=deep, headers={"content-type": "application/json"}).status_code == 400
    agent = Agent(app)
    bearer = {"authorization": f"Bearer {agent.sign_in()['access_token']}", "content-type": "application/json"}
    assert web.post("/mcp", content=b"[" * 200_000, headers=bearer).status_code == 400


def test_the_clients_own_name_cannot_reorder_the_page():
    app, _, _ = make()
    agent = Agent(app)
    agent.register(client_name="‮gnp.exe")
    assert "<strong><bdi>‮gnp.exe</bdi></strong>" in agent.authorize().text
