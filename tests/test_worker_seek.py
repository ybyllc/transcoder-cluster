"""Worker 裁剪参数与进度计算测试。"""

from transcoder_cluster.core.worker import (
    WorkerHandler,
    parse_time_value,
    split_input_seek_args,
)


def test_parse_time_value():
    assert parse_time_value("8734.220") == 8734.220
    assert parse_time_value("02:25:34.220") == 8734.220
    assert parse_time_value("10") == 10.0
    assert parse_time_value("01:05") == 65.0
    assert parse_time_value("abc") is None
    assert parse_time_value("1:2:3:4") is None
    assert parse_time_value("") is None


def test_split_input_seek_args_moves_ss_before_input():
    ffmpeg_args = ["-c:v", "libx265", "-ss", "02:25:34.220", "-crf", "26", "-t", "10", "-c:a", "aac"]

    input_args, output_args, seek_seconds, limit_seconds = split_input_seek_args(ffmpeg_args)

    assert input_args == ["-ss", "02:25:34.220"]
    assert output_args == ["-c:v", "libx265", "-crf", "26", "-t", "10", "-c:a", "aac"]
    assert seek_seconds == 8734.22
    assert limit_seconds == 10.0


def test_split_input_seek_args_without_trim():
    ffmpeg_args = ["-c:v", "libx265", "-crf", "26"]

    input_args, output_args, seek_seconds, limit_seconds = split_input_seek_args(ffmpeg_args)

    assert input_args == []
    assert output_args == ffmpeg_args
    assert seek_seconds is None
    assert limit_seconds is None


def test_compute_effective_duration():
    assert WorkerHandler._compute_effective_duration(100.0, 10.0, None) == 90.0
    assert WorkerHandler._compute_effective_duration(100.0, 10.0, 5.0) == 5.0
    assert WorkerHandler._compute_effective_duration(100.0, 150.0, None) is None
    assert WorkerHandler._compute_effective_duration(None, 10.0, None) is None
