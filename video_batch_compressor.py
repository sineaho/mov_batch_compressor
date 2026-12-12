import json
import os
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from dataclasses import asdict, dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    from tkinterdnd2 import DND_FILES, TkinterDnD

    HAS_DND = True
except ImportError:
    DND_FILES = None
    TkinterDnD = None
    HAS_DND = False


CONFIG_FILE = "video_compressor_config.json"
LOG_HISTORY_FILE = "video_compression_history.jsonl"
SUPPORTED_EXTS = {
    ".mov",
    ".avi",
    ".mp4",
    ".mkv",
    ".wmv",
    ".flv",
    ".webm",
    ".m4v",
    ".ts",
    ".mts",
    ".m2ts",
    ".mpg",
    ".mpeg",
    ".3gp",
}


@dataclass
class CompressionSettings:
    codec_label: str = "H.265 / HEVC (CPU - 최고 압축률)"
    quality_value: int = 28
    preset_label: str = "slow (고효율 압축)"
    resolution: str = "원본 유지"
    fps: str = "원본 유지"
    audio_bitrate: str = "96k"
    output_ext: str = ".mp4"
    delete_source_after_compress: bool = False
    rename_mode: str = "원본 파일명 유지"
    prefix_or_base: str = "compressed_"
    suffix: str = ""
    start_index: int = 1
    output_dir: str = ""


@dataclass
class MediaProbeInfo:
    duration_sec: float = 0.0
    video_codec: str = "unknown"
    width: int = 0
    height: int = 0
    fps: float = 0.0
    bitrate_kbps: float = 0.0
    bpp: float = 0.0
    compression_grade: str = "분석 불가"


@dataclass
class VideoTaskItem:
    source_path: Path
    output_stem: str
    media_info: MediaProbeInfo
    status: str = "대기 중"
    progress_pct: float = 0.0
    orig_size_mb: float = 0.0
    comp_size_mb: float = 0.0
    elapsed_sec: float = 0.0


class ConfigRepository:
    """설정 저장 및 로드를 담당하는 저장소 (SRP)"""

    def __init__(self, config_path: Path):
        self.config_path = config_path

    def load(self) -> CompressionSettings:
        if not self.config_path.exists():
            return CompressionSettings()
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            valid_keys = CompressionSettings.__dataclass_fields__.keys()
            filtered = {k: v for k, v in data.items() if k in valid_keys}
            return CompressionSettings(**filtered)
        except (OSError, json.JSONDecodeError, TypeError):
            return CompressionSettings()

    def save(self, settings: CompressionSettings) -> None:
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(asdict(settings), f, ensure_ascii=False, indent=2)
        except OSError:
            pass


class CompressionAuditLogger:
    """압축 작업 결과 및 절감 통계 기록 (SRP)"""

    def __init__(self, log_path: Path):
        self.log_path = log_path

    def record(
        self,
        task: VideoTaskItem,
        output_path: Path,
        settings: CompressionSettings,
        source_deleted: bool,
    ) -> None:
        saved_mb = max(0.0, task.orig_size_mb - task.comp_size_mb)
        ratio_pct = (saved_mb / task.orig_size_mb * 100.0) if task.orig_size_mb > 0 else 0.0
        entry = {
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
            "source": str(task.source_path),
            "source_deleted": source_deleted,
            "source_codec": task.media_info.video_codec,
            "source_kbps": round(task.media_info.bitrate_kbps, 1),
            "output": str(output_path),
            "target_codec": settings.codec_label,
            "quality": settings.quality_value,
            "orig_mb": round(task.orig_size_mb, 2),
            "comp_mb": round(task.comp_size_mb, 2),
            "compression_ratio_pct": round(ratio_pct, 1),
            "elapsed_sec": round(task.elapsed_sec, 2),
        }
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError:
            pass


class FilenameResolver:
    """출력 파일명 생성, 특수문자 정제 및 충돌 방지 (SRP)"""

    INVALID_CHARS = re.compile(r'[\\/*?:"<>|]')

    @classmethod
    def sanitize_stem(cls, name: str) -> str:
        cleaned = cls.INVALID_CHARS.sub("_", name).strip()
        return cleaned if cleaned else "output_video"

    @classmethod
    def generate_stem(cls, original_stem: str, index: int, settings: CompressionSettings) -> str:
        mode = settings.rename_mode
        if mode == "접두사/접미사 추가":
            raw = f"{settings.prefix_or_base}{original_stem}{settings.suffix}"
        elif mode == "기본 이름 + 일련번호":
            base = settings.prefix_or_base.strip() or "video"
            num = settings.start_index + index
            raw = f"{base}_{num:03d}{settings.suffix}"
        else:
            raw = original_stem
        return cls.sanitize_stem(raw)

    @staticmethod
    def resolve_unique_path(directory: Path, stem: str, ext: str) -> Path:
        candidate = directory / f"{stem}{ext}"
        counter = 1
        while candidate.exists():
            candidate = directory / f"{stem}_{counter}{ext}"
            counter += 1
        return candidate


class CodecRegistry:
    """CPU 및 GPU 하드웨어 인코더 옵션 매핑 (OCP)"""

    CODEC_SPECS: Dict[str, Dict[str, object]] = {
        "H.265 / HEVC (CPU - 최고 압축률)": {
            "encoder": "libx265",
            "quality_flag": "-crf",
            "is_gpu": False,
            "efficiency": 1.0,
            "extra_args": ["-tag:v", "hvc1"],
        },
        "H.264 / AVC (CPU - 범용 호환성)": {
            "encoder": "libx264",
            "quality_flag": "-crf",
            "is_gpu": False,
            "efficiency": 1.35,
            "extra_args": ["-pix_fmt", "yuv420p"],
        },
        "AV1 (CPU - 극한 압축/저속)": {
            "encoder": "libsvtav1",
            "quality_flag": "-crf",
            "is_gpu": False,
            "efficiency": 0.82,
            "extra_args": [],
        },
        "HEVC NVENC (NVIDIA GPU 초고속)": {
            "encoder": "hevc_nvenc",
            "quality_flag": "-cq",
            "is_gpu": True,
            "efficiency": 1.15,
            "extra_args": ["-rc", "vbr", "-b:v", "0", "-tag:v", "hvc1"],
        },
        "H.264 NVENC (NVIDIA GPU 고속)": {
            "encoder": "h264_nvenc",
            "quality_flag": "-cq",
            "is_gpu": True,
            "efficiency": 1.45,
            "extra_args": ["-rc", "vbr", "-b:v", "0", "-pix_fmt", "yuv420p"],
        },
        "HEVC QSV (Intel GPU 가속)": {
            "encoder": "hevc_qsv",
            "quality_flag": "-global_quality",
            "is_gpu": True,
            "efficiency": 1.18,
            "extra_args": ["-tag:v", "hvc1"],
        },
        "HEVC AMF (AMD GPU 가속)": {
            "encoder": "hevc_amf",
            "quality_flag": "-qp_i",
            "is_gpu": True,
            "efficiency": 1.20,
            "extra_args": ["-tag:v", "hvc1"],
        },
    }

    PRESET_MAP: Dict[str, Tuple[str, str]] = {
        "ultrafast (최고 속도)": ("ultrafast", "p1"),
        "fast (빠름)": ("fast", "p3"),
        "medium (균형)": ("medium", "p4"),
        "slow (고효율 압축)": ("slow", "p6"),
        "veryslow (최대 압축)": ("veryslow", "p7"),
    }

    RESOLUTION_MAP: Dict[str, Optional[str]] = {
        "원본 유지": None,
        "1080p (FHD)": "scale=-2:1080",
        "720p (HD)": "scale=-2:720",
        "480p (SD)": "scale=-2:480",
    }

    RESOLUTION_HEIGHT_MAP: Dict[str, Optional[int]] = {
        "원본 유지": None,
        "1080p (FHD)": 1080,
        "720p (HD)": 720,
        "480p (SD)": 480,
    }

    @classmethod
    def get_available_labels(cls, supported_encoders: set) -> List[str]:
        available = []
        for label, spec in cls.CODEC_SPECS.items():
            enc = str(spec["encoder"])
            if not supported_encoders or enc in supported_encoders:
                available.append(label)
        return available if available else list(cls.CODEC_SPECS.keys())


class CompressionEstimator:
    """예상/실제 출력 용량 및 압축률(절감률 %) 추출기 (SRP)"""

    @staticmethod
    def estimate_output(task: VideoTaskItem, settings: CompressionSettings) -> Tuple[float, float]:
        info = task.media_info
        if info.duration_sec <= 0 or task.orig_size_mb <= 0:
            return 0.0, 0.0

        width = info.width if info.width > 0 else 1920
        height = info.height if info.height > 0 else 1080
        fps = info.fps if info.fps > 0 else 30.0

        target_h = CodecRegistry.RESOLUTION_HEIGHT_MAP.get(settings.resolution)
        if target_h and height > target_h:
            scale_ratio = target_h / float(height)
            height = target_h
            width = max(2, int(width * scale_ratio))

        if settings.fps != "원본 유지":
            try:
                target_fps = float(settings.fps.replace("fps", "").strip())
                fps = min(fps, target_fps)
            except ValueError:
                pass

        spec = CodecRegistry.CODEC_SPECS.get(
            settings.codec_label,
            CodecRegistry.CODEC_SPECS["H.265 / HEVC (CPU - 최고 압축률)"],
        )
        codec_factor = float(spec.get("efficiency", 1.0))

        crf_delta = settings.quality_value - 28
        target_bpp = 0.055 * (0.88 ** crf_delta) * codec_factor
        target_bpp = max(0.012, min(0.45, target_bpp))

        est_video_kbps = (width * height * fps * target_bpp) / 1000.0
        if info.bitrate_kbps > 0:
            est_video_kbps = min(est_video_kbps, info.bitrate_kbps * 1.05)

        if settings.audio_bitrate == "음소거 (오디오 제거)":
            est_audio_kbps = 0.0
        else:
            est_audio_kbps = float(settings.audio_bitrate.replace("k", ""))

        total_kbps = est_video_kbps + est_audio_kbps
        est_size_mb = (total_kbps * info.duration_sec) / 8192.0
        saved_pct = ((task.orig_size_mb - est_size_mb) / task.orig_size_mb) * 100.0
        return max(0.1, est_size_mb), saved_pct

    @classmethod
    def get_effective_metrics(
        cls, task: VideoTaskItem, settings: CompressionSettings
    ) -> Tuple[float, float, bool]:
        if task.comp_size_mb > 0 and task.orig_size_mb > 0:
            actual_ratio = (1.0 - (task.comp_size_mb / task.orig_size_mb)) * 100.0
            return task.comp_size_mb, actual_ratio, True
        est_mb, est_ratio = cls.estimate_output(task, settings)
        return est_mb, est_ratio, False


class TaskSorter:
    """파일명, 출력명, 압축률(%), 용량, 코덱, 비트레이트, 상태 기준 정렬 유틸리티 (SRP)"""

    SORT_KEYS: Dict[str, str] = {
        "압축률 (절감 %)": "compression_ratio",
        "예상/실제 용량 (MB)": "comp_size",
        "원본 용량 (MB)": "orig_size",
        "원본 파일명": "orig_name",
        "출력(압축) 파일명": "out_name",
        "현재 코덱명": "codec",
        "비트레이트 (kbps)": "bitrate",
        "진행률": "progress",
        "상태": "status",
    }

    @staticmethod
    def _natural_key(text: str) -> List[Any]:
        return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]

    @classmethod
    def sort_tasks(
        cls,
        tasks: List[VideoTaskItem],
        key_id: str,
        reverse: bool,
        settings: CompressionSettings,
    ) -> List[VideoTaskItem]:
        def build_sort_tuple(task: VideoTaskItem) -> Tuple[Any, ...]:
            if key_id == "compression_ratio":
                _, ratio_pct, _ = CompressionEstimator.get_effective_metrics(task, settings)
                return (ratio_pct, cls._natural_key(task.source_path.name))
            if key_id == "comp_size":
                size_mb, _, _ = CompressionEstimator.get_effective_metrics(task, settings)
                return (size_mb, cls._natural_key(task.source_path.name))
            if key_id == "orig_size":
                return (task.orig_size_mb,)
            if key_id == "orig_name":
                return (cls._natural_key(task.source_path.name),)
            if key_id == "out_name":
                return (cls._natural_key(f"{task.output_stem}{settings.output_ext}"),)
            if key_id in {"codec", "current_info"}:
                return (task.media_info.video_codec.lower(), task.media_info.bitrate_kbps)
            if key_id == "bitrate":
                return (task.media_info.bitrate_kbps,)
            if key_id == "progress":
                return (task.progress_pct,)
            if key_id == "status":
                return (task.status, cls._natural_key(task.source_path.name))
            return (cls._natural_key(task.source_path.name),)

        return sorted(tasks, key=build_sort_tuple, reverse=reverse)


class FFmpegService:
    """FFmpeg/FFprobe 실행, 미디어 압축률 분석, GPU 인코더 탐지 및 진행률 파싱 (SRP)"""

    TIME_PATTERN = re.compile(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)")

    def __init__(self, ffmpeg_bin: str = "ffmpeg", ffprobe_bin: str = "ffprobe"):
        self.ffmpeg_bin = ffmpeg_bin
        self.ffprobe_bin = ffprobe_bin

    @staticmethod
    def _creation_flags() -> int:
        return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

    def detect_encoders(self) -> Tuple[bool, set]:
        try:
            res = subprocess.run(
                [self.ffmpeg_bin, "-hide_banner", "-encoders"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                creationflags=self._creation_flags(),
            )
            encoders = set()
            for line in res.stdout.splitlines():
                parts = line.strip().split()
                if len(parts) >= 2 and parts[0].startswith("V"):
                    encoders.add(parts[1])
            return True, encoders
        except (OSError, subprocess.SubprocessError):
            return False, set()

    def probe_media(self, input_path: Path, file_size_bytes: int) -> MediaProbeInfo:
        try:
            res = subprocess.run(
                [
                    self.ffprobe_bin,
                    "-v",
                    "error",
                    "-select_streams",
                    "v:0",
                    "-show_entries",
                    "stream=codec_name,width,height,r_frame_rate,bit_rate:format=duration,bit_rate",
                    "-of",
                    "json",
                    str(input_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=True,
                creationflags=self._creation_flags(),
            )
            data = json.loads(res.stdout)
            streams = data.get("streams", [])
            fmt = data.get("format", {})
            stream = streams[0] if streams else {}

            duration = float(fmt.get("duration") or 0.0)
            codec = str(stream.get("codec_name") or "unknown")
            width = int(stream.get("width") or 0)
            height = int(stream.get("height") or 0)

            fps = 0.0
            fps_raw = str(stream.get("r_frame_rate") or "0/1")
            if "/" in fps_raw:
                num, den = fps_raw.split("/", 1)
                if float(den) > 0:
                    fps = float(num) / float(den)
            else:
                fps = float(fps_raw)

            raw_br = stream.get("bit_rate") or fmt.get("bit_rate")
            if raw_br:
                bitrate_kbps = float(raw_br) / 1000.0
            elif duration > 0:
                bitrate_kbps = (file_size_bytes * 8.0) / duration / 1000.0
            else:
                bitrate_kbps = 0.0

            bpp = 0.0
            if width > 0 and height > 0 and fps > 0 and bitrate_kbps > 0:
                bpp = (bitrate_kbps * 1000.0) / (width * height * fps)

            grade = self._classify_compression_grade(codec, bpp)
            return MediaProbeInfo(
                duration_sec=duration,
                video_codec=codec,
                width=width,
                height=height,
                fps=fps,
                bitrate_kbps=bitrate_kbps,
                bpp=bpp,
                compression_grade=grade,
            )
        except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError):
            return MediaProbeInfo()

    @staticmethod
    def _classify_compression_grade(codec: str, bpp: float) -> str:
        c = codec.lower()
        if c in {"rawvideo", "prores", "dnxhd", "ffv1", "huffyuv", "utvideo"} or bpp >= 0.35:
            return "비압축/초고용량 (대폭 절감 가능)"
        if c in {"mpeg4", "msmpeg4v3", "msmpeg4v2", "mjpeg", "wmv2", "wmv3", "mpeg2video"} or bpp >= 0.16:
            return "저압축/구형코덱 (50~80% 절감 기대)"
        if bpp >= 0.08:
            return "표준 압축 (30~60% 절감 기대)"
        if bpp > 0:
            return "이미 고압축 상태 (절감폭 작음)"
        return "분석 정보 없음"

    def build_command(self, input_path: Path, output_path: Path, settings: CompressionSettings) -> List[str]:
        spec = CodecRegistry.CODEC_SPECS.get(
            settings.codec_label,
            CodecRegistry.CODEC_SPECS["H.265 / HEVC (CPU - 최고 압축률)"],
        )
        encoder = str(spec["encoder"])
        quality_flag = str(spec["quality_flag"])
        is_gpu = bool(spec["is_gpu"])
        extra_args = list(spec["extra_args"])  # type: ignore

        cpu_preset, nvenc_preset = CodecRegistry.PRESET_MAP.get(settings.preset_label, ("slow", "p6"))

        cmd = [
            self.ffmpeg_bin,
            "-y",
            "-i",
            str(input_path),
            "-c:v",
            encoder,
            quality_flag,
            str(settings.quality_value),
        ]

        if encoder in {"hevc_nvenc", "h264_nvenc"}:
            cmd.extend(["-preset", nvenc_preset])
        elif not is_gpu:
            cmd.extend(["-preset", cpu_preset])

        cmd.extend(extra_args)

        scale_filter = CodecRegistry.RESOLUTION_MAP.get(settings.resolution)
        if scale_filter:
            cmd.extend(["-vf", scale_filter])

        if settings.fps != "원본 유지":
            fps_val = settings.fps.replace("fps", "").strip()
            cmd.extend(["-r", fps_val])

        if settings.audio_bitrate == "음소거 (오디오 제거)":
            cmd.append("-an")
        else:
            cmd.extend(["-c:a", "aac", "-b:a", settings.audio_bitrate])

        if settings.output_ext == ".mp4":
            cmd.extend(["-movflags", "+faststart"])

        cmd.append(str(output_path))
        return cmd

    def compress_with_progress(
        self,
        input_path: Path,
        output_path: Path,
        settings: CompressionSettings,
        total_duration: float,
        cancel_event: threading.Event,
        on_process_started: Callable[[subprocess.Popen], None],
        on_progress: Callable[[float], None],
    ) -> Tuple[bool, str]:
        if cancel_event.is_set():
            return False, "사용자 취소"

        cmd = self.build_command(input_path, output_path, settings)

        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=self._creation_flags(),
            )
            on_process_started(proc)

            stderr_tail: List[str] = []
            if proc.stderr is not None:
                for line in proc.stderr:
                    if cancel_event.is_set():
                        proc.terminate()
                        break
                    stderr_tail.append(line.strip())
                    if len(stderr_tail) > 8:
                        stderr_tail.pop(0)

                    if total_duration > 0:
                        match = self.TIME_PATTERN.search(line)
                        if match:
                            h, m, s = map(float, match.groups())
                            cur_sec = h * 3600 + m * 60 + s
                            pct = min(99.5, max(0.0, (cur_sec / total_duration) * 100.0))
                            on_progress(pct)

            proc.wait()

            if cancel_event.is_set():
                if output_path.exists():
                    output_path.unlink(missing_ok=True)
                return False, "작업 중단됨"

            if proc.returncode == 0 and output_path.exists():
                on_progress(100.0)
                return True, "완료"

            return False, f"FFmpeg 오류 (코드 {proc.returncode}): {' | '.join(stderr_tail[-3:])}"
        except OSError as exc:
            return False, f"실행 오류: {exc}"


class DragDropParser:
    """TkinterDnD 드롭 문자열을 지원하는 모든 동영상 Path 목록으로 변환 (SRP)"""

    @staticmethod
    def parse_drop_data(raw_data: str, root: tk.Misc) -> List[Path]:
        try:
            items = root.tk.splitlist(raw_data)
        except tk.TclError:
            items = raw_data.split()

        collected: List[Path] = []
        for item in items:
            p = Path(item.strip("{}"))
            if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS:
                collected.append(p)
            elif p.is_dir():
                for child in sorted(p.rglob("*")):
                    if child.is_file() and child.suffix.lower() in SUPPORTED_EXTS:
                        collected.append(child)
        return collected


class VideoBatchCompressorApp:
    """MOV/AVI/MKV/MP4 등 다중 포맷 압축률 분리 탭 정렬, 원본 삭제 체크, 전체/선택 실행 지원 GUI"""

    COLUMN_LABELS: Dict[str, str] = {
        "orig_name": "원본 파일명",
        "out_name": "출력 파일명 (더블클릭 편집)",
        "current_info": "현재 압축 상태 (코덱 · 비트레이트 · 등급)",
        "orig_size": "원본 용량",
        "comp_size": "예상 / 실제 용량",
        "compression_ratio": "압축률 (절감 %)",
        "progress": "진행률",
        "status": "상태",
    }

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("동영상 일괄 최대 압축 & 압축률 분석기 (MOV · AVI · MKV · MP4)")
        self.root.geometry("1280x820")
        self.root.minsize(1040, 700)

        self.config_repo = ConfigRepository(Path(CONFIG_FILE))
        self.audit_logger = CompressionAuditLogger(Path(LOG_HISTORY_FILE))
        self.settings = self.config_repo.load()
        self.ffmpeg = FFmpegService()

        self.ffmpeg_ok, self.supported_encoders = self.ffmpeg.detect_encoders()
        self.available_codecs = CodecRegistry.get_available_labels(self.supported_encoders)

        self.tasks: List[VideoTaskItem] = []
        self.is_running = False
        self.cancel_event = threading.Event()
        self.current_process: Optional[subprocess.Popen] = None

        self.current_sort_key: Optional[str] = None
        self.current_sort_reverse: bool = False

        self._init_variables()
        self._build_ui()
        self._register_dnd()
        self._report_startup_environment()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _init_variables(self) -> None:
        default_codec = (
            self.settings.codec_label
            if self.settings.codec_label in self.available_codecs
            else self.available_codecs[0]
        )
        self.var_codec = tk.StringVar(value=default_codec)
        self.var_quality = tk.IntVar(value=self.settings.quality_value)
        self.var_preset = tk.StringVar(value=self.settings.preset_label)
        self.var_resolution = tk.StringVar(value=self.settings.resolution)
        self.var_fps = tk.StringVar(value=self.settings.fps)
        self.var_audio = tk.StringVar(value=self.settings.audio_bitrate)
        self.var_ext = tk.StringVar(value=self.settings.output_ext)
        self.var_delete_source = tk.BooleanVar(value=self.settings.delete_source_after_compress)

        self.var_rename_mode = tk.StringVar(value=self.settings.rename_mode)
        self.var_prefix_base = tk.StringVar(value=self.settings.prefix_or_base)
        self.var_suffix = tk.StringVar(value=self.settings.suffix)
        self.var_start_idx = tk.IntVar(value=self.settings.start_index)
        self.var_output_dir = tk.StringVar(value=self.settings.output_dir)

        self.var_sort_by = tk.StringVar(value="압축률 (절감 %)")
        self.var_sort_order = tk.StringVar(value="내림차순 (▼)")

    def _build_ui(self) -> None:
        main_frame = ttk.Frame(self.root, padding=12)
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 1. 상단 파일 제어 및 정렬 툴바
        top_bar = ttk.Frame(main_frame)
        top_bar.pack(fill=tk.X, pady=(0, 8))

        ttk.Button(top_bar, text="+ 동영상 추가", command=self._add_files).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(top_bar, text="+ 폴더 일괄 추가", command=self._add_folder).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(top_bar, text="선택 삭제", command=self._remove_selected).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(top_bar, text="목록 비우기", command=self._clear_all).pack(side=tk.LEFT, padx=(0, 5))
        ttk.Button(top_bar, text="저장 폴더 열기", command=self._open_output_folder).pack(side=tk.LEFT, padx=(0, 10))

        ttk.Separator(top_bar, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=(0, 8))
        ttk.Label(top_bar, text="정렬:").pack(side=tk.LEFT, padx=(0, 4))
        sort_cb = ttk.Combobox(
            top_bar,
            textvariable=self.var_sort_by,
            values=list(TaskSorter.SORT_KEYS.keys()),
            state="readonly",
            width=18,
        )
        sort_cb.pack(side=tk.LEFT, padx=(0, 4))
        sort_cb.bind("<<ComboboxSelected>>", lambda _: self._apply_toolbar_sort())

        order_cb = ttk.Combobox(
            top_bar,
            textvariable=self.var_sort_order,
            values=["오름차순 (▲)", "내림차순 (▼)"],
            state="readonly",
            width=12,
        )
        order_cb.pack(side=tk.LEFT, padx=(0, 4))
        order_cb.bind("<<ComboboxSelected>>", lambda _: self._apply_toolbar_sort())

        ttk.Button(top_bar, text="정렬 실행", command=self._apply_toolbar_sort).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(
            top_bar,
            text="압축률 높은순(▼)",
            command=self._sort_by_compression_ratio_desc,
        ).pack(side=tk.LEFT)

        dnd_hint = "드래그앤드롭 · 헤더클릭 정렬" if HAS_DND else "표 헤더클릭 정렬 · 파일명 더블클릭"
        ttk.Label(top_bar, text=dnd_hint, foreground="#555555").pack(side=tk.RIGHT)

        # 2. 파일 목록 테이블
        tree_frame = ttk.Frame(main_frame)
        tree_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        columns = (
            "orig_name",
            "out_name",
            "current_info",
            "orig_size",
            "comp_size",
            "compression_ratio",
            "progress",
            "status",
        )
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="headings", height=10)

        for col_id in columns:
            self.tree.heading(
                col_id,
                text=self.COLUMN_LABELS[col_id],
                command=lambda c=col_id: self._on_heading_click(c),
            )

        self.tree.column("orig_name", width=185, anchor=tk.W)
        self.tree.column("out_name", width=195, anchor=tk.W)
        self.tree.column("current_info", width=285, anchor=tk.W)
        self.tree.column("orig_size", width=85, anchor=tk.E)
        self.tree.column("comp_size", width=120, anchor=tk.E)
        self.tree.column("compression_ratio", width=120, anchor=tk.E)
        self.tree.column("progress", width=65, anchor=tk.CENTER)
        self.tree.column("status", width=100, anchor=tk.CENTER)

        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<Double-1>", self._on_tree_double_click)
        self.tree.bind("<Delete>", lambda _: self._remove_selected())
        self.tree.bind("<Control-a>", self._select_all_rows)
        self.tree.bind("<Control-A>", self._select_all_rows)

        # 3. 일괄 파일명 변경 규칙 패널
        rename_group = ttk.LabelFrame(main_frame, text="일괄 파일명 변경 규칙", padding=10)
        rename_group.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(rename_group, text="규칙:").grid(row=0, column=0, sticky=tk.W, padx=(0, 4))
        mode_cb = ttk.Combobox(
            rename_group,
            textvariable=self.var_rename_mode,
            values=["원본 파일명 유지", "접두사/접미사 추가", "기본 이름 + 일련번호"],
            state="readonly",
            width=20,
        )
        mode_cb.grid(row=0, column=1, padx=(0, 10))
        mode_cb.bind("<<ComboboxSelected>>", lambda _: self._update_rename_inputs_state())

        self.lbl_prefix = ttk.Label(rename_group, text="접두사/기본명:")
        self.lbl_prefix.grid(row=0, column=2, sticky=tk.W, padx=(0, 4))
        self.ent_prefix = ttk.Entry(rename_group, textvariable=self.var_prefix_base, width=18)
        self.ent_prefix.grid(row=0, column=3, padx=(0, 10))

        ttk.Label(rename_group, text="접미사:").grid(row=0, column=4, sticky=tk.W, padx=(0, 4))
        self.ent_suffix = ttk.Entry(rename_group, textvariable=self.var_suffix, width=14)
        self.ent_suffix.grid(row=0, column=5, padx=(0, 10))

        ttk.Label(rename_group, text="시작 번호:").grid(row=0, column=6, sticky=tk.W, padx=(0, 4))
        self.spn_start = ttk.Spinbox(rename_group, from_=0, to=9999, textvariable=self.var_start_idx, width=6)
        self.spn_start.grid(row=0, column=7, padx=(0, 10))

        ttk.Button(rename_group, text="목록에 규칙 일괄 적용", command=self._apply_batch_rename).grid(
            row=0, column=8, padx=(4, 0)
        )
        self._update_rename_inputs_state()

        # 4. 최대 압축 및 GPU 가속 인코딩 옵션 패널
        opt_group = ttk.LabelFrame(
            main_frame,
            text="압축률 조절 & GPU 가속 설정 (설정 변경 시 '예상 / 실제 용량' 및 '압축률 (절감 %)' 탭이 즉시 갱신됩니다)",
            padding=10,
        )
        opt_group.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(opt_group, text="코덱/가속:").grid(row=0, column=0, sticky=tk.W, padx=(0, 4), pady=3)
        codec_cb = ttk.Combobox(
            opt_group,
            textvariable=self.var_codec,
            values=self.available_codecs,
            state="readonly",
            width=30,
        )
        codec_cb.grid(row=0, column=1, padx=(0, 12), pady=3)
        codec_cb.bind("<<ComboboxSelected>>", lambda _: self._on_settings_changed())

        ttk.Label(opt_group, text="CRF/CQ (높을수록 저용량):").grid(row=0, column=2, sticky=tk.W, padx=(0, 4), pady=3)
        crf_spn = ttk.Spinbox(
            opt_group,
            from_=16,
            to=42,
            textvariable=self.var_quality,
            width=6,
            command=self._on_settings_changed,
        )
        crf_spn.grid(row=0, column=3, padx=(0, 12), pady=3)
        crf_spn.bind("<KeyRelease>", lambda _: self._on_settings_changed())

        ttk.Label(opt_group, text="인코딩 프리셋:").grid(row=0, column=4, sticky=tk.W, padx=(0, 4), pady=3)
        ttk.Combobox(
            opt_group,
            textvariable=self.var_preset,
            values=list(CodecRegistry.PRESET_MAP.keys()),
            state="readonly",
            width=18,
        ).grid(row=0, column=5, padx=(0, 12), pady=3)

        ttk.Label(opt_group, text="확장자:").grid(row=0, column=6, sticky=tk.W, padx=(0, 4), pady=3)
        ext_cb = ttk.Combobox(
            opt_group,
            textvariable=self.var_ext,
            values=[".mp4", ".mov", ".mkv"],
            state="readonly",
            width=7,
        )
        ext_cb.grid(row=0, column=7, pady=3)
        ext_cb.bind("<<ComboboxSelected>>", lambda _: self._on_settings_changed())

        ttk.Label(opt_group, text="해상도 축소:").grid(row=1, column=0, sticky=tk.W, padx=(0, 4), pady=3)
        res_cb = ttk.Combobox(
            opt_group,
            textvariable=self.var_resolution,
            values=list(CodecRegistry.RESOLUTION_MAP.keys()),
            state="readonly",
            width=15,
        )
        res_cb.grid(row=1, column=1, sticky=tk.W, padx=(0, 12), pady=3)
        res_cb.bind("<<ComboboxSelected>>", lambda _: self._on_settings_changed())

        ttk.Label(opt_group, text="프레임(FPS):").grid(row=1, column=2, sticky=tk.W, padx=(0, 4), pady=3)
        fps_cb = ttk.Combobox(
            opt_group,
            textvariable=self.var_fps,
            values=["원본 유지", "30fps", "24fps"],
            state="readonly",
            width=10,
        )
        fps_cb.grid(row=1, column=3, padx=(0, 12), pady=3)
        fps_cb.bind("<<ComboboxSelected>>", lambda _: self._on_settings_changed())

        ttk.Label(opt_group, text="오디오 비트레이트:").grid(row=1, column=4, sticky=tk.W, padx=(0, 4), pady=3)
        aud_cb = ttk.Combobox(
            opt_group,
            textvariable=self.var_audio,
            values=["128k", "96k", "64k", "음소거 (오디오 제거)"],
            state="readonly",
            width=18,
        )
        aud_cb.grid(row=1, column=5, columnspan=3, sticky=tk.W, pady=3)
        aud_cb.bind("<<ComboboxSelected>>", lambda _: self._on_settings_changed())

        guide_text = (
            "💡 다중 선택 실행: 표에서 Ctrl/Shift+클릭으로 원하는 항목만 선택한 뒤 '▶ 선택 항목 압축'을 누르세요.  "
            "CRF/CQ +6마다 용량 약 절반 감소 · 구형 AVI/MOV는 H.265 또는 AV1 선택 시 대폭 절감"
        )
        ttk.Label(opt_group, text=guide_text, foreground="#1f4e78").grid(
            row=2, column=0, columnspan=8, sticky=tk.W, pady=(6, 0)
        )

        # 5. 저장 경로 설정
        dir_frame = ttk.Frame(main_frame)
        dir_frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(dir_frame, text="저장 폴더 (비워두면 원본 폴더에 저장):").pack(side=tk.LEFT, padx=(0, 6))
        ttk.Entry(dir_frame, textvariable=self.var_output_dir).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(dir_frame, text="폴더 선택", command=self._choose_output_dir).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(dir_frame, text="초기화", command=lambda: self.var_output_dir.set("")).pack(side=tk.LEFT)

        # 6. 원본 파일 삭제 체크버튼 + 진행 상태 + 전체/선택 실행 버튼
        action_frame = ttk.Frame(main_frame)
        action_frame.pack(fill=tk.X, pady=(0, 6))

        self.chk_delete_source = ttk.Checkbutton(
            action_frame,
            text="압축 완료 후 원본 파일 삭제",
            variable=self.var_delete_source,
        )
        self.chk_delete_source.pack(side=tk.LEFT, padx=(0, 10))

        self.progress = ttk.Progressbar(action_frame, mode="determinate")
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))

        self.btn_start_selected = ttk.Button(
            action_frame,
            text="▶ 선택 항목 압축",
            command=self._start_selected_compression,
        )
        self.btn_start_selected.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_start = ttk.Button(
            action_frame,
            text="▶ 전체 일괄 압축",
            command=self._start_all_compression,
        )
        self.btn_start.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_stop = ttk.Button(action_frame, text="■ 중단", command=self._stop_compression, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT)

        # 7. 하단 로그 창
        self.log_text = tk.Text(
            main_frame, height=7, state=tk.DISABLED, bg="#1e1e1e", fg="#d4d4d4", font=("Consolas", 9)
        )
        self.log_text.pack(fill=tk.X)

    def _select_all_rows(self, _event: tk.Event) -> str:
        children = self.tree.get_children()
        if children:
            self.tree.selection_set(children)
        return "break"

    def _on_settings_changed(self) -> None:
        if self.current_sort_key in {"compression_ratio", "comp_size", "out_name"} and self.tasks:
            settings = self._collect_settings()
            self.tasks = TaskSorter.sort_tasks(
                self.tasks, self.current_sort_key, self.current_sort_reverse, settings
            )
        self._refresh_tree()

    def _sort_by_compression_ratio_desc(self) -> None:
        if self.is_running or not self.tasks:
            return
        self.var_sort_by.set("압축률 (절감 %)")
        self.var_sort_order.set("내림차순 (▼)")
        self.current_sort_key = "compression_ratio"
        self.current_sort_reverse = True
        self._execute_sort("compression_ratio", True)

    def _on_heading_click(self, col_id: str) -> None:
        if self.is_running or not self.tasks:
            return
        if self.current_sort_key == col_id:
            self.current_sort_reverse = not self.current_sort_reverse
        else:
            self.current_sort_key = col_id
            self.current_sort_reverse = col_id in {"compression_ratio", "orig_size", "comp_size", "progress"}

        self._execute_sort(col_id, self.current_sort_reverse)

    def _apply_toolbar_sort(self) -> None:
        if self.is_running or not self.tasks:
            return
        label = self.var_sort_by.get()
        key_id = TaskSorter.SORT_KEYS.get(label, "compression_ratio")
        reverse = "내림차순" in self.var_sort_order.get()
        self.current_sort_key = key_id
        self.current_sort_reverse = reverse
        self._execute_sort(key_id, reverse)

    def _execute_sort(self, key_id: str, reverse: bool) -> None:
        settings = self._collect_settings()
        self.tasks = TaskSorter.sort_tasks(self.tasks, key_id, reverse, settings)
        self._update_heading_indicators()
        self._refresh_tree()
        display_name = self.COLUMN_LABELS.get(key_id, key_id)
        arrow = "내림차순(▼)" if reverse else "오름차순(▲)"
        self._log(f"목록 정렬 완료: [{display_name}] 기준 {arrow}")

    def _update_heading_indicators(self) -> None:
        for col_id, base_label in self.COLUMN_LABELS.items():
            if col_id == self.current_sort_key:
                arrow = " ▼" if self.current_sort_reverse else " ▲"
                self.tree.heading(col_id, text=f"{base_label}{arrow}")
            else:
                self.tree.heading(col_id, text=base_label)

    def _register_dnd(self) -> None:
        if not HAS_DND or DND_FILES is None:
            return
        try:
            self.root.drop_target_register(DND_FILES)  # type: ignore[attr-defined]
            self.root.dnd_bind("<<Drop>>", self._on_drop_files)  # type: ignore[attr-defined]
        except Exception:
            pass

    def _on_drop_files(self, event: tk.Event) -> None:
        if self.is_running:
            return
        raw_data = getattr(event, "data", "")
        if not raw_data:
            return
        paths = DragDropParser.parse_drop_data(raw_data, self.root)
        if paths:
            self._append_paths(paths)
        else:
            self._log("[알림] 드롭된 항목에서 지원되는 동영상(MOV, AVI, MKV, MP4 등)을 찾지 못했습니다.")

    def _report_startup_environment(self) -> None:
        if not self.ffmpeg_ok:
            self._log("[경고] 시스템 PATH에서 'ffmpeg'를 찾을 수 없습니다. FFmpeg를 먼저 설치해 주세요.")
            messagebox.showwarning(
                "FFmpeg 미설치",
                "시스템 환경 변수(PATH)에서 FFmpeg를 찾을 수 없습니다.\nFFmpeg를 설치한 뒤 실행해 주세요.",
            )
            return

        gpu_list = [
            enc
            for enc in ("hevc_nvenc", "h264_nvenc", "hevc_qsv", "hevc_amf")
            if enc in self.supported_encoders
        ]
        gpu_msg = ", ".join(gpu_list) if gpu_list else "없음 (CPU 인코딩 사용)"
        dnd_msg = "활성화됨" if HAS_DND else "비활성 (pip install tkinterdnd2 시 활성)"
        self._log(f"환경 준비 완료 | 지원 포맷: MOV·AVI·MKV·MP4·WMV 등 | GPU: {gpu_msg} | 드래그앤드롭: {dnd_msg}")

    def _log(self, message: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"{message}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _collect_settings(self) -> CompressionSettings:
        try:
            q_val = int(self.var_quality.get())
        except (tk.TclError, ValueError):
            q_val = 28

        try:
            s_idx = int(self.var_start_idx.get())
        except (tk.TclError, ValueError):
            s_idx = 1

        return CompressionSettings(
            codec_label=self.var_codec.get(),
            quality_value=q_val,
            preset_label=self.var_preset.get(),
            resolution=self.var_resolution.get(),
            fps=self.var_fps.get(),
            audio_bitrate=self.var_audio.get(),
            output_ext=self.var_ext.get(),
            delete_source_after_compress=bool(self.var_delete_source.get()),
            rename_mode=self.var_rename_mode.get(),
            prefix_or_base=self.var_prefix_base.get(),
            suffix=self.var_suffix.get(),
            start_index=s_idx,
            output_dir=self.var_output_dir.get().strip(),
        )

    def _update_rename_inputs_state(self) -> None:
        mode = self.var_rename_mode.get()
        if mode == "원본 파일명 유지":
            self.ent_prefix.configure(state=tk.DISABLED)
            self.ent_suffix.configure(state=tk.DISABLED)
            self.spn_start.configure(state=tk.DISABLED)
        elif mode == "접두사/접미사 추가":
            self.lbl_prefix.configure(text="접두사:")
            self.ent_prefix.configure(state=tk.NORMAL)
            self.ent_suffix.configure(state=tk.NORMAL)
            self.spn_start.configure(state=tk.DISABLED)
        else:
            self.lbl_prefix.configure(text="기본 이름:")
            self.ent_prefix.configure(state=tk.NORMAL)
            self.ent_suffix.configure(state=tk.NORMAL)
            self.spn_start.configure(state=tk.NORMAL)

    def _add_files(self) -> None:
        ext_pattern = " ".join(f"*{ext}" for ext in sorted(SUPPORTED_EXTS))
        paths = filedialog.askopenfilenames(
            title="압축할 동영상 파일 선택 (MOV, AVI, MKV, MP4 등)",
            filetypes=[
                ("지원 동영상 전체", ext_pattern),
                ("AVI / MOV 파일", "*.avi *.AVI *.mov *.MOV"),
                ("MP4 / MKV 파일", "*.mp4 *.MP4 *.mkv *.MKV"),
                ("모든 파일", "*.*"),
            ],
        )
        if paths:
            self._append_paths([Path(p) for p in paths])

    def _add_folder(self) -> None:
        folder = filedialog.askdirectory(title="동영상 파일이 있는 폴더 선택")
        if not folder:
            return
        found = sorted(
            p for p in Path(folder).iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS
        )
        if not found:
            messagebox.showinfo("알림", "선택한 폴더에 지원되는 동영상 파일(MOV, AVI, MKV, MP4 등)이 없습니다.")
            return
        self._append_paths(found)

    def _append_paths(self, paths: List[Path]) -> None:
        existing = {t.source_path.resolve() for t in self.tasks}
        settings = self._collect_settings()
        added_count = 0

        for p in paths:
            resolved = p.resolve()
            if not resolved.is_file() or resolved in existing:
                continue
            if resolved.suffix.lower() not in SUPPORTED_EXTS:
                continue

            size_bytes = resolved.stat().st_size
            size_mb = size_bytes / (1024 * 1024)
            idx = len(self.tasks)
            stem = FilenameResolver.generate_stem(resolved.stem, idx, settings)
            media_info = self.ffmpeg.probe_media(resolved, size_bytes) if self.ffmpeg_ok else MediaProbeInfo()

            self.tasks.append(
                VideoTaskItem(
                    source_path=resolved,
                    output_stem=stem,
                    media_info=media_info,
                    orig_size_mb=size_mb,
                )
            )
            existing.add(resolved)
            added_count += 1

        if self.current_sort_key and added_count > 0:
            self.tasks = TaskSorter.sort_tasks(
                self.tasks, self.current_sort_key, self.current_sort_reverse, settings
            )

        self._refresh_tree()
        if added_count:
            self._log(f"{added_count}개 파일 추가 및 현재 압축 상태 분석 완료 (총 {len(self.tasks)}개)")

    def _remove_selected(self) -> None:
        if self.is_running:
            return
        selected = self.tree.selection()
        if not selected:
            return
        indices = sorted([int(item_id) for item_id in selected], reverse=True)
        for idx in indices:
            if 0 <= idx < len(self.tasks):
                self.tasks.pop(idx)
        self._refresh_tree()

    def _clear_all(self) -> None:
        if self.is_running:
            return
        self.tasks.clear()
        self._refresh_tree()

    def _apply_batch_rename(self) -> None:
        if self.is_running or not self.tasks:
            return
        settings = self._collect_settings()
        for idx, task in enumerate(self.tasks):
            task.output_stem = FilenameResolver.generate_stem(task.source_path.stem, idx, settings)
        self._refresh_tree()
        self._log("현재 목록 순서대로 일괄 파일명 변경 규칙을 적용했습니다.")

    def _on_tree_double_click(self, event: tk.Event) -> None:
        if self.is_running:
            return
        region = self.tree.identify("region", event.x, event.y)
        if region == "heading":
            return
        row_id = self.tree.identify_row(event.y)
        if not row_id:
            return
        idx = int(row_id)
        task = self.tasks[idx]
        new_stem = simpledialog.askstring(
            "출력 파일명 변경",
            f"원본: {task.source_path.name}\n새 출력 파일명을 입력하세요 (확장자 제외):",
            initialvalue=task.output_stem,
            parent=self.root,
        )
        if new_stem is not None and new_stem.strip():
            task.output_stem = FilenameResolver.sanitize_stem(new_stem)
            self._refresh_tree()

    def _choose_output_dir(self) -> None:
        folder = filedialog.askdirectory(title="압축 파일 저장 폴더 선택")
        if folder:
            self.var_output_dir.set(folder)

    def _open_output_folder(self) -> None:
        custom_dir = self.var_output_dir.get().strip()
        if custom_dir and Path(custom_dir).exists():
            target = Path(custom_dir)
        elif self.tasks:
            target = self.tasks[0].source_path.parent
        else:
            target = Path.cwd()

        try:
            if os.name == "nt":
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.run(["open", str(target)], check=False)
            else:
                subprocess.run(["xdg-open", str(target)], check=False)
        except OSError as exc:
            messagebox.showerror("오류", f"폴더를 열 수 없습니다: {exc}")

    @staticmethod
    def _format_current_info(info: MediaProbeInfo) -> str:
        if info.duration_sec <= 0 and info.video_codec == "unknown":
            return "분석 불가"
        res_part = f"{info.height}p" if info.height > 0 else "?"
        br_part = f"{info.bitrate_kbps:.0f}kbps" if info.bitrate_kbps > 0 else "?kbps"
        return f"{info.video_codec} · {res_part} · {br_part} | {info.compression_grade}"

    def _refresh_tree(self) -> None:
        selected_ids = set(self.tree.selection())
        self.tree.delete(*self.tree.get_children())
        settings = self._collect_settings()
        ext = settings.output_ext

        for idx, task in enumerate(self.tasks):
            size_mb, ratio_pct, is_actual = CompressionEstimator.get_effective_metrics(task, settings)
            if size_mb > 0:
                prefix_tag = "[실제]" if is_actual else "[예상]"
                tilde = "" if is_actual else "~"
                size_str = f"{prefix_tag} {tilde}{size_mb:.1f} MB"
                sign = "-" if ratio_pct >= 0 else "+"
                ratio_str = f"{prefix_tag} {sign}{abs(ratio_pct):.1f}%"
            else:
                size_str = "-"
                ratio_str = "-"

            iid = str(idx)
            self.tree.insert(
                "",
                tk.END,
                iid=iid,
                values=(
                    task.source_path.name,
                    f"{task.output_stem}{ext}",
                    self._format_current_info(task.media_info),
                    f"{task.orig_size_mb:.1f} MB",
                    size_str,
                    ratio_str,
                    f"{task.progress_pct:.0f}%",
                    task.status,
                ),
            )
            if iid in selected_ids:
                self.tree.selection_add(iid)

    def _update_row_progress(self, idx: int, pct: float) -> None:
        if 0 <= idx < len(self.tasks):
            self.tasks[idx].progress_pct = pct
            item_id = str(idx)
            if self.tree.exists(item_id):
                self.tree.set(item_id, "progress", f"{pct:.0f}%")

    def _start_selected_compression(self) -> None:
        if self.is_running:
            return
        if not self.tasks:
            messagebox.showinfo("알림", "먼저 압축할 동영상 파일을 추가해 주세요.")
            return
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("알림", "압축할 항목을 목록에서 선택해 주세요.\n(Ctrl 또는 Shift 클릭으로 다중 선택 가능)")
            return
        target_indices = sorted(int(item_id) for item_id in selected if 0 <= int(item_id) < len(self.tasks))
        self._launch_compression(target_indices, mode_label="선택 항목 압축")

    def _start_all_compression(self) -> None:
        if self.is_running:
            return
        if not self.tasks:
            messagebox.showinfo("알림", "먼저 압축할 동영상 파일을 추가해 주세요.")
            return
        target_indices = list(range(len(self.tasks)))
        self._launch_compression(target_indices, mode_label="전체 일괄 압축")

    def _launch_compression(self, target_indices: List[int], mode_label: str) -> None:
        if not target_indices:
            return
        if not self.ffmpeg_ok:
            messagebox.showerror("오류", "FFmpeg가 설치되어 있지 않아 인코딩을 시작할 수 없습니다.")
            return

        settings = self._collect_settings()
        if settings.delete_source_after_compress:
            confirmed = messagebox.askyesno(
                "원본 파일 삭제 확인",
                f"[{mode_label} - {len(target_indices)}개 파일]\n"
                "'압축 완료 후 원본 파일 삭제' 옵션이 켜져 있습니다.\n"
                "각 파일이 정상 압축된 뒤 원본 파일이 영구 삭제됩니다. 계속할까요?",
            )
            if not confirmed:
                return

        self.config_repo.save(settings)

        self.is_running = True
        self.cancel_event.clear()
        self.btn_start.configure(state=tk.DISABLED)
        self.btn_start_selected.configure(state=tk.DISABLED)
        self.btn_stop.configure(state=tk.NORMAL)
        self.chk_delete_source.configure(state=tk.DISABLED)
        self.progress.configure(maximum=len(target_indices), value=0)

        target_set = set(target_indices)
        for idx, task in enumerate(self.tasks):
            if idx in target_set:
                task.status = "대기 중"
                task.progress_pct = 0.0
                task.comp_size_mb = 0.0
                task.elapsed_sec = 0.0
        self._refresh_tree()

        self._log(f"=== {mode_label} 시작 (대상: {len(target_indices)}개 / 전체 목록: {len(self.tasks)}개) ===")
        thread = threading.Thread(
            target=self._worker_loop,
            args=(settings, target_indices, mode_label),
            daemon=True,
        )
        thread.start()

    def _stop_compression(self) -> None:
        if not self.is_running:
            return
        self.cancel_event.set()
        if self.current_process and self.current_process.poll() is None:
            self.current_process.terminate()
        self._log("중단 요청됨: 현재 작업을 종료합니다...")

    def _try_delete_source_safely(self, source_path: Path, output_path: Path) -> Tuple[bool, str]:
        try:
            src_resolved = source_path.resolve()
            out_resolved = output_path.resolve()
            if src_resolved == out_resolved:
                return False, "원본과 출력 경로가 동일하여 삭제를 건너뜀"
            if not out_resolved.exists() or out_resolved.stat().st_size <= 0:
                return False, "출력 파일 검증 실패로 원본 삭제를 건너뜀"
            if src_resolved.exists():
                src_resolved.unlink()
                return True, "원본 파일 삭제 완료"
            return False, "원본 파일이 이미 존재하지 않음"
        except OSError as exc:
            return False, f"원본 삭제 실패: {exc}"

    def _worker_loop(
        self, settings: CompressionSettings, target_indices: List[int], mode_label: str
    ) -> None:
        success_count = 0
        deleted_count = 0
        total_orig_mb = 0.0
        total_comp_mb = 0.0
        batch_start = time.perf_counter()
        total_targets = len(target_indices)

        for step, idx in enumerate(target_indices):
            task = self.tasks[idx]
            if self.cancel_event.is_set():
                task.status = "취소됨"
                self.root.after(0, self._refresh_tree)
                continue

            task.status = "압축 중..."
            self.root.after(0, self._refresh_tree)

            target_dir = Path(settings.output_dir) if settings.output_dir else task.source_path.parent
            target_dir.mkdir(parents=True, exist_ok=True)
            out_path = FilenameResolver.resolve_unique_path(target_dir, task.output_stem, settings.output_ext)

            self.root.after(
                0,
                self._log,
                f"[{step + 1}/{total_targets}] 시작 ({settings.codec_label}): {task.source_path.name} -> {out_path.name}",
            )

            t0 = time.perf_counter()
            ok, msg = self.ffmpeg.compress_with_progress(
                input_path=task.source_path,
                output_path=out_path,
                settings=settings,
                total_duration=task.media_info.duration_sec,
                cancel_event=self.cancel_event,
                on_process_started=lambda p: setattr(self, "current_process", p),
                on_progress=lambda pct, i=idx: self.root.after(0, self._update_row_progress, i, pct),
            )
            task.elapsed_sec = time.perf_counter() - t0

            if ok:
                task.comp_size_mb = out_path.stat().st_size / (1024 * 1024)
                success_count += 1
                total_orig_mb += task.orig_size_mb
                total_comp_mb += task.comp_size_mb

                source_deleted = False
                delete_note = ""
                if settings.delete_source_after_compress:
                    source_deleted, delete_note = self._try_delete_source_safely(task.source_path, out_path)
                    if source_deleted:
                        deleted_count += 1

                task.status = "완료 (원본삭제)" if source_deleted else "완료"
                self.audit_logger.record(task, out_path, settings, source_deleted)

                log_msg = f"  └ 완료 ({task.elapsed_sec:.1f}초): {task.orig_size_mb:.1f}MB → {task.comp_size_mb:.1f}MB"
                if settings.delete_source_after_compress:
                    log_msg += f" | {delete_note}"
                self.root.after(0, self._log, log_msg)
            else:
                task.status = "실패" if not self.cancel_event.is_set() else "취소됨"
                self.root.after(0, self._log, f"  └ {msg}")

            self.root.after(0, self._update_batch_progress, step + 1)

        batch_elapsed = time.perf_counter() - batch_start
        self.root.after(
            0,
            self._on_all_finished,
            mode_label,
            total_targets,
            success_count,
            deleted_count,
            total_orig_mb,
            total_comp_mb,
            batch_elapsed,
        )

    def _update_batch_progress(self, value: int) -> None:
        self.progress.configure(value=value)
        self._refresh_tree()

    def _on_all_finished(
        self,
        mode_label: str,
        total_targets: int,
        success_count: int,
        deleted_count: int,
        total_orig_mb: float,
        total_comp_mb: float,
        batch_elapsed: float,
    ) -> None:
        self.is_running = False
        self.current_process = None
        self.btn_start.configure(state=tk.NORMAL)
        self.btn_start_selected.configure(state=tk.NORMAL)
        self.btn_stop.configure(state=tk.DISABLED)
        self.chk_delete_source.configure(state=tk.NORMAL)

        saved_mb = max(0.0, total_orig_mb - total_comp_mb)
        saved_pct = (saved_mb / total_orig_mb * 100.0) if total_orig_mb > 0 else 0.0
        del_part = f" | 원본 삭제: {deleted_count}개" if deleted_count > 0 else ""
        summary = (
            f"{mode_label} 종료 ({batch_elapsed:.1f}초 소요) | 성공: {success_count}/{total_targets}개{del_part} | "
            f"총 절감: {total_orig_mb:.1f}MB → {total_comp_mb:.1f}MB (-{saved_pct:.1f}%)"
        )
        self._log(summary)
        if not self.cancel_event.is_set():
            messagebox.showinfo(f"{mode_label} 완료", summary)

    def _on_close(self) -> None:
        if self.is_running:
            if not messagebox.askyesno("종료 확인", "현재 압축 작업이 진행 중입니다. 중단하고 종료할까요?"):
                return
            self._stop_compression()
        self.config_repo.save(self._collect_settings())
        self.root.destroy()


def create_root_window() -> tk.Tk:
    if HAS_DND and TkinterDnD is not None:
        return TkinterDnD.Tk()
    return tk.Tk()


if __name__ == "__main__":
    root = create_root_window()
    app = VideoBatchCompressorApp(root)
    root.mainloop()