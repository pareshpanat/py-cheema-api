from cheema import Cheema, PrometheusMiddleware, TestClient
from cheema.observability import _prom_line


def test_labels_are_escaped():
    assert _prom_line("m", {"route": 'a\\b"c\nd'}, 1) == 'm{route="a\\\\b\\"c\\nd"} 1'
    assert _prom_line("m", {"route": "/users/{id}"}, 1) == 'm{route="/users/{id}"} 1'


def test_made_up_methods_share_one_label(tmp_path):
    app, metrics = Cheema(), PrometheusMiddleware()
    app.use_asgi(metrics)

    @app.get("/x")
    async def x():
        return 1

    app.mount_static("/static", str(tmp_path))

    @app.route("PURGE", "/cache")
    async def purge():
        return 1

    child = Cheema()

    @child.route("REPORT", "/r")
    async def report():
        return 1

    app.mount("/sub", child)
    with TestClient(app) as client:
        for n in range(20):
            client.request(f"M{n}", "/x")
            client.request(f"M{n}", "/static/a")
        client.request("PURGE", "/cache")
        client.request("PATCH", "/nowhere")
        client.get("/x")
    methods = {method for method, _, _ in metrics._total}
    assert methods == {"OTHER", "PURGE", "PATCH", "GET"}
