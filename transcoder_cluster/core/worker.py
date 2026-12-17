"""
Worker 节点模块 - 处理转码任务

提供 HTTP API 接收任务，执行 FFmpeg 转码，返回结果
"""

import base64
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse

from transcoder_cluster.utils.config import config
from transcoder_cluster.utils.logger import get_logger

logger = get_logger(__name__)

# 流式传输协议：原始二进制上传 + 异步转码 + 状态轮询，避免整包文件进内存
STREAM_PROTOCOL = "stream-v1"
STREAM_PROTOCOL_HEADER = "X-TC-Protocol"
STREAM_TASK_ID_HEADER = "X-TC-Task-Id"
STREAM_VIDEO_NAME_HEADER = "X-TC-Video-Name"
STREAM_FFMPEG_ARGS_HEADER = "X-TC-Ffmpeg-Args"
LEGACY_PROTOCOL = "legacy-json"

UPLOAD_CHUNK_SIZE = 1024 * 1024  # 流式接收分块 1MB
DOWNLOAD_CHUNK_SIZE = 1024 * 1024  # 流式下发分块 1MB
MIN_FREE_SPACE_MARGIN = 256 * 1024 * 1024  # Worker 接收前至少预留 256MB 磁盘空间


class _TaskStoppedError(Exception):
    """任务接收阶段收到停止请求。"""


def b64url_encode(text: str) -> str:
    """把 UTF-8 文本编码为可放入 HTTP 头的 base64url 字符串。"""
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


def b64url_decode(value: str) -> str:
    """解码 b64url_encode 生成的字符串。"""
    stripped = (value or "").strip()
    padding = "=" * (-len(stripped) % 4)
    return base64.urlsafe_b64decode((stripped + padding).encode("ascii")).decode("utf-8")


class WorkerHTTPServer(ThreadingHTTPServer):
    """支持并发请求的 Worker HTTP 服务。"""

    daemon_threads = True
    allow_reuse_address = True


def parse_time_value(value: str) -> Optional[float]:
    """解析 FFmpeg 时间参数（秒 / MM:SS / HH:MM:SS.mmm）。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if ":" not in text:
            return float(text)
        parts = text.split(":")
        if len(parts) > 3:
            return None
        seconds = 0.0
        for part in parts:
            seconds = seconds * 60 + float(part)
        return seconds
    except ValueError:
        return None


def split_input_seek_args(
    ffmpeg_args: List[str],
) -> Tuple[List[str], List[str], Optional[float], Optional[float]]:
    """把 -ss 移到输入侧（-i 之前）实现快速定位裁剪，并提取 -ss/-t 用于进度计算。"""
    input_args: List[str] = []
    output_args: List[str] = []
    seek_seconds: Optional[float] = None
    limit_seconds: Optional[float] = None
    args = list(ffmpeg_args or [])
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "-ss" and index + 1 < len(args):
            value = args[index + 1]
            input_args.extend(["-ss", value])
            parsed = parse_time_value(value)
            if parsed is not None:
                seek_seconds = parsed
            index += 2
            continue
        if arg == "-t" and index + 1 < len(args):
            value = args[index + 1]
            output_args.extend(["-t", value])
            parsed = parse_time_value(value)
            if parsed is not None:
                limit_seconds = parsed
            index += 2
            continue
        output_args.append(arg)
        index += 1
    return input_args, output_args, seek_seconds, limit_seconds


def parse_ffmpeg_progress(line: str) -> Optional[float]:
    """
    解析 FFmpeg 输出中的进度信息

    Args:
        line: FFmpeg 输出的一行文本

    Returns:
        当前转码秒数，如果无法解析则返回 None
    """
    match = re.search(r"time=(\d+):(\d+):([\d\.]+)", line)
    if match:
        h, m, s = map(float, match.groups())
        return h * 3600 + m * 60 + s
    return None


def parse_trim_start(ffmpeg_args: list) -> Optional[float]:
    """从 FFmpeg 参数中解析输出裁剪起点（秒）。"""
    for index, arg in enumerate(ffmpeg_args):
        if arg != "-ss" or index + 1 >= len(ffmpeg_args):
            continue
        text = str(ffmpeg_args[index + 1]).strip()
        try:
            if ":" in text:
                parts = text.split(":")
                if len(parts) > 3:
                    return None
                seconds = 0.0
                for part in parts:
                    seconds = seconds * 60 + float(part)
                return seconds
            return float(text)
        except ValueError:
            return None
    return None


def get_ffmpeg_version(ffmpeg_path: str) -> Optional[str]:
    """获取 FFmpeg 版本号。"""
    try:
        result = subprocess.run(
            [ffmpeg_path, "-version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return None
        first_line = result.stdout.splitlines()[0] if result.stdout else ""
        match = re.search(r"ffmpeg version\s+([^\s]+)", first_line)
        return match.group(1) if match else first_line or None
    except Exception:
        return None


def list_ffmpeg_encoders(ffmpeg_path: str) -> list:
    """获取 FFmpeg 支持的编码器列表。"""
    try:
        result = subprocess.run(
            [ffmpeg_path, "-hide_banner", "-encoders"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if result.returncode != 0:
            return []

        encoders = []
        for line in result.stdout.splitlines():
            # 示例: " V....D libx264            H.264 / AVC ..."；排除 " V..... = Video" 图例行
            match = re.match(r"^\s*[A-Z\.]{6}\s+([^\s=]\S*)\s+", line)
            if match:
                encoders.append(match.group(1))
        return sorted(set(encoders))
    except Exception:
        return []


class WorkerHandler(BaseHTTPRequestHandler):
    """Worker HTTP 请求处理器"""

    TASK_OUTPUT_TTL_SECONDS = 300

    # 类级别变量，用于存储状态
    status: Dict[str, Any] = {"status": "idle", "current_task": None, "progress": 0, "task_id": None}
    capabilities: Dict[str, Any] = {}
    on_task_complete: Optional[Callable] = None
    _output_task_labels: Dict[str, str] = {}
    _task_lock = threading.Lock()

    # 当前 FFmpeg 进程
    _ffmpeg_proc: Optional[subprocess.Popen] = None
    _stop_requested: bool = False

    def log_message(self, format: str, *args) -> None:
        """重写日志方法，使用自定义 logger"""
        logger.debug("%s - %s", self.address_string(), format % args)

    def do_POST(self) -> None:
        """处理 POST 请求"""
        if self.path == "/task":
            if self.headers.get(STREAM_PROTOCOL_HEADER) == STREAM_PROTOCOL:
                self._handle_task_stream()
            else:
                self._handle_task()
        elif self.path == "/task/check":
            self._handle_task_check()
        elif self.path == "/stop":
            self._handle_stop()
        else:
            self.send_error(404, "Not Found")

    def _send_json(self, status_code: int, payload: Dict[str, Any]) -> None:
        """发送 JSON 响应。"""
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _try_send_json(self, status_code: int, payload: Dict[str, Any]) -> None:
        """尽力发送 JSON 响应（连接已断开时忽略异常）。"""
        try:
            self._send_json(status_code, payload)
        except Exception as error:
            logger.debug(f"发送响应失败（连接可能已断开）: {error}")

    @staticmethod
    def _sanitize_task_label(task_label: str) -> str:
        """清洗任务号，避免拼入文件名后出现路径分隔符等非法字符。"""
        cleaned = re.sub(r"[^0-9A-Za-z_.-]", "_", str(task_label or "task"))
        return cleaned[:64] or "task"

    def _handle_task_check(self) -> None:
        """流式上传前置检查（磁盘余量 + 节点空闲），避免大文件上传中途被拒导致连接重置。"""
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            content_length = 0
        if content_length <= 0:
            self._try_send_json(400, {"status": "error", "error": "缺少有效的 Content-Length"})
            return

        try:
            free_bytes = shutil.disk_usage(config.work_dir).free
        except OSError:
            free_bytes = None
        if free_bytes is not None and free_bytes < content_length + MIN_FREE_SPACE_MARGIN:
            self._try_send_json(
                507,
                {
                    "status": "error",
                    "error": (
                        f"Worker 磁盘空间不足: 需要 {content_length / 1024 ** 3:.2f}GB，"
                        f"剩余 {free_bytes / 1024 ** 3:.2f}GB"
                    ),
                },
            )
            return

        with WorkerHandler._task_lock:
            current = str(WorkerHandler.status.get("status", "")).lower()
        if current in ("receiving", "processing"):
            self._try_send_json(409, {"status": "error", "error": "Worker 正忙，正在处理其他任务"})
            return

        self._send_json(200, {"status": "ok"})

    def _handle_task_stream(self) -> None:
        """处理流式上传任务：分块写入磁盘 → 立即返回 202 → 后台线程执行 FFmpeg。"""
        input_path = None
        output_path = None
        task_label = "unknown"
        accepted = False
        try:
            task_label = self.headers.get(STREAM_TASK_ID_HEADER) or "unknown"
            try:
                video_name = b64url_decode(self.headers.get(STREAM_VIDEO_NAME_HEADER, ""))
                ffmpeg_args = json.loads(b64url_decode(self.headers.get(STREAM_FFMPEG_ARGS_HEADER, "")))
                if not isinstance(ffmpeg_args, list):
                    raise ValueError("ffmpeg_args 必须是列表")
            except Exception as error:
                self._try_send_json(400, {"status": "error", "error": f"任务头信息无效: {error}"})
                return

            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                content_length = 0
            if content_length <= 0:
                self._try_send_json(400, {"status": "error", "error": "缺少有效的 Content-Length"})
                return

            # 接收前检查磁盘余量，避免装下一半才发现空间不足
            try:
                free_bytes = shutil.disk_usage(config.work_dir).free
            except OSError:
                free_bytes = None
            if free_bytes is not None and free_bytes < content_length + MIN_FREE_SPACE_MARGIN:
                self._try_send_json(
                    507,
                    {
                        "status": "error",
                        "error": (
                            f"Worker 磁盘空间不足: 需要 {content_length / 1024 ** 3:.2f}GB，"
                            f"剩余 {free_bytes / 1024 ** 3:.2f}GB"
                        ),
                    },
                )
                return

            safe_name = os.path.basename(str(video_name).replace("\\", "/")).strip() or "input.mp4"
            upload_name = f"{self._sanitize_task_label(task_label)}_{safe_name}"
            input_path = os.path.join(config.work_dir, upload_name)
            output_path = os.path.join(config.work_dir, "output_" + upload_name)

            with WorkerHandler._task_lock:
                current = str(WorkerHandler.status.get("status", "")).lower()
                if current in ("receiving", "processing"):
                    self._try_send_json(409, {"status": "error", "error": "Worker 正忙，正在处理其他任务"})
                    return
                WorkerHandler._stop_requested = False
                WorkerHandler.status = {
                    "status": "receiving",
                    "current_task": None,
                    "progress": 0,
                    "task_id": task_label,
                    "start_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }

            logger.info(f"开始流式接收任务 {task_label}，总大小: {content_length / 1024 / 1024:.2f} MB")
            received = 0
            with open(input_path, "wb") as target:
                while received < content_length:
                    if WorkerHandler._stop_requested:
                        raise _TaskStoppedError()
                    to_read = min(UPLOAD_CHUNK_SIZE, content_length - received)
                    chunk = self.rfile.read(to_read)
                    if not chunk:
                        break
                    target.write(chunk)
                    received += len(chunk)
                    WorkerHandler.status["progress"] = int(received * 100 / content_length)

            if WorkerHandler._stop_requested:
                raise _TaskStoppedError()
            if received != content_length:
                raise IOError(f"上传不完整: 已接收 {received}/{content_length} 字节")
            logger.info(f"任务 {task_label} 文件接收完成")

            WorkerHandler.status = {
                "status": "processing",
                "current_task": input_path,
                "progress": 0,
                "task_id": task_label,
                "start_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._send_json(202, {"status": "accepted", "task_id": task_label})
            accepted = True
            threading.Thread(
                target=self._run_stream_task,
                args=(input_path, output_path, ffmpeg_args, task_label),
                daemon=True,
            ).start()
        except _TaskStoppedError:
            WorkerHandler.status = {
                "status": "stopped",
                "current_task": None,
                "progress": 0,
                "task_id": task_label,
                "error": "转码被用户中断",
                "end_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._try_send_json(200, {"status": "stopped", "error": "转码被用户中断"})
        except Exception as e:
            logger.error(f"处理流式任务失败: {e}")
            WorkerHandler.status = {
                "status": "error",
                "current_task": None,
                "progress": 0,
                "task_id": task_label,
                "error": str(e),
                "end_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._try_send_json(500, {"status": "error", "error": str(e)})
        finally:
            if not accepted:
                # 未成功进入转码阶段（参数错误/中断/上传失败）：清理半成品文件
                self._safe_remove_file(input_path, reason="任务结束", task_label=task_label)
                self._safe_remove_file(output_path, reason="任务失败", task_label=task_label)

    def _run_stream_task(
        self, input_path: str, output_path: str, ffmpeg_args: List[str], task_label: str
    ) -> None:
        """后台线程：执行 FFmpeg 并清理输入/失败产物。"""
        transcode_success = False
        try:
            result = self._execute_ffmpeg(input_path, output_path, ffmpeg_args, task_label=task_label)
            transcode_success = result.get("status") == "success"
            if transcode_success:
                self._output_task_labels[os.path.basename(output_path)] = task_label
        except Exception as error:
            logger.error(f"后台转码线程异常: {error}")
            WorkerHandler.status = {
                "status": "error",
                "current_task": None,
                "progress": 0,
                "task_id": task_label,
                "error": str(error),
                "end_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
        finally:
            WorkerHandler._ffmpeg_proc = None
            # 输入文件在任务结束后即删除，避免源视频滞留。
            self._safe_remove_file(input_path, reason="任务结束", task_label=task_label)
            if not transcode_success:
                self._output_task_labels.pop(os.path.basename(output_path), None)
                self._safe_remove_file(output_path, reason="任务失败", task_label=task_label)
            else:
                # 成功任务输出由下载接口优先清理，并加超时兜底。
                self._schedule_cleanup(
                    output_path,
                    delay_seconds=self.TASK_OUTPUT_TTL_SECONDS,
                    reason=f"超时未下载自动清理({self.TASK_OUTPUT_TTL_SECONDS}s)",
                    task_label=task_label,
                )

    @staticmethod
    def _safe_remove_file(file_path: Optional[str], reason: str = "", task_label: Optional[str] = None) -> None:
        """安全删除任务文件。"""
        if not file_path:
            return
        if not os.path.exists(file_path):
            return
        try:
            os.remove(file_path)
            task_hint = f"任务号 {task_label}" if task_label else "任务文件"
            if reason:
                logger.info(f"已清理{task_hint}（{reason}）")
            else:
                logger.info(f"已清理{task_hint}")
        except Exception as error:
            logger.warning(f"清理任务文件失败: {file_path} | {error}")

    @classmethod
    def _schedule_cleanup(
        cls,
        file_path: Optional[str],
        delay_seconds: int,
        reason: str,
        task_label: Optional[str] = None,
    ) -> None:
        """延迟清理，避免任务结果长期残留。"""
        if not file_path:
            return

        def delayed_cleanup():
            time.sleep(delay_seconds)
            cls._output_task_labels.pop(os.path.basename(file_path), None)
            cls._safe_remove_file(file_path, reason=reason, task_label=task_label)

        threading.Thread(target=delayed_cleanup, daemon=True).start()

    def _handle_task(self) -> None:
        """处理转码任务"""
        input_path = None
        output_path = None
        transcode_success = False
        task_label = None
        try:
            # 新任务开始前清理历史停止标志。
            WorkerHandler._stop_requested = False
            # 更新状态为接收中
            WorkerHandler.status = {
                "status": "receiving",
                "current_task": None,
                "progress": 0,
                "task_id": None,
                "start_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            
            # 接收数据
            content_length = int(self.headers["Content-Length"])
            received = 0
            chunks = []
            chunk_size = 1024 * 1024  # 1MB

            logger.info(f"开始接收文件，总大小: {content_length/1024/1024:.2f} MB")

            while received < content_length:
                to_read = min(chunk_size, content_length - received)
                chunk = self.rfile.read(to_read)
                if not chunk:
                    break
                chunks.append(chunk)
                received += len(chunk)
                
                # 更新接收进度
                recv_progress = int(received / content_length * 100)
                WorkerHandler.status["progress"] = recv_progress

            logger.info("文件接收完成")

            # 解析任务数据
            post_data = b"".join(chunks)
            task = json.loads(post_data.decode())
            task_label = str(task.get("task_id") or "unknown")
            WorkerHandler.status["task_id"] = task_label
            video_file = task["video_file"]
            ffmpeg_args = task["ffmpeg_args"]

            # 保存上传的视频文件
            file_path = os.path.join(config.work_dir, video_file["name"])
            with open(file_path, "wb") as f:
                f.write(base64.b64decode(video_file["data"]))

            # 执行转码
            input_path = file_path
            output_path = os.path.join(config.work_dir, "output_" + video_file["name"])

            result = self._execute_ffmpeg(input_path, output_path, ffmpeg_args, task_label=task_label)
            transcode_success = result.get("status") == "success"

            if transcode_success and output_path:
                self._output_task_labels[os.path.basename(output_path)] = task_label

            # 返回结果
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

        except Exception as e:
            logger.error(f"处理任务失败: {e}")
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"status": "error", "error": str(e)}).encode())
        finally:
            # 输入文件在任务结束后即删除，避免源视频滞留。
            self._safe_remove_file(input_path, reason="任务结束", task_label=task_label)
            # 失败任务产物立即删除，避免无效输出长期残留。
            if not transcode_success:
                if output_path:
                    self._output_task_labels.pop(os.path.basename(output_path), None)
                self._safe_remove_file(output_path, reason="任务失败", task_label=task_label)
            else:
                # 成功任务输出由下载接口优先清理，并加超时兜底。
                self._schedule_cleanup(
                    output_path,
                    delay_seconds=self.TASK_OUTPUT_TTL_SECONDS,
                    reason=f"超时未下载自动清理({self.TASK_OUTPUT_TTL_SECONDS}s)",
                    task_label=task_label,
                )

    def _execute_ffmpeg(
        self, input_path: str, output_path: str, ffmpeg_args: list, task_label: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        执行 FFmpeg 转码

        Args:
            input_path: 输入文件路径
            output_path: 输出文件路径
            ffmpeg_args: FFmpeg 参数列表

        Returns:
            包含转码结果的字典
        """
        WorkerHandler.status = {
            "status": "processing",
            "current_task": input_path,
            "progress": 0,
            "task_id": task_label,
            "start_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

        input_args, output_args, seek_seconds, limit_seconds = split_input_seek_args(ffmpeg_args)
        cmd = [config.ffmpeg_path, "-y"] + input_args + ["-i", input_path] + output_args + [output_path]
        logger.info(f"开始转码: {' '.join(cmd)}")

        try:
            # Windows 上隐藏 ffmpeg 命令行窗口
            startupinfo = None
            creationflags = 0
            if os.name == 'nt':  # Windows
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = subprocess.SW_HIDE
                creationflags = subprocess.CREATE_NO_WINDOW
            
            proc = subprocess.Popen(
                cmd,
                stderr=subprocess.PIPE,
                stdout=subprocess.DEVNULL,  # ffmpeg 主要用 stderr 输出进度
                text=True,
                startupinfo=startupinfo,
                creationflags=creationflags
            )
            
            # 保存进程引用以便可以终止
            WorkerHandler._ffmpeg_proc = proc

            # 获取裁剪后的有效转码时长（用于进度百分比）
            duration = self._compute_effective_duration(
                self._get_video_duration(input_path), seek_seconds, limit_seconds
            )

            # 实时读取进度，同时检查停止请求
            last_percent = -1
            last_log_percent = -1
            while True:
                # 检查是否请求停止
                if WorkerHandler._stop_requested:
                    logger.info("收到停止请求，正在终止 FFmpeg 进程...")
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                    WorkerHandler._ffmpeg_proc = None
                    WorkerHandler.status = {
                        "status": "stopped",
                        "current_task": None,
                        "progress": 0,
                        "task_id": task_label,
                        "error": "转码被用户中断",
                        "end_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    }
                    logger.info("FFmpeg 进程已终止")
                    return {"status": "stopped", "error": "转码被用户中断"}
                
                # 非阻塞读取一行
                line = proc.stderr.readline()
                if not line:
                    # 检查进程是否结束
                    if proc.poll() is not None:
                        break
                    continue
                
                sec = parse_ffmpeg_progress(line)
                if sec and duration:
                    percent = max(0, min(100, int(sec / duration * 100)))
                    if percent != last_percent:
                        WorkerHandler.status["progress"] = percent
                        last_percent = percent
                    # 每10%输出一次日志
                    if percent >= last_log_percent + 10:
                        logger.info(f"转码进度: {percent}%")
                        last_log_percent = percent

            proc.wait()
            WorkerHandler._ffmpeg_proc = None

            if WorkerHandler._stop_requested:
                WorkerHandler.status = {
                    "status": "stopped",
                    "current_task": None,
                    "progress": 0,
                    "task_id": task_label,
                    "error": "转码被用户中断",
                    "end_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
                return {"status": "stopped", "error": "转码被用户中断"}

            if proc.returncode == 0:
                WorkerHandler.status = {
                    "status": "completed",
                    "current_task": None,
                    "progress": 100,
                    "task_id": task_label,
                    "output_file": output_path,
                    "end_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                }
                logger.info(f"转码完成: {output_path}")
                return {"status": "success", "output_file": output_path}
            else:
                WorkerHandler.status = {
                    "status": "error",
                    "current_task": None,
                    "progress": 0,
                    "task_id": task_label,
                    "error": f"FFmpeg 返回码: {proc.returncode}",
                }
                return {"status": "fail", "error": f"FFmpeg returned code {proc.returncode}"}

        except Exception as e:
            WorkerHandler._ffmpeg_proc = None
            WorkerHandler.status = {
                "status": "error",
                "current_task": None,
                "progress": 0,
                "task_id": task_label,
                "error": str(e),
            }
            logger.error(f"转码失败: {e}")
            return {"status": "error", "error": str(e)}

    def _get_video_duration(self, video_path: str) -> Optional[float]:
        """获取视频时长"""
        try:
            import ffmpeg

            probe = ffmpeg.probe(video_path)
            return float(probe["format"]["duration"])
        except Exception as e:
            logger.warning(f"获取视频时长失败: {e}")
            return None

    @staticmethod
    def _compute_effective_duration(
        duration: Optional[float], seek_seconds: Optional[float], limit_seconds: Optional[float]
    ) -> Optional[float]:
        """计算裁剪后的有效转码时长，用于进度百分比。"""
        if not duration:
            return None
        remaining = duration - (seek_seconds or 0)
        if limit_seconds is not None:
            remaining = min(remaining, limit_seconds)
        if remaining <= 0:
            return None
        return remaining

    def do_GET(self) -> None:
        """处理 GET 请求"""
        if self.path.startswith("/download"):
            self._handle_download()
        elif self.path == "/ping":
            self._handle_ping()
        elif self.path == "/status":
            self._handle_status()
        elif self.path == "/capabilities":
            self._handle_capabilities()
        else:
            self.send_error(404, "Not Found")

    def _handle_download(self) -> None:
        """处理文件下载请求"""
        query = parse_qs(urlparse(self.path).query)
        filename = query.get("file", [None])[0]

        if filename:
            safe_name = os.path.basename(filename)
            file_path = os.path.join(config.work_dir, safe_name)
            if os.path.exists(file_path):
                task_label = self._output_task_labels.pop(safe_name, None)
                ascii_ext = os.path.splitext(safe_name)[1].encode("ascii", "ignore").decode("ascii")
                encoded_name = quote(safe_name, safe="")
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header(
                    "Content-Disposition",
                    f"attachment; filename=\"download{ascii_ext}\"; filename*=UTF-8''{encoded_name}",
                )
                self.send_header("Content-Length", str(os.path.getsize(file_path)))
                self.end_headers()
                try:
                    with open(file_path, "rb") as f:
                        while True:
                            chunk = f.read(DOWNLOAD_CHUNK_SIZE)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                except Exception as error:
                    logger.warning(f"下载响应异常: {safe_name} | {error}")
                finally:
                    # 结果一旦尝试下发即清理，避免隐私与空间泄漏。
                    self._safe_remove_file(file_path, reason="下载完成后清理", task_label=task_label)
                return

        self.send_response(404)
        self.end_headers()
        self.wfile.write(b"File not found")

    def _handle_ping(self) -> None:
        """处理健康检查请求"""
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"pong")

    def _handle_status(self) -> None:
        """处理状态查询请求"""
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(WorkerHandler.status).encode())

    def _handle_stop(self) -> None:
        """处理停止当前任务请求。"""
        WorkerHandler._stop_requested = True
        proc = WorkerHandler._ffmpeg_proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
            except Exception as error:
                logger.debug(f"终止 FFmpeg 进程请求失败: {error}")

        current_status = str(WorkerHandler.status.get("status", "")).lower()
        if current_status in ("receiving", "uploading", "processing"):
            WorkerHandler.status["status"] = "stopped"

        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps({"status": "success"}).encode())

    @classmethod
    def _build_capabilities(cls) -> Dict[str, Any]:
        """构建并缓存节点能力信息。"""
        ffmpeg_version = get_ffmpeg_version(config.ffmpeg_path)
        encoders = list_ffmpeg_encoders(config.ffmpeg_path) if ffmpeg_version else []
        nvenc_supported = "h264_nvenc" in encoders or "hevc_nvenc" in encoders

        cls.capabilities = {
            "ffmpeg_installed": bool(ffmpeg_version),
            "ffmpeg_version": ffmpeg_version,
            "encoders": encoders,
            "nvenc_supported": nvenc_supported,
            "protocols": [LEGACY_PROTOCOL, STREAM_PROTOCOL],
        }
        return cls.capabilities

    def _handle_capabilities(self) -> None:
        """处理能力查询请求。"""
        capabilities = WorkerHandler.capabilities or WorkerHandler._build_capabilities()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(capabilities).encode())


class Worker:
    """
    Worker 节点类

    启动 HTTP 服务器监听任务请求，执行转码任务
    """

    def __init__(self, port: int = 9000, work_dir: str = None):
        """
        初始化 Worker

        Args:
            port: 监听端口
            work_dir: 工作目录
        """
        self.port = port
        self.work_dir = work_dir or config.work_dir
        # WorkerHandler 统一读取全局 config.work_dir，这里同步命令行/GUI 指定的目录
        config.work_dir = self.work_dir
        self.server: Optional[WorkerHTTPServer] = None
        self._server_thread: Optional[threading.Thread] = None
        self._running = False

        # 确保工作目录存在
        os.makedirs(self.work_dir, exist_ok=True)

    def start(self) -> None:
        """启动 Worker 服务器（阻塞直到收到 KeyboardInterrupt 或 stop() 被调用）"""
        self.server = WorkerHTTPServer(("0.0.0.0", self.port), WorkerHandler)
        self._running = True

        logger.info(f"Worker 启动于 http://0.0.0.0:{self.port}")
        logger.info(f"工作目录: {self.work_dir}")

        # 在主线程中运行 serve_forever
        # KeyboardInterrupt 会被抛出到调用者
        try:
            self.server.serve_forever()
        finally:
            self._running = False

    def start_async(self) -> None:
        """异步启动 Worker 服务器（在后台线程中运行，立即返回）"""
        self.server = WorkerHTTPServer(("0.0.0.0", self.port), WorkerHandler)
        self._running = True

        logger.info(f"Worker 启动于 http://0.0.0.0:{self.port}")
        logger.info(f"工作目录: {self.work_dir}")

        # 在单独的线程中运行 serve_forever
        self._server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._server_thread.start()

    def stop_ffmpeg(self) -> None:
        """停止当前运行的 FFmpeg 进程"""
        WorkerHandler._stop_requested = True
        if WorkerHandler._ffmpeg_proc and WorkerHandler._ffmpeg_proc.poll() is None:
            logger.info("正在终止 FFmpeg 进程...")
            try:
                WorkerHandler._ffmpeg_proc.terminate()
                WorkerHandler._ffmpeg_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                WorkerHandler._ffmpeg_proc.kill()
                WorkerHandler._ffmpeg_proc.wait()
            except Exception as e:
                logger.debug(f"终止 FFmpeg 进程时出错: {e}")
            WorkerHandler._ffmpeg_proc = None

    def stop(self) -> None:
        """停止 Worker 服务器"""
        # 首先停止 FFmpeg 进程
        self.stop_ffmpeg()
        
        if self.server:
            was_running = self._running
            self._running = False
            if was_running:
                logger.info("正在停止 Worker...")
                try:
                    self.server.shutdown()
                except Exception as e:
                    logger.debug(f"shutdown() 异常（可忽略）: {e}")
                if self._server_thread:
                    self._server_thread.join(timeout=2)
                logger.info("Worker 已停止")

    @classmethod
    def get_status(cls) -> Dict[str, Any]:
        """获取当前状态"""
        return WorkerHandler.status


def main():
    """Worker 命令行入口"""
    import argparse

    parser = argparse.ArgumentParser(description="启动 Transcoder Cluster Worker 节点")
    parser.add_argument("--port", type=int, default=9000, help="监听端口 (默认: 9000)")
    parser.add_argument("--work-dir", type=str, default=None, help="工作目录")

    args = parser.parse_args()

    worker = Worker(port=args.port, work_dir=args.work_dir)
    worker.start()


if __name__ == "__main__":
    main()
