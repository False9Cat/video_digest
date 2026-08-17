#!/usr/bin/env python3
"""複数の動画から「音量」と「動きの激しさ」を手がかりにハイライト区間を検出し、
それらをつなぎ合わせて1本のダイジェスト動画を生成するツール。

使い方:
    python highlight_digest.py video1.mp4 video2.mp4 -o digest.mp4
    python highlight_digest.py video1.mp4 --report-only          # 検出結果だけJSONで確認
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, asdict
from pathlib import Path

import cv2
import numpy as np


@dataclass
class Segment:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True)


def ffprobe_duration(path: Path) -> float:
    out = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True, text=True, check=True,
    )
    return float(out.stdout.strip())


def get_fps(path: Path) -> float:
    cap = cv2.VideoCapture(str(path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    cap.release()
    return fps


def get_resolution(path: Path) -> tuple[int, int]:
    cap = cv2.VideoCapture(str(path))
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1920
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 1080
    cap.release()
    return w, h


def extract_thumbnails(
    path: Path, duration: float, count: int = 15, thumb_size: tuple[int, int] = (56, 32)
) -> list[bytes]:
    """動画全体からcount枚のサムネイルをPNGバイト列として均等間隔で抽出する。
    GUIのタイムラインでフィルムストリップ表示するのに使う。
    """
    if duration <= 0:
        return []
    cap = cv2.VideoCapture(str(path))
    w, h = thumb_size
    thumbs: list[bytes] = []
    for i in range(count):
        t = duration * (i + 0.5) / count
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
        ok, frame = cap.read()
        if not ok:
            continue
        small = cv2.resize(frame, (w, h))
        ok2, buf = cv2.imencode(".png", small)
        if ok2:
            thumbs.append(buf.tobytes())
    cap.release()
    return thumbs


def extract_thumbnail_at(
    path: Path, at_time: float, thumb_size: tuple[int, int] = (64, 36)
) -> bytes | None:
    """指定時刻のフレームを1枚だけPNGバイト列で返す。GUIの区間一覧のサムネ用。"""
    cap = cv2.VideoCapture(str(path))
    cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, at_time) * 1000)
    ok, frame = cap.read()
    cap.release()
    if not ok:
        return None
    small = cv2.resize(frame, thumb_size)
    ok2, buf = cv2.imencode(".png", small)
    return buf.tobytes() if ok2 else None


def analyze_audio(path: Path, window: float) -> np.ndarray:
    """window秒ごとのRMS音量を返す(音声トラックのみをデコードするので軽い)。"""
    sr = 16000
    cmd = [
        "ffmpeg", "-v", "error", "-i", str(path),
        "-f", "s16le", "-ac", "1", "-ar", str(sr), "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, check=True)
    audio = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
    win_samples = int(window * sr)
    n_windows = len(audio) // win_samples
    if n_windows == 0:
        return np.zeros(0)
    trimmed = audio[: n_windows * win_samples].reshape(n_windows, win_samples)
    return np.sqrt(np.mean(trimmed ** 2, axis=1) + 1e-12)


def analyze_motion(
    path: Path,
    window: float,
    sample_fps: float = 3.0,
    progress_callback=None,
) -> np.ndarray:
    """window秒ごとの動きの激しさ(オプティカルフローの平均マグニチュード)を返す。
    フレームを間引いて解析することで1〜2時間の動画でも現実的な時間で処理する。
    それでも動画全体を読み進める必要があるため数分かかることがあり、
    progress_callback(0.0〜1.0)を渡すと進捗を定期的に通知する。
    """
    cap = cv2.VideoCapture(str(path))
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    total_frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0
    frame_interval = max(int(round(fps / sample_fps)), 1)
    frames_per_window = max(int(round(window * sample_fps)), 1)

    scores: list[float] = []
    window_buf: list[float] = []
    prev_gray = None
    frame_idx = 0
    last_report_frame = 0
    report_every = max(int(fps * 2), 1)  # 約2秒の映像を処理するごとに進捗通知

    while True:
        ok = cap.grab()
        if not ok:
            break
        if frame_idx % frame_interval == 0:
            ok, frame = cap.retrieve()
            if not ok:
                break
            small = cv2.resize(frame, (320, 180))
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            if prev_gray is not None:
                flow = cv2.calcOpticalFlowFarneback(
                    prev_gray, gray, None, 0.5, 2, 15, 2, 5, 1.2, 0
                )
                mag = np.sqrt(flow[..., 0] ** 2 + flow[..., 1] ** 2)
                window_buf.append(float(mag.mean()))
            prev_gray = gray
            if len(window_buf) >= frames_per_window:
                scores.append(float(np.mean(window_buf)))
                window_buf = []
        frame_idx += 1

        if progress_callback is not None and total_frames > 0 and frame_idx - last_report_frame >= report_every:
            last_report_frame = frame_idx
            progress_callback(min(frame_idx / total_frames, 1.0))

    if window_buf:
        scores.append(float(np.mean(window_buf)))
    cap.release()
    if progress_callback is not None:
        progress_callback(1.0)
    return np.array(scores)


def zscore(x: np.ndarray) -> np.ndarray:
    if len(x) == 0:
        return x
    std = x.std()
    if std < 1e-9:
        return np.zeros_like(x)
    return (x - x.mean()) / std


def compute_segments_from_scores(
    audio_scores: np.ndarray,
    motion_scores: np.ndarray,
    window: float,
    top_percent: float,
    audio_weight: float,
    motion_weight: float,
    pre_margin: float,
    post_margin: float,
    min_gap: float,
    min_len: float,
    max_len: float,
) -> list[Segment]:
    """解析済みのスコア配列からハイライト区間を計算する(音声・動き解析はしない、軽い処理)。
    GUIでのパラメータ調整など、解析をやり直さずに何度も呼ぶ用途を想定。
    """
    n = min(len(audio_scores), len(motion_scores))
    if n == 0:
        return []
    audio_scores = audio_scores[:n]
    motion_scores = motion_scores[:n]

    combined = audio_weight * zscore(audio_scores) + motion_weight * zscore(motion_scores)
    threshold = np.percentile(combined, 100 - top_percent)
    mask = combined >= threshold

    # 連続するTrue区間をSegmentに変換
    raw_segments: list[Segment] = []
    start_idx = None
    for i, flag in enumerate(mask):
        if flag and start_idx is None:
            start_idx = i
        elif not flag and start_idx is not None:
            raw_segments.append(Segment(start_idx * window, i * window))
            start_idx = None
    if start_idx is not None:
        raw_segments.append(Segment(start_idx * window, n * window))

    # マージン付与
    duration = n * window
    margined = [
        Segment(max(0.0, s.start - pre_margin), min(duration, s.end + post_margin))
        for s in raw_segments
    ]

    # 近接区間をマージ
    merged: list[Segment] = []
    for seg in margined:
        if merged and seg.start - merged[-1].end <= min_gap:
            merged[-1] = Segment(merged[-1].start, max(merged[-1].end, seg.end))
        else:
            merged.append(seg)

    # 短すぎる区間を除外、長すぎる区間は先頭からmax_lenに切り詰め
    result = []
    for seg in merged:
        if seg.duration < min_len:
            continue
        if seg.duration > max_len:
            seg = Segment(seg.start, seg.start + max_len)
        result.append(seg)

    return result


def detect_segments(
    path: Path,
    window: float,
    top_percent: float,
    audio_weight: float,
    motion_weight: float,
    pre_margin: float,
    post_margin: float,
    min_gap: float,
    min_len: float,
    max_len: float,
) -> list[Segment]:
    audio_scores = analyze_audio(path, window)
    motion_scores = analyze_motion(path, window)
    return compute_segments_from_scores(
        audio_scores, motion_scores, window,
        top_percent, audio_weight, motion_weight,
        pre_margin, post_margin, min_gap, min_len, max_len,
    )


def has_video_stream(path: Path) -> bool:
    out = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_type",
            "-of", "csv=p=0",
            str(path),
        ],
        capture_output=True, text=True,
    )
    return out.stdout.strip() == "video"


def cut_segment(
    src: Path,
    seg: Segment,
    out_path: Path,
    encoder: str,
    accurate_seek: bool = False,
    target_resolution: tuple[int, int] | None = None,
    target_fps: float | None = None,
) -> None:
    codec_args = (
        ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20"]
        if encoder == "nvenc"
        else ["-c:v", "libx264", "-preset", "fast", "-crf", "20"]
    )
    if accurate_seek:
        # 先頭からデコードして正確にシークする(遅いが確実)。
        # 高速シークがキーフレーム情報の乱れた箇所に着地して映像が
        # 欠落するケースへのフォールバック用。
        seek_args = ["-i", str(src), "-ss", f"{seg.start:.3f}"]
    else:
        seek_args = ["-ss", f"{seg.start:.3f}", "-i", str(src)]

    filter_args = []
    if target_resolution is not None or target_fps is not None:
        parts = []
        if target_resolution is not None:
            w, h = target_resolution
            parts.append(f"scale={w}:{h}")
        if target_fps is not None:
            parts.append(f"fps={target_fps}")
        filter_args = ["-vf", ",".join(parts)]

    cmd = [
        "ffmpeg", "-y", "-v", "error",
        *seek_args,
        "-t", f"{seg.duration:.3f}",
        *filter_args,
        *codec_args,
        "-c:a", "aac", "-b:a", "160k",
        str(out_path),
    ]
    subprocess.run(cmd, check=True)


def cut_segment_safe(
    src: Path,
    seg: Segment,
    out_path: Path,
    encoder: str,
    target_resolution: tuple[int, int] | None = None,
    target_fps: float | None = None,
) -> bool:
    """高速シークで切り出し、映像が欠落していたら正確シークで再試行する。
    それでも欠落する場合はFalseを返す(呼び出し側で除外・警告する)。
    """
    cut_segment(
        src, seg, out_path, encoder, accurate_seek=False,
        target_resolution=target_resolution, target_fps=target_fps,
    )
    if has_video_stream(out_path):
        return True

    print(
        f"  [warn] {src.name} {seg.start:.1f}-{seg.end:.1f}秒: "
        f"高速シークで映像が欠落したため正確シークで再試行します...",
        file=sys.stderr,
    )
    cut_segment(
        src, seg, out_path, encoder, accurate_seek=True,
        target_resolution=target_resolution, target_fps=target_fps,
    )
    if has_video_stream(out_path):
        return True

    print(
        f"  [skip] {src.name} {seg.start:.1f}-{seg.end:.1f}秒: "
        f"映像が取得できないためこの区間は除外します(元動画のその箇所を確認してください)",
        file=sys.stderr,
    )
    out_path.unlink(missing_ok=True)
    return False


def concat_segments(segment_files: list[Path], out_path: Path) -> None:
    with tempfile.NamedTemporaryFile(
        mode="w", suffix=".txt", delete=False, encoding="utf-8"
    ) as f:
        for p in segment_files:
            f.write(f"file '{p.resolve().as_posix()}'\n")
        list_path = f.name
    try:
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "concat", "-safe", "0",
            "-i", list_path,
            "-c", "copy",
            str(out_path),
        ]
        subprocess.run(cmd, check=True)
    finally:
        Path(list_path).unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help="入力動画ファイル(複数可)")
    parser.add_argument("-o", "--output", type=Path, default=Path("digest.mp4"))
    parser.add_argument("--window", type=float, default=1.0, help="解析の時間窓(秒)")
    parser.add_argument("--top-percent", type=float, default=15.0, help="全体のうち上位何%をハイライトにするか")
    parser.add_argument("--audio-weight", type=float, default=0.5)
    parser.add_argument("--motion-weight", type=float, default=0.5)
    parser.add_argument("--pre-margin", type=float, default=2.0, help="ハイライト開始前に足す秒数")
    parser.add_argument("--post-margin", type=float, default=3.0, help="ハイライト終了後に足す秒数")
    parser.add_argument("--min-gap", type=float, default=2.0, help="この秒数以内の区間は結合する")
    parser.add_argument("--min-len", type=float, default=2.0, help="これより短い区間は捨てる")
    parser.add_argument("--max-len", type=float, default=20.0, help="1区間の最大長(秒)")
    parser.add_argument("--encoder", choices=["libx264", "nvenc"], default="libx264")
    parser.add_argument("--report-only", action="store_true", help="切り出しをせず検出結果のJSONだけ表示")
    parser.add_argument(
        "--no-normalize", action="store_true",
        help="解像度・fpsの正規化をしない(動画の解像度・fpsが揃っている場合のみ推奨)",
    )
    parser.add_argument(
        "--output-fps", choices=["auto", "30", "60"], default="auto",
        help="出力fps。autoなら入力の中の最低fps(既定)、30/60を指定すると最終出力だけそのfpsにする",
    )
    args = parser.parse_args()

    existing_inputs = [p for p in args.inputs if p.exists()]
    target_resolution = None
    target_fps = None
    if not args.no_normalize and existing_inputs:
        # 解像度は1本目の動画基準、fpsは既定では複製の無駄が出ないよう入力の中の最低値に合わせるが、
        # --output-fpsで最終出力だけ30/60fpsを明示的に指定することもできる
        target_resolution = get_resolution(existing_inputs[0])
        auto_fps = min(get_fps(p) for p in existing_inputs)
        target_fps = {"30": 30.0, "60": 60.0}.get(args.output_fps, auto_fps)
        print(
            f"解像度・fpsを正規化します: {target_resolution[0]}x{target_resolution[1]} "
            f"/ {target_fps:.2f}fps (--no-normalizeで無効化できます)",
            file=sys.stderr,
        )

    work_dir = Path(tempfile.mkdtemp(prefix="highlight_digest_"))
    all_segment_files: list[Path] = []
    report: dict[str, list[dict]] = {}

    try:
        for video_idx, src in enumerate(args.inputs):
            if not src.exists():
                print(f"[skip] ファイルが見つかりません: {src}", file=sys.stderr)
                continue

            print(f"[{src.name}] 解析中...", file=sys.stderr)
            segments = detect_segments(
                src,
                window=args.window,
                top_percent=args.top_percent,
                audio_weight=args.audio_weight,
                motion_weight=args.motion_weight,
                pre_margin=args.pre_margin,
                post_margin=args.post_margin,
                min_gap=args.min_gap,
                min_len=args.min_len,
                max_len=args.max_len,
            )
            total = sum(s.duration for s in segments)
            print(
                f"[{src.name}] {len(segments)}区間検出 / 合計{total:.1f}秒",
                file=sys.stderr,
            )
            report[str(src)] = [asdict(s) for s in segments]

            if args.report_only:
                continue

            for seg_idx, seg in enumerate(segments):
                out_path = work_dir / f"v{video_idx:03d}_s{seg_idx:03d}.mp4"
                if cut_segment_safe(
                    src, seg, out_path, args.encoder,
                    target_resolution=target_resolution, target_fps=target_fps,
                ):
                    all_segment_files.append(out_path)

        if args.report_only:
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return

        if not all_segment_files:
            print("ハイライト区間が1つも見つかりませんでした。--top-percent を上げるなど調整してください。", file=sys.stderr)
            return

        print(f"{len(all_segment_files)}個の区間を結合中...", file=sys.stderr)
        concat_segments(all_segment_files, args.output)
        print(f"完成: {args.output}", file=sys.stderr)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
