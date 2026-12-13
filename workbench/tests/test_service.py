"""识别服务：线程生命周期、运行时设置、最新帧替换和结果交付。"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace

import numpy as np
import pytest
from synthetic_scene import Placement, compose

from screenshot_recognition import service as svc
from screenshot_recognition.config import ConfigError, default_config, parse_config, with_interval
from screenshot_recognition.matcher import Matcher
from screenshot_recognition.models import Detection, Frame, RecognitionResult
from screenshot_recognition.process_picker import WindowInfo, WindowLostError
from screenshot_recognition.window_capture import WindowNotCapturableError
from screenshot_recognition.service import RecognitionService, ServiceError, State
from screenshot_recognition.template_store import TemplateStore

SIZE = (240, 160)


def scene(*placements, seed=22):
    return compose(*SIZE, placements, seed=seed)[0]


SOURCE = scene(Placement("hero", 20, 20), Placement("enemy", 120, 60), seed=11)
HERO_CROP = SOURCE[20:64, 20:64].copy()  # 模板四周带了不同背景的像素
ENEMY_CROP = SOURCE[60:104, 120:164].copy()
TARGET_FRAME = scene(Placement("hero", 150, 90), Placement("enemy", 30, 30))


class FakeTarget:
    """WindowTarget 的替身；validate_after 次之后开始失效。"""

    def __init__(self, validate_after: int | None = None) -> None:
        self.hwnd, self.pid = 4321, 77
        self.validate_after = validate_after
        self.validations = 0

    def validate(self) -> None:
        self.validations += 1
        if self.validate_after is not None and self.validations > self.validate_after:
            raise WindowLostError("窗口句柄已失效: hwnd=4321")


class FrameSource:
    """给采样线程用的假截图函数，记录每次采集的时刻。"""

    def __init__(self, image: np.ndarray = TARGET_FRAME) -> None:
        self.image = image
        self.times: list[float] = []
        self.gate: threading.Event | None = None

    def __call__(self, hwnd, backend, area, **kwargs) -> np.ndarray:
        self.times.append(time.monotonic())
        if self.gate is not None:
            self.gate.wait(10)
        return self.image


def wait_until(predicate, timeout: float = 5.0, message: str = "条件未在超时内满足") -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(message)


@pytest.fixture
def store(tmp_path) -> TemplateStore:
    library = TemplateStore(tmp_path / "templates")
    library.create_category("英雄", category_id="hero")
    library.create_category("敌人", category_id="enemy")
    return library


def add_template(store: TemplateStore, crop: np.ndarray, category: str) -> str:
    record = store.add_template(crop, category, source_size=SIZE, bbox=(0, 0, crop.shape[1], crop.shape[0]))
    return record.template_id


def make_service(store: TemplateStore, tmp_path, **kwargs) -> tuple[RecognitionService, list]:
    saved: list = []
    config = kwargs.pop("config", default_config())
    service = RecognitionService(config, store, on_config_changed=saved.append, **kwargs)
    return service, saved


class TestStartAndStop:
    def test_start_without_templates_does_not_enter_recognition(self, store, tmp_path):
        service, _ = make_service(store, tmp_path)
        with pytest.raises(ServiceError):
            service.start()
        assert service.state is State.STOPPED
        assert service._recognition_thread is None

    def test_start_reports_problem_files_but_still_runs(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        broken = add_template(store, ENEMY_CROP, "enemy")
        (store.category_dir("enemy") / f"{broken}.png").unlink()
        service, _ = make_service(store, tmp_path)
        problems = service.start()
        assert len(problems) == 1 and "不存在" in problems[0].reason
        assert service.state is State.RUNNING
        statuses = drain(service.take_status)
        assert any("模板库问题" in status.message for status in statuses)
        assert any("1 张可用模板" in status.message for status in statuses)
        assert service.stop() == []

    def test_only_broken_templates_blocks_start(self, store, tmp_path):
        template_id = add_template(store, HERO_CROP, "hero")
        (store.category_dir("hero") / f"{template_id}.png").write_bytes(b"broken")
        service, _ = make_service(store, tmp_path)
        with pytest.raises(ServiceError) as info:
            service.start()
        assert info.value.problems and service.state is State.STOPPED

    def test_disabled_categories_do_not_count_as_available(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        store.set_category_enabled("hero", False)
        service, _ = make_service(store, tmp_path)
        with pytest.raises(ServiceError):
            service.start()

    def test_double_start_is_rejected(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        service.start()
        try:
            with pytest.raises(ServiceError):
                service.start()
        finally:
            assert service.stop() == []

    def test_stop_when_stopped_is_harmless(self, store, tmp_path):
        service, _ = make_service(store, tmp_path)
        assert service.stop() == [] and service.state is State.STOPPED

    def test_stop_joins_threads_and_closes_the_pipeline(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        service.start()
        threads = (service._recognition_thread,)
        assert service.stop() == []
        assert all(not thread.is_alive() for thread in threads)
        assert service.submit_frame(SOURCE) is False, "停止后不再接收帧"

    def test_restart_after_stop_works(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        results: list = []
        service.on_result(results.append)
        for attempt in range(3):
            service.start()
            service.submit_frame(TARGET_FRAME)
            wait_until(lambda: len(results) == attempt + 1)
            assert results[-1].detections, "每次重启后都应正常识别"
            assert service.stop() == []
        assert service.state is State.STOPPED

    def test_thread_stuck_in_capture_is_reported_not_killed(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        source = FrameSource()
        gate = threading.Event()
        source.gate = gate
        service, _ = make_service(store, tmp_path, capture_fn=source)
        service.start(FakeTarget())
        wait_until(lambda: bool(source.times), message="采样线程应开始截图")
        thread = service._sampler_thread
        stuck = service.stop(timeout=0.3)
        assert stuck == ["screenshot-capture"] and thread.is_alive()
        assert any("未退出" in status.message for status in drain(service.take_status))
        gate.set()  # 模拟卡住的截图调用终于返回
        thread.join(timeout=5)
        assert not thread.is_alive()

    def test_submit_frame_rejects_size_mismatch_when_expected(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        config = parse_config({"capture": {"expected_size": [100, 50]}})
        service, _ = make_service(store, tmp_path, config=config)
        service.start()
        try:
            assert service.submit_frame(TARGET_FRAME) is False
            assert any("预期尺寸" in status.message for status in drain(service.take_status))
            assert service.submit_frame(np.zeros((50, 100, 3), np.uint8)) is True
        finally:
            service.stop()


class TestResults:
    def test_submitted_frame_produces_a_structured_result(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        add_template(store, ENEMY_CROP, "enemy")
        service, _ = make_service(store, tmp_path)
        results: list = []
        service.on_result(results.append)
        service.start()
        try:
            service.submit_frame(TARGET_FRAME, captured_at=500.0)
            wait_until(lambda: len(results) == 1)
            result = results[0]
            assert result.frame_sequence == 1 and result.captured_at_monotonic == 500.0
            assert result.image_size == SIZE
            found = {detection.category_id: detection.bbox for detection in result.detections}
            assert found == {"hero": (150, 90, 44, 44), "enemy": (30, 30, 44, 44)}
            assert all(detection.category_name for detection in result.detections)
            assert result.processing_ms > 0 and set(result.category_stats) == {"hero", "enemy"}
            update = service.take_update()
            assert update.result is result and update.image.shape[:2] == (160, 240)
            assert update.image.flags.writeable is False
        finally:
            service.stop()

    def test_frame_with_no_target_gives_empty_detections(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        results: list = []
        service.on_result(results.append)
        service.start()
        try:
            service.submit_frame(scene(seed=99))
            wait_until(lambda: len(results) == 1)
            assert results[0].detections == ()
            assert results[0].category_stats["hero"].best_score < 0.86
        finally:
            service.stop()

    def test_slow_recognition_keeps_only_the_latest_pending_frame(self, store, tmp_path):
        """"采集快于识别时最多等待一帧：旧待处理帧被替换，正在识别的帧正常完成。"""
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        results: list = []
        service.on_result(results.append)
        original = Matcher.detect
        entered = threading.Event()

        def slow_detect(self, frame):
            entered.set()
            time.sleep(0.12)
            return original(self, frame)

        service.start()
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(Matcher, "detect", slow_detect)
                service.submit_frame(TARGET_FRAME)  # 帧 1
                assert entered.wait(5), "帧 1 应已取走并开始识别"
                for _ in range(4):  # 识别仍在进行时连续到来 4 帧，只有最后一帧会留下
                    service.submit_frame(TARGET_FRAME)
                    time.sleep(0.005)
                wait_until(lambda: len(results) == 2)
                time.sleep(0.05)
            assert [result.frame_sequence for result in results] == [1, 5]
            stats = service.stats()
            assert stats.dropped == 3 and stats.processed == 2 and stats.published == 5
        finally:
            service.stop()

    def test_ui_update_slot_keeps_only_the_latest_result(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        service.start()
        try:
            for _ in range(5):
                service.submit_frame(TARGET_FRAME)
            wait_until(lambda: service.stats().processed >= 1)
            time.sleep(0.05)
            updates = drain(service.take_update)
            assert len(updates) == 1, "界面忙时结果不积压，只留最新"
        finally:
            service.stop()

    def test_recognition_error_is_reported_and_thread_survives(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        results: list = []
        service.on_result(results.append)
        original = Matcher.detect
        calls = {"count": 0}

        def failing_once(self, frame):
            calls["count"] += 1
            if calls["count"] == 1:
                raise RuntimeError("boom")
            return original(self, frame)

        service.start()
        try:
            with pytest.MonkeyPatch.context() as patch:
                patch.setattr(Matcher, "detect", failing_once)
                # 缓冲只留最新一帧：连续投两帧时第二帧可能替换掉还没取走的第一帧，
                # 所以等第一帧处理完再投第二帧。
                service.submit_frame(TARGET_FRAME)
                wait_until(lambda: service.stats().recognition_errors == 1)
                service.submit_frame(TARGET_FRAME)
                wait_until(lambda: len(results) == 1)
            stats = service.stats()
            assert stats.recognition_errors == 1 and stats.processed == 1
            assert any("识别异常" in status.message and "帧 1" in status.message for status in drain(service.take_status))
        finally:
            service.stop()

    def test_result_callback_exception_does_not_kill_the_thread(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        good: list = []

        def broken(result):
            raise ValueError("consumer bug")

        service.on_result(broken)
        service.on_result(good.append)
        service.start()
        try:
            for expected in (1, 2):
                service.submit_frame(TARGET_FRAME)
                wait_until(lambda: len(good) == expected)
        finally:
            service.stop()

    def test_recovery_after_a_temporary_capture_error_is_shown_as_info(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        source = FrameSource()
        state = {"attempts": 0}

        def flaky(hwnd, backend, area, **kwargs):
            state["attempts"] += 1
            if state["attempts"] <= 2:
                raise WindowNotCapturableError("窗口已最小化")
            return source(hwnd, backend, area, **kwargs)

        service, _ = make_service(store, tmp_path, capture_fn=flaky)
        recovered: list = []

        def seen_recovery() -> bool:
            recovered.extend(status for status in drain(service.take_status) if status.message == "采集已恢复")
            return bool(recovered)

        try:
            service.start(FakeTarget())
            wait_until(seen_recovery)
            assert recovered[0].level == "info" and recovered[0].clears_error is True
        finally:
            assert service.stop() == []

    def test_latest_image_is_available_for_freezing(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        assert service.latest_image() is None
        service.start()
        try:
            service.submit_frame(TARGET_FRAME)
            wait_until(lambda: service.latest_image() is not None)
            assert np.array_equal(service.latest_image(), TARGET_FRAME)
        finally:
            service.stop()


class TestRuntimeSettings:
    def test_interval_is_validated_before_being_applied(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, saved = make_service(store, tmp_path)
        for bad in (0, "abc", 12.5, True, None):
            with pytest.raises(ConfigError):
                service.set_interval_ms(bad)
        assert service.config.capture.interval_ms == default_config().capture.interval_ms
        assert saved == [], "无效值不应触发保存"

    def test_interval_change_is_applied_and_persisted(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, saved = make_service(store, tmp_path)
        service.set_interval_ms(40)
        assert service.config.capture.interval_ms == 40 and saved[-1].capture.interval_ms == 40

    def test_interval_change_takes_effect_without_restart(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        source = FrameSource()
        config = with_interval(default_config(), 40)
        service, _ = make_service(store, tmp_path, capture_fn=source, config=config)
        service.start(FakeTarget())
        try:
            wait_until(lambda: len(source.times) >= 8)
            early = np.diff(source.times[:8]) * 1000
            service.set_interval_ms(180)
            mark = len(source.times)
            wait_until(lambda: len(source.times) >= mark + 5)
            late = np.diff(source.times[mark + 1 :]) * 1000
            assert np.median(early) < 120, f"改之前应接近 40ms，实际 {early}"
            assert np.median(late) > 150, f"改之后应接近 180ms，实际 {late}"
            assert service.stats().configured_interval_ms == 180
            assert service.stats().measured_interval_ms == pytest.approx(late[-1], abs=1.0)
        finally:
            assert service.stop() == []

    def test_persist_failure_keeps_the_new_setting_and_reports_it(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")

        def cannot_save(config):
            raise OSError("disk full")

        service = RecognitionService(default_config(), store, on_config_changed=cannot_save)
        service.set_interval_ms(77)
        assert service.config.capture.interval_ms == 77
        assert any("写入配置文件失败" in status.message for status in drain(service.take_status))

    def test_apply_config_reloads_templates_when_recognition_changes(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, saved = make_service(store, tmp_path)
        results: list = []
        service.on_result(results.append)
        service.start()
        try:
            service.submit_frame(TARGET_FRAME)
            wait_until(lambda: len(results) == 1)
            assert results[0].category_stats["hero"].threshold == 0.86
            new_config = parse_config({"recognition": {"default_threshold": 0.91, "nms_iou_threshold": 0.2}})
            results.clear()
            assert service.apply_config(new_config) == ()
            service.submit_frame(TARGET_FRAME)
            wait_until(lambda: len(results) == 1)
            assert results[0].category_stats["hero"].threshold == 0.91
            assert saved[-1].recognition.default_threshold == 0.91
        finally:
            service.stop()

    def test_apply_config_wakes_the_sampler_for_a_shorter_interval(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        source = FrameSource()
        service, _ = make_service(store, tmp_path, capture_fn=source, config=with_interval(default_config(), 5000))
        service.start(FakeTarget())
        try:
            wait_until(lambda: len(source.times) >= 1)
            started = time.monotonic()
            service.apply_config(with_interval(default_config(), 30))
            wait_until(lambda: len(source.times) >= 4, timeout=3)
            assert time.monotonic() - started < 2, "缩短间隔后不必等完原来的 5 秒"
        finally:
            assert service.stop() == []


class TestWindowLifecycle:
    def test_attach_validates_the_window_before_using_it(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        service.start()
        try:
            with pytest.raises(WindowLostError):
                service.attach_window(FakeTarget(validate_after=0))
            assert service.window is None and service.state is State.RUNNING
        finally:
            service.stop()

    def test_attach_requires_a_started_service(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        with pytest.raises(ServiceError):
            service.attach_window(FakeTarget())

    def test_second_window_cannot_replace_a_running_sampler(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        source = FrameSource()
        service, _ = make_service(store, tmp_path, capture_fn=source)
        service.start(FakeTarget())
        try:
            with pytest.raises(ServiceError):
                service.attach_window(FakeTarget())
        finally:
            assert service.stop() == []

    def test_window_lost_pauses_and_lists_candidates_for_reselection(self, store, tmp_path, monkeypatch):
        add_template(store, HERO_CROP, "hero")
        source = FrameSource()
        service, _ = make_service(store, tmp_path, capture_fn=source)
        candidate = WindowInfo(hwnd=999, pid=77, title="Game", class_name="UnityWndClass", rect=(0, 0, 1280, 720))
        monkeypatch.setattr(svc, "list_windows_for_pid", lambda pid: [candidate])
        service.start(FakeTarget(validate_after=2))
        try:
            wait_until(lambda: service.state is State.WINDOW_LOST)
            event = service.take_window_lost()
            assert "失效" in event.message and "Game" in event.message
            assert event.candidates == (candidate,)
            captured_before = len(source.times)
            time.sleep(0.1)
            assert len(source.times) == captured_before, "失效后不再用旧句柄采集"
            assert any("重新选择" in status.message for status in drain(service.take_status))
            service.attach_window(FakeTarget())  # 用户重新选择窗口后恢复
            assert service.state is State.RUNNING
            wait_until(lambda: len(source.times) >= captured_before + 2)
        finally:
            assert service.stop() == []

    def test_window_lost_reports_when_the_process_is_gone(self, store, tmp_path, monkeypatch):
        add_template(store, HERO_CROP, "hero")
        source = FrameSource()
        service, _ = make_service(store, tmp_path, capture_fn=source)
        monkeypatch.setattr(svc, "list_windows_for_pid", lambda pid: [])
        service.start(FakeTarget(validate_after=1))
        try:
            wait_until(lambda: service.state is State.WINDOW_LOST)
            event = service.take_window_lost()
            assert event.candidates == () and "进程已退出" in event.message
        finally:
            assert service.stop() == []

    def test_captured_frames_flow_through_the_whole_pipeline(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        source = FrameSource()
        service, _ = make_service(store, tmp_path, capture_fn=source, config=with_interval(default_config(), 20))
        results: list = []
        service.on_result(results.append)
        service.start(FakeTarget())
        try:
            wait_until(lambda: len(results) >= 5)
            stats = service.stats()
            assert stats.state is State.RUNNING and stats.processed >= 5
            assert stats.published >= 5 and stats.last_frame_sequence >= 5
            assert stats.measured_interval_ms is not None and stats.capture_ms is not None
            assert all(result.frame_sequence for result in results)
            assert [r.frame_sequence for r in results] == sorted(r.frame_sequence for r in results)
            assert np.array_equal(service.latest_image(), TARGET_FRAME)
        finally:
            assert service.stop() == []


class TestTemplateReload:
    def test_reload_uses_new_templates_for_new_frames(self, store, tmp_path):
        add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        results: list = []
        service.on_result(results.append)
        service.start()
        try:
            service.submit_frame(TARGET_FRAME)
            wait_until(lambda: len(results) == 1)
            assert [d.category_id for d in results[0].detections] == ["hero"]
            add_template(store, ENEMY_CROP, "enemy")
            assert service.reload_templates() == ()
            service.submit_frame(TARGET_FRAME)
            wait_until(lambda: len(results) == 2)
            assert sorted(d.category_id for d in results[1].detections) == ["enemy", "hero"]
            assert service.stats().template_count == 2
        finally:
            service.stop()

    def test_reload_reports_problem_files(self, store, tmp_path):
        template_id = add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        service.start()
        try:
            (store.category_dir("hero") / f"{template_id}.json").write_text("{", encoding="utf-8")
            add_template(store, ENEMY_CROP, "enemy")
            problems = service.reload_templates()
            assert len(problems) == 1 and service.stats().template_count == 1
            assert any("模板库问题" in status.message for status in drain(service.take_status))
        finally:
            service.stop()

    def test_reload_with_no_usable_template_stops_recognition(self, store, tmp_path):
        template_id = add_template(store, HERO_CROP, "hero")
        service, _ = make_service(store, tmp_path)
        service.start()
        store.delete_template(template_id)
        service.reload_templates()
        assert service.state is State.STOPPED
        assert any("识别已停止" in status.message for status in drain(service.take_status))

    def test_per_category_threshold_from_the_library_is_applied(self, store, tmp_path):
        # 敌人是圆形，模板四角带着来源背景，换背景后分数略低于 1：阈值拉高就不再命中。
        add_template(store, ENEMY_CROP, "enemy")
        service, _ = make_service(store, tmp_path)
        results: list = []
        service.on_result(results.append)
        service.start()
        try:
            service.submit_frame(TARGET_FRAME)
            wait_until(lambda: len(results) == 1)
            best = results[0].detections[0].score
            assert 0.86 <= best < 1.0
            store.set_category_threshold("enemy", (best + 1.0) / 2)
            results.clear()
            service.reload_templates()
            service.submit_frame(TARGET_FRAME)
            wait_until(lambda: len(results) == 1)
            assert results[0].detections == (), "阈值高于最高分时不应命中"
            assert results[0].category_stats["enemy"].threshold == pytest.approx((best + 1.0) / 2)
        finally:
            service.stop()


def drain(take) -> list:
    items = []
    while True:
        item = take()
        if item is None:
            return items
        items.append(item)


class FakeClock:
    """可以手动推进的单调时钟。"""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def metrics_lines(caplog) -> list[str]:
    """只取识别服务写的指标行；同样以“帧 ”开头的错误提示（例如疑似黑屏）不算。"""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "screenshot_recognition.service"
        and record.levelno == logging.INFO
        and record.getMessage().startswith("帧 ")
    ]


class TestMetricsLog:
    """默认日志只记录耗时、丢帧、帧年龄和匹配分数，并带上 PID、HWND、帧序号和截图后端。"""

    def run_with(self, store, tmp_path, caplog, image, clock=None):
        add_template(store, HERO_CROP, "hero")
        add_template(store, ENEMY_CROP, "enemy")
        service, _ = make_service(store, tmp_path, capture_fn=FrameSource(image), clock=clock or FakeClock())
        caplog.set_level(logging.INFO, logger="screenshot_recognition")
        return service

    def test_metrics_line_is_written_for_the_first_frame_then_once_per_interval(self, store, tmp_path, caplog):
        clock = FakeClock()
        service = self.run_with(store, tmp_path, caplog, TARGET_FRAME, clock)
        try:
            service.start(FakeTarget())
            wait_until(lambda: service.stats().processed >= 4)
            lines = metrics_lines(caplog)
            assert len(lines) == 1, "第一帧写一行；间隔未到不再写"
            line = lines[0]
            for fragment in (
                "帧 ", "pid=77 hwnd=4321", "pillow_window/client", f"{SIZE[0]}x{SIZE[1]}",
                "采集 ", "识别 ", "帧龄 ", "实测间隔 ", "丢弃 0", "拒绝 0", "采集错误 0", "识别错误 0", "命中 2",
                "敌人 ", "英雄 ", "×1",
            ):
                assert fragment in line, f"指标日志缺少 {fragment!r}: {line}"
            assert "最近错误" not in line
            clock.advance(service.METRICS_LOG_INTERVAL_S)
            wait_until(lambda: len(metrics_lines(caplog)) >= 2)
            assert "pid=77 hwnd=4321" in metrics_lines(caplog)[1]
        finally:
            assert service.stop() == []

    def test_line_without_detections_has_no_score_summary(self, store, tmp_path, caplog):
        background_only = scene(seed=22)
        service = self.run_with(store, tmp_path, caplog, background_only)
        try:
            service.start(FakeTarget())
            wait_until(lambda: metrics_lines(caplog))
            line = metrics_lines(caplog)[0]
            assert "命中 0" in line
            assert "×" not in line
        finally:
            assert service.stop() == []

    def test_line_reports_missing_window_and_the_latest_capture_error(self, store, tmp_path, caplog):
        blank = np.zeros((SIZE[1], SIZE[0], 3), dtype=np.uint8)  # 纯黑帧：会被标记为疑似黑屏
        service = self.run_with(store, tmp_path, caplog, blank)
        try:
            service.start(FakeTarget())
            wait_until(lambda: metrics_lines(caplog))
            line = metrics_lines(caplog)[0]
            assert "最近错误: 帧 " in line and "疑似黑屏" in line
            assert f"{SIZE[0]}x{SIZE[1]}" in line, "画面尺寸应按 宽x高 记录"
        finally:
            assert service.stop() == []
        # 只启动识别、不挂接窗口（内存帧入口）
        service = self.run_with(store, tmp_path, caplog, TARGET_FRAME)
        try:
            service.start()
            service.submit_frame(TARGET_FRAME)
            wait_until(lambda: "无目标窗口" in "\n".join(metrics_lines(caplog)))
            assert "pid=" not in metrics_lines(caplog)[-1]
        finally:
            assert service.stop() == []

    def test_scores_are_summarised_per_category_with_best_score_and_count(self):
        def detection(category: str, score: float) -> Detection:
            return Detection(category, "名字" + category, score, (0, 0, 10, 10), "tpl-x")

        result = RecognitionResult(
            frame_sequence=1, captured_at_monotonic=0.0, processed_at_monotonic=0.0,
            image_size=(120, 160), processing_ms=1.0,
            detections=[detection("a", 0.91), detection("b", 1.0), detection("a", 0.95)],
        )
        assert svc._format_scores(result) == "（名字a 0.950×2，名字b 1.000×1）"
        assert svc._format_scores(replace(result, detections=[])) == ""
