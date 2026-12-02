import http.client
import socket
import ssl
import sys
from types import SimpleNamespace

import pytest

import plexpy
from plexpy import webstart


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    original_connect = socket.socket.connect

    def connect(sock, address):
        if isinstance(address, tuple) and address[0] == "127.0.0.1":
            return original_connect(sock, address)
        raise RuntimeError("only loopback connections are permitted in these tests")

    monkeypatch.setattr(socket.socket, "connect", connect)


@pytest.fixture
def web_server(app_config, monkeypatch):
    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            assert (await receive())["type"] == "lifespan.startup"
            await send({"type": "lifespan.startup.complete"})
            assert (await receive())["type"] == "lifespan.shutdown"
            await send({"type": "lifespan.shutdown.complete"})
            return
        if scope["path"] == "/restart":
            webstart.restart()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ready"})

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    app_config.HTTP_HOST = "127.0.0.1"
    monkeypatch.setattr(plexpy, "HTTP_PORT", port)
    monkeypatch.setattr(plexpy, "HTTP_ROOT", "/")
    monkeypatch.setattr(plexpy, "SIGNAL", None)
    monkeypatch.setitem(sys.modules, "plexpy.webapp", SimpleNamespace(create_app=lambda options: app))
    try:
        yield port
    finally:
        webstart.stop()


def _get(port, path="/", context=None):
    if context:
        connection = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=2)
    else:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def test_request_can_schedule_restart_before_the_server_drains(web_server):
    webstart.start()

    assert _get(web_server, "/restart") == (200, b"ready")
    assert plexpy.SIGNAL == "restart-web"
    webstart.stop()

    with pytest.raises(OSError):
        _get(web_server)

    webstart.start()
    assert _get(web_server) == (200, b"ready")


def test_start_surfaces_a_bind_failure(web_server, monkeypatch):
    alerts = []
    monkeypatch.setattr(plexpy, "alert_message", alerts.append)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", web_server))
        listener.listen()
        with pytest.raises(SystemExit) as error:
            webstart.start()

    assert error.value.code == 1
    assert alerts and str(web_server) in alerts[0]


@pytest.mark.skipif(not ssl.HAS_TLSv1_3, reason="TLS 1.3 is unavailable")
def test_server_uses_configured_minimum_tls_version(web_server, app_config, tmp_path):
    app_config.ENABLE_HTTPS = 1
    app_config.HTTPS_CREATE_CERT = 1
    app_config.HTTPS_CERT = str(tmp_path / "server.crt")
    app_config.HTTPS_KEY = str(tmp_path / "server.key")
    app_config.HTTPS_MIN_TLS_VERSION = "TLSv1.3"
    app_config.HTTPS_IP = "127.0.0.1"

    webstart.start()
    context = ssl.create_default_context(cafile=app_config.HTTPS_CERT)
    assert _get(web_server, context=context) == (200, b"ready")

    context.maximum_version = ssl.TLSVersion.TLSv1_2
    with pytest.raises((ssl.SSLError, ConnectionResetError)):
        _get(web_server, context=context)
