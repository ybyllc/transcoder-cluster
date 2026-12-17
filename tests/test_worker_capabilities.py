"""Worker 能力探测测试。"""

import subprocess

from transcoder_cluster.core.worker import (
    get_ffmpeg_version,
    list_ffmpeg_encoders,
    parse_trim_start,
)


class DummyResult:
    """模拟 subprocess.run 返回值。"""

    def __init__(self, returncode=0, stdout=""):
        self.returncode = returncode
        self.stdout = stdout


def test_get_ffmpeg_version(monkeypatch):
    """应从 version 输出提取版本号。"""

    def fake_run(*args, **kwargs):
        return DummyResult(stdout="ffmpeg version 7.0-full_build-www.gyan.dev\n")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert get_ffmpeg_version("ffmpeg") == "7.0-full_build-www.gyan.dev"


def test_parse_trim_start():
    """应能从 FFmpeg 参数中解析裁剪起点。"""
    assert parse_trim_start(["-i", "input.mp4", "-ss", "10"]) == 10
    assert parse_trim_start(["-ss", "1:02:03.5"]) == 3723.5
    assert parse_trim_start(["-c:v", "libx264"]) is None


def test_list_ffmpeg_encoders(monkeypatch):
    """应从 encoders 输出中提取编码器列表（含 D 等标志位，排除图例）。"""
    stdout = """
Encoders:
 V..... = Video
 A..... = Audio
 ------
 V....D libx264              H.264 / AVC / MPEG-4 AVC / MPEG-4 part 10
 V....D libx265              H.265 / HEVC
 V....D h264_nvenc           NVIDIA NVENC H.264 encoder
 A....D aac                  AAC (Advanced Audio Coding)
"""

    def fake_run(*args, **kwargs):
        return DummyResult(stdout=stdout)

    monkeypatch.setattr(subprocess, "run", fake_run)
    encoders = list_ffmpeg_encoders("ffmpeg")
    assert "libx264" in encoders
    assert "libx265" in encoders
    assert "h264_nvenc" in encoders
    assert "aac" in encoders
    assert "=" not in encoders
