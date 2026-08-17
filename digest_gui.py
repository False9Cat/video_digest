#!/usr/bin/env python3
"""highlight_digest.py のGUI版。
動画をファイルダイアログで選び、パラメータをスライダーで調整して自動検出→
検出結果をプレビューしながら直接編集(開始/終了の修正・削除・手動追加)し、
最終的にダイジェストを生成する。

使い方:
    python digest_gui.py
"""

from __future__ import annotations

import json
import math
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

import highlight_digest as hd

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD
    DND_AVAILABLE = True
except ImportError:
    DND_AVAILABLE = False

try:
    import vlc
    VLC_AVAILABLE = True
except (ImportError, OSError):
    VLC_AVAILABLE = False

TYPING_WIDGET_CLASSES = {"Entry", "TEntry", "TCombobox", "Text", "TSpinbox"}

VIDEO_EXTENSIONS = {".mp4", ".mov", ".avi", ".mkv", ".ts", ".m2ts", ".wmv"}
VIDEO_FILETYPES = [
    ("動画ファイル", "*.mp4 *.mov *.avi *.mkv *.ts *.m2ts *.wmv"),
    ("すべてのファイル", "*.*"),
]

WINDOW = 1.0  # 解析の時間窓(秒)。変更したい場合はCLI版(highlight_digest.py)を使う。
EDITABLE_COLUMNS = {"start", "end"}
PROJECT_FILETYPES = [("プロジェクトファイル", "*.vdproj.json"), ("すべてのファイル", "*.*")]

# --- ダークテーマの配色 ---
BG = "#1e1f22"           # ウィンドウ全体の背景
BG_PANEL = "#2b2d30"     # ラベルフレームの見出しなど
BG_INPUT = "#333438"     # 入力欄・リスト・キャンバスの背景
FG = "#e6e6e6"           # 通常テキスト
FG_MUTED = "#9a9a9a"     # 補足テキスト
BORDER = "#45474a"       # 枠線
ACCENT = "#4f8cff"       # プライマリボタン・アクセント
ACCENT_HOVER = "#6ea1ff"
ACCENT_ACTIVE = "#3a72d9"
SUCCESS = "#3ecf6e"      # 生成実行などの強調ボタン
SUCCESS_HOVER = "#57dd82"
DANGER = "#e0566a"       # 削除系ボタン
DANGER_HOVER = "#ea7182"
SELECT_BG = "#3a5a8c"    # Treeview選択行など
TIMELINE_BG = "#3a3d42"  # タイムラインcanvasの下地(サムネ未取得時)


class DigestApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        root.title("ハイライトダイジェスト作成ツール")
        root.geometry("1000x800")
        root.minsize(760, 480)
        self._setup_theme()

        self.video_paths: list[Path] = []
        self.scores: dict[Path, tuple] = {}  # path -> (audio_scores, motion_scores)
        self.durations: dict[Path, float] = {}  # path -> 動画の全体長(秒)
        # タイムラインのサムネイル: ズーム段階(level)ごとに (level, bucket_index) -> 画像 でキャッシュ。
        # ズームすると必要なバケットが動的に増え、表示中の範囲だけをバックグラウンドで取得する。
        self.thumbnail_cache: dict[Path, dict[tuple[int, int], tk.PhotoImage]] = {}
        self._thumb_requested: dict[Path, set[tuple[int, int]]] = {}
        self.segment_thumb_cache: dict[tuple, tk.PhotoImage] = {}  # (path,start,end) -> 区間サムネ(一覧用)
        self.segments: dict[Path, list[hd.Segment]] = {}  # 編集可能な最終リスト
        self.tree_row_map: dict[str, tuple[Path, hd.Segment]] = {}
        self.timeline_canvases: dict[Path, tuple[ttk.Frame, tk.Canvas]] = {}  # 再利用用
        self.dirty = False  # 自動検出後に手動編集されたか
        self.msg_queue: queue.Queue = queue.Queue()
        self._edit_entry: tk.Entry | None = None
        self._timeline_drag: dict | None = None  # タイムラインのドラッグ編集状態
        self._current_player: subprocess.Popen | None = None  # 再生中のffplayプロセス(1つだけに保つ)
        self.timeline_zoom = 1.0  # 全動画共通のズーム倍率(1.0=全体表示)
        self._generating = False

        # --- 埋め込みプレイヤー(VLC)関連。プレイヤー自体は「編集プレビュー」ボタンで開く別窓に埋め込む ---
        self.active_video: Path | None = None  # 現在プレビュー編集窓で開いている動画
        self.pending_in_point: float | None = None  # Iキーでマークした開始点
        self.fps_cache: dict[Path, float] = {}
        self.preview_popup: dict | None = None  # 開いているプレビュー編集窓(1つだけ)
        self.overall_preview: dict | None = None  # 完成イメージを再生する全体プレビュー窓(1つだけ、編集不可)
        self._overall_index_0based = 0  # 全体プレビューで現在再生中の区間インデックス(0始まり)
        self._overall_pending_index: int | None = None  # play_item_at_indexで明示的にジャンプした先
        self._overall_first_event_seen = False  # 最初の「0番目読み込み完了」イベントを無視するためのフラグ
        self.selected_segment: tuple[Path, hd.Segment] | None = None  # タイムラインで選択中の区間
        self.undo_stack: list[dict[Path, list[hd.Segment]]] = []
        self.MAX_UNDO = 50
        self.vlc_instance = vlc.Instance() if VLC_AVAILABLE else None
        self.vlc_player = self.vlc_instance.media_player_new() if VLC_AVAILABLE else None

        self._build_widgets()
        self._placeholder_thumb = tk.PhotoImage(width=64, height=36)
        self.root.after(100, self._poll_queue)
        if VLC_AVAILABLE:
            self.root.after(200, self._update_playhead)
            self.root.bind_all("<space>", self._on_key_space)
            self.root.bind_all("<Left>", self._on_key_left)
            self.root.bind_all("<Right>", self._on_key_right)
            self.root.bind_all("<i>", self._on_key_i)
            self.root.bind_all("<I>", self._on_key_i)
            self.root.bind_all("<o>", self._on_key_o)
            self.root.bind_all("<O>", self._on_key_o)
            # マウスのサイド(戻る/進む)ボタン。<Button-8>/<Button-9>という記法はこの環境のTkでは
            # 直接バインドできない("bad button number")ため、汎用の<ButtonPress>で受けて
            # event.numで判定する(XButton1/2は8/9として届くことが多い)
            self.root.bind_all("<ButtonPress>", self._on_mouse_button_press, add="+")
        self.root.bind_all("<Delete>", self._on_key_delete)
        self.root.bind_all("<Control-z>", self._on_key_undo)
        self.root.bind_all("<Control-Z>", self._on_key_undo)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------- ダークテーマ ----------
    def _setup_theme(self) -> None:
        self.root.configure(bg=BG)
        style = ttk.Style(self.root)
        style.theme_use("clam")  # 色指定が確実に反映される描画テーマに切り替える

        style.configure(
            ".", background=BG, foreground=FG, fieldbackground=BG_INPUT,
            bordercolor=BORDER, darkcolor=BG_PANEL, lightcolor=BG_PANEL,
            troughcolor=BG_INPUT, focuscolor=ACCENT,
        )
        style.configure("TFrame", background=BG)
        style.configure("TLabelframe", background=BG, bordercolor=BORDER)
        style.configure("TLabelframe.Label", background=BG, foreground=FG)
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("TCheckbutton", background=BG, foreground=FG)
        style.map("TCheckbutton", background=[("active", BG)], foreground=[("disabled", FG_MUTED)])

        style.configure("TButton", background=ACCENT, foreground="white", borderwidth=0, padding=6)
        style.map(
            "TButton",
            background=[("disabled", "#4a4c50"), ("pressed", ACCENT_ACTIVE), ("active", ACCENT_HOVER)],
            foreground=[("disabled", FG_MUTED)],
        )
        style.configure("Accent.TButton", background=SUCCESS, foreground="white", borderwidth=0, padding=8)
        style.map("Accent.TButton", background=[("disabled", "#4a4c50"), ("pressed", SUCCESS), ("active", SUCCESS_HOVER)])
        style.configure("Danger.TButton", background=DANGER, foreground="white", borderwidth=0, padding=4)
        style.map("Danger.TButton", background=[("disabled", "#4a4c50"), ("active", DANGER_HOVER)])

        style.configure("TEntry", fieldbackground=BG_INPUT, foreground=FG, insertcolor=FG, bordercolor=BORDER)
        style.configure(
            "TCombobox", fieldbackground=BG_INPUT, foreground=FG, background=BG_INPUT,
            arrowcolor=FG, bordercolor=BORDER,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", BG_INPUT)], foreground=[("readonly", FG)],
            selectbackground=[("readonly", BG_INPUT)], selectforeground=[("readonly", FG)],
        )
        self.root.option_add("*TCombobox*Listbox.background", BG_INPUT)
        self.root.option_add("*TCombobox*Listbox.foreground", FG)
        self.root.option_add("*TCombobox*Listbox.selectBackground", SELECT_BG)

        style.configure("TScale", background=BG, troughcolor=BG_INPUT)
        style.configure(
            "Horizontal.TProgressbar", background=ACCENT, troughcolor=BG_INPUT, bordercolor=BORDER,
        )
        style.configure(
            "Treeview", background=BG_INPUT, fieldbackground=BG_INPUT, foreground=FG,
            bordercolor=BORDER, rowheight=40,
        )
        style.configure("Treeview.Heading", background=BG_PANEL, foreground=FG, bordercolor=BORDER)
        style.map("Treeview.Heading", background=[("active", BG_PANEL)])
        style.map("Treeview", background=[("selected", SELECT_BG)], foreground=[("selected", "white")])
        style.configure(
            "TScrollbar", background=BG_PANEL, troughcolor=BG, bordercolor=BORDER, arrowcolor=FG,
        )

    # ---------- スクロール可能なメインコンテナ ----------
    # ウィンドウより中身が高くなっても、ウィンドウ自体を手動で伸ばさなくて済むように、
    # 全セクションをこのCanvas+Scrollbarの中(self.scroll_frame)に配置する。
    def _build_scroll_container(self) -> ttk.Frame:
        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)

        canvas = tk.Canvas(outer, bg=BG, highlightthickness=0)
        vbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=vbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        vbar.pack(side="right", fill="y")

        inner = ttk.Frame(canvas)
        inner_id = canvas.create_window((0, 0), window=inner, anchor="nw")

        def on_inner_configure(_event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))

        def on_canvas_configure(event):
            canvas.itemconfigure(inner_id, width=event.width)

        inner.bind("<Configure>", on_inner_configure)
        canvas.bind("<Configure>", on_canvas_configure)

        def on_mousewheel(event: tk.Event) -> None:
            # タイムラインのcanvas自身がホイールを処理する場合はそちらを優先し、ここでは何もしない
            if getattr(event.widget, "_owns_wheel", False):
                return
            canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

        canvas.bind_all("<MouseWheel>", on_mousewheel)
        self._scroll_canvas = canvas
        return inner

    # ---------- UI構築 ----------
    def _build_widgets(self) -> None:
        self.scroll_frame = self._build_scroll_container()

        # --- ツールバー(プロジェクトの保存/読み込み) ---
        toolbar = ttk.Frame(self.scroll_frame)
        toolbar.pack(fill="x", padx=10, pady=(8, 0))
        ttk.Button(toolbar, text="プロジェクトを開く...", command=self.load_project).pack(side="left")
        ttk.Button(toolbar, text="プロジェクトを保存...", command=self.save_project).pack(side="left", padx=6)
        ttk.Label(
            toolbar,
            text="(動画一覧・編集済みの区間・パラメータを保存します。解析結果自体は保存されません)",
            foreground=FG_MUTED,
        ).pack(side="left", padx=6)

        # --- ファイル選択エリア ---
        hint = "(ここに動画ファイルをドラッグ&ドロップでも追加できます)" if DND_AVAILABLE else ""
        file_frame = ttk.LabelFrame(self.scroll_frame, text=f"① 動画ファイル {hint}")
        file_frame.pack(fill="x", padx=10, pady=5)

        self.file_listbox = tk.Listbox(
            file_frame, height=5, selectmode="extended",
            bg=BG_INPUT, fg=FG, selectbackground=SELECT_BG, selectforeground="white",
            highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
            borderwidth=0,
        )
        self.file_listbox.pack(side="left", fill="both", expand=True, padx=5, pady=5)
        if DND_AVAILABLE:
            self.file_listbox.drop_target_register(DND_FILES)
            self.file_listbox.dnd_bind("<<Drop>>", self._on_drop_files)
        if VLC_AVAILABLE:
            self.file_listbox.bind("<<ListboxSelect>>", self._on_file_select)

        btn_col = ttk.Frame(file_frame)
        btn_col.pack(side="left", padx=5)
        ttk.Button(btn_col, text="追加...", command=self.add_files).pack(fill="x", pady=2)
        ttk.Button(
            btn_col, text="選択を削除", command=self.remove_selected, style="Danger.TButton"
        ).pack(fill="x", pady=2)
        self.analyze_button = ttk.Button(
            btn_col, text="② 解析開始", command=self.start_analyze, style="Accent.TButton"
        )
        self.analyze_button.pack(fill="x", pady=(20, 2))

        # --- 解析の進捗表示 ---
        progress_frame = ttk.Frame(self.scroll_frame)
        progress_frame.pack(fill="x", padx=10, pady=(0, 5))
        self.progress_bar = ttk.Progressbar(progress_frame, orient="horizontal", mode="determinate", maximum=100)
        self.progress_bar.pack(side="left", fill="x", expand=True)
        self.status_label = ttk.Label(progress_frame, text="", width=40, anchor="w")
        self.status_label.pack(side="left", padx=8)

        if not VLC_AVAILABLE:
            ttk.Label(
                self.scroll_frame,
                text="※ VLCが見つからないため「編集プレビュー」ボタンは無効です"
                     "(VLC media playerをインストールすると有効になります)",
                foreground="#a03030",
            ).pack(anchor="w", padx=12)

        # --- パラメータエリア ---
        param_frame = ttk.LabelFrame(self.scroll_frame, text="③ 自動検出パラメータ")
        param_frame.pack(fill="x", padx=10, pady=5)

        self.vars: dict[str, tk.DoubleVar] = {}
        params = [
            ("top_percent", "抽出割合(上位何%)", 1, 50, 15.0),
            ("audio_weight", "音量の重み", 0, 1, 0.5),
            ("motion_weight", "動きの重み", 0, 1, 0.5),
            ("pre_margin", "開始前マージン(秒)", 0, 10, 2.0),
            ("post_margin", "終了後マージン(秒)", 0, 10, 3.0),
            ("min_gap", "区間結合の間隔(秒)", 0, 10, 2.0),
            ("min_len", "最短区間(秒)", 0, 10, 2.0),
            ("max_len", "最長区間(秒)", 5, 60, 20.0),
        ]
        for key, label, lo, hi, default in params:
            row = ttk.Frame(param_frame)
            row.pack(fill="x", padx=5, pady=1)
            ttk.Label(row, text=label, width=16).pack(side="left")
            var = tk.DoubleVar(value=default)
            self.vars[key] = var
            value_label = ttk.Label(row, text=f"{default:.2f}", width=6)
            value_label.pack(side="right")

            def on_change(v, lbl=value_label, var=var):
                lbl.config(text=f"{var.get():.2f}")

            ttk.Scale(row, from_=lo, to=hi, variable=var, command=on_change).pack(
                side="left", fill="x", expand=True, padx=5
            )

        ttk.Button(
            param_frame, text="このパラメータで自動検出(再計算)", command=self.apply_auto_detect
        ).pack(pady=5)

        # --- プレビュー/編集エリア ---
        preview_frame = ttk.LabelFrame(
            self.scroll_frame, text="④ 検出区間プレビュー・編集(開始/終了はダブルクリックで直接編集できます。Delete:削除 Ctrl+Z:元に戻す)"
        )
        preview_frame.pack(fill="both", expand=True, padx=10, pady=5)

        columns = ("video", "start", "end", "duration")
        self.tree = ttk.Treeview(preview_frame, columns=columns, show="tree headings", height=6)
        self.tree.heading("#0", text="サムネ")
        self.tree.column("#0", width=70, anchor="center", stretch=False)
        for col, label, w in [
            ("video", "動画", 200), ("start", "開始(秒)", 100),
            ("end", "終了(秒)", 100), ("duration", "長さ(秒)", 100),
        ]:
            self.tree.heading(col, text=label)
            self.tree.column(col, width=w, anchor="center")
        self.tree.pack(fill="both", expand=True, padx=5, pady=5)
        self.tree.bind("<Double-1>", self._on_tree_double_click)

        edit_btn_row = ttk.Frame(preview_frame)
        edit_btn_row.pack(fill="x", padx=5, pady=2)
        ttk.Button(
            edit_btn_row, text="選択区間を削除", command=self.delete_selected_segments, style="Danger.TButton"
        ).pack(side="left")
        ttk.Button(edit_btn_row, text="区間を手動追加...", command=self.add_manual_segment).pack(side="left", padx=5)
        ttk.Button(edit_btn_row, text="▶ 選択区間を再生", command=self.play_selected_segment).pack(side="left", padx=5)

        self.summary_label = ttk.Label(preview_frame, text="(まだ解析していません)")
        self.summary_label.pack(anchor="w", padx=5)

        # --- タイムラインプレビューエリア ---
        timeline_frame = ttk.LabelFrame(
            self.scroll_frame, text="⑤ タイムライン(動画ごとの抽出区間。「編集プレビュー」ボタンで個別に開いて編集できます)"
        )
        timeline_frame.pack(fill="x", padx=10, pady=5)

        volume_row = ttk.Frame(timeline_frame)
        volume_row.pack(fill="x", padx=5, pady=(5, 0))
        ttk.Label(volume_row, text="再生音量:", width=10).pack(side="left")
        self.volume_var = tk.IntVar(value=40)  # 起動直後にいきなり大音量で驚かないよう控えめな既定値に
        self.main_volume_label = ttk.Label(volume_row, text="40", width=4)
        self.main_volume_label.pack(side="right")

        ttk.Scale(
            volume_row, from_=0, to=100, variable=self.volume_var, command=self._on_volume_change
        ).pack(side="left", fill="x", expand=True, padx=5)

        zoom_row = ttk.Frame(timeline_frame)
        zoom_row.pack(fill="x", padx=5, pady=(2, 0))
        ttk.Label(zoom_row, text="ズーム:", width=10).pack(side="left")
        ttk.Button(zoom_row, text="－", width=3, command=self.zoom_out).pack(side="left")
        self.zoom_label = ttk.Label(zoom_row, text="1.0x", width=6, anchor="center")
        self.zoom_label.pack(side="left", padx=3)
        ttk.Button(zoom_row, text="＋", width=3, command=self.zoom_in).pack(side="left")
        ttk.Button(zoom_row, text="全体表示", command=self.zoom_reset).pack(side="left", padx=8)
        ttk.Label(
            zoom_row, text="(タイムライン上: ホイールで移動、Ctrl+ホイールで拡大縮小)",
            foreground="#666666",
        ).pack(side="left")

        self.timeline_container = ttk.Frame(timeline_frame)
        self.timeline_container.pack(fill="x", padx=5, pady=5)

        # --- 出力設定・実行エリア ---
        out_frame = ttk.LabelFrame(self.scroll_frame, text="⑥ ダイジェスト生成")
        out_frame.pack(fill="x", padx=10, pady=5)

        if VLC_AVAILABLE:
            ttk.Button(
                out_frame, text="▶ 全体プレビュー再生(完成イメージをそのまま再生。編集はできません)",
                command=self.open_overall_preview,
            ).pack(fill="x", padx=5, pady=(5, 0))

        row1 = ttk.Frame(out_frame)
        row1.pack(fill="x", padx=5, pady=2)
        ttk.Label(row1, text="出力先:", width=8).pack(side="left")
        self.output_var = tk.StringVar(value=str(Path.cwd() / "digest.mp4"))
        ttk.Entry(row1, textvariable=self.output_var).pack(side="left", fill="x", expand=True, padx=5)
        ttk.Button(row1, text="参照...", command=self.choose_output).pack(side="left")

        row2 = ttk.Frame(out_frame)
        row2.pack(fill="x", padx=5, pady=2)
        ttk.Label(row2, text="エンコーダ:", width=8).pack(side="left")
        self.encoder_var = tk.StringVar(value="libx264")
        ttk.Combobox(
            row2, textvariable=self.encoder_var, values=["libx264", "nvenc"],
            state="readonly", width=10,
        ).pack(side="left", padx=5)
        self.normalize_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            row2, text="解像度・fpsを正規化(解像度は1本目基準)",
            variable=self.normalize_var,
        ).pack(side="left", padx=10)
        self.generate_button = ttk.Button(
            row2, text="ダイジェスト生成実行", command=self.start_generate, style="Accent.TButton"
        )
        self.generate_button.pack(side="right")

        row_fps = ttk.Frame(out_frame)
        row_fps.pack(fill="x", padx=5, pady=2)
        ttk.Label(row_fps, text="出力fps:", width=8).pack(side="left")
        self.output_fps_var = tk.StringVar(value="自動(編集時と同じ)")
        ttk.Combobox(
            row_fps, textvariable=self.output_fps_var,
            values=["自動(編集時と同じ)", "30", "60"], state="readonly", width=16,
        ).pack(side="left", padx=5)
        ttk.Label(
            row_fps, text="(基本は編集時に使う最低fpsですが、最終出力だけ30/60を指定できます)",
            foreground="#666666",
        ).pack(side="left")

        row3 = ttk.Frame(out_frame)
        row3.pack(fill="x", padx=5, pady=2)
        self.generate_progress = ttk.Progressbar(row3, orient="horizontal", mode="determinate", maximum=100)
        self.generate_progress.pack(side="left", fill="x", expand=True)
        self.generate_status_label = ttk.Label(row3, text="", width=30, anchor="w")
        self.generate_status_label.pack(side="left", padx=8)

        # --- ログエリア ---
        log_frame = ttk.LabelFrame(self.scroll_frame, text="ログ")
        log_frame.pack(fill="both", padx=10, pady=5)
        self.log_text = tk.Text(
            log_frame, height=6, state="disabled",
            bg=BG_INPUT, fg=FG, insertbackground=FG,
            highlightthickness=1, highlightbackground=BORDER, highlightcolor=ACCENT,
            borderwidth=0,
        )
        self.log_text.pack(fill="both", padx=5, pady=5)

    # ---------- ファイル操作 ----------
    def add_files(self) -> None:
        paths = filedialog.askopenfilenames(title="動画ファイルを選択", filetypes=VIDEO_FILETYPES)
        self._add_video_paths(paths)

    def _add_video_paths(self, paths) -> int:
        added = 0
        for p in paths:
            path = Path(p)
            if path.is_file() and path not in self.video_paths:
                self.video_paths.append(path)
                self.file_listbox.insert("end", str(path))
                added += 1
        return added

    def _on_drop_files(self, event: tk.Event) -> None:
        raw_paths = self.root.tk.splitlist(event.data)
        video_paths = [p for p in raw_paths if Path(p).suffix.lower() in VIDEO_EXTENSIONS]
        skipped = len(raw_paths) - len(video_paths)
        added = self._add_video_paths(video_paths)
        msg = f"ドラッグ&ドロップで{added}件の動画を追加しました"
        if skipped:
            msg += f"(動画以外の{skipped}件は無視しました)"
        self.log(msg)

    def remove_selected(self) -> None:
        for idx in reversed(self.file_listbox.curselection()):
            path = self.video_paths.pop(idx)
            self.scores.pop(path, None)
            self.segments.pop(path, None)
            self.durations.pop(path, None)
            self.thumbnail_cache.pop(path, None)
            self._thumb_requested.pop(path, None)
            self.file_listbox.delete(idx)
        self._refresh_tree()

    def choose_output(self) -> None:
        path = filedialog.asksaveasfilename(
            title="出力ファイル", defaultextension=".mp4",
            filetypes=[("MP4", "*.mp4")], initialfile="digest.mp4",
        )
        if path:
            self.output_var.set(path)

    # ---------- プロジェクトの保存/読み込み ----------
    def save_project(self) -> None:
        if not self.video_paths:
            messagebox.showwarning("確認", "動画が読み込まれていません")
            return
        path = filedialog.asksaveasfilename(
            title="プロジェクトを保存", defaultextension=".vdproj.json",
            filetypes=PROJECT_FILETYPES, initialfile="project.vdproj.json",
        )
        if not path:
            return
        data = {
            "version": 1,
            "videos": [
                {
                    "path": str(p),
                    "segments": [{"start": s.start, "end": s.end} for s in self.segments.get(p, [])],
                }
                for p in self.video_paths
            ],
            "params": {key: var.get() for key, var in self.vars.items()},
            "output": self.output_var.get(),
            "encoder": self.encoder_var.get(),
            "output_fps": self.output_fps_var.get(),
            "normalize": self.normalize_var.get(),
        }
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except OSError as e:
            messagebox.showerror("エラー", f"保存に失敗しました: {e}")
            return
        self.log(f"プロジェクトを保存しました: {path}")

    def load_project(self) -> None:
        path = filedialog.askopenfilename(title="プロジェクトを開く", filetypes=PROJECT_FILETYPES)
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            messagebox.showerror("エラー", f"読み込みに失敗しました: {e}")
            return

        if self.video_paths and not messagebox.askyesno(
            "確認", "現在の内容は破棄されます。プロジェクトを読み込みますか?"
        ):
            return

        self.video_paths = []
        self.segments = {}
        self.durations = {}
        self.scores = {}
        self.thumbnail_cache = {}
        self._thumb_requested = {}
        self.segment_thumb_cache = {}
        self.selected_segment = None
        self.undo_stack = []
        self.dirty = False
        self.file_listbox.delete(0, "end")

        missing = []
        for video_entry in data.get("videos", []):
            p = Path(video_entry["path"])
            if not p.exists():
                missing.append(str(p))
                continue
            self.video_paths.append(p)
            self.file_listbox.insert("end", str(p))
            self.segments[p] = [
                hd.Segment(s["start"], s["end"]) for s in video_entry.get("segments", [])
            ]
            try:
                self.durations[p] = hd.ffprobe_duration(p)
            except (subprocess.CalledProcessError, ValueError):
                self.log(f"[{p.name}] 長さの取得に失敗しました")

        params = data.get("params", {})
        for key, value in params.items():
            if key in self.vars:
                self.vars[key].set(value)
        if "output" in data:
            self.output_var.set(data["output"])
        if "encoder" in data:
            self.encoder_var.set(data["encoder"])
        if "output_fps" in data:
            self.output_fps_var.set(data["output_fps"])
        if "normalize" in data:
            self.normalize_var.set(bool(data["normalize"]))

        self._refresh_tree()
        self.log(f"プロジェクトを読み込みました: {path}")
        if missing:
            messagebox.showwarning(
                "確認",
                "見つからなかった動画ファイルがあります(スキップしました):\n" + "\n".join(missing),
            )

    # ---------- ログ/キュー ----------
    def log(self, text: str) -> None:
        self.msg_queue.put(("log", text))

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.msg_queue.get_nowait()
                if kind == "log":
                    self.log_text.config(state="normal")
                    self.log_text.insert("end", payload + "\n")
                    self.log_text.see("end")
                    self.log_text.config(state="disabled")
                elif kind == "analyze_done":
                    path, audio_scores, motion_scores, duration = payload
                    self.scores[path] = (audio_scores, motion_scores)
                    self.durations[path] = duration
                elif kind == "thumbnails":
                    path, thumb_bytes = payload
                    cache = self.thumbnail_cache.setdefault(path, {})
                    for i, b in enumerate(thumb_bytes):
                        cache[(0, i)] = tk.PhotoImage(data=b)  # レベル0(全体表示)として登録
                elif kind == "segment_thumb":
                    path, start, end, thumb_bytes = payload
                    key = (path, round(start, 1), round(end, 1))
                    self.segment_thumb_cache[key] = tk.PhotoImage(data=thumb_bytes)
                    self._apply_cached_thumbnails_to_tree()
                elif kind == "dyn_thumb":
                    path, level, bucket, thumb_bytes = payload
                    self.thumbnail_cache.setdefault(path, {})[(level, bucket)] = tk.PhotoImage(data=thumb_bytes)
                    self._redraw_timelines_for_path(path)
                elif kind == "overall_next":
                    if self.overall_preview is not None:
                        if self._overall_pending_index is not None:
                            # 明示的なシーク(play_item_at_index)によるイベントなので、そのインデックスを正とする
                            self._overall_index_0based = self._overall_pending_index
                            self._overall_pending_index = None
                            self._overall_first_event_seen = True
                        elif not self._overall_first_event_seen:
                            # 最初のイベントは「0番目の読み込み完了」を示すだけなので増やさない
                            self._overall_first_event_seen = True
                        else:
                            # 自然な再生の流れで次の区間に進んだ場合
                            self._overall_index_0based += 1
                        total = len(self.overall_preview["segments"])
                        idx_display = min(self._overall_index_0based + 1, total)
                        self.overall_preview["progress_label"].config(text=f"区間 {idx_display}/{total}")
                elif kind == "progress":
                    name, stage, pct = payload
                    self.progress_bar["value"] = pct
                    self.status_label.config(text=f"[{name}] {stage} {pct:.0f}%")
                elif kind == "analyze_all_done":
                    self.analyze_button.config(state="normal")
                    self.progress_bar["value"] = 100
                    self.status_label.config(text="解析完了")
                    self.apply_auto_detect(force=True)
                elif kind == "gen_progress":
                    stage, pct = payload
                    self.generate_progress["value"] = pct
                    self.generate_status_label.config(text=f"{stage} {pct:.0f}%")
                elif kind == "generate_done":
                    self._generating = False
                    self.generate_button.config(state="normal")
                elif kind == "error":
                    messagebox.showerror("エラー", payload)
                elif kind == "info":
                    messagebox.showinfo("完了", payload)
        except queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    # ---------- 解析 ----------
    def start_analyze(self) -> None:
        if not self.video_paths:
            messagebox.showwarning("確認", "動画ファイルを追加してください")
            return
        self.analyze_button.config(state="disabled")
        self.progress_bar["value"] = 0
        self.status_label.config(text="解析開始...")
        self.log(f"解析を開始します({len(self.video_paths)}本)。動き検出は10分の動画あたり1〜2分ほどかかります。")
        threading.Thread(target=self._analyze_worker, daemon=True).start()

    def _analyze_worker(self) -> None:
        for path in self.video_paths:
            if path in self.scores:
                continue
            self.log(f"[{path.name}] 音量解析中...")
            self.msg_queue.put(("progress", (path.name, "音量解析中", 0)))
            try:
                audio_scores = hd.analyze_audio(path, WINDOW)

                def on_progress(frac: float, name: str = path.name) -> None:
                    self.msg_queue.put(("progress", (name, "動き解析中", frac * 100)))

                self.log(f"[{path.name}] 動き解析中...")
                motion_scores = hd.analyze_motion(path, WINDOW, progress_callback=on_progress)
                duration = hd.ffprobe_duration(path)
                thumb_bytes = hd.extract_thumbnails(path, duration, count=15, thumb_size=(64, 36))
            except Exception as e:
                self.log(f"[{path.name}] 解析失敗: {e}")
                continue
            self.msg_queue.put(("analyze_done", (path, audio_scores, motion_scores, duration)))
            self.msg_queue.put(("thumbnails", (path, thumb_bytes)))
            self.log(f"[{path.name}] 解析完了")
        self.msg_queue.put(("analyze_all_done", None))
        self.log("すべての解析が完了しました。自動検出結果を表示します。")

    # ---------- 自動検出(明示的な実行のみ。手動編集を不用意に消さないため) ----------
    def apply_auto_detect(self, force: bool = False) -> None:
        if not self.scores:
            if not force:
                messagebox.showwarning("確認", "先に解析を実行してください")
            return
        if self.dirty and not force:
            if not messagebox.askyesno(
                "確認", "手動編集した内容は失われます。自動検出結果で上書きしますか?"
            ):
                return
        if self.segments:
            self._push_undo()
        for path in self.video_paths:
            if path not in self.scores:
                continue
            audio_scores, motion_scores = self.scores[path]
            self.segments[path] = hd.compute_segments_from_scores(
                audio_scores, motion_scores, WINDOW,
                top_percent=self.vars["top_percent"].get(),
                audio_weight=self.vars["audio_weight"].get(),
                motion_weight=self.vars["motion_weight"].get(),
                pre_margin=self.vars["pre_margin"].get(),
                post_margin=self.vars["post_margin"].get(),
                min_gap=self.vars["min_gap"].get(),
                min_len=self.vars["min_len"].get(),
                max_len=self.vars["max_len"].get(),
            )
        self.dirty = False
        self._refresh_tree()

    # ---------- プレビュー描画(self.segmentsをそのまま表示。解析・自動検出はしない) ----------
    def _refresh_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        self.tree_row_map.clear()
        total = 0.0
        count = 0
        missing_thumbs: list[tuple[Path, float, float]] = []
        for path in self.video_paths:
            for seg in self.segments.get(path, []):
                key = (path, round(seg.start, 1), round(seg.end, 1))
                image = self.segment_thumb_cache.get(key, self._placeholder_thumb)
                iid = self.tree.insert("", "end", image=image, values=(
                    path.name, f"{seg.start:.1f}", f"{seg.end:.1f}", f"{seg.duration:.1f}",
                ))
                self.tree_row_map[iid] = (path, seg)
                total += seg.duration
                count += 1
                if key not in self.segment_thumb_cache:
                    missing_thumbs.append((path, seg.start, seg.end))
        self.summary_label.config(text=f"合計 {count} 区間 / ハイライト合計 {total:.1f} 秒")
        self._refresh_timelines()
        if missing_thumbs:
            threading.Thread(
                target=self._fetch_segment_thumbs_worker, args=(missing_thumbs,), daemon=True
            ).start()

    def _fetch_segment_thumbs_worker(self, items: list[tuple[Path, float, float]]) -> None:
        for path, start, end in items:
            try:
                thumb_bytes = hd.extract_thumbnail_at(path, start)
            except Exception:
                thumb_bytes = None
            if thumb_bytes is not None:
                self.msg_queue.put(("segment_thumb", (path, start, end, thumb_bytes)))

    def _apply_cached_thumbnails_to_tree(self) -> None:
        for iid, (path, seg) in self.tree_row_map.items():
            key = (path, round(seg.start, 1), round(seg.end, 1))
            image = self.segment_thumb_cache.get(key)
            if image is not None:
                self.tree.item(iid, image=image)

    def _mark_dirty(self) -> None:
        self.dirty = True

    def _on_volume_change(self, _value=None) -> None:
        vol = int(self.volume_var.get())
        self.main_volume_label.config(text=str(vol))
        if self.preview_popup is not None:
            self.preview_popup["volume_label"].config(text=str(vol))
        if VLC_AVAILABLE and self.vlc_player is not None:
            try:
                self.vlc_player.audio_set_volume(vol)
            except Exception:
                pass
        if self.overall_preview is not None:
            self.overall_preview["volume_label"].config(text=str(vol))
            try:
                self.overall_preview["player"].audio_set_volume(vol)
            except Exception:
                pass

    # ---------- undo ----------
    def _snapshot_segments(self) -> dict:
        return {p: [hd.Segment(s.start, s.end) for s in segs] for p, segs in self.segments.items()}

    def _push_undo(self, snapshot: dict | None = None) -> None:
        self.undo_stack.append(snapshot if snapshot is not None else self._snapshot_segments())
        if len(self.undo_stack) > self.MAX_UNDO:
            self.undo_stack.pop(0)

    def undo(self) -> None:
        if not self.undo_stack:
            return
        self.segments = self.undo_stack.pop()
        self.selected_segment = None
        self._mark_dirty()
        self._refresh_tree()
        self.log("元に戻しました")

    # ---------- タイムライン(動画ごとのシークバー風プレビュー・動画編集ソフト風のドラッグ編集) ----------
    EDGE_PX = 6       # 端をつまんだと判定する範囲(px)
    MIN_DRAG_PX = 4   # これ未満の移動は「クリック」扱い
    MIN_SEG_LEN = 0.5  # 区間の最短長さ(秒)
    ZOOM_MIN = 1.0
    ZOOM_MAX = 30.0
    BASE_THUMB_COUNT = 15  # ズーム1.0x(全体表示)でのサムネ枚数。ズームするごとに段階的に密度が上がる

    TARGET_THUMB_PX = 55  # サムネ1枚あたりの目安ピクセル幅。画面(仮想)幅が広いほどレベルを上げて密度を保つ

    def _thumb_level(self, width: float) -> int:
        target_buckets = max(1.0, width / self.TARGET_THUMB_PX)
        level = 0
        while self.BASE_THUMB_COUNT * (2 ** level) < target_buckets:
            level += 1
        return level

    def _get_visible_thumbnails(
        self, canvas: tk.Canvas, path: Path, duration: float, width: int
    ) -> list[tuple[float, tk.PhotoImage]]:
        """現在表示中の範囲に必要なサムネイルを返す。足りない分はバックグラウンドで取得を依頼する。
        ズームだけでなく画面(仮想)幅にも応じてバケット数が決まるため、ウィンドウを広げても
        サムネイルの密度(1枚あたりの表示幅)がほぼ一定に保たれる。
        """
        level = self._thumb_level(width)
        n_buckets = self.BASE_THUMB_COUNT * (2 ** level)
        bucket_w = width / n_buckets

        x0_frac, x1_frac = canvas.xview()
        first_bucket = max(0, int(x0_frac * n_buckets) - 1)
        last_bucket = min(n_buckets - 1, int(x1_frac * n_buckets) + 1)

        cache = self.thumbnail_cache.get(path, {})
        result = []
        missing = []
        for b in range(first_bucket, last_bucket + 1):
            img = cache.get((level, b))
            if img is not None:
                result.append((b * bucket_w, img))
            else:
                missing.append(b)
        if missing:
            self._request_thumbnails(path, level, n_buckets, missing)
        return result

    def _request_thumbnails(self, path: Path, level: int, n_buckets: int, buckets: list[int]) -> None:
        duration = self.durations.get(path)
        if not duration:
            return
        requested = self._thumb_requested.setdefault(path, set())
        todo = [b for b in buckets if (level, b) not in requested]
        if not todo:
            return
        for b in todo:
            requested.add((level, b))

        def worker() -> None:
            for b in todo:
                t = duration * (b + 0.5) / n_buckets
                try:
                    data = hd.extract_thumbnail_at(path, t, thumb_size=(64, 36))
                except Exception:
                    data = None
                if data is not None:
                    self.msg_queue.put(("dyn_thumb", (path, level, b, data)))

        threading.Thread(target=worker, daemon=True).start()

    def _timeline_width(self, canvas: tk.Canvas) -> int:
        return max(1, int(canvas.winfo_width() * self.timeline_zoom))

    def zoom_in(self) -> None:
        self._apply_zoom(self.timeline_zoom * 1.5)

    def zoom_out(self) -> None:
        self._apply_zoom(self.timeline_zoom / 1.5)

    def zoom_reset(self) -> None:
        self._apply_zoom(1.0)

    def _apply_zoom(self, new_zoom: float) -> None:
        self.timeline_zoom = max(self.ZOOM_MIN, min(self.ZOOM_MAX, new_zoom))
        self.zoom_label.config(text=f"{self.timeline_zoom:.1f}x")
        self._redraw_all_timelines()

    def _redraw_all_timelines(self) -> None:
        for path, (_row, canvas) in self.timeline_canvases.items():
            duration = self.durations.get(path)
            if duration:
                self._draw_timeline(canvas, path, duration)

    CTRL_STATE_MASK = 0x0004  # tkinterのevent.stateでControlキー押下を示すビット

    def _on_timeline_wheel(self, event: tk.Event, path: Path, duration: float) -> str:
        canvas = event.widget
        ctrl_held = bool(event.state & self.CTRL_STATE_MASK)

        if not ctrl_held:
            # Ctrlなしの通常スクロールはタイムラインの横移動(パン)にする
            width = self._timeline_width(canvas)
            step_frac = 60 / width if width > 0 else 0.02
            direction = 1 if event.delta < 0 else -1
            new_frac = max(0.0, min(1.0, canvas.xview()[0] + direction * step_frac))
            canvas.xview_moveto(new_frac)
            ruler = getattr(canvas, "ruler_canvas", None)
            if ruler is not None:
                ruler.xview_moveto(new_frac)
            return "break"

        factor = 1.2 if event.delta > 0 else (1 / 1.2)
        old_zoom = self.timeline_zoom
        new_zoom = max(self.ZOOM_MIN, min(self.ZOOM_MAX, old_zoom * factor))
        if new_zoom == old_zoom:
            return "break"
        old_width = self._timeline_width(canvas)
        cx = canvas.canvasx(event.x)
        time_at_cursor = (cx / old_width) * duration

        self.timeline_zoom = new_zoom
        self.zoom_label.config(text=f"{self.timeline_zoom:.1f}x")
        self._redraw_all_timelines()

        new_width = self._timeline_width(canvas)
        new_cx = (time_at_cursor / duration) * new_width
        frac = max(0.0, min(1.0, (new_cx - event.x) / new_width))
        canvas.xview_moveto(frac)
        ruler = getattr(canvas, "ruler_canvas", None)
        if ruler is not None:
            ruler.xview_moveto(frac)
        return "break"

    def _refresh_timelines(self) -> None:
        wanted = [p for p in self.video_paths if self.durations.get(p)]
        wanted_set = set(wanted)

        # 対象外になった動画の行を削除
        for path in list(self.timeline_canvases.keys()):
            if path not in wanted_set:
                row, _canvas = self.timeline_canvases.pop(path)
                row.destroy()

        for path in wanted:
            duration = self.durations[path]
            if path in self.timeline_canvases:
                row, canvas = self.timeline_canvases[path]
                row.pack_forget()
                row.pack(fill="x", pady=3)  # video_paths の順序を維持するため再pack
            else:
                row = ttk.Frame(self.timeline_container)
                row.pack(fill="x", pady=3)

                top = ttk.Frame(row)
                top.pack(fill="x")
                ttk.Label(top, text=path.name, width=18, anchor="w").pack(side="left")
                if VLC_AVAILABLE:
                    ttk.Button(
                        top, text="▶ 編集プレビュー", command=lambda p=path: self.open_preview_editor(p)
                    ).pack(side="left", padx=(0, 5))
                canvas = tk.Canvas(
                    top, height=44, bg=TIMELINE_BG, highlightthickness=1, highlightbackground=BORDER
                )
                canvas.pack(side="left", fill="x", expand=True, padx=5)

                bottom = ttk.Frame(row)
                bottom.pack(fill="x")
                ttk.Label(bottom, text="", width=18).pack(side="left")
                hbar = ttk.Scrollbar(bottom, orient="horizontal", command=canvas.xview)
                hbar.pack(side="left", fill="x", expand=True, padx=5)
                canvas.configure(xscrollcommand=hbar.set)

                self._bind_timeline_canvas(canvas, path, duration)
                self.timeline_canvases[path] = (row, canvas)
            self._draw_timeline(canvas, path, duration)

    def _bind_timeline_canvas(self, canvas: tk.Canvas, path: Path, duration: float) -> None:
        canvas._owns_wheel = True  # メインウィンドウのスクロールと衝突しないようにする目印
        canvas.bind("<Configure>", lambda e, c=canvas, p=path, d=duration: self._draw_timeline(c, p, d))
        canvas.bind("<Motion>", lambda e, p=path, d=duration: self._on_timeline_motion(e, p, d))
        canvas.bind("<ButtonPress-1>", lambda e, p=path, d=duration: self._on_timeline_press(e, p, d))
        canvas.bind("<B1-Motion>", self._on_timeline_drag)
        canvas.bind("<ButtonRelease-1>", self._on_timeline_release)
        canvas.bind("<MouseWheel>", lambda e, p=path, d=duration: self._on_timeline_wheel(e, p, d))

    def _draw_timeline(self, canvas: tk.Canvas, path: Path, duration: float) -> None:
        canvas.delete("all")
        viewport_w = canvas.winfo_width()
        height = canvas.winfo_height()
        if viewport_w <= 1 or height <= 1 or duration <= 0:
            return
        width = self._timeline_width(canvas)
        canvas.configure(scrollregion=(0, 0, width, height))
        bar_h = 8
        thumb_h = height - bar_h

        canvas.create_rectangle(0, 0, width, thumb_h, fill=TIMELINE_BG, outline="")
        visible_images = self._get_visible_thumbnails(canvas, path, duration, width)
        for x, img in visible_images:
            canvas.create_image(x, 0, anchor="nw", image=img)
        canvas.thumbnail_refs = [img for _x, img in visible_images]  # ガベージコレクション防止

        selected_seg = self.selected_segment[1] if self.selected_segment and self.selected_segment[0] == path else None
        for seg in self.segments.get(path, []):
            x1 = max(0, (seg.start / duration) * width)
            x2 = min(width, (seg.end / duration) * width)
            is_selected = seg is selected_seg
            fill = "#f0c040" if is_selected else "#3a7bd5"
            edge = "#a07000" if is_selected else "#1d4e89"
            canvas.create_rectangle(x1, thumb_h, x2, height, fill=fill, outline="")
            canvas.create_rectangle(x1, thumb_h, x1 + 2, height, fill=edge, outline="")
            canvas.create_rectangle(x2 - 2, thumb_h, x2, height, fill=edge, outline="")

        if VLC_AVAILABLE and self.preview_popup is not None and path == self.active_video:
            if self.pending_in_point is not None:
                ix = max(0, min(width, (self.pending_in_point / duration) * width))
                canvas.create_line(ix, 0, ix, height, fill="#e05050", width=2, dash=(3, 2))
            cur_ms = self.vlc_player.get_time()
            if cur_ms is not None and cur_ms >= 0:
                cx = max(0, min(width, (cur_ms / 1000 / duration) * width))
                # 白線だと見づらいとの指摘のため、太い蛍光色の線+三角マーカーで強調する
                canvas.create_line(cx, 0, cx, height, fill="#00e5ff", width=3)
                canvas.create_line(cx, 0, cx, height, fill="#003844", width=1)
                canvas.create_polygon(
                    cx - 5, 0, cx + 5, 0, cx, 7, fill="#00e5ff", outline="#003844"
                )

        canvas.create_rectangle(0, 0, width - 1, height - 1, outline=BORDER)

        ruler = getattr(canvas, "ruler_canvas", None)
        if ruler is not None:
            self._draw_ruler(ruler, width, duration)

    NICE_TICK_INTERVALS = [0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600]

    def _pick_tick_interval(self, visible_span: float, target_ticks: int = 8) -> float:
        if visible_span <= 0:
            return self.NICE_TICK_INTERVALS[0]
        raw = visible_span / target_ticks
        for interval in self.NICE_TICK_INTERVALS:
            if interval >= raw:
                return interval
        return self.NICE_TICK_INTERVALS[-1]

    def _draw_ruler(self, ruler: tk.Canvas, width: float, duration: float) -> None:
        ruler.delete("all")
        height = ruler.winfo_height()
        if width <= 1 or height <= 1 or duration <= 0:
            return
        ruler.configure(scrollregion=(0, 0, width, height))

        x0_frac, x1_frac = ruler.xview()
        visible_span = max((x1_frac - x0_frac) * duration, 0.01)
        interval = self._pick_tick_interval(visible_span)

        start_t = math.floor((x0_frac * duration) / interval) * interval
        end_t = min(duration, x1_frac * duration + interval)
        t = max(0.0, start_t)
        while t <= end_t:
            x = (t / duration) * width
            ruler.create_line(x, 0, x, 5, fill=FG_MUTED)
            ruler.create_text(x + 2, height / 2 + 2, text=self._fmt_time(t), anchor="w", font=("", 7), fill=FG)
            t += interval

    # ---- ドラッグ編集のヒットテスト・状態遷移(座標はすべてcanvasx変換済みのcontent空間) ----
    def _hit_test(self, canvas: tk.Canvas, path: Path, duration: float, cx: float) -> tuple[str, object]:
        width = self._timeline_width(canvas)
        for seg in self.segments.get(path, []):
            x1 = (seg.start / duration) * width
            x2 = (seg.end / duration) * width
            if abs(cx - x1) <= self.EDGE_PX:
                return ("resize-left", seg)
            if abs(cx - x2) <= self.EDGE_PX:
                return ("resize-right", seg)
            if x1 < cx < x2:
                return ("move", seg)
        return ("pan", None)  # 区間の外側をドラッグした場合はタイムラインの移動(パン)に使う

    def _on_timeline_motion(self, event: tk.Event, path: Path, duration: float) -> None:
        if self._timeline_drag is not None:
            return
        canvas = event.widget
        cx = canvas.canvasx(event.x)
        kind, _seg = self._hit_test(canvas, path, duration, cx)
        if kind in ("resize-left", "resize-right"):
            canvas.config(cursor="sb_h_double_arrow")
        elif kind == "move":
            canvas.config(cursor="fleur")
        else:
            canvas.config(cursor="hand2")

    def _on_timeline_press(self, event: tk.Event, path: Path, duration: float) -> None:
        canvas = event.widget
        cx = canvas.canvasx(event.x)
        kind, seg = self._hit_test(canvas, path, duration, cx)
        self._timeline_drag = {
            "kind": kind,
            "path": path,
            "seg": seg,
            "duration": duration,
            "canvas": canvas,
            "start_x": cx,
            "start_screen_x": event.x,
            "start_xview": canvas.xview()[0],
            "orig_start": seg.start if seg else None,
            "orig_end": seg.end if seg else None,
            "moved": False,
            # 既存区間の編集(resize/move)は途中経過を直接書き換えるので、
            # 実際に動いた場合にundoへ積めるよう開始前の状態を保持しておく
            "undo_snapshot": self._snapshot_segments() if seg is not None else None,
        }

    def _on_timeline_drag(self, event: tk.Event) -> None:
        d = self._timeline_drag
        if d is None:
            return
        canvas = d["canvas"]
        width = self._timeline_width(canvas)
        duration = d["duration"]

        if d["kind"] == "pan":
            # 空白部分のドラッグはタイムラインのスクロール(パン)として扱う
            screen_dx = event.x - d["start_screen_x"]
            if abs(screen_dx) >= self.MIN_DRAG_PX:
                d["moved"] = True
            if not d["moved"]:
                return
            new_frac = max(0.0, min(1.0, d["start_xview"] - screen_dx / width))
            canvas.xview_moveto(new_frac)
            ruler = getattr(canvas, "ruler_canvas", None)
            if ruler is not None:
                ruler.xview_moveto(new_frac)
            return

        cx = canvas.canvasx(event.x)
        dx = cx - d["start_x"]
        if abs(dx) >= self.MIN_DRAG_PX:
            d["moved"] = True
        if not d["moved"]:
            return
        dt = (dx / width) * duration

        seg = d["seg"]
        if d["kind"] == "resize-left":
            seg.start = max(0.0, min(d["orig_end"] - self.MIN_SEG_LEN, d["orig_start"] + dt))
        elif d["kind"] == "resize-right":
            seg.end = min(duration, max(d["orig_start"] + self.MIN_SEG_LEN, d["orig_end"] + dt))
        elif d["kind"] == "move":
            length = d["orig_end"] - d["orig_start"]
            new_start = max(0.0, min(duration - length, d["orig_start"] + dt))
            seg.start = new_start
            seg.end = new_start + length
        self._draw_timeline(canvas, d["path"], duration)

    def _on_timeline_release(self, event: tk.Event) -> None:
        d = self._timeline_drag
        self._timeline_drag = None
        if d is None:
            return
        path = d["path"]
        duration = d["duration"]
        canvas = d["canvas"]

        if not d["moved"]:
            # 実質的にドラッグではなくクリックだった場合、クリックした実際の位置にシークする
            # (区間の開始位置に飛ぶのではなく、サムネのクリック位置=見たい場面に対応させる)
            width = self._timeline_width(canvas)
            clicked_time = max(0.0, min(duration, (d["start_x"] / width) * duration))
            if d["kind"] != "pan":
                self.selected_segment = (path, d["seg"])
                self._draw_timeline(canvas, path, duration)
            self._seek_and_activate(path, clicked_time)
            return

        if d["kind"] == "pan":
            return  # パンは既にドラッグ中に反映済み

        if d.get("undo_snapshot") is not None:
            self._push_undo(d["undo_snapshot"])

        self._mark_dirty()
        self._refresh_tree()

    # ---------- 埋め込みプレイヤー(VLC、「編集プレビュー」ボタンで開く別窓に埋め込む) ----------
    def _on_file_select(self, event: tk.Event | None = None) -> None:
        pass  # プレイヤーは常設ではなくなったため、ファイル選択だけでは何もしない

    def open_preview_editor(self, path: Path, seek_to: float | None = None) -> None:
        if not VLC_AVAILABLE:
            messagebox.showerror("エラー", "VLCが見つからないため編集プレビューは使えません")
            return
        duration = self.durations.get(path)
        if not duration:
            messagebox.showwarning("確認", "先に解析を実行してください")
            return

        if self.preview_popup is not None and self.preview_popup["path"] == path:
            self.preview_popup["toplevel"].lift()
            if seek_to is not None:
                self.vlc_player.set_time(int(seek_to * 1000))
            return
        self._close_preview_popup()  # 別の動画のポップアップが開いていれば閉じる(常に1つだけにする)

        top = tk.Toplevel(self.root, bg=BG)
        top.title(f"編集プレビュー - {path.name}")
        top.geometry("840x600")
        top.protocol("WM_DELETE_WINDOW", self._close_preview_popup)

        video_frame = tk.Frame(top, bg="black")
        video_frame.pack(fill="both", expand=True, padx=5, pady=5)

        transport = ttk.Frame(top)
        transport.pack(fill="x", padx=5, pady=(0, 5))
        play_button = ttk.Button(transport, text="▶ 再生", command=self.toggle_play_pause)
        play_button.pack(side="left")
        ttk.Button(transport, text="⏮ -1F", command=lambda: self.step_frame(-1)).pack(side="left", padx=3)
        ttk.Button(transport, text="+1F ⏭", command=lambda: self.step_frame(1)).pack(side="left")
        ttk.Button(transport, text="I 開始点", command=self.mark_in_point).pack(side="left", padx=(15, 3))
        ttk.Button(transport, text="O 終了点", command=self.mark_out_point).pack(side="left")
        time_label = ttk.Label(transport, text="--:-- / --:--", width=16, anchor="center")
        time_label.pack(side="left", padx=15)

        in_range_label = ttk.Label(
            transport, text="○ 抽出区間外", width=12, anchor="center",
            background="#5a5d63", foreground="white",
        )
        in_range_label.pack(side="left", padx=5)

        popup_volume_label = ttk.Label(transport, text=str(self.volume_var.get()), width=4)
        popup_volume_label.pack(side="right")

        ttk.Scale(
            transport, from_=0, to=100, variable=self.volume_var, command=self._on_volume_change, length=100
        ).pack(side="right", padx=5)
        ttk.Label(transport, text="音量:").pack(side="right")

        ttk.Label(
            transport, text="Space:再生/停止 ←→:1フレーム Delete:区間削除 Ctrl+Z:元に戻す", foreground="#666666"
        ).pack(side="left", padx=10)

        timeline_row = ttk.Frame(top)
        timeline_row.pack(fill="x", padx=5, pady=5)
        canvas = tk.Canvas(
            timeline_row, height=60, bg=TIMELINE_BG, highlightthickness=1, highlightbackground=BORDER
        )
        canvas.pack(fill="x", expand=True)
        ruler = tk.Canvas(timeline_row, height=18, bg=BG_PANEL, highlightthickness=0)
        ruler.pack(fill="x", expand=True)

        def _sync_xview(*args):
            canvas.xview(*args)
            ruler.xview(*args)

        hbar = ttk.Scrollbar(timeline_row, orient="horizontal", command=_sync_xview)
        hbar.pack(fill="x")
        canvas.configure(xscrollcommand=hbar.set)
        canvas.ruler_canvas = ruler
        self._bind_timeline_canvas(canvas, path, duration)

        self.preview_popup = {
            "path": path, "toplevel": top, "canvas": canvas,
            "play_button": play_button, "time_label": time_label,
            "volume_label": popup_volume_label, "in_range_label": in_range_label,
        }

        self.root.update_idletasks()
        self.vlc_player.set_hwnd(video_frame.winfo_id())
        self.load_into_player(path, seek_to=seek_to, autoplay=False)
        self.root.after(50, lambda: self._draw_timeline(canvas, path, duration))

    def _close_preview_popup(self) -> None:
        if self.preview_popup is None:
            return
        try:
            self.vlc_player.stop()
        except Exception:
            pass
        try:
            self.preview_popup["toplevel"].destroy()
        except Exception:
            pass
        self.preview_popup = None
        self.active_video = None
        self.pending_in_point = None

    # ---------- 全体プレビュー(完成イメージの再生。編集操作は無し) ----------
    def open_overall_preview(self) -> None:
        if not VLC_AVAILABLE:
            messagebox.showerror("エラー", "VLCが見つからないため全体プレビューは使えません")
            return
        all_segments = [
            (path, seg)
            for path in self.video_paths
            for seg in sorted(self.segments.get(path, []), key=lambda s: s.start)
        ]
        if not all_segments:
            messagebox.showwarning("確認", "抽出区間がありません")
            return

        self._close_overall_preview()

        top = tk.Toplevel(self.root, bg=BG)
        top.title("全体プレビュー(完成イメージ)")
        top.geometry("840x520")
        top.protocol("WM_DELETE_WINDOW", self._close_overall_preview)

        video_frame = tk.Frame(top, bg="black")
        video_frame.pack(fill="both", expand=True, padx=5, pady=5)

        transport = ttk.Frame(top)
        transport.pack(fill="x", padx=5, pady=(0, 5))
        play_button = ttk.Button(transport, text="⏸ 一時停止", command=self._toggle_overall_play_pause)
        play_button.pack(side="left")
        progress_label = ttk.Label(transport, text=f"区間 1/{len(all_segments)}", width=12)
        progress_label.pack(side="left", padx=10)
        time_label = ttk.Label(transport, text="--:-- / --:--", width=16, anchor="center")
        time_label.pack(side="left", padx=10)

        volume_label = ttk.Label(transport, text=str(self.volume_var.get()), width=4)
        volume_label.pack(side="right")
        ttk.Scale(
            transport, from_=0, to=100, variable=self.volume_var, command=self._on_volume_change, length=100
        ).pack(side="right", padx=5)
        ttk.Label(transport, text="音量:").pack(side="right")

        seek_canvas = tk.Canvas(
            top, height=34, bg=TIMELINE_BG, highlightthickness=1, highlightbackground=BORDER
        )
        seek_canvas.pack(fill="x", padx=5, pady=(0, 5))
        seek_canvas.bind("<Button-1>", self._on_overall_seek_click)

        list_player = self.vlc_instance.media_list_player_new()
        media_list = self.vlc_instance.media_list_new()
        for path, seg in all_segments:
            media = self.vlc_instance.media_new(
                str(path), f":start-time={seg.start:.3f}", f":stop-time={seg.end:.3f}"
            )
            media_list.add_media(media)
        list_player.set_media_list(media_list)
        player = list_player.get_media_player()

        self._overall_index_0based = 0
        self._overall_pending_index = None
        self._overall_first_event_seen = False
        event_manager = player.event_manager()
        event_manager.event_attach(
            vlc.EventType.MediaPlayerMediaChanged, self._on_overall_media_changed
        )

        self.root.update_idletasks()
        player.set_hwnd(video_frame.winfo_id())
        try:
            player.audio_set_volume(int(self.volume_var.get()))
        except Exception:
            pass

        starts = []
        acc = 0.0
        for _p, seg in all_segments:
            starts.append(acc)
            acc += seg.duration
        total = acc

        self.overall_preview = {
            "toplevel": top, "list_player": list_player, "player": player,
            "play_button": play_button, "time_label": time_label,
            "progress_label": progress_label, "segments": all_segments,
            "volume_label": volume_label, "seek_canvas": seek_canvas,
            "starts": starts, "total": total,
        }
        list_player.play()

    def _on_overall_media_changed(self, event) -> None:
        # libvlcの内部スレッドから呼ばれるため、Tk操作はキュー経由でメインスレッドに渡す
        self.msg_queue.put(("overall_next", None))

    def _toggle_overall_play_pause(self) -> None:
        if self.overall_preview is None:
            return
        list_player = self.overall_preview["list_player"]
        if list_player.is_playing():
            list_player.pause()
        else:
            list_player.play()
        try:
            self.overall_preview["toplevel"].focus_set()  # ボタンにフォーカスが残らないようにする
        except Exception:
            pass

    def _update_overall_preview(self) -> None:
        if self.overall_preview is None:
            return
        player = self.overall_preview["player"]
        length_ms = player.get_length()
        cur_ms = player.get_time()
        if length_ms and length_ms > 0 and cur_ms is not None and cur_ms >= 0:
            self.overall_preview["time_label"].config(
                text=f"{self._fmt_time(cur_ms / 1000)} / {self._fmt_time(length_ms / 1000)}"
            )
        is_playing = self.overall_preview["list_player"].is_playing()
        self.overall_preview["play_button"].config(text="⏸ 一時停止" if is_playing else "▶ 再生")
        self._draw_overall_seekbar()

    def _current_overall_index(self) -> int:
        segments = self.overall_preview["segments"]
        return max(0, min(len(segments) - 1, self._overall_index_0based))

    def _current_overall_time(self) -> float:
        idx0 = self._current_overall_index()
        starts = self.overall_preview["starts"]
        elapsed_in_clip = (self.overall_preview["player"].get_time() or 0) / 1000.0
        return starts[idx0] + elapsed_in_clip

    def _draw_overall_seekbar(self) -> None:
        canvas = self.overall_preview["seek_canvas"]
        canvas.delete("all")
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        total = self.overall_preview["total"]
        if width <= 1 or height <= 1 or total <= 0:
            return
        starts = self.overall_preview["starts"]
        segments = self.overall_preview["segments"]
        for i, (start, (_path, seg)) in enumerate(zip(starts, segments)):
            x1 = (start / total) * width
            x2 = ((start + seg.duration) / total) * width
            color = "#3a7bd5" if i % 2 == 0 else "#5a9bd8"  # 交互の色で区間の境目を分かりやすくする
            canvas.create_rectangle(x1, 0, x2, height, fill=color, outline="#1d4e89")

        cur = self._current_overall_time()
        cx = max(0, min(width, (cur / total) * width))
        canvas.create_line(cx, 0, cx, height, fill="#00e5ff", width=3)
        canvas.create_line(cx, 0, cx, height, fill="#003844", width=1)
        canvas.create_polygon(cx - 5, 0, cx + 5, 0, cx, 7, fill="#00e5ff", outline="#003844")

    def _on_overall_seek_click(self, event: tk.Event) -> None:
        if self.overall_preview is None:
            return
        canvas = event.widget
        width = canvas.winfo_width()
        total = self.overall_preview["total"]
        if width <= 1 or total <= 0:
            return
        target = max(0.0, min(total, (event.x / width) * total))
        self._seek_overall(target)

    def _seek_overall(self, target_time: float) -> None:
        if self.overall_preview is None:
            return
        starts = self.overall_preview["starts"]
        segments = self.overall_preview["segments"]
        target_time = min(target_time, self.overall_preview["total"] - 0.05)
        idx = 0
        for i, s in enumerate(starts):
            if s <= target_time:
                idx = i
            else:
                break
        offset = max(0.0, target_time - starts[idx])
        list_player = self.overall_preview["list_player"]
        player = self.overall_preview["player"]

        if idx == self._current_overall_index():
            player.set_time(int(offset * 1000))
        else:
            was_playing = list_player.is_playing()
            self._overall_pending_index = idx
            list_player.play_item_at_index(idx)

            def do_seek() -> None:
                if self.overall_preview is None:
                    return
                player.set_time(int(offset * 1000))
                if not was_playing:
                    list_player.pause()

            self.root.after(200, do_seek)

    def _close_overall_preview(self) -> None:
        if self.overall_preview is None:
            return
        try:
            self.overall_preview["list_player"].stop()
        except Exception:
            pass
        try:
            self.overall_preview["toplevel"].destroy()
        except Exception:
            pass
        self.overall_preview = None

    def _redraw_timelines_for_path(self, path: Path) -> None:
        duration = self.durations.get(path)
        if not duration:
            return
        entry = self.timeline_canvases.get(path)
        if entry is not None:
            self._draw_timeline(entry[1], path, duration)
        if self.preview_popup is not None and self.preview_popup["path"] == path:
            self._draw_timeline(self.preview_popup["canvas"], path, duration)

    def load_into_player(
        self, path: Path, seek_to: float | None = None, autoplay: bool = False
    ) -> None:
        if not VLC_AVAILABLE:
            return
        self.active_video = path
        self.pending_in_point = None
        media = self.vlc_instance.media_new(str(path))
        self.vlc_player.set_media(media)
        try:
            # 読み込み直後〜一時停止が反映されるまでの一瞬だけ音が鳴ってしまうのを防ぐため、
            # 一旦ミュートしておき、一時停止が確定してから元の音量に戻す(_after_load側)
            self.vlc_player.audio_set_volume(0 if not autoplay else int(self.volume_var.get()))
        except Exception:
            pass
        self.vlc_player.play()
        # 読み込み直後はseek/pauseが効かないことがあるため、実際に再生準備ができるまで待ってから実行する
        # (固定時間待つだけだとタイミング次第でシークが失われることがあったため、状態をポーリングする)
        self._wait_for_player_ready(path, seek_to, autoplay, attempts=0)

    def _wait_for_player_ready(
        self, path: Path, seek_to: float | None, autoplay: bool, attempts: int
    ) -> None:
        if self.active_video != path:
            return  # その間に別の動画に切り替わっていたら何もしない
        length = self.vlc_player.get_length()
        if (length and length > 0) or attempts >= 40:  # 最大2秒(50ms x 40)待って諦める
            self._after_load(path, seek_to, autoplay)
        else:
            self.root.after(50, lambda: self._wait_for_player_ready(path, seek_to, autoplay, attempts + 1))

    def _after_load(self, path: Path, seek_to: float | None, autoplay: bool) -> None:
        if self.active_video != path:
            return
        # 一時停止した直後にシークすると位置が0にリセットされることがあったため、
        # 先に一時停止で落ち着かせてから少し待ってシークする順序にしている
        if not autoplay:
            self.vlc_player.set_pause(1)
            try:
                self.vlc_player.audio_set_volume(int(self.volume_var.get()))  # ミュート解除
            except Exception:
                pass
        if seek_to is not None:
            self.root.after(100, lambda: self._do_seek(path, seek_to, autoplay))

    def _do_seek(self, path: Path, seek_to: float, autoplay: bool) -> None:
        if self.active_video != path:
            return
        self.vlc_player.set_time(int(seek_to * 1000))
        # シークが反映されないことがあるため、実際に反映されたか確認し、ずれていれば再試行する
        self.root.after(100, lambda: self._verify_seek(path, seek_to, autoplay, attempts=0))

    def _verify_seek(self, path: Path, seek_to: float, autoplay: bool, attempts: int) -> None:
        if self.active_video != path:
            return
        target_ms = int(seek_to * 1000)
        cur_ms = self.vlc_player.get_time()
        if cur_ms is not None and abs(cur_ms - target_ms) <= 500:
            return  # 反映済み
        if attempts >= 10:  # 約1秒試して諦める
            return
        self.vlc_player.set_time(target_ms)
        self.root.after(100, lambda: self._verify_seek(path, seek_to, autoplay, attempts + 1))

    def _seek_and_activate(self, path: Path, at_time: float) -> None:
        if not VLC_AVAILABLE:
            self._play_preview(path, at_time, 10.0)  # VLCがない場合は従来のffplayにフォールバック
            return
        if self.preview_popup is not None and self.preview_popup["path"] == path:
            self.vlc_player.set_time(int(at_time * 1000))
            # 直後のシークは反映されないことがあるため、反映確認・再試行の仕組みに乗せる
            self.root.after(100, lambda: self._verify_seek(path, at_time, True, attempts=0))
        else:
            self.open_preview_editor(path, seek_to=at_time)

    def _release_button_focus(self) -> None:
        """ボタン操作後にフォーカスをボタンから外す。
        フォーカスがボタンに残ったままだと、次にSpace/矢印キーなどを押した際に
        ボタン自身のキー操作とアプリ側のショートカットが二重に発火してしまうため
        (例: Spaceで再生→一時停止が2回走って結局状態が変わらないように見える)。
        """
        if self.preview_popup is not None:
            try:
                self.preview_popup["toplevel"].focus_set()
            except Exception:
                pass

    def toggle_play_pause(self, event: tk.Event | None = None) -> None:
        if not VLC_AVAILABLE or self.active_video is None:
            return
        if self.vlc_player.is_playing():
            self.vlc_player.set_pause(1)
        else:
            self.vlc_player.play()
        self._release_button_focus()

    def step_frame(self, direction: int) -> None:
        if not VLC_AVAILABLE or self.active_video is None:
            return
        # libvlcのnext_frame()はこの環境(D3D11VAハードウェアデコード)では効かないため、
        # 前後どちらもフレーム長分の時間シークで代用する(検証済み: 誤差なく正確に動く)
        self.vlc_player.set_pause(1)
        fps = self.fps_cache.get(self.active_video)
        if fps is None:
            fps = hd.get_fps(self.active_video)
            self.fps_cache[self.active_video] = fps
        cur_ms = self.vlc_player.get_time()
        new_ms = max(0, cur_ms + direction * int(1000 / fps))
        self.vlc_player.set_time(new_ms)
        self._release_button_focus()

    def mark_in_point(self) -> None:
        if not VLC_AVAILABLE or self.active_video is None:
            messagebox.showwarning("確認", "先に動画を選択してください")
            return
        self.pending_in_point = self.vlc_player.get_time() / 1000.0
        self.log(f"[{self.active_video.name}] 開始点をマーク: {self.pending_in_point:.2f}秒 (Oキーで終了点を確定)")
        self._release_button_focus()

    def mark_out_point(self) -> None:
        if not VLC_AVAILABLE or self.active_video is None:
            return
        if self.pending_in_point is None:
            messagebox.showinfo("確認", "先にIキー(または「I 開始点」ボタン)で開始点をマークしてください")
            return
        out_time = self.vlc_player.get_time() / 1000.0
        start, end = sorted((self.pending_in_point, out_time))
        if end - start < self.MIN_SEG_LEN:
            messagebox.showwarning("確認", f"区間が短すぎます(最短{self.MIN_SEG_LEN}秒)")
            return
        self._push_undo()
        self._add_or_merge_segment(self.active_video, start, end)
        self.pending_in_point = None
        self._mark_dirty()
        self._refresh_tree()
        self._release_button_focus()

    def _add_or_merge_segment(self, path: Path, start: float, end: float) -> None:
        """既存区間と重なる場合は結合し、重ならなければ新規区間として追加する。"""
        segs = self.segments.setdefault(path, [])
        overlapping = [s for s in segs if s.start <= end and s.end >= start]
        if overlapping:
            start = min(start, min(s.start for s in overlapping))
            end = max(end, max(s.end for s in overlapping))
            for s in overlapping:
                segs.remove(s)
            self.log(f"[{path.name}] 既存区間と結合: {start:.2f}-{end:.2f}秒")
        else:
            self.log(f"[{path.name}] 区間を追加: {start:.2f}-{end:.2f}秒")
        segs.append(hd.Segment(start, end))

    @staticmethod
    def _fmt_time(seconds: float) -> str:
        seconds = max(0, int(seconds))
        m, s = divmod(seconds, 60)
        return f"{m:02d}:{s:02d}"

    def _update_playhead(self) -> None:
        if self.preview_popup is not None and self.active_video is not None:
            length_ms = self.vlc_player.get_length()
            cur_ms = self.vlc_player.get_time()
            if length_ms and length_ms > 0 and cur_ms is not None and cur_ms >= 0:
                self.preview_popup["time_label"].config(
                    text=f"{self._fmt_time(cur_ms / 1000)} / {self._fmt_time(length_ms / 1000)}"
                )
                cur_sec = cur_ms / 1000
                in_range = any(
                    s.start <= cur_sec <= s.end for s in self.segments.get(self.active_video, [])
                )
                label = self.preview_popup["in_range_label"]
                if in_range:
                    label.config(text="● 抽出区間内", background=SUCCESS)
                else:
                    label.config(text="○ 抽出区間外", background="#5a5d63")
            is_playing = self.vlc_player.is_playing()
            self.preview_popup["play_button"].config(text="⏸ 一時停止" if is_playing else "▶ 再生")
            self._redraw_timelines_for_path(self.active_video)
        if self.overall_preview is not None:
            self._update_overall_preview()
        self.root.after(200, self._update_playhead)

    def _is_typing_context(self, event: tk.Event | None = None) -> bool:
        widget = None
        if event is not None and getattr(event, "widget", None) is not None:
            try:
                widget = event.widget.winfo_toplevel().focus_get()
            except (tk.TclError, AttributeError):
                widget = None
        if widget is None:
            widget = self.root.focus_get()
        if widget is None:
            return False
        try:
            return widget.winfo_class() in TYPING_WIDGET_CLASSES
        except tk.TclError:
            return False

    def _on_key_space(self, event: tk.Event | None = None) -> str | None:
        if self._is_typing_context(event):
            return None
        self.toggle_play_pause()
        return "break"

    def _on_key_left(self, event: tk.Event | None = None) -> None:
        if not self._is_typing_context(event):
            self.step_frame(-1)

    def _on_key_right(self, event: tk.Event | None = None) -> None:
        if not self._is_typing_context(event):
            self.step_frame(1)

    def _on_key_i(self, event: tk.Event | None = None) -> None:
        if not self._is_typing_context(event):
            self.mark_in_point()

    def _on_key_o(self, event: tk.Event | None = None) -> None:
        if not self._is_typing_context(event):
            self.mark_out_point()

    def _seek_relative(self, delta_seconds: float) -> None:
        if not VLC_AVAILABLE or self.active_video is None:
            return
        cur_ms = self.vlc_player.get_time()
        if cur_ms is None:
            return
        length_ms = self.vlc_player.get_length() or 0
        new_ms = max(0, cur_ms + int(delta_seconds * 1000))
        if length_ms > 0:
            new_ms = min(new_ms, length_ms)
        self.vlc_player.set_time(new_ms)

    def _on_mouse_button_press(self, event: tk.Event) -> None:
        # サイドボタン(戻る/進む)の番号は環境依存(実機診断でnum=4/5と判明したためこれを使用)
        if event.num == 4:
            self._on_mouse_back(event)
        elif event.num == 5:
            self._on_mouse_forward(event)

    def _on_mouse_back(self, event: tk.Event | None = None) -> None:
        self._seek_relative(-10.0)

    def _on_mouse_forward(self, event: tk.Event | None = None) -> None:
        self._seek_relative(10.0)

    def _on_key_delete(self, event: tk.Event | None = None) -> None:
        if self._is_typing_context(event):
            return
        if self.tree.selection():
            self.delete_selected_segments()
        elif self.selected_segment is not None:
            path, seg = self.selected_segment
            segs = self.segments.get(path, [])
            if seg in segs:
                self._push_undo()
                segs.remove(seg)
                self.selected_segment = None
                self._mark_dirty()
                self._refresh_tree()

    def _on_key_undo(self, event: tk.Event | None = None) -> None:
        if not self._is_typing_context(event):
            self.undo()

    def _on_close(self) -> None:
        self._stop_preview()
        self._close_preview_popup()
        self._close_overall_preview()
        if VLC_AVAILABLE and self.vlc_player is not None:
            try:
                self.vlc_player.stop()
            except Exception:
                pass
        self.root.destroy()

    def _stop_preview(self) -> None:
        player = self._current_player
        if player is not None and player.poll() is None:
            try:
                player.terminate()
            except Exception:
                pass
        self._current_player = None

    def _play_preview(self, path: Path, start: float, duration: float) -> None:
        self._stop_preview()  # 直前のプレビューウィンドウを閉じてから新しく開く(常に1つだけにする)
        try:
            self._current_player = subprocess.Popen([
                "ffplay", "-autoexit", "-loglevel", "quiet", "-window_title",
                f"{path.name} ({start:.1f}s-)",
                "-volume", str(self.volume_var.get()),
                "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", str(path),
            ])
        except FileNotFoundError:
            messagebox.showerror("エラー", "ffplayが見つかりません(ffmpegと同じフォルダにあるはずです)")

    def play_selected_segment(self) -> None:
        selected = self.tree.selection()
        if not selected:
            messagebox.showwarning("確認", "再生する区間をリストから選択してください")
            return
        path, seg = self.tree_row_map[selected[0]]
        self._play_preview(path, seg.start, seg.duration)

    # ---------- インライン編集(開始/終了をダブルクリック、それ以外の列はダブルクリックで再生) ----------
    def _on_tree_double_click(self, event: tk.Event) -> None:
        if self._edit_entry is not None:
            return
        region = self.tree.identify("region", event.x, event.y)
        if region != "cell":
            return
        row_id = self.tree.identify_row(event.y)
        col_id = self.tree.identify_column(event.x)
        if not row_id or row_id not in self.tree_row_map:
            return
        col_index = int(col_id[1:]) - 1
        columns = self.tree["columns"]
        col_name = columns[col_index]
        if col_name not in EDITABLE_COLUMNS:
            # 開始/終了以外の列をダブルクリックした場合はその区間を再生する
            path, seg = self.tree_row_map[row_id]
            self._play_preview(path, seg.start, seg.duration)
            return

        bbox = self.tree.bbox(row_id, col_id)
        if not bbox:
            return
        x, y, w, h = bbox
        current_value = self.tree.set(row_id, col_name)

        entry = tk.Entry(self.tree, bg=BG_INPUT, fg=FG, insertbackground=FG, borderwidth=1)
        entry.insert(0, current_value)
        entry.select_range(0, "end")
        entry.focus()
        entry.place(x=x, y=y, width=w, height=h)
        self._edit_entry = entry

        def commit(_event=None) -> None:
            new_text = entry.get()
            entry.destroy()
            self._edit_entry = None
            try:
                new_value = float(new_text)
            except ValueError:
                messagebox.showwarning("確認", "数値を入力してください")
                return
            path, seg = self.tree_row_map[row_id]
            new_start = new_value if col_name == "start" else seg.start
            new_end = new_value if col_name == "end" else seg.end
            if new_end <= new_start:
                messagebox.showwarning("確認", "終了は開始より後の時刻にしてください")
                return
            self._push_undo()
            seg.start, seg.end = new_start, new_end
            self._mark_dirty()
            self._refresh_tree()

        def cancel(_event=None) -> None:
            entry.destroy()
            self._edit_entry = None

        entry.bind("<Return>", commit)
        entry.bind("<FocusOut>", commit)
        entry.bind("<Escape>", cancel)

    # ---------- 手動削除・追加 ----------
    def delete_selected_segments(self) -> None:
        selected = self.tree.selection()
        if not selected:
            return
        self._push_undo()
        for iid in selected:
            path, seg = self.tree_row_map.get(iid, (None, None))
            if path is None:
                continue
            segs = self.segments.get(path, [])
            if seg in segs:
                segs.remove(seg)
            if self.selected_segment is not None and self.selected_segment[1] is seg:
                self.selected_segment = None
        self._mark_dirty()
        self._refresh_tree()

    def add_manual_segment(self) -> None:
        if not self.video_paths:
            messagebox.showwarning("確認", "先に動画ファイルを追加してください")
            return

        dialog = tk.Toplevel(self.root, bg=BG)
        dialog.title("区間を手動追加")
        dialog.geometry("360x160")
        dialog.transient(self.root)
        dialog.grab_set()

        ttk.Label(dialog, text="動画:").pack(anchor="w", padx=10, pady=(10, 0))
        video_var = tk.StringVar(value=self.video_paths[0].name)
        name_to_path = {p.name: p for p in self.video_paths}
        ttk.Combobox(
            dialog, textvariable=video_var, values=list(name_to_path.keys()), state="readonly"
        ).pack(fill="x", padx=10)

        row = ttk.Frame(dialog)
        row.pack(fill="x", padx=10, pady=10)
        ttk.Label(row, text="開始(秒):").pack(side="left")
        start_var = tk.StringVar(value="0")
        ttk.Entry(row, textvariable=start_var, width=10).pack(side="left", padx=5)
        ttk.Label(row, text="終了(秒):").pack(side="left")
        end_var = tk.StringVar(value="10")
        ttk.Entry(row, textvariable=end_var, width=10).pack(side="left", padx=5)

        def on_ok() -> None:
            try:
                start_v = float(start_var.get())
                end_v = float(end_var.get())
            except ValueError:
                messagebox.showwarning("確認", "数値を入力してください")
                return
            if end_v <= start_v:
                messagebox.showwarning("確認", "終了は開始より後の時刻にしてください")
                return
            path = name_to_path[video_var.get()]
            self._push_undo()
            self.segments.setdefault(path, []).append(hd.Segment(start_v, end_v))
            self._mark_dirty()
            self._refresh_tree()
            dialog.destroy()

        btn_row = ttk.Frame(dialog)
        btn_row.pack(pady=5)
        ttk.Button(btn_row, text="追加", command=on_ok).pack(side="left", padx=5)
        ttk.Button(btn_row, text="キャンセル", command=dialog.destroy).pack(side="left")

    # ---------- ダイジェスト生成 ----------
    def start_generate(self) -> None:
        if self._generating:
            messagebox.showinfo("確認", "すでにダイジェスト生成を実行中です")
            return
        if not self.segments or not any(self.segments.values()):
            messagebox.showwarning("確認", "検出区間がありません(解析→自動検出を実行してください)")
            return
        output = Path(self.output_var.get())
        self._generating = True
        self.generate_button.config(state="disabled")
        self.generate_progress["value"] = 0
        self.generate_status_label.config(text="開始...")
        threading.Thread(target=self._generate_worker, args=(output,), daemon=True).start()

    def _generate_worker(self, output: Path) -> None:
        work_dir = Path(tempfile.mkdtemp(prefix="highlight_digest_gui_"))
        encoder = self.encoder_var.get()
        segment_files = []

        all_segments = [
            (video_idx, path, seg)
            for video_idx, path in enumerate(self.video_paths)
            for seg in sorted(self.segments.get(path, []), key=lambda s: s.start)
        ]
        total = len(all_segments)

        target_resolution = None
        target_fps = None
        if self.normalize_var.get() and self.video_paths:
            # 解像度は1本目の動画基準。fpsは既定では編集時と同じ(複製の無駄が出ない最低値)だが、
            # 最終出力だけ30/60fpsを明示的に指定することもできる
            used_paths = {path for _v, path, _s in all_segments}
            target_resolution = hd.get_resolution(self.video_paths[0])
            auto_fps = min(hd.get_fps(p) for p in used_paths)
            fps_choice = self.output_fps_var.get()
            if fps_choice == "30":
                target_fps = 30.0
            elif fps_choice == "60":
                target_fps = 60.0
            else:
                target_fps = auto_fps
            self.log(
                f"解像度・fpsを正規化します: {target_resolution[0]}x{target_resolution[1]} / {target_fps:.2f}fps"
                + ("" if fps_choice == "自動(編集時と同じ)" else f"(編集時の自動計算値は{auto_fps:.2f}fps)")
            )

        try:
            seg_counters: dict[Path, int] = {}
            for i, (video_idx, path, seg) in enumerate(all_segments):
                seg_idx = seg_counters.get(path, 0)
                seg_counters[path] = seg_idx + 1
                out_path = work_dir / f"v{video_idx:03d}_s{seg_idx:03d}.mp4"
                self.log(f"[{path.name}] {seg.start:.1f}-{seg.end:.1f}秒を切り出し中...")
                self.msg_queue.put((
                    "gen_progress",
                    (f"[{path.name}] 切り出し中 ({i + 1}/{total})", (i / max(total, 1)) * 90),
                ))
                try:
                    if hd.cut_segment_safe(
                        path, seg, out_path, encoder,
                        target_resolution=target_resolution, target_fps=target_fps,
                    ):
                        segment_files.append(out_path)
                    else:
                        self.log("  → 映像が取得できず除外しました")
                except subprocess.CalledProcessError as e:
                    self.log(f"  → 切り出し失敗: {e}")

            if not segment_files:
                self.msg_queue.put(("error", "ハイライト区間が1つも切り出せませんでした"))
                return

            self.log(f"{len(segment_files)}個の区間を結合中...")
            self.msg_queue.put(("gen_progress", ("結合中", 95)))
            try:
                hd.concat_segments(segment_files, output)
            except subprocess.CalledProcessError as e:
                self.msg_queue.put(("error", f"結合に失敗しました: {e}"))
                return

            self.log(f"完成: {output}")
            self.msg_queue.put(("gen_progress", ("完了", 100)))
            self.msg_queue.put(("info", f"ダイジェストを生成しました:\n{output}"))
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            self.msg_queue.put(("generate_done", None))


def main() -> None:
    root = TkinterDnD.Tk() if DND_AVAILABLE else tk.Tk()
    DigestApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
