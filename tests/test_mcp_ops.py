import pytest

from cheema import Cheema
from cheema.jobstore import JobQueue
from cheema.mcp import fixed_token_auth
from cheema.testing import TestClient

TOKEN = "ops-token-for-tests-0001"


def rpc(client, method, params=None, headers=None):
    body = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    resp = client.post("/mcp", json=body, headers=headers or {})
    return resp.status_code, resp.json()


def tool_names(client, headers=None):
    _, body = rpc(client, "tools/list", headers=headers)
    return [t["name"] for t in body["result"]["tools"]]


def call(client, name, arguments=None, headers=None):
    status, body = rpc(client, "tools/call", {"name": name, "arguments": arguments or {}}, headers=headers)
    assert status == 200, body
    return body["result"]


def ops_app(**actuator):
    app = Cheema(title="Orders", version="1.2.0")

    def actuator_auth(req):
        return req.headers.get("authorization") == f"Bearer {TOKEN}"

    act = app.add_actuator(auth=actuator_auth, **actuator)
    return app, act


# -- ops ------------------------------------------------------------------------------------

def test_add_ops_offers_read_only_tools_that_call_the_actuator():
    app, act = ops_app(include=["health", "info", "metrics", "circuitbreakers", "auditevents"])
    mcp = app.add_mcp()
    mcp.add_ops(act)
    with TestClient(app) as client:
        _, body = rpc(client, "tools/list")
        tools = {t["name"]: t for t in body["result"]["tools"]}
        assert sorted(tools) == ["get_circuit_breakers", "get_health", "get_info", "get_metrics"]
        assert all(t["annotations"]["readOnlyHint"] for t in tools.values())
        health = call(client, "get_health")
        assert health["isError"] is False
        assert health["structuredContent"]["status"] == "UP"
        # metrics isn't public on the actuator, so the actuator's own auth decides
        refused = call(client, "get_metrics")
        assert refused["isError"] is True and "401" in refused["content"][0]["text"]
        allowed = call(client, "get_metrics", headers={"authorization": f"Bearer {TOKEN}"})
        assert allowed["isError"] is False


def test_add_ops_audit_events_takes_filters():
    app, act = ops_app(include=["health", "auditevents"])
    app.use_audit()
    mcp = app.add_mcp()
    mcp.add_ops(act, include=["auditevents"])
    with TestClient(app) as client:
        _, body = rpc(client, "tools/list")
        tool = body["result"]["tools"][0]
        assert tool["name"] == "get_audit_events"
        assert set(tool["inputSchema"]["properties"]) == {"action", "actor", "outcome", "since", "limit"}
        result = call(client, "get_audit_events", {"limit": 5, "outcome": "success"}, headers={"authorization": f"Bearer {TOKEN}"})
        assert result["isError"] is False
        assert "events" in result["structuredContent"]
        bad = call(client, "get_audit_events", {"limit": "many"}, headers={"authorization": f"Bearer {TOKEN}"})
        assert bad["isError"] is True


def test_add_ops_star_takes_every_included_endpoint_it_knows():
    app, act = ops_app(include=["health", "info", "env", "loggers", "startup"])
    mcp = app.add_mcp()
    mcp.add_ops(act, include="*")
    with TestClient(app) as client:
        assert tool_names(client) == ["get_health", "get_info", "get_startup"]


@pytest.mark.parametrize("endpoint", ["env", "threaddump", "loggers", "prometheus", "admin"])
def test_add_ops_never_offers_risky_endpoints(endpoint):
    app, act = ops_app(include=["health", endpoint])
    mcp = app.add_mcp()
    with pytest.raises(ValueError, match="never offers"):
        mcp.add_ops(act, include=[endpoint])


def test_add_ops_checks_names_and_the_actuator():
    app, act = ops_app(include=["health"])
    mcp = app.add_mcp()
    with pytest.raises(ValueError, match="doesn't include it"):
        mcp.add_ops(act, include=["metrics"])
    with pytest.raises(ValueError, match="doesn't know"):
        mcp.add_ops(act, include=["nope"])
    other = Cheema()
    separate = other.add_actuator(port=0)
    with pytest.raises(ValueError, match="own port"):
        other.add_mcp().add_ops(separate, include=["health"])


def test_ops_tools_follow_mcp_auth():
    app, act = ops_app(include=["health", "metrics"])
    mcp = app.add_mcp(auth=fixed_token_auth(TOKEN), resource_url="https://api.example.com/mcp")
    mcp.add_ops(act, include=["health", "metrics"])
    with TestClient(app) as client:
        resp = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert resp.status_code == 401
        headers = {"authorization": f"Bearer {TOKEN}"}
        assert call(client, "get_metrics", headers=headers)["isError"] is False


# -- jobs -----------------------------------------------------------------------------------

def jobs_app(*, allow_writes=False):
    app = Cheema(title="Orders", version="1.2.0")
    ran = []

    @app.every(3600, name="nightly-report")
    def nightly_report():
        ran.append("nightly-report")

    mcp = app.add_mcp(allow_writes=allow_writes)
    return app, mcp, ran


def test_add_jobs_lists_jobs_and_skips_tools_with_nothing_behind_them():
    app, mcp, _ = jobs_app()
    mcp.add_jobs()
    with TestClient(app) as client:
        assert tool_names(client) == ["list_scheduled_jobs"]
        result = call(client, "list_scheduled_jobs")
        jobs = result["structuredContent"]["scheduler"]["jobs"]
        assert [j["name"] for j in jobs] == ["nightly-report"]


def test_get_job_queues_reports_each_queue():
    app = Cheema(title="Orders", version="1.2.0")
    app.add_job_queue(JobQueue(name="mail"), workers=False)
    mcp = app.add_mcp()
    mcp.add_jobs()
    with TestClient(app) as client:
        assert tool_names(client) == ["get_job_queues"]
        result = call(client, "get_job_queues")
        assert result["isError"] is False, result
        assert "mail" in result["structuredContent"]


def test_run_scheduled_job_needs_allow_run_and_allow_writes():
    app, mcp, _ = jobs_app()
    with pytest.raises(ValueError, match="allow_writes=True"):
        mcp.add_jobs(allow_run=True)


def test_run_scheduled_job_runs_the_job_now():
    app, mcp, ran = jobs_app(allow_writes=True)
    mcp.add_jobs(allow_run=True)
    with TestClient(app) as client:
        _, body = rpc(client, "tools/list")
        tools = {t["name"]: t for t in body["result"]["tools"]}
        assert sorted(tools) == ["list_scheduled_jobs", "run_scheduled_job"]
        assert tools["run_scheduled_job"]["annotations"]["readOnlyHint"] is False
        assert tools["run_scheduled_job"]["inputSchema"]["required"] == ["job"]
        result = call(client, "run_scheduled_job", {"job": "nightly-report"})
        assert result["isError"] is False, result
        assert result["structuredContent"]["job"] == "nightly-report"
        assert ran == ["nightly-report"]
        missing = call(client, "run_scheduled_job", {"job": "nope"})
        assert missing["isError"] is True and "404" in missing["content"][0]["text"]


def test_jobs_tools_are_only_reachable_through_mcp():
    app, mcp, _ = jobs_app(allow_writes=True)
    mcp.add_jobs(allow_run=True)
    with TestClient(app) as client:
        assert client.post("/mcp/_cheema/tool/run_scheduled_job?job=nightly-report").status_code == 404


# -- commands -------------------------------------------------------------------------------

def commands_app(*, allow_writes=True):
    app = Cheema(title="Orders", version="1.2.0")
    seen = {}

    @app.command()
    def seed_users(count: int, prefix: str = "user", admins: bool = False, tags: list[str] = ()):  # noqa: B006
        """Create test users."""
        seen.update(count=count, prefix=prefix, admins=admins, tags=list(tags or []))
        return {"created": count}

    @app.command()
    async def check_data():
        """Check the data and return an exit code."""
        return 3

    mcp = app.add_mcp(allow_writes=allow_writes)
    return app, mcp, seen


def test_add_commands_offers_commands_as_tools():
    app, mcp, seen = commands_app()
    mcp.add_commands(["seed-users", "check-data"])
    with TestClient(app) as client:
        _, body = rpc(client, "tools/list")
        tools = {t["name"]: t for t in body["result"]["tools"]}
        assert sorted(tools) == ["check_data", "seed_users"]
        seed = tools["seed_users"]
        assert seed["description"] == "Create test users."
        assert seed["inputSchema"]["required"] == ["count"]
        assert seed["inputSchema"]["properties"]["count"] == {"type": "integer"}
        assert seed["inputSchema"]["properties"]["admins"] == {"type": "boolean", "default": False}
        assert seed["inputSchema"]["properties"]["tags"]["type"] == "array"
        assert seed["annotations"]["readOnlyHint"] is False
        result = call(client, "seed_users", {"count": 3, "admins": True, "tags": ["a", "b"]})
        assert result["isError"] is False, result
        assert result["structuredContent"] == {"command": "seed-users", "result": {"created": 3}}
        assert seen == {"count": 3, "prefix": "user", "admins": True, "tags": ["a", "b"]}
        missing = call(client, "seed_users", {})
        assert missing["isError"] is True and "count" in missing["content"][0]["text"]
        unknown = call(client, "seed_users", {"count": 1, "nope": 1})
        assert unknown["isError"] is True
        failed = call(client, "check_data")
        assert failed["isError"] is True and "exit_code" in failed["content"][0]["text"]


def test_add_commands_needs_allow_writes_and_real_commands():
    app, mcp, _ = commands_app(allow_writes=False)
    with pytest.raises(ValueError, match="allow_writes=True"):
        mcp.add_commands(["seed-users"])
    app, mcp, _ = commands_app()
    with pytest.raises(ValueError, match="doesn't exist"):
        mcp.add_commands(["nope"])
    with pytest.raises(ValueError, match="needs the names"):
        mcp.add_commands([])
