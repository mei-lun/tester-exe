"""HidBridgeClient：握手、请求配对、超时、崩溃和协议错误的处理。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from input_controller import protocol
from input_controller.bridge_client import HidBridgeClient
from input_controller.exceptions import BridgeCallError, BridgeProcessError, BridgeProtocolError, BridgeResponseTimeout
from conftest import fake_command, wait_until


@pytest.fixture
def make_client(tmp_path: Path):
    clients: list[HidBridgeClient] = []

    def make(*args: Any, **options: Any) -> HidBridgeClient:
        options.setdefault("startup_timeout", 3.0)
        options.setdefault("command_timeout", 1.0)
        client = HidBridgeClient(fake_command(tmp_path / f"log-{len(clients)}.log", *args), **options)
        clients.append(client)
        return client

    yield make
    for client in clients:
        client.close()


def test_ready_handshake_and_calls(make_client: Any) -> None:
    client: HidBridgeClient = make_client()
    ready = client.start()
    assert ready.protocol == protocol.PROTOCOL_VERSION
    assert ready.key_table_version == protocol.KEY_TABLE_VERSION
    assert ready.driver_connected is True
    assert ready.capabilities["scroll"] is False
    assert client.call("ping") == {"pong": True}
    assert client.call("status", timeout=0.5)["armed"] is False
    with pytest.raises(BridgeCallError) as rejected:
        client.call("click", {"button": "left"})
    assert rejected.value.code == "NOT_ARMED"
    assert client.call("arm") == {"armed": True}
    assert client.call("click", {"button": "left"}) == {"completed": True}


@pytest.mark.parametrize("option", ["--protocol", "--key-table"])
def test_handshake_version_mismatch_is_fatal(make_client: Any, option: str) -> None:
    client: HidBridgeClient = make_client(option, "99")
    with pytest.raises(BridgeProtocolError, match="不一致"):
        client.start()
    assert client.broken is not None
    with pytest.raises(BridgeProtocolError):  # 之后的调用立即失败，不再等待
        client.call("ping")
    wait_until(lambda: client.returncode is not None)  # 握手失败的 bridge 被结束


def test_unparsable_output_breaks_the_client(make_client: Any) -> None:
    client: HidBridgeClient = make_client("--garbage")
    try:
        client.start()  # ready 与坏行几乎同时到达，握手能否成功取决于时序
    except BridgeProtocolError:
        pass
    with pytest.raises(BridgeProtocolError):
        client.call("ping")
    assert client.broken is not None


def test_unexpected_message_shape_breaks_the_client(make_client: Any) -> None:
    client: HidBridgeClient = make_client("--extra-line", '{"foo": 1}')
    client.start()
    try:
        client.call("ping")
    except BridgeProcessError:
        pass  # 响应与坏行几乎同时到达，第一次调用成功与否取决于时序
    wait_until(lambda: client.broken is not None)
    with pytest.raises(BridgeProtocolError):
        client.call("ping")


def test_response_id_mismatch_is_a_protocol_error(make_client: Any) -> None:
    client: HidBridgeClient = make_client("--id-shift", "5")
    client.start()
    with pytest.raises(BridgeProcessError, match="对不上"):
        client.call("ping")
    assert client.broken is not None


def test_bridge_exit_during_a_call_marks_the_result_as_sent(make_client: Any) -> None:
    client: HidBridgeClient = make_client("--exit-on", "click")
    client.start()
    with pytest.raises(BridgeProcessError) as crashed:
        client.call("click", {"button": "left"})
    assert crashed.value.sent is True
    wait_until(lambda: client.returncode is not None)
    assert client.returncode == 3
    with pytest.raises(BridgeProcessError) as again:
        client.call("ping")
    assert again.value.sent is False


def test_bridge_that_never_says_ready_fails_startup(make_client: Any) -> None:
    client: HidBridgeClient = make_client("--never-ready", startup_timeout=0.5)
    with pytest.raises(BridgeProcessError, match="ready"):
        client.start()
    assert client.running is False


def test_missing_executable_fails_startup(tmp_path: Path) -> None:
    client = HidBridgeClient([str(tmp_path / "missing.exe")], startup_timeout=1.0, command_timeout=1.0)
    with pytest.raises(BridgeProcessError) as info:
        client.start()
    assert info.value.sent is False


def test_late_response_is_discarded_and_never_matched_to_the_next_request(make_client: Any, caplog: pytest.LogCaptureFixture) -> None:
    client: HidBridgeClient = make_client("--hang-on", "click")
    client.start()
    client.call("arm")
    with pytest.raises(BridgeResponseTimeout):
        client.call("click", {"button": "left"}, timeout=0.3)
    assert client.call("ping") == {"pong": True}
    assert client.stale_responses == 1
    assert "丢弃迟到" in caplog.text


def test_stderr_is_drained_and_kept(make_client: Any) -> None:
    client: HidBridgeClient = make_client("--stderr-text", "fake bridge diagnostic")
    client.start()
    wait_until(lambda: "fake bridge diagnostic" in client.stderr_tail)


def test_events_are_delivered_to_the_callback(make_client: Any) -> None:
    events: list[dict[str, Any]] = []
    client: HidBridgeClient = make_client("--expire-holds-after-ms", "100", on_event=events.append)
    client.start()
    client.call("arm")
    client.call("key_down", {"key": "A"})
    wait_until(lambda: any(event.get("event") == "hold_expired" for event in events))
    assert all("id" not in event for event in events)


def test_ops_outside_the_whitelist_are_refused_locally(make_client: Any) -> None:
    client: HidBridgeClient = make_client()
    client.start()
    with pytest.raises(ValueError):
        client.call("exec", {"cmd": "calc"})
    assert client.call("status")["armed"] is False


def test_oversized_request_is_refused_before_sending(make_client: Any) -> None:
    client: HidBridgeClient = make_client()
    client.start()
    with pytest.raises(BridgeProtocolError) as info:
        client.call("type_text", {"text": "x" * 5000})
    assert info.value.sent is False


def test_request_ids_increase_and_are_reported_when_sent(make_client: Any) -> None:
    client: HidBridgeClient = make_client()
    client.start()
    sent: list[int] = []
    for _ in range(3):
        client.call("ping", on_sent=sent.append)
    assert sent == [1, 2, 3]
