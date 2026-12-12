"""InputController：状态机、唯一动作队列、安全停止和故障处理。

全部通过假 bridge 运行，不需要安装驱动；对应方案文档测试矩阵里不依赖真实设备的条目。
"""
from __future__ import annotations

import dataclasses
import logging
import time
from concurrent.futures import CancelledError
from pathlib import Path
from typing import Any

import pytest

from input_controller import protocol
from input_controller.actions import ActionStatus, ControllerState, InputAction
from input_controller.config import LoggingConfig
from input_controller.controller import InputController, SyncInputController
from input_controller.exceptions import (
    ActionFailed,
    ActionOutcomeUnknown,
    ActionRejected,
    ActionTimeout,
    BridgeProcessError,
    BridgeProtocolError,
    ControllerDisarmed,
    ControllerFaulted,
    CoordinatesUnverified,
    DriverStateUnknown,
    DriverUnavailable,
    InputControllerError,
    NotStartedError,
    QueueFull,
    UnsupportedOperation,
)
from conftest import fast_config, fake_command, read_log, startup_record, wait_until


def ops(log: Path) -> list[str]:
    return [record["op"] for record in read_log(log)]


def test_starts_disarmed_and_refuses_input_until_armed(make_controller: Any) -> None:
    controller, log = make_controller()
    assert controller.status().state is ControllerState.STOPPED
    with pytest.raises(NotStartedError):
        controller.click()
    controller.start()
    status = controller.status()
    assert status.state is ControllerState.DISARMED  # 启动后默认 DISARMED
    assert status.driver_connected is True
    assert status.bridge_version == "fake-0.1.0"
    with pytest.raises(ControllerDisarmed):
        controller.click()
    assert ops(log) == []


def test_missing_driver_blocks_arming(make_controller: Any) -> None:
    controller, log = make_controller("--driver-missing")
    controller.start()
    status = controller.status()
    assert status.state is ControllerState.DISARMED
    assert status.driver_connected is False
    assert status.last_error.startswith("DRIVER_UNAVAILABLE")
    with pytest.raises(DriverUnavailable):
        controller.arm()
    assert controller.status().state is ControllerState.DISARMED
    with pytest.raises(ControllerDisarmed):
        controller.click()
    assert ops(log) == ["arm"]


def test_actions_are_serialized_through_one_queue(make_controller: Any) -> None:
    controller, log = make_controller()
    controller.start()
    controller.arm()
    futures = [
        controller.click("left"),
        controller.key_tap("a"),
        controller.key_tap("s", ["ctrl", "SHIFT"]),
        controller.type_text("Hi!"),
        controller.move_relative(10, -5),
    ]
    results = [future.result(5) for future in futures]
    assert [result.status for result in results] == [ActionStatus.COMPLETED] * 5
    assert [result.op for result in results] == ["click", "key_tap", "key_tap", "type_text", "move_relative"]
    assert [result.request_id for result in results] == [2, 3, 4, 5, 6]
    assert all(result.started_at is not None and result.finished_at >= result.started_at for result in results)
    assert results[3].data["typed"] == 3
    requests = read_log(log)
    assert [request["id"] for request in requests] == [1, 2, 3, 4, 5, 6]
    assert [request["op"] for request in requests] == ["arm", "click", "key_tap", "key_tap", "type_text", "move_relative"]
    assert requests[1]["args"] == {"button": "left"}
    assert requests[2]["args"] == {"key": "A"}  # 键名规范化成大写
    assert requests[3]["args"] == {"key": "S", "modifiers": ["LEFTCTRL", "LEFTSHIFT"]}
    assert requests[4]["args"] == {"text": "Hi!"}
    assert requests[5]["args"] == {"dx": 10, "dy": -5}
    assert controller.status().queue_depth == 0


def test_full_queue_rejects_new_actions_without_blocking(make_controller: Any) -> None:
    controller, log = make_controller("--slow-ms", "300", config=fast_config(queue_capacity=1))
    controller.start()
    controller.arm()
    first = controller.click()
    wait_until(lambda: "click" in ops(log))  # 第一个动作已被队列线程取走并在执行
    second = controller.click()  # 占满队列里唯一的位置
    started = time.monotonic()
    with pytest.raises(QueueFull):
        controller.click()
    assert time.monotonic() - started < 0.2  # reject_new：立即返回，不阻塞调用线程
    assert first.result(5).completed and second.result(5).completed


def test_stop_and_release_pauses_the_queue_and_can_resume(make_controller: Any) -> None:
    controller, log = make_controller("--slow-ms", "300")
    controller.start()
    controller.arm()
    in_flight = controller.click()
    wait_until(lambda: "click" in ops(log))
    queued = [controller.click() for _ in range(3)]
    controller.stop_and_release()
    status = controller.status()
    assert status.state is ControllerState.DISARMED
    assert status.release_confirmed is True
    assert in_flight.result(5).completed  # 正在执行的动作跑完了
    for future in queued:  # 尚未开始的动作被取消
        with pytest.raises(CancelledError):
            future.result(5)
    with pytest.raises(ControllerDisarmed):
        controller.click()
    assert ops(log) == ["arm", "click", "disarm", "release_all"]
    controller.arm()  # 可以重新 arm 恢复
    assert controller.click().result(5).completed


def test_disarm_releases_and_rejects_new_actions(make_controller: Any) -> None:
    controller, log = make_controller()
    controller.start()
    controller.arm()
    controller.key_down("a").result(5)
    controller.disarm()
    assert controller.status().state is ControllerState.DISARMED
    assert controller.status().held_keys == ()
    with pytest.raises(ControllerDisarmed):
        controller.key_tap("b")
    controller.disarm()  # 已经是 DISARMED：不再与 bridge 通讯
    assert ops(log) == ["arm", "key_down", "disarm"]


def test_close_releases_and_shuts_the_bridge_down(make_controller: Any) -> None:
    controller, log = make_controller()
    controller.start()
    controller.arm()
    controller.key_down("a")
    wait_until(lambda: controller.status().held_keys == ("A",))
    controller.close()
    status = controller.status()
    assert status.state is ControllerState.STOPPED
    assert status.release_confirmed is True
    assert ops(log) == ["arm", "key_down", "release_all", "shutdown"]
    controller.close()  # 幂等
    controller.start()  # 同一实例可以重新启动
    assert controller.status().state is ControllerState.DISARMED


def test_invalid_arguments_never_reach_the_bridge(make_controller: Any) -> None:
    controller, log = make_controller()
    controller.start()
    controller.arm()
    for call in (
        lambda: controller.move_relative(128, 0),
        lambda: controller.move_relative(-128, 0),
        lambda: controller.move_relative(1.5, 0),
        lambda: controller.move_relative(True, 0),
        lambda: controller.click("thumb"),
        lambda: controller.click("LEFT"),
        lambda: controller.click(x=5),
        lambda: controller.click(y=5),
        lambda: controller.key_tap("FOO"),
        lambda: controller.key_tap("a", ["b"]),
        lambda: controller.key_tap("a", ["CONTROL"]),
        lambda: controller.key_up(""),
        lambda: controller.type_text("中文"),
        lambda: controller.type_text("x" * 129),
        lambda: controller.type_text("a\rb"),
        lambda: controller.move_to(10, 10, "window"),
        lambda: controller.scroll(0, 3),
    ):
        with pytest.raises((ValueError, UnsupportedOperation)):
            call()
    assert ops(log) == ["arm"]
    assert controller.status().state is ControllerState.ARMED


def test_absolute_coordinates_stay_disabled_until_verified(make_controller: Any) -> None:
    controller, log = make_controller()
    controller.start()
    controller.arm()
    with pytest.raises(CoordinatesUnverified):
        controller.move_to(10, 20)
    with pytest.raises(CoordinatesUnverified):
        controller.click("left", 10, 20)
    assert controller.move_relative(1, 1).result(5).completed  # 相对移动不受影响
    assert ops(log) == ["arm", "move_relative"]


def test_absolute_coordinates_in_desktop_mode(make_controller: Any) -> None:
    controller, log = make_controller(config=fast_config(coordinate_mode="desktop"))
    controller.start()
    controller.arm()
    moved = controller.move_to(100, 200).result(5)
    assert moved.completed and moved.data == {"completed": True, "x": 100, "y": 200}
    clicked = controller.click("right", 100, 200).result(5)
    assert clicked.completed
    assert [request["args"] for request in read_log(log)[1:]] == [
        {"x": 100, "y": 200},
        {"button": "right", "x": 100, "y": 200},
    ]


def test_running_config_is_forwarded_to_the_bridge(make_controller: Any) -> None:
    controller, log = make_controller(config=fast_config(coordinate_mode="desktop"))
    controller.start()
    argv = startup_record(log)["argv"]
    for expected in ("--stdio", "--enable-move-to", "--max-text-length", "--max-hold-ms", "--move-timeout-ms"):
        assert expected in argv
    assert argv[argv.index("--max-text-length") + 1] == "128"
    assert argv[argv.index("--press-delay-ms") + 1] == "0"


def test_runtime_actions_are_validated_before_execution(make_controller: Any) -> None:
    controller, log = make_controller()
    controller.start()
    controller.arm()
    done = controller.submit(InputAction("a1", "key_tap", target_category="login", key="enter")).result(5)
    assert done.completed and done.action_id == "a1"

    def submit(action: Any) -> Any:
        return controller.submit(action).result(5)

    rejected = submit(InputAction("a2", "key_tap", key="NOPE"))
    assert rejected.status is ActionStatus.REJECTED and rejected.error_code == "INVALID_ARGUMENT"
    rejected = submit(InputAction("a3", "type_text", text="中文"))
    assert rejected.error_code == "INVALID_ARGUMENT"
    rejected = submit(InputAction("a4", "click", screen_x=5, screen_y=6))
    assert rejected.status is ActionStatus.REJECTED and rejected.error_code == "COORDINATES_UNVERIFIED"
    rejected = submit(InputAction("a5", "scroll"))  # 不在 submit 支持的种类里
    assert rejected.status is ActionStatus.REJECTED
    rejected = submit(InputAction("", "key_tap", key="a"))
    assert rejected.status is ActionStatus.REJECTED
    rejected = submit("key_tap")
    assert rejected.status is ActionStatus.REJECTED and rejected.action_id == ""
    stale = time.monotonic() - 1
    expired = submit(InputAction("a6", "type_text", text="hi", deadline_monotonic=stale))
    assert expired.status is ActionStatus.REJECTED and expired.error_code == protocol.CODE_EXPIRED
    assert [request["args"] for request in read_log(log)] == [{}, {"key": "ENTER"}]


def test_guard_can_reject_actions_without_stopping_the_queue(make_controller: Any) -> None:
    seen: list[str] = []

    def guard(action: InputAction) -> bool:
        seen.append(action.kind)
        if action.kind == "type_text":
            raise RuntimeError("boom")
        return action.kind != "key_tap"

    controller, log = make_controller(guard=guard)
    controller.start()
    controller.arm()
    assert controller.click().result(5).completed
    rejected = controller.key_tap("a").result(5)
    assert rejected.status is ActionStatus.REJECTED and rejected.error_code == protocol.CODE_GUARD_REJECTED
    broken = controller.type_text("x").result(5)
    assert broken.status is ActionStatus.REJECTED and broken.error_code == protocol.CODE_GUARD_ERROR
    assert seen == ["click", "key_tap", "type_text"]
    assert controller.status().state is ControllerState.ARMED
    assert ops(log) == ["arm", "click"]


def test_bridge_rejection_keeps_the_controller_armed(make_controller: Any) -> None:
    controller, _ = make_controller("--fail", "click:INVALID_ARGUMENT")
    controller.start()
    controller.arm()
    result = controller.click().result(5)
    assert result.status is ActionStatus.REJECTED and result.error_code == "INVALID_ARGUMENT"
    with pytest.raises(ActionRejected):
        result.raise_for_status()
    assert controller.status().state is ControllerState.ARMED
    assert controller.key_tap("a").result(5).completed


@pytest.mark.parametrize(
    "code, released",
    [("DRIVER_ERROR", True), ("DRIVER_ERROR", False), ("DRIVER_UNAVAILABLE", True), ("ACTION_TIMEOUT", True)],
)
def test_execution_failures_disarm_and_report_release(make_controller: Any, code: str, released: bool) -> None:
    controller, _ = make_controller("--fail", f"click:{code}:{str(released).lower()}")
    controller.start()
    controller.arm()
    result = controller.click().result(5)
    assert result.status is ActionStatus.FAILED and result.error_code == code
    assert result.data["released"] is released
    with pytest.raises(ActionFailed):
        result.raise_for_status()
    if code == "DRIVER_UNAVAILABLE":
        with pytest.raises(DriverUnavailable):
            result.raise_for_status()
    status = controller.status()
    assert status.state is ControllerState.DISARMED
    assert status.release_confirmed is released
    assert status.driver_connected is (code != "DRIVER_UNAVAILABLE")
    assert status.queue_depth == 0
    with pytest.raises(ControllerDisarmed):
        controller.click()
    if code == "DRIVER_UNAVAILABLE":
        with pytest.raises(DriverUnavailable):  # 设备仍然缺失
            controller.arm()
    else:
        controller.arm()  # 重新 arm 之后恢复
        assert controller.status().state is ControllerState.ARMED


def test_lost_ack_is_unknown_and_never_resent(make_controller: Any, caplog: pytest.LogCaptureFixture) -> None:
    controller, log = make_controller("--hang-on", "click")
    controller.start()
    controller.arm()
    result = controller.click().result(5)
    assert result.status is ActionStatus.UNKNOWN and result.error_code == protocol.CODE_TIMEOUT
    with pytest.raises(ActionTimeout):
        result.raise_for_status()
    status = controller.status()
    assert status.state is ControllerState.FAULTED and status.release_confirmed is False
    with pytest.raises(ControllerFaulted):
        controller.arm()
    with pytest.raises(ControllerFaulted):
        controller.click()
    with caplog.at_level(logging.WARNING, logger="input_controller"):
        controller.stop_and_release()
    assert controller.status().release_confirmed is True  # 迟到的响应被丢弃，释放仍然得到确认
    assert "丢弃迟到" in caplog.text
    controller.close()
    assert ops(log).count("click") == 1  # 没有重发
    assert controller.status().state is ControllerState.STOPPED


def test_bridge_crash_leaves_device_state_unknown(make_controller: Any) -> None:
    controller, _ = make_controller("--exit-on", "click")
    controller.start()
    controller.arm()
    result = controller.click().result(5)
    assert result.status is ActionStatus.UNKNOWN and result.error_code == protocol.CODE_BRIDGE_EXITED
    with pytest.raises(ActionOutcomeUnknown):
        result.raise_for_status()
    assert controller.status().state is ControllerState.FAULTED
    with pytest.raises(DriverStateUnknown):
        controller.stop_and_release()
    with pytest.raises(DriverStateUnknown):
        controller.close()
    status = controller.status()
    assert status.state is ControllerState.STOPPED and status.release_confirmed is False
    controller.close()


def test_held_keys_and_buttons_are_tracked(make_controller: Any) -> None:
    controller, _ = make_controller("--expire-holds-after-ms", "400")
    controller.start()
    controller.arm()
    controller.key_down("ctrl").result(5)
    controller.key_down("a").result(5)
    controller.button_down("left").result(5)
    status = controller.status()
    assert status.held_keys == ("A", "LEFTCTRL") and status.held_buttons == ("left",)
    controller.key_up("a").result(5)
    assert controller.status().held_keys == ("LEFTCTRL",)
    wait_until(lambda: not controller.status().held_keys and not controller.status().held_buttons)  # 看门狗到期
    assert controller.status().state is ControllerState.ARMED
    controller.button_down("middle").result(5)
    assert controller.refresh_status().held_buttons == ("middle",)


def test_bridge_that_stopped_accepting_input_is_followed(make_controller: Any) -> None:
    controller, _ = make_controller("--status-armed", "false")
    controller.start()
    controller.arm()
    assert controller.refresh_status().state is ControllerState.DISARMED
    with pytest.raises(ControllerDisarmed):
        controller.click()


def test_status_subscriptions_follow_the_state_machine(make_controller: Any) -> None:
    controller, _ = make_controller()
    states: list[ControllerState] = []
    unsubscribe = controller.subscribe(lambda status: states.append(status.state))
    controller.start()
    controller.arm()
    controller.click().result(5)
    controller.disarm()
    unsubscribe()
    count = len(states)
    controller.close()
    assert states[0] is ControllerState.CONNECTING
    assert states[-1] is ControllerState.DISARMED
    assert ControllerState.ARMED in states
    assert len(states) == count  # 退订之后不再收到通知


def test_text_payload_is_not_logged_by_default(make_controller: Any, caplog: pytest.LogCaptureFixture) -> None:
    controller, _ = make_controller()
    controller.start()
    controller.arm()
    with caplog.at_level(logging.DEBUG, logger="input_controller"):
        controller.type_text("s3cret").result(5)
    assert "s3cret" not in caplog.text
    assert "type_text" in caplog.text


def test_text_payload_can_be_logged_explicitly(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    config = dataclasses.replace(fast_config(), logging=LoggingConfig(record_text_payload=True))
    controller = InputController(config, executable=fake_command(tmp_path / "bridge.log"))
    try:
        controller.start()
        controller.arm()
        with caplog.at_level(logging.DEBUG, logger="input_controller"):
            controller.type_text("visible").result(5)
        assert "visible" in caplog.text
    finally:
        controller.close()


def test_sync_wrapper_goes_through_the_same_queue(make_controller: Any) -> None:
    controller, _ = make_controller()
    sync = SyncInputController(controller, timeout=5)
    sync.start()
    sync.arm()
    assert sync.click().completed
    assert sync.type_text("ok").data["typed"] == 2
    assert sync.key_tap("c", ["ctrl"]).completed
    with pytest.raises(ValueError):
        sync.move_relative(999, 0)
    sync.disarm()
    with pytest.raises(ControllerDisarmed):
        sync.click()


def test_min_action_interval_is_enforced(make_controller: Any) -> None:
    controller, _ = make_controller(config=fast_config(min_action_interval_ms=120))
    controller.start()
    controller.arm()
    first = controller.click().result(5)
    second = controller.click().result(5)
    third = controller.click().result(5)
    assert second.started_at - first.started_at >= 0.11
    assert third.started_at - second.started_at >= 0.11


def test_lifetime_rules(make_controller: Any) -> None:
    controller, _ = make_controller()
    with pytest.raises(NotStartedError):
        controller.arm()
    with pytest.raises(NotStartedError):
        controller.click()
    with pytest.raises(NotStartedError):
        controller.disarm()
    controller.start()
    with pytest.raises(InputControllerError):
        controller.start()
    controller.close()
    with pytest.raises(NotStartedError):
        controller.click()
    controller.start()
    assert controller.status().state is ControllerState.DISARMED


def test_context_manager_closes_the_controller(tmp_path: Path) -> None:
    log = tmp_path / "bridge.log"
    with InputController(fast_config(), executable=fake_command(log)) as controller:
        controller.arm()
        assert controller.click().result(5).completed
    assert controller.status().state is ControllerState.STOPPED
    assert ops(log) == ["arm", "click", "release_all", "shutdown"]

    with pytest.raises(RuntimeError):  # 块内已有异常时，关闭不覆盖它
        with InputController(fast_config(), executable=fake_command(log)) as controller:
            raise RuntimeError("boom")
    assert controller.status().state is ControllerState.STOPPED


@pytest.mark.parametrize(
    "bridge_args, error",
    [(("--protocol", "99"), BridgeProtocolError), (("--key-table", "7"), BridgeProtocolError),
     (("--never-ready",), BridgeProcessError)],
)
def test_handshake_failure_faults_the_controller(make_controller: Any, bridge_args: tuple, error: type) -> None:
    controller, _ = make_controller(*bridge_args)
    with pytest.raises(error):
        controller.start()
    status = controller.status()
    assert status.state is ControllerState.FAULTED and status.last_error
    with pytest.raises(ControllerFaulted):
        controller.arm()
    controller.close()  # 从未连上设备：不需要释放
    assert controller.status().state is ControllerState.STOPPED
    with pytest.raises(error):  # 可以重试；假 bridge 的行为不变，所以仍然失败
        controller.start()
    assert controller.status().state is ControllerState.FAULTED
