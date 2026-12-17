"""流式传输协议测试。"""

import threading
import time
from collections import namedtuple
from pathlib import Path

import pytest

import transcoder_cluster.core.controller as controller_module
from transcoder_cluster.core.controller import Controller
from transcoder_cluster.core.worker import (
    WorkerHandler,
    WorkerHTTPServer,
    b64url_decode,
    b64url_encode,
)
from transcoder_cluster.utils.config import config


@pytest.fixture
def stream_worker(tmp_path, monkeypatch):
    received = {}

    def fake_execute_ffmpeg(self, input_path, output_path, ffmpeg_args, task_label=None):
        received["input_path"] = input_path
        received["ffmpeg_args"] = ffmpeg_args
        received["task_label"] = task_label
        data = Path(input_path).read_bytes()
        received["input_bytes"] = data
        Path(output_path).write_bytes(b"OUT:" + data[:1024])
        WorkerHandler.status = {
            "status": "completed",
            "current_task": None,
            "progress": 100,
            "task_id": task_label,
            "output_file": output_path,
        }
        return {"status": "success", "output_file": output_path}

    work_dir = tmp_path / "worker"
    work_dir.mkdir()
    monkeypatch.setattr(config, "work_dir", str(work_dir))
    monkeypatch.setattr(WorkerHandler, "_execute_ffmpeg", fake_execute_ffmpeg)
    monkeypatch.setattr(
        WorkerHandler, "_schedule_cleanup", classmethod(lambda cls, *args, **kwargs: None)
    )
    WorkerHandler.status = {"status": "idle", "current_task": None, "progress": 0, "task_id": None}
    WorkerHandler.capabilities = {
        "ffmpeg_installed": True,
        "ffmpeg_version": "test",
        "encoders": ["libx264", "libx265"],
        "nvenc_supported": False,
        "protocols": ["legacy-json", "stream-v1"],
    }

    server = WorkerHTTPServer(("127.0.0.1", 0), WorkerHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, received
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_b64url_roundtrip_with_chinese():
    text = "输入 视频-测试.mp4"
    assert b64url_decode(b64url_encode(text)) == text


def test_stream_upload_transcode_download(tmp_path, stream_worker):
    port, received = stream_worker
    input_file = tmp_path / "输入 测试.mp4"
    payload = bytes(range(256)) * (3 * 4096)
    input_file.write_bytes(payload)
    output_file = tmp_path / "输出 测试.mp4"

    controller = Controller()
    controller.worker_port = port
    task = controller.create_task(
        str(input_file), str(output_file), ["-c:v", "libx265", "-crf", "26"]
    )

    result = controller.submit_task(task, "127.0.0.1")

    assert result["status"] == "success"
    assert task.status == "completed"
    assert received["input_bytes"] == payload
    assert received["ffmpeg_args"] == ["-c:v", "libx265", "-crf", "26"]
    assert received["task_label"] == task.id

    downloaded = controller.download_result(
        "127.0.0.1", Path(result["output_file"]).name, str(output_file)
    )
    assert downloaded is True
    assert output_file.read_bytes() == b"OUT:" + payload[:1024]
    assert not (tmp_path / "输出 测试.mp4.part").exists()
    assert str(received["input_path"]).endswith("输入 测试.mp4")

    deadline = time.time() + 2
    while time.time() < deadline and Path(received["input_path"]).exists():
        time.sleep(0.05)
    assert not Path(received["input_path"]).exists()


def test_stream_rejects_when_worker_busy(tmp_path, stream_worker):
    port, _received = stream_worker
    WorkerHandler.status = {
        "status": "processing",
        "current_task": None,
        "progress": 50,
        "task_id": "other_task",
    }
    input_file = tmp_path / "sample.mp4"
    input_file.write_bytes(b"x" * 1024)
    output_file = tmp_path / "sample_out.mp4"

    controller = Controller()
    controller.worker_port = port
    task = controller.create_task(str(input_file), str(output_file), ["-c:v", "libx265"])

    result = controller.submit_task(task, "127.0.0.1")

    assert result["status"] == "error"
    assert "正忙" in result["error"]
    assert task.status == "failed"


def test_stream_preflight_rejects_low_disk_space(tmp_path, stream_worker, monkeypatch):
    port, _received = stream_worker
    import transcoder_cluster.core.worker as worker_module

    DiskUsage = namedtuple("DiskUsage", "total used free")
    monkeypatch.setattr(worker_module.shutil, "disk_usage", lambda path: DiskUsage(100, 99, 1))

    input_file = tmp_path / "sample.mp4"
    input_file.write_bytes(b"x" * 1024)
    controller = Controller()
    controller.worker_port = port
    task = controller.create_task(str(input_file), str(tmp_path / "out.mp4"), ["-c:v", "libx265"])

    result = controller.submit_task(task, "127.0.0.1")

    assert result["status"] == "error"
    assert "磁盘空间不足" in result["error"]


def test_worker_work_dir_syncs_config(tmp_path):
    from transcoder_cluster.core.worker import Worker

    original = config.work_dir
    try:
        target = tmp_path / "custom_work"
        Worker(port=0, work_dir=str(target))
        assert config.work_dir == str(target)
        assert target.exists()
    finally:
        config.work_dir = original


def test_legacy_rejects_oversized_file(tmp_path, monkeypatch):
    monkeypatch.setattr(controller_module, "LEGACY_UPLOAD_LIMIT_BYTES", 4)
    input_file = tmp_path / "big.mp4"
    input_file.write_bytes(b"12345")
    controller = Controller()
    task = controller.create_task(str(input_file), str(tmp_path / "out.mp4"), ["-c:v", "libx265"])

    result = controller._submit_task_legacy(task, "127.0.0.1")

    assert result["status"] == "error"
    assert "流式传输" in result["error"]
