"""1件の予約を録画する（`web-dvr run --job ID`）。

流れ：
1. 今日が予約の日付か、まだ終了時刻の前かを確かめる（launchd は年を区別しないため）
2. 事前確認（空き容量・ffmpeg・ffprobe）
3. 終了時刻まで streamlink を動かす。配信が切れたら待ってつなぎ直し、部分ファイルを増やす
4. 部分ファイルを ffmpeg で1つの mp4 にまとめる（再エンコードなし）。失敗したら部分ファイルを残す

ログは実行ごとのファイルに時刻付きで残し、結果を runs.log に1行で追記する。
"""

from __future__ import annotations

import enum
import fcntl
import logging
import shutil
import signal
import subprocess
import sys
import threading
import time as time_mod
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import IO, Iterator

from .config import Config, Job, Settings

RETRY_DELAY_SEC = 30
STOP_GRACE_SEC = 30

log = logging.getLogger("web_dvr")


class Status(enum.Enum):
    SUCCESS = "成功"
    NO_STREAM = "配信なし"
    FAILED = "失敗"
    SKIPPED = "対象外"


EXIT_CODES = {Status.SUCCESS: 0, Status.SKIPPED: 0, Status.NO_STREAM: 2, Status.FAILED: 1}


@dataclass(frozen=True)
class Outcome:
    status: Status
    reason: str
    output: Path | None = None
    duration_sec: float | None = None
    size_bytes: int | None = None


def decide(job: Job, now: datetime) -> tuple[bool, str, datetime | None]:
    """録画するかどうか。(録画する, 理由, 終了時刻)。"""
    today = now.date()
    if today not in job.dates:
        return False, f"{today} は予約の日付ではありません", None
    deadline = datetime.combine(today, job.end)
    if now >= deadline:
        return False, f"終了時刻 {job.end:%H:%M} を過ぎてから起動しました", None
    return True, "", deadline


def run_job(config: Config, job_id: str, now: datetime | None = None) -> int:
    job = config.job(job_id)
    settings = config.settings
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    started = now or datetime.now()

    run_log = settings.log_dir / f"{started:%Y-%m-%d_%H%M%S}_{job.id}.log"
    handler = _attach_log_handler(run_log)
    with _job_lock(settings.log_dir, job.id) as acquired:
        if not acquired:
            outcome = Outcome(Status.FAILED, "同じ予約の録画がすでに動いています")
        else:
            outcome = _run_guarded(job, settings, started)

    log.info("結果: %s（%s）", outcome.status.value, outcome.reason)
    _append_summary(settings.log_dir / "runs.log", started, job, outcome, run_log)
    logging.getLogger().removeHandler(handler)
    handler.close()
    return EXIT_CODES[outcome.status]


def _run_guarded(job: Job, settings: Settings, started: datetime) -> Outcome:
    try:
        return _run(job, settings, started)
    except Exception as e:  # 想定外のエラーも runs.log に残す
        log.exception("想定外のエラー")
        return Outcome(Status.FAILED, f"想定外のエラー: {type(e).__name__}: {e}")


def _run(job: Job, settings: Settings, started: datetime) -> Outcome:
    log.info("開始: job=%s title=%s url=%s quality=%s", job.id, job.title, job.url, job.quality)
    should, reason, deadline = decide(job, started)
    if not should or deadline is None:
        return Outcome(Status.SKIPPED, reason)
    log.info("終了時刻: %s", deadline.isoformat(timespec="minutes"))

    problem = _preflight(settings)
    if problem:
        return Outcome(Status.FAILED, problem)

    day = started.date()
    parts_dir = settings.output_dir / ".parts" / f"{day:%Y-%m-%d}_{job.id}_{started:%H%M%S}"
    parts_dir.mkdir(parents=True, exist_ok=True)
    parts = _record_until(job, deadline, parts_dir)

    if not parts:
        shutil.rmtree(parts_dir, ignore_errors=True)
        return Outcome(Status.NO_STREAM, "終了時刻までに配信を録画できませんでした（休講・配信の遅れ・URLの誤りなど）")

    out = _output_path(settings.output_dir, job, day)
    ok, detail = _concat(settings.ffmpeg, parts, out)
    if not ok:
        return Outcome(Status.FAILED, f"mp4へのまとめに失敗しました。部分ファイルを残しています: {parts_dir}（{detail}）")

    duration = _probe_duration(settings.ffprobe, out)
    size = out.stat().st_size
    shutil.rmtree(parts_dir, ignore_errors=True)
    log.info("保存: %s（%s、%s）", out, _fmt_duration(duration), _fmt_size(size))
    note = f"部分ファイル{len(parts)}個をまとめました" if len(parts) > 1 else "途中で切れずに録画しました"
    return Outcome(Status.SUCCESS, note, out, duration, size)


def _preflight(settings: Settings) -> str | None:
    for name, path in (("ffmpeg", settings.ffmpeg), ("ffprobe", settings.ffprobe)):
        if not path.is_file() or not path.stat().st_mode & 0o111:
            return f"{name} が見つからないか実行できません: {path}"
    settings.output_dir.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(settings.output_dir).free / 1e9
    log.info("空き容量: %.1f GB（%s）", free_gb, settings.output_dir)
    if free_gb < settings.min_free_gb:
        return f"空き容量が足りません: {free_gb:.1f} GB < {settings.min_free_gb} GB"
    return None


def _record_until(job: Job, deadline: datetime, parts_dir: Path) -> list[Path]:
    """終了時刻まで streamlink を繰り返し動かし、中身のある部分ファイルを返す。"""
    parts: list[Path] = []
    attempt = 0
    while datetime.now() < deadline:
        attempt += 1
        part = parts_dir / f"part{attempt:03d}.ts"
        cmd = [
            sys.executable, "-m", "streamlink",
            "--loglevel", "info",
            "--retry-streams", str(RETRY_DELAY_SEC),  # 配信が始まるまで待つ
            "--retry-max", "0",                        # 回数の上限なし（終了時刻で止める）
            "--retry-open", "3",
            "--force",
            "--progress", "no",
            "--output", str(part),
            job.url, job.quality,
        ]
        log.info("streamlink 起動（%d回目）: %s", attempt, part.name)
        code = _run_until(cmd, deadline, prefix="streamlink")
        size = part.stat().st_size if part.exists() else 0
        log.info("streamlink 終了（%d回目）: 終了コード=%s、サイズ=%s", attempt, code, _fmt_size(size))
        if size > 0:
            parts.append(part)
        else:
            part.unlink(missing_ok=True)

        remaining = (deadline - datetime.now()).total_seconds()
        if remaining <= 0:
            break
        wait = min(RETRY_DELAY_SEC, remaining)
        log.info("終了時刻まで %d 分。%d 秒待ってつなぎ直します", remaining // 60, wait)
        time_mod.sleep(wait)
    return parts


def _run_until(cmd: list[str], deadline: datetime, prefix: str) -> int | None:
    """子プロセスを動かし、出力を1行ずつログに流す。終了時刻になったら止める。"""
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1
    )
    assert proc.stdout is not None
    reader = threading.Thread(target=_pump, args=(proc.stdout, prefix), daemon=True)
    reader.start()
    timeout = max(0.0, (deadline - datetime.now()).total_seconds())
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        log.info("終了時刻になったので %s を止めます", prefix)
        proc.send_signal(signal.SIGINT)  # streamlink は SIGINT でファイルを閉じて終わる
        try:
            proc.wait(timeout=STOP_GRACE_SEC)
        except subprocess.TimeoutExpired:
            log.warning("%s が %d 秒以内に止まらないので強制終了します", prefix, STOP_GRACE_SEC)
            proc.kill()
            proc.wait()
    reader.join(timeout=5)
    return proc.returncode


def _pump(stream: IO[str], prefix: str) -> None:
    for line in stream:
        line = line.rstrip()
        if line:
            log.info("%s: %s", prefix, line)


def _output_path(output_dir: Path, job: Job, day: date) -> Path:
    folder = output_dir / job.title
    folder.mkdir(parents=True, exist_ok=True)
    base = f"{day:%Y-%m-%d}_{job.title}"
    out = folder / f"{base}.mp4"
    n = 2
    while out.exists():  # 同じ日に2回録画しても上書きしない
        out = folder / f"{base}_{n}.mp4"
        n += 1
    return out


def _concat(ffmpeg: Path, parts: list[Path], out: Path) -> tuple[bool, str]:
    list_file = parts[0].parent / "concat.txt"
    list_file.write_text(
        "".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8"
    )
    tmp = out.with_name(out.stem + ".partial.mp4")
    cmd = [
        str(ffmpeg), "-hide_banner", "-loglevel", "warning", "-y",
        "-f", "concat", "-safe", "0", "-i", str(list_file),
        "-c", "copy", "-movflags", "+faststart",
        str(tmp),
    ]
    log.info("ffmpeg でまとめます: 部分ファイル%d個 → %s", len(parts), out.name)
    far_future = datetime.now() + timedelta(hours=2)
    code = _run_until(cmd, far_future, prefix="ffmpeg")
    if code != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        return False, f"ffmpeg の終了コード={code}"
    tmp.rename(out)
    return True, ""


def _probe_duration(ffprobe: Path, path: Path) -> float | None:
    proc = subprocess.run(
        [str(ffprobe), "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(proc.stdout.strip())
    except ValueError:
        log.warning("録画の長さを読めませんでした: %s", proc.stderr.strip())
        return None


def _attach_log_handler(path: Path) -> logging.Handler:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    return handler


def _job_lock(log_dir: Path, job_id: str) -> "_LockContext":
    return _LockContext(log_dir / f".lock-{job_id}")


class _LockContext:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.f: IO[str] | None = None

    def __enter__(self) -> bool:
        self.f = self.path.open("w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def __exit__(self, *exc: object) -> None:
        if self.f is not None:
            self.f.close()


def _append_summary(path: Path, started: datetime, job: Job, o: Outcome, run_log: Path) -> None:
    cols = [
        f"{started:%Y-%m-%d %H:%M:%S}",
        job.id,
        o.status.value,
        _fmt_duration(o.duration_sec) if o.duration_sec is not None else "-",
        _fmt_size(o.size_bytes) if o.size_bytes is not None else "-",
        o.reason,
        str(o.output) if o.output else "-",
        run_log.name,
    ]
    with path.open("a", encoding="utf-8") as f:
        f.write("\t".join(cols) + "\n")


def _fmt_duration(sec: float | None) -> str:
    if sec is None:
        return "長さ不明"
    s = int(sec)
    return f"{s // 3600}h{s % 3600 // 60:02d}m{s % 60:02d}s"


def _fmt_size(n: int) -> str:
    if n < 1000:
        return f"{n}B"
    value = float(n)
    for unit in ("KB", "MB", "GB"):
        value /= 1000
        if value < 1000 or unit == "GB":
            break
    return f"{value:.1f}{unit}"


def iter_upcoming(config: Config, now: datetime) -> Iterator[tuple[Job, datetime, datetime]]:
    for job in config.jobs:
        for d in job.dates:
            start = datetime.combine(d, job.start)
            end = datetime.combine(d, job.end)
            if end > now:
                yield job, start, end
