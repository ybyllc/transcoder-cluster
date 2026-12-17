#!/usr/bin/env python3
"""
GUI 控制端应用（单页流程工作台）
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
import zipfile
from tkinter import filedialog
from typing import Any, Dict, List, Optional, Tuple

import requests
import ttkbootstrap as ttk
from ttkbootstrap.constants import *
from ttkbootstrap.dialogs import Messagebox
from ttkbootstrap.widgets import ToolTip

from gui.tk_compat import ensure_supported_tk, use_native_ttk_on_legacy_macos
from transcoder_cluster import __version__
from transcoder_cluster.core.controller import Controller, Task
from transcoder_cluster.core.discovery import DiscoveryService
from transcoder_cluster.transcode.presets import get_preset, list_presets
from transcoder_cluster.utils.config import config
from transcoder_cluster.utils.logger import get_logger

ttk = use_native_ttk_on_legacy_macos(ttk)
logger = get_logger(__name__)

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".flv", ".wmv", ".m4v", ".ts", ".webm"}
CODEC_OPTIONS = ["libx265", "libx264", "hevc_nvenc", "h264_nvenc"]
CODEC_DEFAULT_QUALITY_HINTS = {
    "libx265": "默认 CRF 28",
    "libx264": "默认 CRF 23",
    "hevc_nvenc": "默认自动质量",
    "h264_nvenc": "默认自动质量",
}

# UI 默认尺寸
BTN_PADDING = (10, 7)
LEFT_PANEL_DEFAULT_WIDTH = 500
RIGHT_PANEL_MIN_WIDTH = 760
PANE_MIN_LEFT_WIDTH = 260
PANE_MAX_LEFT_WIDTH = 550


class ControllerApp:
    """GUI 控制端应用。"""

    def __init__(self, root: ttk.Window):
        self.root = root
        self.controller = Controller()
        self.discovery = DiscoveryService(on_node_discovered=self._on_node_discovered)

        self.selected_files: List[str] = []
        self.file_info_map: Dict[str, str] = {}
        self.file_tree_item_map: Dict[str, str] = {}
        self.current_tasks: List[Task] = []
        self.node_capabilities: Dict[str, Dict[str, Any]] = {}
        self.node_runtime_status: Dict[str, Dict[str, Any]] = {}
        self._capabilities_fetching: set = set()
        self.active_worker_ips: List[str] = []
        self._stop_in_progress = False
        self._stop_worker_requests_done = True

        self.running = False
        self.dispatch_thread: Optional[threading.Thread] = None
        self.dispatch_stop_event = threading.Event()
        self._last_discovery_time = 0.0
        self._pane_width_initialized = False
        self._pane_init_attempts = 0

        self.user_config_path = os.path.join(os.getcwd(), "controller_gui_config.json")
        self._load_user_config()

        self._create_ui()
        self._check_local_ffmpeg_async()
        self._refresh_nodes_tree()

        self.discovery.start()
        self._broadcast_discovery()
        self._schedule_refresh()

    def _create_ui(self):
        main_frame = ttk.Frame(self.root, padding=10)
        main_frame.pack(fill=BOTH, expand=YES)

        self.content_pane = ttk.Panedwindow(main_frame, orient=HORIZONTAL)
        self.content_pane.pack(fill=BOTH, expand=YES)

        self.left_panel_frame = ttk.Frame(self.content_pane, width=LEFT_PANEL_DEFAULT_WIDTH)
        self.left_panel_frame.pack_propagate(False)

        self.left_scroll_container = ttk.Frame(self.left_panel_frame)
        self.left_scroll_container.pack(side=TOP, fill=BOTH, expand=YES)

        self.left_canvas = tk.Canvas(self.left_scroll_container, highlightthickness=0)
        self.left_v_scrollbar = tk.Scrollbar(
            self.left_scroll_container,
            orient=VERTICAL,
            command=self.left_canvas.yview,
        )
        self.left_h_scrollbar = tk.Scrollbar(
            self.left_scroll_container,
            orient=HORIZONTAL,
            command=self.left_canvas.xview,
        )
        self.left_canvas.configure(
            yscrollcommand=self.left_v_scrollbar.set,
            xscrollcommand=self.left_h_scrollbar.set,
        )
        self.left_v_scrollbar.pack(side=RIGHT, fill=Y)
        self.left_h_scrollbar.pack(side=BOTTOM, fill=X)
        self.left_canvas.pack(side=LEFT, fill=BOTH, expand=YES)
        self._left_v_scroll_enabled = False
        self._left_h_scroll_enabled = False

        self.left_frame = ttk.Frame(self.left_canvas)
        self.left_canvas_window = self.left_canvas.create_window((0, 0), window=self.left_frame, anchor="nw")
        self.left_frame.bind("<Configure>", self._on_left_content_configure)
        self.left_canvas.bind("<Configure>", self._on_left_canvas_configure)

        self.left_action_frame = ttk.Frame(self.left_panel_frame, padding=(0, 8, 0, 0))
        self.left_action_frame.pack(side=BOTTOM, fill=X)

        self.right_frame = ttk.Frame(self.content_pane)
        try:
            self.content_pane.add(self.left_panel_frame, weight=2)
            self.content_pane.add(self.right_frame, weight=3)
        except tk.TclError:
            self.content_pane.add(self.left_panel_frame)
            self.content_pane.add(self.right_frame)
        self.content_pane.bind("<Configure>", self._ensure_initial_pane_width, add="+")
        self.content_pane.bind("<ButtonRelease-1>", self._ensure_initial_pane_width, add="+")
        self.root.after_idle(self._set_initial_pane_width)

        self.bottom_frame = ttk.Frame(main_frame)
        self.bottom_frame.pack(fill=X, pady=(10, 0))

        self._create_left_flow_panel()
        self._create_left_action_panel()
        self._create_right_file_panel()
        self._create_bottom_status_panel()
        self._bind_left_scroll_widgets(self.left_frame)

    def _set_initial_pane_width(self):
        """设置左栏初始宽度，用户可拖拽调整。"""
        try:
            total_width = self.content_pane.winfo_width()
            if total_width <= 20:
                if self._pane_init_attempts < 12:
                    self._pane_init_attempts += 1
                    self.root.after(80, self._set_initial_pane_width)
                return

            if self._clamp_left_pane_width(preferred=LEFT_PANEL_DEFAULT_WIDTH):
                self._pane_width_initialized = True
            elif self._pane_init_attempts < 12:
                self._pane_init_attempts += 1
                self.root.after(80, self._set_initial_pane_width)
        except Exception:
            pass

    def _get_left_pane_bounds(self) -> Tuple[int, int]:
        """计算左栏允许的最小/最大宽度。"""
        total_width = self.content_pane.winfo_width()
        if total_width <= 20:
            return PANE_MIN_LEFT_WIDTH, PANE_MAX_LEFT_WIDTH

        max_left_by_window = max(PANE_MIN_LEFT_WIDTH, total_width - RIGHT_PANEL_MIN_WIDTH)
        max_left = min(PANE_MAX_LEFT_WIDTH, max_left_by_window)
        if max_left < PANE_MIN_LEFT_WIDTH:
            max_left = PANE_MIN_LEFT_WIDTH
        return PANE_MIN_LEFT_WIDTH, max_left

    def _clamp_left_pane_width(self, preferred: Optional[int] = None) -> bool:
        """将左栏宽度限制在允许范围内。"""
        min_left, max_left = self._get_left_pane_bounds()
        current = int(self.content_pane.sashpos(0))
        target = int(preferred) if preferred is not None else current
        target = max(min_left, min(max_left, target))

        if current != target:
            self.content_pane.sashpos(0, target)
        self.left_panel_frame.configure(width=target)
        return int(self.content_pane.sashpos(0)) > 1

    def _ensure_initial_pane_width(self, _event=None):
        """兜底保证首帧左栏不被压成 0。"""
        if not self._pane_width_initialized:
            self._set_initial_pane_width()
            return
        self._clamp_left_pane_width()

    def _create_left_flow_panel(self):
        ffmpeg_frame = ttk.Frame(self.left_frame, padding=(0, 0, 0, 8))
        ffmpeg_frame.pack(fill=X)
        self.ffmpeg_version_var = ttk.StringVar(value="FFmpeg: 检测中...")
        ttk.Label(ffmpeg_frame, textvariable=self.ffmpeg_version_var, font=("Arial", 10)).pack(side=LEFT)

        self.install_ffmpeg_btn = ttk.Button(
            ffmpeg_frame,
            text="安装 FFmpeg",
            bootstyle="warning",
            command=self._install_ffmpeg,
            padding=BTN_PADDING,
        )
        self.install_ffmpeg_btn.pack(side=RIGHT)
        ToolTip(self.install_ffmpeg_btn, text="检测不到 FFmpeg 时可自动下载安装")

        files_frame = ttk.Labelframe(self.left_frame, text="添加文件", padding=10)
        files_frame.pack(fill=X, pady=(0, 8))

        files_button_row = ttk.Frame(files_frame)
        files_button_row.pack(fill=X)
        ttk.Button(files_button_row, text="添加文件", bootstyle="primary", command=self._add_files, padding=BTN_PADDING).pack(side=LEFT)
        ttk.Button(files_button_row, text="添加文件夹", bootstyle="info", command=self._add_folder, padding=BTN_PADDING).pack(side=LEFT, padx=(8, 0))
        ttk.Button(files_button_row, text="清空列表", bootstyle="danger", command=self._clear_files, padding=BTN_PADDING).pack(side=LEFT, padx=(20, 0))

        suffix_row = ttk.Frame(files_frame)
        suffix_row.pack(fill=X, pady=(8, 0))
        suffix_label = ttk.Label(suffix_row, text="输出文件后缀：")
        suffix_label.pack(side=LEFT)
        ToolTip(suffix_label, text="默认值是 _transcoded；留空会自动使用默认值。")
        self.output_suffix_var = ttk.StringVar(value="_transcoded")
        suffix_entry = ttk.Entry(suffix_row, textvariable=self.output_suffix_var, width=18)
        suffix_entry.pack(side=LEFT, padx=(6, 0))
        ToolTip(suffix_entry, text="默认值是 _transcoded；留空会自动使用默认值。")

        cfg_frame = ttk.Labelframe(self.left_frame, text="转码配置", padding=10)
        cfg_frame.pack(fill=X, pady=(0, 8))

        preset_label = ttk.Label(cfg_frame, text="预设:")
        preset_label.grid(row=0, column=0, sticky=W, pady=3)
        ToolTip(preset_label, text="选择一组常用转码参数组合，适合快速开始。")
        self.preset_var = ttk.StringVar()
        self.preset_combo = ttk.Combobox(cfg_frame, textvariable=self.preset_var, values=list_presets(), state="readonly", width=26)
        self.preset_combo.grid(row=0, column=1, sticky=W, pady=3)
        preset_names = list_presets()
        if preset_names:
            self.preset_combo.set(preset_names[0])
        self.preset_combo.bind("<<ComboboxSelected>>", self._on_preset_changed)

        codec_label = ttk.Label(cfg_frame, text="编码器:")
        codec_label.grid(row=1, column=0, sticky=W, pady=3)
        ToolTip(
            codec_label,
            text="x265：体积更小，时间更长（默认）。\nx264：体积正常，时间快。",
        )
        self.codec_var = ttk.StringVar(value="libx265")
        self.codec_combo = ttk.Combobox(cfg_frame, textvariable=self.codec_var, values=CODEC_OPTIONS, state="readonly", width=26)
        self.codec_combo.grid(row=1, column=1, sticky=W, pady=3)
        self.codec_combo.bind("<<ComboboxSelected>>", self._on_codec_changed)

        crf_label = ttk.Label(cfg_frame, text="CRF/CQ:")
        crf_label.grid(row=2, column=0, sticky=W, pady=3)
        self.crf_label_tooltip = ToolTip(crf_label, text="")
        crf_row = ttk.Frame(cfg_frame)
        crf_row.grid(row=2, column=1, sticky=W, pady=3)
        self.crf_var = ttk.StringVar(value="28")
        crf_entry = ttk.Entry(crf_row, textvariable=self.crf_var, width=10)
        crf_entry.pack(side=LEFT)
        self.crf_entry_tooltip = ToolTip(crf_entry, text="")

        resolution_label = ttk.Label(cfg_frame, text="最大分辨率:")
        resolution_label.grid(row=3, column=0, sticky=W, pady=3)
        ToolTip(resolution_label, text="超过该宽高时会按比例缩小，不拉伸。")
        size_row = ttk.Frame(cfg_frame)
        size_row.grid(row=3, column=1, sticky=W, pady=3)

        ttk.Label(size_row, text="宽").pack(side=LEFT)
        self.max_width_var = ttk.StringVar(value="")
        ttk.Entry(size_row, textvariable=self.max_width_var, width=8).pack(side=LEFT, padx=(4, 10))

        ttk.Label(size_row, text="高").pack(side=LEFT)
        self.max_height_var = ttk.StringVar(value="")
        ttk.Entry(size_row, textvariable=self.max_height_var, width=8).pack(side=LEFT, padx=(4, 0))

        trim_label = ttk.Label(cfg_frame, text="裁剪开头(秒):")
        trim_label.grid(row=4, column=0, sticky=W, pady=3)
        ToolTip(trim_label, text="从指定秒数开始保留，之前的画面会被裁掉；0 表示不裁剪。")
        self.trim_start_var = ttk.StringVar(value="0")
        self.trim_start_entry = ttk.Entry(cfg_frame, textvariable=self.trim_start_var, width=10)
        self.trim_start_entry.grid(row=4, column=1, sticky=W, pady=3)
        ToolTip(self.trim_start_entry, text="从指定秒数开始保留，之前的画面会被裁掉；0 表示不裁剪。")

        self.codec_support_var = ttk.StringVar(value="编码器支持: 等待节点")
        ttk.Label(
            cfg_frame,
            textvariable=self.codec_support_var,
            bootstyle="info",
        ).grid(row=5, column=0, columnspan=2, sticky=W, pady=(6, 0))

        delete_row = ttk.Frame(cfg_frame)
        delete_row.grid(row=6, column=0, columnspan=2, sticky=W, pady=(6, 0))
        self.delete_original_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            delete_row,
            text="成功后删除原文件",
            variable=self.delete_original_var,
        ).pack(side=LEFT)
        ttk.Label(
            delete_row,
            text="谨慎：删除后不可恢复",
            bootstyle="danger",
        ).pack(side=LEFT, padx=(8, 0))

        dispatch_frame = ttk.Labelframe(self.left_frame, text="任务模式", padding=10)
        dispatch_frame.pack(fill=X, pady=(0, 8))

        self.dispatch_mode_var = ttk.StringVar(value="auto")
        ttk.Radiobutton(dispatch_frame, text="分配任务至全部节点", variable=self.dispatch_mode_var, value="auto", command=self._on_dispatch_mode_changed).pack(anchor=W)

        single_row = ttk.Frame(dispatch_frame)
        single_row.pack(fill=X, pady=(6, 0))

        ttk.Radiobutton(single_row, text="指定节点 IP", variable=self.dispatch_mode_var, value="single", command=self._on_dispatch_mode_changed).pack(side=LEFT)

        self.node_var = ttk.StringVar()
        self.node_combo = ttk.Combobox(single_row, textvariable=self.node_var, state="readonly", width=15)
        self.node_combo.pack(side=LEFT, padx=(8, 0))

        ttk.Button(
            single_row,
            text="刷新",
            width=6,
            bootstyle="secondary",
            command=self._broadcast_discovery,
            padding=BTN_PADDING,
        ).pack(side=LEFT, padx=(6, 0))

        self._update_crf_tooltip()
        self._on_preset_changed()
        self._on_dispatch_mode_changed()

    def _create_left_action_panel(self):
        """左侧固定底部操作区，始终可见。"""
        run_frame = ttk.Labelframe(self.left_action_frame, text="开始转码", padding=10)
        run_frame.pack(fill=X)

        self.start_btn = ttk.Button(
            run_frame,
            text="开始转码",
            bootstyle="success",
            command=self._start_transcode,
            padding=(12, 9),
        )
        self.start_btn.pack(fill=X)

    def _set_run_button_mode(self, running: bool, stopping: bool = False):
        """切换开始/停止按钮状态。"""
        if stopping:
            self.start_btn.config(text="停止中", bootstyle="secondary", state=DISABLED, command=self._stop_transcode)
            return

        if running:
            self.start_btn.config(text="停止转码", bootstyle="danger", state=NORMAL, command=self._stop_transcode)
        else:
            self.start_btn.config(text="开始转码", bootstyle="success", state=NORMAL, command=self._start_transcode)

    def _create_right_file_panel(self):
        files_frame = ttk.Labelframe(self.right_frame, text="文件列表", padding=8)
        files_frame.pack(fill=BOTH, expand=YES)

        columns = ("task_no", "file", "source", "status", "progress", "worker", "output")
        self.files_tree = ttk.Treeview(files_frame, columns=columns, show="headings", bootstyle="primary")

        self.files_tree.heading("task_no", text="任务号")
        self.files_tree.heading("file", text="文件")
        self.files_tree.heading("source", text="源分辨率")
        self.files_tree.heading("status", text="状态")
        self.files_tree.heading("progress", text="进度")
        self.files_tree.heading("worker", text="节点")
        self.files_tree.heading("output", text="输出")

        self.files_tree.column("task_no", width=70, anchor=CENTER)
        self.files_tree.column("file", width=240)
        self.files_tree.column("source", width=100, anchor=CENTER)
        self.files_tree.column("status", width=100, anchor=CENTER)
        self.files_tree.column("progress", width=80, anchor=CENTER)
        self.files_tree.column("worker", width=120, anchor=CENTER)
        self.files_tree.column("output", width=260)

        self.files_tree.pack(fill=BOTH, expand=YES)

        list_actions = ttk.Frame(files_frame)
        list_actions.pack(fill=X, pady=(8, 0))
        ttk.Button(
            list_actions,
            text="清空列表",
            bootstyle="danger",
            command=self._clear_files,
            padding=BTN_PADDING,
        ).pack(side=RIGHT)

        self.files_blank_context_menu = tk.Menu(self.root, tearoff=0)
        self.files_blank_context_menu.add_command(label="添加文件", command=self._add_files)
        self.files_blank_context_menu.add_command(label="添加文件夹", command=self._add_folder)
        self.files_blank_context_menu.add_separator()
        self.files_blank_context_menu.add_command(label="清空列表", command=self._clear_files)

        self.files_item_context_menu = tk.Menu(self.root, tearoff=0)
        self.files_item_context_menu.add_command(label="删除任务", command=self._remove_selected_task)
        self.files_tree.bind("<Button-3>", self._show_files_context_menu, add="+")
        self.files_tree.bind("<Button-2>", self._show_files_context_menu, add="+")

    def _create_bottom_status_panel(self):
        total_frame = ttk.Labelframe(self.bottom_frame, text="总进度", padding=8)
        total_frame.pack(fill=X)

        self.overall_progress_var = ttk.IntVar(value=0)
        self.overall_progress = ttk.Progressbar(total_frame, variable=self.overall_progress_var, maximum=100, bootstyle="success-striped")
        self.overall_progress.pack(fill=X)

        self.overall_label_var = ttk.StringVar(value="总进度: 0% (0/0)")
        ttk.Label(total_frame, textvariable=self.overall_label_var).pack(anchor=W, pady=(4, 0))

        nodes_frame = ttk.Frame(self.bottom_frame, padding=8)
        nodes_frame.pack(fill=X, pady=(8, 0))

        nodes_header = ttk.Frame(nodes_frame)
        nodes_header.pack(fill=X, pady=(0, 6))
        ttk.Label(nodes_header, text="节点状态").pack(side=LEFT)
        ttk.Button(
            nodes_header,
            text="刷新节点",
            bootstyle="secondary",
            command=self._refresh_nodes_now,
            padding=BTN_PADDING,
        ).pack(side=RIGHT)

        node_columns = ("hostname", "ip", "status", "progress", "ffmpeg", "nvenc")
        self.nodes_tree = ttk.Treeview(nodes_frame, columns=node_columns, show="headings", height=6)

        self.nodes_tree.heading("hostname", text="主机名")
        self.nodes_tree.heading("ip", text="IP")
        self.nodes_tree.heading("status", text="状态")
        self.nodes_tree.heading("progress", text="进度")
        self.nodes_tree.heading("ffmpeg", text="FFmpeg")
        self.nodes_tree.heading("nvenc", text="NVENC")

        self.nodes_tree.column("hostname", width=130)
        self.nodes_tree.column("ip", width=130)
        self.nodes_tree.column("status", width=120, anchor=CENTER)
        self.nodes_tree.column("progress", width=80, anchor=CENTER)
        self.nodes_tree.column("ffmpeg", width=160)
        self.nodes_tree.column("nvenc", width=80, anchor=CENTER)

        self.nodes_tree.pack(fill=X)

    def _on_left_content_configure(self, _event=None):
        """同步左侧滚动区域大小。"""
        self.left_canvas.configure(scrollregion=self.left_canvas.bbox("all"))
        self._update_left_scroll_state()

    def _on_left_canvas_configure(self, event):
        """让左侧内容宽度跟随画布宽度。"""
        target_width = max(event.width, self.left_frame.winfo_reqwidth())
        self.left_canvas.itemconfigure(self.left_canvas_window, width=target_width)
        self._update_left_scroll_state()

    def _update_left_scroll_state(self):
        """仅在内容超出可视区时启用左栏滚动。"""
        bbox = self.left_canvas.bbox("all")
        canvas_height = self.left_canvas.winfo_height()
        canvas_width = self.left_canvas.winfo_width()
        if not bbox or canvas_height <= 1 or canvas_width <= 1:
            return

        content_height = bbox[3] - bbox[1]
        content_width = bbox[2] - bbox[0]
        should_v_scroll = content_height > canvas_height + 2
        should_h_scroll = content_width > canvas_width + 2

        if should_v_scroll != self._left_v_scroll_enabled:
            self._left_v_scroll_enabled = should_v_scroll
            if should_v_scroll:
                if not self.left_v_scrollbar.winfo_ismapped():
                    self.left_v_scrollbar.pack(side=RIGHT, fill=Y)
            else:
                self.left_canvas.yview_moveto(0.0)
                if self.left_v_scrollbar.winfo_ismapped():
                    self.left_v_scrollbar.pack_forget()

        if should_h_scroll != self._left_h_scroll_enabled:
            self._left_h_scroll_enabled = should_h_scroll
            if should_h_scroll:
                if not self.left_h_scrollbar.winfo_ismapped():
                    self.left_h_scrollbar.pack(side=BOTTOM, fill=X)
            else:
                self.left_canvas.xview_moveto(0.0)
                if self.left_h_scrollbar.winfo_ismapped():
                    self.left_h_scrollbar.pack_forget()

    def _on_left_mousewheel(self, event):
        """处理左侧滚动条滚轮滚动。"""
        if not self._left_v_scroll_enabled:
            return "break"
        if event.delta:
            self.left_canvas.yview_scroll(int(-event.delta / 120), "units")
        elif event.num == 4:
            self.left_canvas.yview_scroll(-1, "units")
        elif event.num == 5:
            self.left_canvas.yview_scroll(1, "units")
        return "break"

    def _on_left_shift_mousewheel(self, event):
        """处理左侧横向滚轮（Shift + 滚轮）。"""
        if not self._left_h_scroll_enabled:
            return "break"
        if event.delta:
            self.left_canvas.xview_scroll(int(-event.delta / 120), "units")
        elif event.num == 4:
            self.left_canvas.xview_scroll(-1, "units")
        elif event.num == 5:
            self.left_canvas.xview_scroll(1, "units")
        return "break"

    def _bind_left_scroll_widgets(self, widget):
        """递归绑定左栏鼠标滚轮事件。"""
        widget.bind("<MouseWheel>", self._on_left_mousewheel, add="+")
        widget.bind("<Shift-MouseWheel>", self._on_left_shift_mousewheel, add="+")
        widget.bind("<Button-4>", self._on_left_mousewheel, add="+")
        widget.bind("<Button-5>", self._on_left_mousewheel, add="+")
        for child in widget.winfo_children():
            self._bind_left_scroll_widgets(child)

    def _on_node_discovered(self, node_info: Dict[str, Any]):
        ip = node_info.get("ip")
        if ip and ip not in self.node_capabilities and ip not in self._capabilities_fetching:
            self._fetch_capabilities_async(ip)
        self.root.after(0, self._refresh_nodes_tree)

    def _broadcast_discovery(self):
        self._last_discovery_time = time.time()
        threading.Thread(target=self.discovery.broadcast_discovery, daemon=True).start()

    def _refresh_nodes_now(self):
        self._broadcast_discovery()
        self._refresh_nodes_tree()
        self._update_codec_support_hint()

    def _show_files_context_menu(self, event):
        row_id = self.files_tree.identify_row(event.y)
        if row_id:
            self.files_tree.selection_set(row_id)
            self.files_tree.focus(row_id)
            menu = self.files_item_context_menu
        else:
            self.files_tree.selection_remove(self.files_tree.selection())
            menu = self.files_blank_context_menu
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def _schedule_refresh(self):
        self._refresh_nodes_tree()
        self._refresh_file_tree()
        self._refresh_overall_progress()
        self._update_codec_support_hint()

        if time.time() - self._last_discovery_time > 8:
            self._broadcast_discovery()

        self.root.after(1000, self._schedule_refresh)

    def _add_files(self):
        paths = filedialog.askopenfilenames(
            title="选择视频文件",
            filetypes=[("视频文件", "*.mp4 *.mkv *.avi *.mov *.flv *.wmv *.m4v *.ts *.webm *.rmvb *.rm *.3gp"), ("所有文件", "*.*")],
        )
        self._add_input_paths(list(paths))

    def _add_folder(self):
        folder = filedialog.askdirectory(title="选择包含视频的文件夹")
        if not folder:
            return

        paths = []
        for root_dir, _, filenames in os.walk(folder):
            for filename in filenames:
                ext = os.path.splitext(filename)[1].lower()
                if ext in VIDEO_EXTENSIONS:
                    paths.append(os.path.join(root_dir, filename))

        self._add_input_paths(paths)

    def _add_input_paths(self, paths: List[str]):
        added = 0
        for path in paths:
            abs_path = os.path.abspath(path)
            if not os.path.isfile(abs_path):
                continue
            if abs_path in self.selected_files:
                continue
            self.selected_files.append(abs_path)
            self.file_info_map[abs_path] = self._probe_resolution(abs_path)
            added += 1

        if added > 0:
            self._refresh_file_tree()
            self._refresh_overall_progress()

    def _clear_files(self):
        if self.running:
            Messagebox.show_warning("任务执行中，暂不允许清空列表", "提示")
            return
        if not self.selected_files:
            return
        confirm = Messagebox.yesno("确认清空当前文件列表吗？", "确认")
        if not self._is_confirmed_yes(confirm):
            return
        self.selected_files = []
        self.file_info_map = {}
        self.file_tree_item_map = {}
        self.current_tasks = []
        self._refresh_file_tree()
        self._refresh_overall_progress()

    def _remove_selected_task(self):
        if self.running:
            Messagebox.show_warning("任务执行中，暂不允许删除任务", "提示")
            return
        selected = self.files_tree.selection()
        if not selected:
            return

        item_id = selected[0]
        file_path = self.file_tree_item_map.get(item_id)
        if not file_path:
            return

        confirm = Messagebox.yesno("确认删除选中的任务吗？", "确认")
        if not self._is_confirmed_yes(confirm):
            return

        self.selected_files = [path for path in self.selected_files if path != file_path]
        self.file_info_map.pop(file_path, None)
        self.current_tasks = [task for task in self.current_tasks if task.input_file != file_path]
        self._refresh_file_tree()
        self._refresh_overall_progress()

    def _probe_resolution(self, file_path: str) -> str:
        try:
            import ffmpeg

            info = ffmpeg.probe(file_path)
            for stream in info.get("streams", []):
                if stream.get("codec_type") == "video":
                    width = stream.get("width")
                    height = stream.get("height")
                    if width and height:
                        return f"{width}x{height}"
        except Exception:
            pass
        return "--"

    def _on_preset_changed(self, _event=None):
        preset_name = self.preset_var.get()
        if not preset_name:
            return

        try:
            preset = get_preset(preset_name)
        except KeyError:
            return

        if preset.codec and preset.codec != "none":
            self.codec_var.set(preset.codec)

        if preset.crf is not None:
            self.crf_var.set(str(preset.crf))

        if preset.resolution and ":" in preset.resolution:
            width, height = preset.resolution.split(":", 1)
            self.max_width_var.set(width)
            self.max_height_var.set(height)
        else:
            self.max_width_var.set("")
            self.max_height_var.set("")

        self.trim_start_var.set(f"{preset.trim_start:g}" if preset.trim_start else "0")

        self._update_crf_tooltip()
        self._update_codec_support_hint()

    def _on_codec_changed(self, _event=None):
        self._update_crf_tooltip()
        self._update_codec_support_hint()

    def _get_codec_default_quality_hint(self, codec: str) -> str:
        return CODEC_DEFAULT_QUALITY_HINTS.get(codec, "使用编码器官方默认值")

    def _build_crf_tooltip_text(self) -> str:
        codec = self.codec_var.get().strip()
        if not codec:
            codec = "libx265"
        default_hint = self._get_codec_default_quality_hint(codec)
        return (
            "值越小，画质越好，体积越大。填0表示默认\n"
            f"{codec}：{default_hint}。"
        )

    def _update_crf_tooltip(self):
        text = self._build_crf_tooltip_text()
        self.crf_label_tooltip.text = text
        self.crf_entry_tooltip.text = text

    def _on_dispatch_mode_changed(self):
        mode = self.dispatch_mode_var.get()
        if mode == "single":
            self.node_combo.config(state="readonly")
        else:
            self.node_combo.config(state="disabled")

    def _get_output_suffix(self) -> str:
        suffix = self.output_suffix_var.get().strip()
        if not suffix:
            suffix = "_transcoded"
            self.output_suffix_var.set(suffix)
        return suffix

    def _build_scale_filter(self, max_width: Optional[int], max_height: Optional[int]) -> Optional[str]:
        if max_width and max_height:
            return f"scale=w=min(iw\\,{max_width}):h=min(ih\\,{max_height}):force_original_aspect_ratio=decrease"
        if max_width:
            return f"scale=w=min(iw\\,{max_width}):h=-2"
        if max_height:
            return f"scale=w=-2:h=min(ih\\,{max_height})"
        return None

    def _build_ffmpeg_args(self) -> List[str]:
        preset_name = self.preset_var.get()
        preset = get_preset(preset_name) if preset_name else None

        codec = self.codec_var.get().strip() or (preset.codec if preset else "libx265")

        crf_value = None
        use_codec_default_quality = False
        crf_text = self.crf_var.get().strip()
        if crf_text:
            parsed_crf = int(crf_text)
            if parsed_crf == 0:
                use_codec_default_quality = True
            else:
                crf_value = parsed_crf
        elif preset and preset.crf is not None:
            crf_value = preset.crf

        max_width = int(self.max_width_var.get()) if self.max_width_var.get().strip() else None
        max_height = int(self.max_height_var.get()) if self.max_height_var.get().strip() else None
        scale_filter = self._build_scale_filter(max_width, max_height)

        trim_text = self.trim_start_var.get().strip()
        trim_start = float(trim_text) if trim_text else 0.0
        if trim_start < 0:
            raise ValueError("裁剪秒数不能为负数")

        args: List[str] = []
        if codec and codec != "none":
            args.extend(["-c:v", codec])

        if scale_filter:
            args.extend(["-vf", scale_filter])

        if not use_codec_default_quality and crf_value is not None and codec and codec != "none":
            if "_nvenc" in codec:
                args.extend(["-cq", str(crf_value)])
            else:
                args.extend(["-crf", str(crf_value)])
        elif preset and preset.bitrate:
            args.extend(["-b:v", preset.bitrate])

        if preset and preset.preset:
            args.extend(["-preset", preset.preset])

        if preset and preset.audio_codec:
            args.extend(["-c:a", preset.audio_codec])

        if preset and preset.audio_bitrate:
            args.extend(["-b:a", preset.audio_bitrate])

        if trim_start > 0:
            args.extend(["-ss", f"{trim_start:g}"])

        return args

    def _worker_supports_codec(self, worker_ip: str, codec: str) -> bool:
        if "_nvenc" not in codec:
            return True

        capabilities = self.node_capabilities.get(worker_ip)
        if not capabilities:
            # 硬件编码必须已明确探测到支持再放行
            return False
        encoders = capabilities.get("encoders") or []
        return codec in encoders

    def _update_codec_support_hint(self):
        codec = self.codec_var.get().strip()
        workers = self._get_discovered_worker_ips()
        if not workers:
            self.codec_support_var.set("编码器支持: 无节点")
            return

        if "_nvenc" not in codec:
            self.codec_support_var.set(f"编码器支持: {codec}（软件）")
            return

        support_count = sum(1 for ip in workers if self._worker_supports_codec(ip, codec))
        known_count = sum(1 for ip in workers if ip in self.node_capabilities)
        if known_count < len(workers):
            self.codec_support_var.set(
                f"编码器支持: {codec} {support_count}/{len(workers)}（检测 {known_count}/{len(workers)}）"
            )
        else:
            self.codec_support_var.set(f"编码器支持: {codec} {support_count}/{len(workers)}")

    def _start_transcode(self):
        if self.running:
            Messagebox.show_warning("已有任务正在执行", "提示")
            return

        if not self.selected_files:
            Messagebox.show_error("请先添加文件或文件夹", "错误")
            return

        try:
            ffmpeg_args = self._build_ffmpeg_args()
        except ValueError:
            Messagebox.show_error("CRF、最大宽/高、裁剪秒数必须是有效数字", "错误")
            return
        except KeyError as error:
            Messagebox.show_error(str(error), "错误")
            return

        codec = self.codec_var.get().strip()
        workers = self._get_discovered_worker_ips()
        if not workers:
            Messagebox.show_error("未发现可用节点，请先刷新节点", "错误")
            return

        mode = self.dispatch_mode_var.get()
        if mode == "single":
            selected_worker = self.node_var.get().strip()
            if not selected_worker:
                Messagebox.show_error("请选择目标节点 IP", "错误")
                return
            workers = [selected_worker]

        target_workers = workers
        if "_nvenc" in codec:
            supported_workers = [ip for ip in workers if self._worker_supports_codec(ip, codec)]
            known_count = sum(1 for ip in workers if ip in self.node_capabilities)
            if not supported_workers and known_count < len(workers):
                Messagebox.show_warning("NVENC 能力检测中，请稍后再试", "提示")
                return
            if not supported_workers:
                Messagebox.show_error(f"没有节点支持编码器 {codec}", "错误")
                return
            if mode == "auto" and len(supported_workers) < len(workers):
                Messagebox.show_info(f"部分节点不支持 {codec}，将自动使用支持的节点执行", "提示")
            target_workers = supported_workers

        # 二次启动时仅处理“新文件 + 未完成文件”，已完成任务默认跳过。
        files_to_run: List[str] = []
        retained_tasks: List[Task] = []
        existing_task_map: Dict[str, Task] = {task.input_file: task for task in self.current_tasks}
        skipped_completed = 0
        for file_path in self.selected_files:
            existing = existing_task_map.get(file_path)
            if existing and str(existing.status).lower() == "completed":
                retained_tasks.append(existing)
                skipped_completed += 1
                continue
            files_to_run.append(file_path)

        if not files_to_run:
            Messagebox.show_info(f"没有待转码任务，已完成 {skipped_completed}/{len(self.selected_files)}", "提示")
            self.current_tasks = retained_tasks
            self._refresh_file_tree()
            self._refresh_overall_progress()
            return

        output_suffix = self._get_output_suffix()
        tasks = self.controller.create_tasks_for_files(
            files_to_run,
            ffmpeg_args,
            max_attempts=2,
            output_suffix=output_suffix,
        )
        self.current_tasks = retained_tasks + tasks

        self.running = True
        self._stop_in_progress = False
        self._stop_worker_requests_done = True
        self.dispatch_stop_event.clear()
        self.active_worker_ips = list(dict.fromkeys(target_workers))
        self._set_run_button_mode(running=True)

        self._refresh_file_tree()
        self._refresh_overall_progress()

        def on_task_update(task: Task):
            self.root.after(0, self._on_task_runtime_update, task)

        def on_node_update(worker_ip: str, status: Dict[str, Any]):
            self.root.after(0, self._on_node_runtime_update, worker_ip, status)

        def dispatch_runner():
            try:
                result = self.controller.dispatch_tasks(
                    tasks,
                    target_workers,
                    on_task_update=on_task_update,
                    on_node_update=on_node_update,
                    stop_event=self.dispatch_stop_event,
                )
                self.root.after(0, self._on_dispatch_finished, result)
            except Exception as error:
                logger.exception("批量派发失败")
                self.root.after(0, self._on_dispatch_error, str(error))

        self.dispatch_thread = threading.Thread(target=dispatch_runner, daemon=True)
        self.dispatch_thread.start()

    def _collect_active_worker_ips(self) -> List[str]:
        workers = list(self.active_worker_ips)
        for task in self.current_tasks:
            if task.worker and str(task.status or "").lower() in ("uploading", "processing"):
                workers.append(task.worker)
        deduped = []
        seen = set()
        for ip in workers:
            if ip and ip not in seen:
                seen.add(ip)
                deduped.append(ip)
        return deduped

    def _stop_transcode(self):
        if not self.running or self._stop_in_progress:
            return
        confirm = Messagebox.yesno("确认停止当前转码任务吗？", "确认")
        if not self._is_confirmed_yes(confirm):
            return

        self._stop_in_progress = True
        self._stop_worker_requests_done = False
        self.dispatch_stop_event.set()
        self._set_run_button_mode(running=True, stopping=True)
        worker_ips = self._collect_active_worker_ips()

        def stop_runner():
            stop_results: Dict[str, bool] = {}
            for worker_ip in worker_ips:
                ok = self.controller.stop_worker_task(worker_ip)
                stop_results[worker_ip] = ok
                if not ok:
                    logger.warning("停止节点任务失败: %s", worker_ip)
            self.root.after(0, self._on_stop_worker_requests_done, stop_results)

        threading.Thread(target=stop_runner, daemon=True).start()

    def _on_stop_worker_requests_done(self, _stop_results: Dict[str, bool]):
        self._stop_worker_requests_done = True
        self._finalize_stop_button_if_ready()

    def _finalize_stop_button_if_ready(self):
        """仅在停止请求和调度线程都结束后恢复按钮。"""
        if not self._stop_in_progress:
            return
        if self.running:
            return
        if not self._stop_worker_requests_done:
            self._set_run_button_mode(running=True, stopping=True)
            return
        self._stop_in_progress = False
        self._stop_worker_requests_done = True
        self._set_run_button_mode(running=False)

    def _on_task_runtime_update(self, _task: Task):
        self._refresh_file_tree()
        self._refresh_overall_progress()

    def _on_node_runtime_update(self, worker_ip: str, status: Dict[str, Any]):
        incoming_state = self._get_status_value(status)
        # 轮询偶发超时时，避免用 unknown 覆盖正在上传/处理中的状态。
        if incoming_state == "unknown":
            current_state = self._get_status_value(self.node_runtime_status.get(worker_ip))
            if current_state in ("receiving", "uploading", "processing"):
                return
        self.node_runtime_status[worker_ip] = status
        self._refresh_nodes_tree()

    def _on_dispatch_finished(self, result: Dict[str, Any]):
        self.running = False
        self.active_worker_ips = []
        if self._stop_in_progress:
            self._finalize_stop_button_if_ready()
        else:
            self._set_run_button_mode(running=False)
        self._refresh_file_tree()
        self._refresh_overall_progress()

        total = result.get("total", 0)
        completed = result.get("completed", 0)
        failed = result.get("failed", 0)
        deleted_count = 0
        delete_errors: List[str] = []
        if self.delete_original_var.get():
            deleted_count, delete_errors = self._delete_completed_original_files()

        summary_lines = [
            "批量转码完成",
            f"总计: {total}",
            f"成功: {completed}",
            f"失败: {failed}",
        ]
        if self.delete_original_var.get():
            summary_lines.append(f"已删除原文件: {deleted_count}")
            if delete_errors:
                summary_lines.append(f"删除失败: {len(delete_errors)}")
                logger.warning("原文件删除失败: %s", " | ".join(delete_errors))

        Messagebox.show_info("\n".join(summary_lines), "完成")

    def _on_dispatch_error(self, error_message: str):
        self.running = False
        self.active_worker_ips = []
        if self._stop_in_progress:
            self._finalize_stop_button_if_ready()
        else:
            self._set_run_button_mode(running=False)
        Messagebox.show_error(f"任务执行异常: {error_message}", "错误")

    def _delete_completed_original_files(self) -> Tuple[int, List[str]]:
        deleted_paths: List[str] = []
        delete_errors: List[str] = []

        for task in self.current_tasks:
            if task.status != "completed":
                continue

            input_path = os.path.abspath(task.input_file)
            output_path = os.path.abspath(task.output_file)
            if input_path == output_path:
                continue
            if not os.path.exists(input_path):
                continue

            try:
                os.remove(input_path)
                deleted_paths.append(input_path)
            except Exception as error:
                delete_errors.append(f"{os.path.basename(input_path)}: {error}")

        if deleted_paths:
            deleted_set = set(deleted_paths)
            self.selected_files = [path for path in self.selected_files if os.path.abspath(path) not in deleted_set]
            for path in deleted_set:
                self.file_info_map.pop(path, None)
            self._refresh_file_tree()
            self._refresh_overall_progress()

        return len(deleted_paths), delete_errors

    def _get_discovered_worker_ips(self) -> List[str]:
        ips = [info.get("ip") for info in self.discovery.discovered_nodes.values() if info.get("ip")]
        seen = set()
        result = []
        for ip in ips:
            if ip not in seen:
                seen.add(ip)
                result.append(ip)
        return result

    def _get_task_by_input(self, input_file: str) -> Optional[Task]:
        for task in self.current_tasks:
            if task.input_file == input_file:
                return task
        return None

    def _get_task_display_no(self, task: Optional[Task], fallback_index: int) -> str:
        """任务号展示：优先使用 task_x 的编号，未创建任务时使用列表序号。"""
        if not task:
            return str(fallback_index)
        task_id = str(task.id or "")
        if task_id.startswith("task_"):
            suffix = task_id.split("_", 1)[1]
            if suffix.isdigit():
                return suffix
        return task_id or str(fallback_index)

    def _get_status_value(self, status: Any) -> str:
        """标准化节点状态值，便于比较。"""
        if isinstance(status, dict):
            return str(status.get("status", "unknown")).lower()
        if status is None:
            return "unknown"
        return str(status).lower()

    @staticmethod
    def _is_confirmed_yes(confirm: Any) -> bool:
        """兼容 Messagebox.yesno 在不同平台/主题下的返回值。"""
        if isinstance(confirm, bool):
            return confirm
        return str(confirm).strip().lower() in {"yes", "true", "ok", "1"}

    def _format_task_status(self, status: str) -> str:
        mapping = {
            "pending": "等待中",
            "uploading": "上传中",
            "processing": "处理中",
            "completed": "已完成",
            "failed": "失败",
            "error": "错误",
        }
        return mapping.get(status, status)

    def _refresh_file_tree(self):
        for item in self.files_tree.get_children():
            self.files_tree.delete(item)
        self.file_tree_item_map = {}

        output_suffix = self._get_output_suffix()
        for index, file_path in enumerate(self.selected_files, start=1):
            task = self._get_task_by_input(file_path)
            task_no = self._get_task_display_no(task, fallback_index=index)
            file_name = os.path.basename(file_path)
            source_resolution = self.file_info_map.get(file_path, "--")

            if task:
                status_text = self._format_task_status(task.status)
                progress_text = f"{int(task.progress)}%"
                worker_text = task.worker or ""
                output_text = os.path.basename(task.output_file)
            else:
                status_text = "待开始"
                progress_text = "0%"
                worker_text = ""
                output_text = os.path.basename(self.controller.build_output_path(file_path, suffix=output_suffix))

            item_id = self.files_tree.insert(
                "",
                END,
                values=(task_no, file_name, source_resolution, status_text, progress_text, worker_text, output_text),
            )
            self.file_tree_item_map[item_id] = file_path

    def _format_node_status(self, status: Any) -> str:
        if isinstance(status, dict):
            state = status.get("status", "unknown")
            progress = int(status.get("progress", 0))
            if state in ("receiving", "uploading"):
                return f"上传中"
            if state == "processing":
                return f"处理中"
            if state in ("idle", "completed"):
                return "空闲"
            if state == "error":
                return "错误"
            return str(state)

        state = str(status)
        mapping = {
            "receiving": "上传中",
            "uploading": "上传中",
            "processing": "处理中",
            "idle": "空闲",
            "completed": "空闲",
            "error": "错误",
            "unknown": "未知",
        }
        return mapping.get(state, state)

    def _refresh_nodes_tree(self):
        for item in self.nodes_tree.get_children():
            self.nodes_tree.delete(item)

        workers = self._get_discovered_worker_ips()
        self.node_combo["values"] = workers
        if workers and self.node_var.get() not in workers:
            self.node_var.set(workers[0])

        for node_info in self.discovery.discovered_nodes.values():
            ip = node_info.get("ip", "")
            runtime_status = self.node_runtime_status.get(ip)
            discovery_status = node_info.get("status", "unknown")
            runtime_state = self._get_status_value(runtime_status)
            if runtime_status and runtime_state != "unknown":
                status_source = runtime_status
            else:
                status_source = discovery_status

            progress = "--"
            if isinstance(status_source, dict):
                progress = f"{int(status_source.get('progress', 0))}%"

            capabilities = self.node_capabilities.get(ip, {})
            ffmpeg_version = capabilities.get("ffmpeg_version") or "--"
            if ffmpeg_version and ffmpeg_version != "--":
                ffmpeg_version = str(ffmpeg_version)[:24]
            nvenc_text = "支持" if capabilities.get("nvenc_supported") else "不支持"
            if not capabilities:
                nvenc_text = "--"

            self.nodes_tree.insert(
                "",
                END,
                values=(
                    node_info.get("hostname", ""),
                    ip,
                    self._format_node_status(status_source),
                    progress,
                    ffmpeg_version,
                    nvenc_text,
                ),
            )

            if ip and ip not in self.node_capabilities and ip not in self._capabilities_fetching:
                self._fetch_capabilities_async(ip)

    def _refresh_overall_progress(self):
        total = len(self.selected_files)
        if total == 0:
            self.overall_progress_var.set(0)
            self.overall_label_var.set("总进度: 0% (0/0)")
            return

        if not self.current_tasks:
            self.overall_progress_var.set(0)
            self.overall_label_var.set(f"总进度: 0% (0/{total})")
            return

        progress_sum = 0
        for task in self.current_tasks:
            task_status = str(task.status or "").lower()
            if task_status == "completed":
                progress_sum += 100
            elif task_status == "processing":
                progress_sum += max(0, min(100, int(task.progress)))
            else:
                # 上传中/等待中/失败等状态先不计入总进度
                progress_sum += 0
        max_progress = len(self.current_tasks) * 100
        overall_percent = int(round((progress_sum * 100) / max_progress)) if max_progress else 0
        completed = sum(1 for task in self.current_tasks if task.status == "completed")

        self.overall_progress_var.set(overall_percent)
        self.overall_label_var.set(f"总进度: {overall_percent}% (已完成 {completed}/{len(self.current_tasks)})")

    def _fetch_capabilities_async(self, worker_ip: str):
        self._capabilities_fetching.add(worker_ip)

        def runner():
            try:
                capabilities = self.controller.get_worker_capabilities(worker_ip)
                self.node_capabilities[worker_ip] = capabilities
            finally:
                self._capabilities_fetching.discard(worker_ip)
                self.root.after(0, self._update_codec_support_hint)
                self.root.after(0, self._refresh_nodes_tree)

        threading.Thread(target=runner, daemon=True).start()

    def _check_local_ffmpeg(self):
        installed = False
        version = ""
        try:
            result = subprocess.run(
                [config.ffmpeg_path, "-version"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0:
                first_line = result.stdout.splitlines()[0] if result.stdout else ""
                version = first_line.replace("ffmpeg version", "").strip()
                installed = True
        except Exception:
            pass

        self._apply_ffmpeg_status(installed, version)

    def _apply_ffmpeg_status(self, installed: bool, version: str = ""):
        if installed:
            self.ffmpeg_version_var.set(f"FFmpeg: {version}")
            if self.install_ffmpeg_btn.winfo_manager():
                self.install_ffmpeg_btn.pack_forget()
            return

        self.ffmpeg_version_var.set("FFmpeg: 未安装")
        self.install_ffmpeg_btn.config(bootstyle="warning")
        if not self.install_ffmpeg_btn.winfo_manager():
            self.install_ffmpeg_btn.pack(side=RIGHT)

    def _check_local_ffmpeg_async(self):
        """后台检测 FFmpeg，避免启动时窗口空白或卡顿。"""
        def runner():
            installed = False
            version = ""
            try:
                result = subprocess.run(
                    [config.ffmpeg_path, "-version"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if result.returncode == 0:
                    first_line = result.stdout.splitlines()[0] if result.stdout else ""
                    version = first_line.replace("ffmpeg version", "").strip()
                    installed = True
            except Exception:
                pass

            self.root.after(0, lambda: self._apply_ffmpeg_status(installed, version))

        threading.Thread(target=runner, daemon=True).start()

    def _install_ffmpeg(self):
        self.install_ffmpeg_btn.config(state=DISABLED)

        def runner():
            try:
                if sys.platform == "win32":
                    self._install_ffmpeg_windows()
                elif sys.platform == "darwin":
                    self._install_ffmpeg_macos()
                else:
                    raise RuntimeError(
                        "当前系统不支持自动安装。请使用系统包管理器安装 FFmpeg，"
                        "或通过 TC_FFMPEG_PATH 指定可执行文件。"
                    )
                self.root.after(0, lambda: Messagebox.show_info("FFmpeg 安装完成", "成功"))
            except Exception as error:
                logger.exception("安装 FFmpeg 失败")
                self.root.after(
                    0,
                    lambda: Messagebox.show_error(
                        f"自动安装失败: {error}\n请安装 FFmpeg 后重启应用，或通过 TC_FFMPEG_PATH 指定路径。",
                        "安装失败",
                    ),
                )
            finally:
                self.root.after(0, self._check_local_ffmpeg)
                self.root.after(0, lambda: self.install_ffmpeg_btn.config(state=NORMAL))

        threading.Thread(target=runner, daemon=True).start()

    def _install_ffmpeg_windows(self):
        download_url = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

        with tempfile.TemporaryDirectory() as temp_dir:
            zip_path = os.path.join(temp_dir, "ffmpeg.zip")
            extract_dir = os.path.join(temp_dir, "extract")

            response = requests.get(download_url, stream=True, timeout=90)
            response.raise_for_status()
            with open(zip_path, "wb") as file:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        file.write(chunk)

            with zipfile.ZipFile(zip_path, "r") as zf:
                zf.extractall(extract_dir)

            ffmpeg_exe = None
            ffprobe_exe = None
            for root_dir, _, files in os.walk(extract_dir):
                if "ffmpeg.exe" in files:
                    ffmpeg_exe = os.path.join(root_dir, "ffmpeg.exe")
                if "ffprobe.exe" in files:
                    ffprobe_exe = os.path.join(root_dir, "ffprobe.exe")

            if not ffmpeg_exe:
                raise RuntimeError("安装包中未找到 ffmpeg.exe")

            install_bin = os.path.join(os.getcwd(), "tools", "ffmpeg", "bin")
            os.makedirs(install_bin, exist_ok=True)

            target_ffmpeg = os.path.join(install_bin, "ffmpeg.exe")
            shutil.copy2(ffmpeg_exe, target_ffmpeg)

            if ffprobe_exe:
                target_ffprobe = os.path.join(install_bin, "ffprobe.exe")
                shutil.copy2(ffprobe_exe, target_ffprobe)

            config.ffmpeg_path = target_ffmpeg
            self._save_user_config()

    def _install_ffmpeg_macos(self):
        """通过 Homebrew 安装 FFmpeg，不修改系统目录。"""
        brew = shutil.which("brew")
        if not brew:
            raise RuntimeError("未找到 Homebrew。请先从 https://brew.sh 安装 Homebrew")

        result = subprocess.run(
            [brew, "install", "ffmpeg"],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            # Homebrew 已安装时会返回非零，仍应继续检查 ffmpeg 是否可用。
            if not shutil.which("ffmpeg"):
                detail = (result.stderr or result.stdout or "未知错误").strip()
                raise RuntimeError(detail[-500:])

        ffmpeg_path = shutil.which("ffmpeg")
        if not ffmpeg_path:
            raise RuntimeError("Homebrew 安装完成，但 PATH 中仍未找到 ffmpeg")
        config.ffmpeg_path = ffmpeg_path
        self._save_user_config()

    def _load_user_config(self):
        if not os.path.exists(self.user_config_path):
            return
        try:
            with open(self.user_config_path, "r", encoding="utf-8") as file:
                data = json.load(file)
            ffmpeg_path = data.get("ffmpeg_path")
            if ffmpeg_path:
                config.ffmpeg_path = ffmpeg_path
        except Exception as error:
            logger.warning(f"读取 GUI 配置失败: {error}")

    def _save_user_config(self):
        try:
            with open(self.user_config_path, "w", encoding="utf-8") as file:
                json.dump({"ffmpeg_path": config.ffmpeg_path}, file, ensure_ascii=False, indent=2)
        except Exception as error:
            logger.warning(f"保存 GUI 配置失败: {error}")

    def run(self):
        self.root.mainloop()

    def close(self):
        self.dispatch_stop_event.set()
        self.discovery.stop()


def main():
    ensure_supported_tk()
    os.environ.setdefault("TK_SILENCE_DEPRECATION", "1")
    version_tag = __version__ if str(__version__).startswith("v") else f"v{__version__}"
    root = ttk.Window(
        title=f"Transcoder Cluster {version_tag} - 主控端",
        themename="cosmo",
        iconphoto=None,
        size=(1700, 1250),
    )
    app = ControllerApp(root)
    # Native Tk on older macOS may defer pack geometry until an idle pass.
    root.update_idletasks()

    def on_close():
        app.close()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    app.run()


if __name__ == "__main__":
    main()
