import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from bridge_server import BridgeServer
from assistive.secure_vault import SecureVaultController


ORIGIN = "http://127.0.0.1:8000"
BASE_URL = "http://127.0.0.1:8000"


def _client(server):
    return TestClient(server.build_starlette_app(), base_url=BASE_URL)


def _token(client):
    response = client.get("/api/bridge-token", headers={"Origin": ORIGIN})
    assert response.status_code == 200
    return response.json()["token"]


def test_bridge_http_api_rejects_missing_invalid_and_expired_tokens():
    server = BridgeServer()
    with _client(server) as client:
        headers = {"Origin": ORIGIN}
        assert client.get("/api/history", headers=headers).status_code == 401
        assert client.get(
            "/api/history",
            headers={**headers, "Authorization": "Bearer invalid"},
        ).status_code == 401

        token = _token(client)
        auth_headers = {**headers, "Authorization": f"Bearer {token}"}
        assert client.get("/api/history", headers=auth_headers).status_code == 200

        server._bridge_token_expires_at = time.monotonic() - 1
        assert client.get("/api/history", headers=auth_headers).status_code == 401
        renewed_token = _token(client)
        assert renewed_token != token
        assert client.get(
            "/api/history",
            headers={**headers, "Authorization": f"Bearer {renewed_token}"},
        ).status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/api/status",
        "/api/history",
        "/api/memory",
        "/api/camera/snapshot",
        "/api/vault/status",
        "/api/vault/records",
        "/api/setup/status",
    ],
)
def test_private_http_endpoints_require_authentication(path):
    server = BridgeServer()
    with _client(server) as client:
        response = client.get(path, headers={"Origin": ORIGIN})
        assert response.status_code == 401


def test_desktop_actions_require_authentication_and_valid_payloads():
    server = BridgeServer()
    with _client(server) as client:
        with patch.object(server, "execute_action") as execute_action:
            no_token = client.post(
                "/api/action",
                headers={"Origin": ORIGIN},
                json={"action": "OPEN_URL", "url": "javascript:alert(1)"},
            )
            assert no_token.status_code == 401

            headers = {"Origin": ORIGIN, "Authorization": f"Bearer {_token(client)}"}
            not_object = client.post("/api/action", headers=headers, json=["OPEN_URL"])
            assert not_object.status_code == 400
            invalid_action = client.post(
                "/api/action",
                headers=headers,
                json={"action": "OPEN_URL\n"},
            )
            assert invalid_action.status_code == 400
            execute_action.assert_not_called()


def test_bridge_http_api_rejects_untrusted_origins_and_hosts():
    server = BridgeServer()
    with _client(server) as client:
        assert client.get(
            "/api/bridge-token",
            headers={"Origin": "https://attacker.example"},
        ).status_code == 403
        assert client.get(
            "/api/bridge-token",
            headers={"Origin": ORIGIN, "Host": "attacker.example"},
        ).status_code == 403
        preflight = client.options("/api/history", headers={"Origin": ORIGIN})
        assert preflight.status_code == 204
        assert preflight.headers["Access-Control-Allow-Origin"] == ORIGIN
        assert "*" not in preflight.headers["Access-Control-Allow-Origin"]


def test_bridge_refuses_non_loopback_bind_addresses():
    server = BridgeServer()
    with pytest.raises(ValueError):
        server._configure_loopback_endpoint("0.0.0.0", 8000)
    with pytest.raises(ValueError):
        server._configure_loopback_endpoint("127.0.0.1", 0)


def test_authenticated_websocket_receives_state_and_executes_actions():
    server = BridgeServer()
    with _client(server) as client:
        token = _token(client)
        with patch.object(server, "get_system_telemetry", return_value={"state": "IDLE"}), patch.object(
            server, "execute_action", return_value={"status": "ok"}
        ) as execute_action:
            with client.websocket_connect(
                "/ws", headers={"Origin": ORIGIN, "Host": "127.0.0.1:8000"}
            ) as websocket:
                websocket.send_json({"type": "AUTH", "token": token})
                assert websocket.receive_json()["state"] == "IDLE"
                websocket.send_json({"action": "SELECT_NAV", "tab": "home"})
                update = websocket.receive_json()
                assert update["action_result"] == {"status": "ok"}
                execute_action.assert_called_once_with(
                    "SELECT_NAV", {"action": "SELECT_NAV", "tab": "home"}
                )


def test_websocket_rejects_unauthenticated_client_before_telemetry_or_actions():
    server = BridgeServer()
    with _client(server) as client:
        with patch.object(server, "get_system_telemetry") as telemetry, patch.object(
            server, "execute_action"
        ) as execute_action:
            with client.websocket_connect(
                "/ws", headers={"Origin": ORIGIN, "Host": "127.0.0.1:8000"}
            ) as websocket:
                websocket.send_json({"action": "UNAUTHORIZED_ACTION"})
                with pytest.raises(WebSocketDisconnect):
                    websocket.receive_json()
            telemetry.assert_not_called()
            execute_action.assert_not_called()
            assert not server.connected_clients


def test_websocket_rejects_untrusted_origin_before_acceptance():
    server = BridgeServer()
    with _client(server) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/ws", headers={"Origin": "https://attacker.example"}
            ):
                pass
        assert not server.connected_clients


def test_websocket_rejects_expired_token_before_telemetry():
    server = BridgeServer()
    with _client(server) as client:
        token = _token(client)
        server._bridge_token_expires_at = time.monotonic() - 1
        with patch.object(server, "get_system_telemetry") as telemetry:
            with client.websocket_connect(
                "/ws", headers={"Origin": ORIGIN, "Host": "127.0.0.1:8000"}
            ) as websocket:
                websocket.send_json({"type": "AUTH", "token": token})
                with pytest.raises(WebSocketDisconnect):
                    websocket.receive_json()
            telemetry.assert_not_called()
        assert not server.connected_clients


def test_vault_setup_endpoint_cannot_replace_initialized_vault(tmp_path):
    vault = SecureVaultController(
        db_path=str(tmp_path / "vault.db"),
        verifier_file=str(tmp_path / "verifier.json"),
        master_key_file=str(tmp_path / "master.dpapi"),
    )
    app = SimpleNamespace(
        engine=SimpleNamespace(vault=vault, security=None, local_memory=None)
    )
    server = BridgeServer(sgcube_app=app)
    with _client(server) as client:
        headers = {"Origin": ORIGIN, "Authorization": f"Bearer {_token(client)}"}
        first = client.post(
            "/api/vault/setup",
            headers=headers,
            json={"master_password": "FIRST_MASTER_PASSWORD"},
        )
        assert first.status_code == 200
        assert vault.save_secure_record("existing", "retained secret")

        second = client.post(
            "/api/vault/setup",
            headers=headers,
            json={"master_password": "ATTACKER_REPLACEMENT_PASSWORD"},
        )
        assert second.status_code == 409
        assert vault.retrieve_secure_record("existing") == "retained secret"
        vault.lock()
        assert not vault.authenticate("ATTACKER_REPLACEMENT_PASSWORD")
        assert vault.authenticate("FIRST_MASTER_PASSWORD")
        assert vault.retrieve_secure_record("existing") == "retained secret"


def test_bridge_action_logging_never_prints_payload_secrets(capsys):
    key_manager = SimpleNamespace(
        set_key=lambda slot, key: True,
        get_masked_key=lambda slot: "masked",
    )
    app = SimpleNamespace(engine=SimpleNamespace(key_manager=key_manager))
    server = BridgeServer(sgcube_app=app)
    secret = "never-log-this-api-key"
    server.execute_action("SAVE_API_KEY", {"api_key": secret})
    assert secret not in capsys.readouterr().out
