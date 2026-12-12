"""真实 HIDDriverBridge.exe 的集成测试：握手、后端选择、配置转发和进程生命周期。

这些测试不需要安装驱动，也不发送任何输入。默认后端是 SendInput：没有按键时 arm、disarm 和关闭
都不会向桌面发出事件，所以可以无人看管地验证握手和启用流程。HIDDriver 后端显式用 --backend hiddriver
启动，在没有驱动的机器上验证它拒绝 arm、所有输入动作都被挡下。exe 尚未构建时整组跳过。
"""
from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from input_controller import protocol
from input_controller.actions import ControllerState
from input_controller.bridge_client import HidBridgeClient
from input_controller.config import BridgeConfig, InputConfig
from input_controller.controller import InputController
from input_controller.exceptions import BridgeProcessError, ControllerDisarmed, DriverUnavailable
from conftest import fast_config

REAL_BRIDGE = Path(__file__).resolve().parents[1] / "bin" / "HIDDriverBridge.exe"

pytestmark = [
    pytest.mark.win32,
    pytest.mark.skipif(not REAL_BRIDGE.is_file(), reason="HIDDriverBridge.exe 尚未构建：先运行 bridge/build.cmd"),
]


def start_client(*extra: str) -> HidBridgeClient:
    client = HidBridgeClient([str(REAL_BRIDGE), "--stdio", *extra], startup_timeout=5.0, command_timeout=1.5)
    client.start()
    return client


@pytest.fixture
def controller():
    """默认后端（SendInput）的控制器。"""
    instance = InputController(fast_config(), executable=REAL_BRIDGE)
    yield instance
    try:
        instance.close()
    except Exception:
        pass


@pytest.fixture
def hiddriver_controller():
    """显式选择 HIDDriver 后端的控制器。"""
    instance = InputController(fast_config(), executable=[str(REAL_BRIDGE), "--backend", "hiddriver"])
    yield instance
    try:
        instance.close()
    except Exception:
        pass


def test_default_backend_is_ready_without_a_driver_and_stays_disarmed() -> None:
    """默认后端是 SendInput：握手就是已连接；启动后仍是 DISARMED，必须显式 arm。
    全程不按任何键，所以不会向桌面发出输入。"""
    client = start_client()
    try:
        ready = client.ready_info
        assert ready.protocol == protocol.PROTOCOL_VERSION
        assert ready.key_table_version == protocol.KEY_TABLE_VERSION
        assert ready.bridge_version == "0.1.0"
        assert ready.driver_connected is True
        assert ready.move_to_enabled is False
        assert dict(ready.capabilities) == {
            "relative_move": True, "absolute_move": True, "scroll": False, "key_hold": True, "modifiers": True,
        }
        assert client.call("ping") == {"pong": True}
        status = client.call("status")
        assert status["connected"] is True and status["armed"] is False
        assert status["held_keys"] == [] and status["held_buttons"] == []
        assert client.call("arm") == {"armed": True}
        assert client.call("status")["armed"] is True
        assert client.call("disarm") == {"armed": False, "released": True}
        assert client.call("status")["armed"] is False
    finally:
        exited_by_itself = client.close()
    assert exited_by_itself
    assert client.returncode == 0
    assert client.stderr_tail == ""


def test_controller_arms_with_the_default_backend(controller: InputController) -> None:
    status = controller.start()
    assert status.state is ControllerState.DISARMED  # 启动后默认 DISARMED，驱动连接成功也不自动启用输入
    assert status.driver_connected is True
    controller.arm()
    assert controller.status().state is ControllerState.ARMED
    controller.close()
    final = controller.status()
    assert final.state is ControllerState.STOPPED
    assert final.release_confirmed is True


def test_unknown_backend_is_refused_at_startup() -> None:
    client = HidBridgeClient([str(REAL_BRIDGE), "--stdio", "--backend", "ps2"], startup_timeout=5.0,
                             command_timeout=1.0)
    try:
        with pytest.raises(BridgeProcessError) as info:
            client.start()
        assert info.value.sent is False
        assert client.returncode == 2
        assert "--backend" in client.stderr_tail
    finally:
        # 万一 bridge 真的启动了，也要关掉它，否则它占着单实例锁，后面的测试都起不来。
        try:
            client.close()
        except Exception:
            pass


def test_hiddriver_handshake_matches_the_protocol_and_needs_a_driver() -> None:
    client = start_client("--backend", "hiddriver")
    try:
        ready = client.ready_info
        assert ready.protocol == protocol.PROTOCOL_VERSION
        assert ready.key_table_version == protocol.KEY_TABLE_VERSION
        assert ready.bridge_version == "0.1.0"
        assert ready.driver_connected is False
        assert ready.move_to_enabled is False
        assert dict(ready.capabilities) == {
            "relative_move": True, "absolute_move": True, "scroll": False, "key_hold": True, "modifiers": True,
        }
        assert ready.limits["max_mouse_delta"] == protocol.MAX_MOUSE_DELTA == 127
        assert ready.limits["max_text_length"] == 128
        assert client.call("ping") == {"pong": True}
        status = client.call("status")
        assert status["armed"] is False and status["connected"] is False
        assert status["held_keys"] == [] and status["held_buttons"] == []
        with pytest.raises(Exception) as rejected:
            client.call("arm")
        assert getattr(rejected.value, "code", None) == "DRIVER_UNAVAILABLE"
    finally:
        exited_by_itself = client.close()
    assert exited_by_itself  # stdin 关闭后 bridge 走 EOF 释放流程并干净退出
    assert client.returncode == 0
    assert client.stderr_tail == ""


def test_running_config_reaches_the_bridge() -> None:
    client = start_client(
        "--max-text-length", "64", "--max-hold-ms", "1500", "--press-delay-ms", "12",
        "--type-char-delay-ms", "7", "--move-timeout-ms", "900", "--enable-move-to",
    )
    try:
        limits = client.ready_info.limits
        assert limits["max_text_length"] == 64
        assert limits["max_hold_ms"] == 1500
        assert limits["press_delay_ms"] == 12
        assert limits["type_char_delay_ms"] == 7
        assert limits["move_timeout_ms"] == 900
        assert client.ready_info.move_to_enabled is True
    finally:
        client.close()


def test_config_beyond_the_hard_limits_is_refused_at_startup() -> None:
    client = HidBridgeClient([str(REAL_BRIDGE), "--stdio", "--max-text-length", "999"], startup_timeout=5.0,
                             command_timeout=1.0)
    with pytest.raises(BridgeProcessError) as info:
        client.start()
    assert info.value.sent is False
    assert client.returncode == 2
    assert "max-text-length" in client.stderr_tail


def test_config_is_forwarded_from_the_controller(controller: InputController) -> None:
    base = fast_config()
    config = dataclasses.replace(
        base,
        bridge=dataclasses.replace(base.bridge, press_delay_ms=15, type_char_delay_ms=9, move_timeout_ms=800),
        input=dataclasses.replace(base.input, max_text_length=48, max_key_hold_ms=2000),
        coordinate=dataclasses.replace(base.coordinate, mode="desktop"),
    )
    tuned = InputController(config, executable=REAL_BRIDGE)
    try:
        tuned.start()
        assert tuned.limits == {
            "max_text_length": 48, "max_hold_ms": 2000, "max_mouse_delta": 127,
            "press_delay_ms": 15, "type_char_delay_ms": 9, "move_timeout_ms": 800,
        }
    finally:
        tuned.close()


def test_without_driver_arming_is_refused_and_nothing_is_sent(hiddriver_controller: InputController) -> None:
    controller = hiddriver_controller
    status = controller.start()
    assert status.state is ControllerState.DISARMED  # 启动后默认 DISARMED
    assert status.driver_connected is False
    assert status.last_error.startswith("DRIVER_UNAVAILABLE")
    with pytest.raises(DriverUnavailable):
        controller.arm()
    assert controller.status().state is ControllerState.DISARMED
    with pytest.raises(ControllerDisarmed):
        controller.click()
    controller.close()
    assert controller.status().release_confirmed is True


def test_second_bridge_instance_is_refused(controller: InputController) -> None:
    controller.start()
    second = InputController(fast_config(), executable=REAL_BRIDGE)
    try:
        with pytest.raises(BridgeProcessError):
            second.start()
        assert second.status().state is ControllerState.FAULTED
    finally:
        second.close()  # 从未连上设备：不需要释放
    assert second.status().state is ControllerState.STOPPED


def test_defaults_are_independently_valid() -> None:
    assert InputConfig().max_text_length == 128 and BridgeConfig().press_delay_ms == 30
