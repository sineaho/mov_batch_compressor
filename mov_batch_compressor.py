import json
import os
import re
import subprocess
import threading
import tkinter as tk
from dataclasses import dataclass, asdict
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk
from typing import Callable, List, Optional


CONFIG_FILE = "mov_compressor_config.json"


@dataclass
class CompressionSettings:
    codec: str = "libx265"
    crf: int = 28
    preset: str = "slow"
    resolution: str = "원본 유지"
    fps: str = "원본 유지"
    audio_bitrate: str = "96k"
    output_ext: str = ".mp4"
    rename_mode: str = "원본 파일명 유지"
    prefix_or_base: str = "compressed_"
    suffix: str = ""
    start_index: int = 1
    output_dir: str = ""


@dataclass
class VideoTaskItem:
    source_path: Path
    output_stem: str
    status: str = "대기 중"
    orig_size_mb: float = 0.0
    comp_size_mb: float = 0.0


class ConfigRepository:
    """설정 저장 및 로드를 담당하는 클래스 (SRP)"""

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


class FilenameResolver:
    """파일명 생성 및 중복 방지 유틸리티 (SRP)"""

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


class FFmpegCompressor:
    """FFmpeg CLI 실행 및 인코딩 명령어 조립 담당 (SRP)"""

    RESOLUTION_MAP = {
        "원본 유지": None,
        "1080p (FHD)": "scale=-2:1080",
        "720p (HD)": "scale=-2:720",
        "480p (SD)": "scale=-2:480",
    }

    def __init__(self, ffmpeg_bin: str = "ffmpeg"):
        self.ffmpeg_bin = ffmpeg_bin

    def is_available(self) -> bool:
        try:
            subprocess.run(
                [self.ffmpeg_bin, "-version"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
                creationflags=self._get_creation_flags(),
            )
            return True
        except (OSError, subprocess.SubprocessError):
            return False

    def build_command(self, input_path: Path, output_path: Path, settings: CompressionSettings) -> List[str]:
        cmd = [
            self.ffmpeg_bin,
            "-y",
            "-i",
            str(input_path),
            "-c:v",
            settings.codec,
            "-crf",
            str(settings.crf),
            "-preset",
            settings.preset,
        ]

        if settings.codec == "libx265":
            cmd.extend(["-tag:v", "hvc1"])

        scale_filter = self.RESOLUTION_MAP.get(settings.resolution)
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

    def compress_file(
        self,
        input_path: Path,
        output_path: Path,
        settings: CompressionSettings,
        cancel_event: threading.Event,
        on_process_started: Callable[[subprocess.Popen], None],
    ) -> tuple[bool, str]:
        if cancel_event.is_set():
            return False, "사용자 취소"

        cmd = self.build_command(input_path, output_path, settings)
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=self._get_creation_flags(),
            )
            on_process_started(proc)
            _, stderr_output = proc.communicate()

            if cancel_event.is_set():
                if output_path.exists():
                    output_path.unlink(missing_ok=True)
                return False, "작업 중단됨"

            if proc.returncode == 0 and output_path.exists():
                return True, "완료"

            last_lines = "\n".join(stderr_output.strip().splitlines()[-4:])
            return False, f"FFmpeg 오류 (코드 {proc.returncode}): {last_lines}"
        except OSError as exc:
            return False, f"실행 오류: {exc}"

    @staticmethod
    def _get_creation_flags() -> int:
        return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


class MovBatchCompressorApp:
    """Tkinter 기반 일괄 MOV 압축 및 파일명 변경 GUI"""

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("MOV 일괄 최대 압축 & 파일명 변경기")
        self.root.geometry("980x700")
        self.root.minsize(860, 620)

        self.config_repo = ConfigRepository(Path(CONFIG_FILE))
        self.settings = self.config_repo.load()
        self.compressor = FFmpegCompressor()

        self.tasks: List[VideoTaskItem] = []
        self.is_running = False
        self.cancel_event = threading.Event()
        self.current_process: Optional[subprocess.Popen] = None

        self._init_variables()
        self._build_ui()
        self._check_ffmpeg_on_startup()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _init_variables(self) -> None:
        self.var_codec = tk.StringVar(value=self.settings.codec)
        self.var_crf = tk.IntVar(value=self.settings.crf)
        self.var_preset = tk.StringVar(value=self.settings.preset)
        self.var_resolution = tk.StringVar(value=self.settings.resolution)
        self.var_fps = tk.StringVar(value=self.settings.fps)
        self.var_audio = tk.StringVar(value=self.settings.audio_bitrate)
        self.var_ext = tk.StringVar(value=self.settings.output_ext)

        self.var_rename_mode = tk.StringVar(value=self.settings.rename_mode)
        self.var_prefix_base = tk.StringVar(value=self.settings.prefix_or_base)
        self.var_suffix = tk.StringVar(value=self.settings.suffix)
        self.var_start_idx = tk.IntVar(value=self.settings.start_index)
        self.var_output_dir = tk.StringVar(value=self.settings.output_dir)

    def _build_ui(self) -> None:
        main_frame = ttk.Frame(self.root, padding=12)
        main_frame.pack(fill=tk.BOTH, expand=True)

        # 1. 상단 파일 제어 버튼 바
        top_bar = ttk.Frame(main_frame)
        top_bar.pack(fill=tk.X, pady=(0, 8))

        ttk.Button(top_bar, text="+ 동영상 파일 추가 (다중 선택)", command=self._add_files).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(top_bar, text="+ 폴더 내 MOV 일괄 추가", command=self._add_folder).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(top_bar, text="선택 항목 삭제", command=self._remove_selected).pack(side=tk.LEFT, padx=(0, 6))
        ttk.Button(top_bar, text="목록 전체 비우기", command=self._clear_all).pack(side=tk.LEFT)

        ttk.Label(
            top_bar,
            text="💡 출력 파일명을 더블클릭하면 개별 수정 가능",
            foreground="#555555",
        ).pack(side=tk.RIGHT)

        # 2. 파일 목록 테이블 (Treeview)
        tree_frame = ttk.Frame(main_frame)
        tree_frame.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        columns = ("orig_name", "out_name", "orig_size", "comp_size", "status")
        self.tree = ttk.Treeview(tree_frame, columns=columns, show="headings", height=10)
        self.tree.heading("orig_name", text="원본 파일명")
        self.tree.heading("out_name", text="출력 파일명 (더블클릭 편집)")
        self.tree.heading("orig_size", text="원본 용량")
        self.tree.heading("comp_size", text="압축 후 용량")
        self.tree.heading("status", text="상태")

        self.tree.column("orig_name", width=260, anchor=tk.W)
        self.tree.column("out_name", width=280, anchor=tk.W)
        self.tree.column("orig_size", width=100, anchor=tk.E)
        self.tree.column("comp_size", width=130, anchor=tk.E)
        self.tree.column("status", width=150, anchor=tk.CENTER)

        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scrollbar.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.tree.bind("<Double-1>", self._on_tree_double_click)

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
        self.ent_prefix = ttk.Entry(rename_group, textvariable=self.var_prefix_base, width=16)
        self.ent_prefix.grid(row=0, column=3, padx=(0, 10))

        ttk.Label(rename_group, text="접미사:").grid(row=0, column=4, sticky=tk.W, padx=(0, 4))
        self.ent_suffix = ttk.Entry(rename_group, textvariable=self.var_suffix, width=12)
        self.ent_suffix.grid(row=0, column=5, padx=(0, 10))

        ttk.Label(rename_group, text="시작 번호:").grid(row=0, column=6, sticky=tk.W, padx=(0, 4))
        self.spn_start = ttk.Spinbox(rename_group, from_=0, to=9999, textvariable=self.var_start_idx, width=6)
        self.spn_start.grid(row=0, column=7, padx=(0, 10))

        ttk.Button(rename_group, text="목록에 규칙 일괄 적용", command=self._apply_batch_rename).grid(
            row=0, column=8, padx=(4, 0)
        )
        self._update_rename_inputs_state()

        # 4. 최대 압축 인코딩 옵션 패널
        opt_group = ttk.LabelFrame(main_frame, text="영상 압축 설정 (최대 압축 추천: H.265 / CRF 28 / slow)", padding=10)
        opt_group.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(opt_group, text="비디오 코덱:").grid(row=0, column=0, sticky=tk.W, padx=(0, 4), pady=3)
        ttk.Combobox(
            opt_group,
            textvariable=self.var_codec,
            values=["libx265", "libx264", "libsvtav1"],
            state="readonly",
            width=12,
        ).grid(row=0, column=1, padx=(0, 14), pady=3)

        ttk.Label(opt_group, text="CRF (높을수록 저용량):").grid(row=0, column=2, sticky=tk.W, padx=(0, 4), pady=3)
        ttk.Spinbox(opt_group, from_=16, to=40, textvariable=self.var_crf, width=6).grid(
            row=0, column=3, padx=(0, 14), pady=3
        )

        ttk.Label(opt_group, text="인코딩 속도:").grid(row=0, column=4, sticky=tk.W, padx=(0, 4), pady=3)
        ttk.Combobox(
            opt_group,
            textvariable=self.var_preset,
            values=["ultrafast", "fast", "medium", "slow", "veryslow"],
            state="readonly",
            width=10,
        ).grid(row=0, column=5, padx=(0, 14), pady=3)

        ttk.Label(opt_group, text="출력 확장자:").grid(row=0, column=6, sticky=tk.W, padx=(0, 4), pady=3)
        ext_cb = ttk.Combobox(
            opt_group,
            textvariable=self.var_ext,
            values=[".mp4", ".mov"],
            state="readonly",
            width=7,
        )
        ext_cb.grid(row=0, column=7, pady=3)
        ext_cb.bind("<<ComboboxSelected>>", lambda _: self._refresh_tree())

        ttk.Label(opt_group, text="해상도 축소:").grid(row=1, column=0, sticky=tk.W, padx=(0, 4), pady=3)
        ttk.Combobox(
            opt_group,
            textvariable=self.var_resolution,
            values=["원본 유지", "1080p (FHD)", "720p (HD)", "480p (SD)"],
            state="readonly",
            width=12,
        ).grid(row=1, column=1, padx=(0, 14), pady=3)

        ttk.Label(opt_group, text="프레임(FPS):").grid(row=1, column=2, sticky=tk.W, padx=(0, 4), pady=3)
        ttk.Combobox(
            opt_group,
            textvariable=self.var_fps,
            values=["원본 유지", "30fps", "24fps"],
            state="readonly",
            width=10,
        ).grid(row=1, column=3, padx=(0, 14), pady=3)

        ttk.Label(opt_group, text="오디오 비트레이트:").grid(row=1, column=4, sticky=tk.W, padx=(0, 4), pady=3)
        ttk.Combobox(
            opt_group,
            textvariable=self.var_audio,
            values=["128k", "96k", "64k", "음소거 (오디오 제거)"],
            state="readonly",
            width=18,
        ).grid(row=1, column=5, columnspan=3, sticky=tk.W, pady=3)

        # 5. 저장 경로 설정
        dir_frame = ttk.Frame(main_frame)
        dir_frame.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(dir_frame, text="저장 폴더 (비워두면 원본과 같은 폴더에 저장):").pack(side=tk.LEFT, padx=(0, 6))
        ttk.Entry(dir_frame, textvariable=self.var_output_dir).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(dir_frame, text="폴더 선택", command=self._choose_output_dir).pack(side=tk.LEFT, padx=(0, 4))
        ttk.Button(dir_frame, text="초기화", command=lambda: self.var_output_dir.set("")).pack(side=tk.LEFT)

        # 6. 진행 상태 및 실행 버튼
        action_frame = ttk.Frame(main_frame)
        action_frame.pack(fill=tk.X, pady=(0, 6))

        self.progress = ttk.Progressbar(action_frame, mode="determinate")
        self.progress.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))

        self.btn_start = ttk.Button(action_frame, text="▶ 일괄 압축 시작", command=self._start_compression)
        self.btn_start.pack(side=tk.LEFT, padx=(0, 6))

        self.btn_stop = ttk.Button(action_frame, text="■ 중단", command=self._stop_compression, state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT)

        # 7. 하단 로그 창
        self.log_text = tk.Text(main_frame, height=6, state=tk.DISABLED, bg="#1e1e1e", fg="#d4d4d4", font=("Consolas", 9))
        self.log_text.pack(fill=tk.X)

    def _check_ffmpeg_on_startup(self) -> None:
        if self.compressor.is_available():
            self._log("FFmpeg 감지 완료. 압축할 .mov 파일을 추가하세요.")
        else:
            self._log("[경고] 시스템 PATH에서 'ffmpeg'를 찾을 수 없습니다. FFmpeg를 설치한 뒤 실행하세요.")
            messagebox.showwarning(
                "FFmpeg 미설치",
                "시스템 환경 변수(PATH)에서 FFmpeg를 찾을 수 없습니다.\nFFmpeg를 설치하거나 실행 파일과 같은 폴더에 배치해 주세요.",
            )

    def _log(self, message: str) -> None:
        self.log_text.configure(state=tk.NORMAL)
        self.log_text.insert(tk.END, f"{message}\n")
        self.log_text.see(tk.END)
        self.log_text.configure(state=tk.DISABLED)

    def _collect_settings(self) -> CompressionSettings:
        return CompressionSettings(
            codec=self.var_codec.get(),
            crf=int(self.var_crf.get()),
            preset=self.var_preset.get(),
            resolution=self.var_resolution.get(),
            fps=self.var_fps.get(),
            audio_bitrate=self.var_audio.get(),
            output_ext=self.var_ext.get(),
            rename_mode=self.var_rename_mode.get(),
            prefix_or_base=self.var_prefix_base.get(),
            suffix=self.var_suffix.get(),
            start_index=int(self.var_start_idx.get()),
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
        paths = filedialog.askopenfilenames(
            title="압축할 MOV / 동영상 파일 선택",
            filetypes=[("MOV 동영상", "*.mov *.MOV"), ("모든 동영상", "*.mov *.mp4 *.mkv *.avi"), ("모든 파일", "*.*")],
        )
        if paths:
            self._append_paths([Path(p) for p in paths])

    def _add_folder(self) -> None:
        folder = filedialog.askdirectory(title="MOV 파일이 있는 폴더 선택")
        if not folder:
            return
        found = sorted(Path(folder).glob("*.[mM][oO][vV]"))
        if not found:
            messagebox.showinfo("알림", "선택한 폴더에 .mov 파일이 없습니다.")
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
            size_mb = resolved.stat().st_size / (1024 * 1024)
            idx = len(self.tasks)
            stem = FilenameResolver.generate_stem(resolved.stem, idx, settings)
            self.tasks.append(VideoTaskItem(source_path=resolved, output_stem=stem, orig_size_mb=size_mb))
            existing.add(resolved)
            added_count += 1

        self._refresh_tree()
        if added_count:
            self._log(f"{added_count}개 파일이 목록에 추가되었습니다. (총 {len(self.tasks)}개)")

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
        self._log("일괄 파일명 변경 규칙을 목록에 적용했습니다.")

    def _on_tree_double_click(self, event: tk.Event) -> None:
        if self.is_running:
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

    def _refresh_tree(self) -> None:
        self.tree.delete(*self.tree.get_children())
        ext = self.var_ext.get()
        for idx, task in enumerate(self.tasks):
            comp_str = "-"
            if task.comp_size_mb > 0:
                ratio = (1 - (task.comp_size_mb / task.orig_size_mb)) * 100 if task.orig_size_mb > 0 else 0
                comp_str = f"{task.comp_size_mb:.1f} MB (-{ratio:.0f}%)"

            self.tree.insert(
                "",
                tk.END,
                iid=str(idx),
                values=(
                    task.source_path.name,
                    f"{task.output_stem}{ext}",
                    f"{task.orig_size_mb:.1f} MB",
                    comp_str,
                    task.status,
                ),
            )

    def _start_compression(self) -> None:
        if self.is_running:
            return
        if not self.tasks:
            messagebox.showinfo("알림", "먼저 압축할 동영상 파일을 추가해 주세요.")
            return
        if not self.compressor.is_available():
            messagebox.showerror("오류", "FFmpeg가 설치되어 있지 않아 인코딩을 시작할 수 없습니다.")
            return

        settings = self._collect_settings()
        self.config_repo.save(settings)

        self.is_running = True
        self.cancel_event.clear()
        self.btn_start.configure(state=tk.DISABLED)
        self.btn_stop.configure(state=tk.NORMAL)
        self.progress.configure(maximum=len(self.tasks), value=0)

        for task in self.tasks:
            task.status = "대기 중"
            task.comp_size_mb = 0.0
        self._refresh_tree()

        thread = threading.Thread(target=self._worker_loop, args=(settings,), daemon=True)
        thread.start()

    def _stop_compression(self) -> None:
        if not self.is_running:
            return
        self.cancel_event.set()
        if self.current_process and self.current_process.poll() is None:
            self.current_process.terminate()
        self._log("중단 요청됨: 현재 작업을 종료합니다...")

    def _worker_loop(self, settings: CompressionSettings) -> None:
        success_count = 0
        for idx, task in enumerate(self.tasks):
            if self.cancel_event.is_set():
                task.status = "취소됨"
                self.root.after(0, self._refresh_tree)
                continue

            task.status = "압축 중..."
            self.root.after(0, self._refresh_tree)

            target_dir = Path(settings.output_dir) if settings.output_dir else task.source_path.parent
            target_dir.mkdir(parents=True, exist_ok=True)
            out_path = FilenameResolver.resolve_unique_path(target_dir, task.output_stem, settings.output_ext)

            self.root.after(0, self._log, f"[{idx + 1}/{len(self.tasks)}] 시작: {task.source_path.name} -> {out_path.name}")

            ok, msg = self.compressor.compress_file(
                input_path=task.source_path,
                output_path=out_path,
                settings=settings,
                cancel_event=self.cancel_event,
                on_process_started=lambda p: setattr(self, "current_process", p),
            )

            if ok:
                task.comp_size_mb = out_path.stat().st_size / (1024 * 1024)
                task.status = "완료"
                success_count += 1
                self.root.after(
                    0,
                    self._log,
                    f"  └ 완료: {task.orig_size_mb:.1f}MB → {task.comp_size_mb:.1f}MB ({out_path})",
                )
            else:
                task.status = "실패" if not self.cancel_event.is_set() else "취소됨"
                self.root.after(0, self._log, f"  └ {msg}")

            self.root.after(0, self._update_progress, idx + 1)

        self.root.after(0, self._on_all_finished, success_count)

    def _update_progress(self, value: int) -> None:
        self.progress.configure(value=value)
        self._refresh_tree()

    def _on_all_finished(self, success_count: int) -> None:
        self.is_running = False
        self.current_process = None
        self.btn_start.configure(state=tk.NORMAL)
        self.btn_stop.configure(state=tk.DISABLED)
        self._log(f"작업 종료: 총 {len(self.tasks)}개 중 {success_count}개 압축 성공.")
        if not self.cancel_event.is_set():
            messagebox.showinfo("완료", f"일괄 압축이 완료되었습니다.\n(성공: {success_count} / 전체: {len(self.tasks)})")

    def _on_close(self) -> None:
        if self.is_running:
            if not messagebox.askyesno("종료 확인", "현재 압축 작업이 진행 중입니다. 중단하고 종료할까요?"):
                return
            self._stop_compression()
        self.config_repo.save(self._collect_settings())
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = MovBatchCompressorApp(root)
    root.mainloop()