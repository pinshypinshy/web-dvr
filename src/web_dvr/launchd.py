"""設定ファイルから LaunchAgent の plist を作り、launchd に読み込ませる。

このモジュールが触る launchd のジョブは、ラベルが LABEL_PREFIX で始まるものだけ。
ラベルは必ず label_for() で作り、既存のファイルを消すときも同じ接頭辞で絞り込む。
（このマシンの Remote Control を支える com.yuki.claude-remote-control などに触れないため）
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .config import Config, Job

LABEL_PREFIX = "com.yuki.web-dvr."
LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"


def label_for(job: Job) -> str:
    return LABEL_PREFIX + job.id


def upcoming_dates(job: Job, now: datetime) -> list[date]:
    """まだ録画の開始時刻を過ぎていない日付。"""
    return [d for d in job.dates if datetime.combine(d, job.start) >= now.replace(second=0, microsecond=0)]


def build_plist(job: Job, config: Config, now: datetime) -> dict[str, Any] | None:
    """launchd に渡す plist の中身。録画する日が残っていなければ None。

    StartCalendarInterval には年を書けないので、ここに並べた月日は毎年発火する。
    年の判定は `web-dvr run` 側で、設定ファイルの dates と照らして行う。
    """
    dates = upcoming_dates(job, now)
    if not dates:
        return None
    exe = Path(sys.executable).parent / "web-dvr"
    log_dir = config.settings.log_dir
    return {
        "Label": label_for(job),
        "ProgramArguments": [
            str(exe),
            "run",
            "--job",
            job.id,
            "--config",
            str(config.path),
        ],
        "StartCalendarInterval": [
            {"Month": d.month, "Day": d.day, "Hour": job.start.hour, "Minute": job.start.minute}
            for d in dates
        ],
        # launchd は ~/.zshenv を読まないので、必要な PATH と文字コードをここで与える
        "EnvironmentVariables": {
            "PATH": f"{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "PYTHONUTF8": "1",
        },
        # Python が起動する前に落ちたときの出力を拾うため
        "StandardOutPath": str(log_dir / f"launchd-{job.id}.log"),
        "StandardErrorPath": str(log_dir / f"launchd-{job.id}.log"),
        "ProcessType": "Background",
    }


@dataclass(frozen=True)
class SyncResult:
    loaded: list[tuple[str, list[date]]]
    removed: list[str]


def sync(config: Config, now: datetime) -> SyncResult:
    LAUNCH_AGENTS_DIR.mkdir(parents=True, exist_ok=True)
    config.settings.log_dir.mkdir(parents=True, exist_ok=True)
    config.settings.output_dir.mkdir(parents=True, exist_ok=True)

    wanted: dict[str, dict[str, Any]] = {}
    loaded: list[tuple[str, list[date]]] = []
    for job in config.jobs:
        plist = build_plist(job, config, now)
        if plist is not None:
            wanted[label_for(job)] = plist
            loaded.append((job.id, upcoming_dates(job, now)))

    removed: list[str] = []
    for path in sorted(LAUNCH_AGENTS_DIR.glob(LABEL_PREFIX + "*.plist")):
        label = path.name.removesuffix(".plist")
        if label not in wanted:
            _bootout(label)
            path.unlink()
            removed.append(label)

    for label, plist in wanted.items():
        path = LAUNCH_AGENTS_DIR / f"{label}.plist"
        with path.open("wb") as f:
            plistlib.dump(plist, f)
        _bootout(label)
        _launchctl("bootstrap", _domain(), str(path))

    return SyncResult(loaded=loaded, removed=removed)


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _bootout(label: str) -> None:
    if not label.startswith(LABEL_PREFIX):
        raise ValueError(f"web-dvr 以外のジョブには触れません: {label}")
    target = f"{_domain()}/{label}"
    loaded = subprocess.run(
        ["/bin/launchctl", "print", target], capture_output=True, text=True
    ).returncode == 0
    if loaded:
        _launchctl("bootout", target)


def _launchctl(*args: str) -> None:
    if not any(a.startswith(_domain()) for a in args):
        raise ValueError(f"launchctl の対象が不正です: {args}")
    if args[0] == "bootout" and not args[1].startswith(f"{_domain()}/{LABEL_PREFIX}"):
        raise ValueError(f"web-dvr 以外のジョブには触れません: {args}")
    proc = subprocess.run(["/bin/launchctl", *args], capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(
            f"launchctl {' '.join(args)} が失敗しました（{proc.returncode}）: {proc.stderr.strip()}"
        )
