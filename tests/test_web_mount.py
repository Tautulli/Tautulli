import asyncio

from tests.web_helpers import make_app, send


def test_status_keeps_its_unprefixed_redirect_for_a_nested_web_root(app_config, monkeypatch):
    app = make_app(app_config, monkeypatch, http_root="/media/tautulli/")

    status = asyncio.run(send(app, "GET", "/media/tautulli/status"))
    redirect = asyncio.run(send(app, "GET", "/status?check=database"))

    assert status.json() == {"result": "success", "message": "Ok"}
    assert redirect.status_code == 303
    assert redirect.headers["Location"] == "http://localhost/media/tautulli/status?check=database"


def test_api_preflight_accepts_case_insensitive_method_and_header_names(app_config, monkeypatch):
    app = make_app(app_config, monkeypatch)

    response = asyncio.run(send(app, "OPTIONS", "/api/v2", headers={
        "Origin": "https://integration.example",
        "Access-Control-Request-Method": "post",
        "Access-Control-Request-Headers": "content-type, x-api-key",
    }))

    assert response.status_code == 204
    assert response.headers["Access-Control-Allow-Origin"] == "https://integration.example"
    assert response.headers["Access-Control-Allow-Credentials"] == "true"
    assert response.headers["Access-Control-Allow-Headers"] == "content-type, x-api-key"
