"""``max_file_size=`` on a route has to let a file of that size in."""
from cheema import Cheema, File, TestClient, UploadFile


def _client():
    app = Cheema(max_body_bytes=1000)

    @app.post("/big", max_file_size=500_000)
    def big(f: UploadFile = File()):
        return {"size": f.size}

    @app.post("/capped", max_file_size=500_000, max_body_bytes=2000)
    def capped(f: UploadFile = File()):
        return {"size": f.size}

    @app.post("/json", max_file_size=500_000)
    def other(body: dict):
        return {}

    return TestClient(app)


def _post(client, path, size):
    return client.post(path, files={"f": ("a.bin", b"0" * size)}).status_code


def test_max_file_size_lifts_the_body_limit_for_an_upload():
    client = _client()
    assert _post(client, "/big", 400_000) == 200
    assert _post(client, "/big", 600_000) == 413


def test_the_routes_own_body_limit_still_wins():
    assert _post(_client(), "/capped", 10_000) == 413


def test_other_bodies_keep_the_apps_limit():
    assert _client().post("/json", json={"a": "x" * 5000}).status_code == 413
