"""設定ファイル（TOML）を読み、厳しく検査して型付きの値にする。

誤りは録画の本番ではなく `web-dvr check` / `web-dvr sync` の時点で見つけたいので、
知らないキー・型の違い・矛盾する値は、すべて ConfigError にする。
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path
from typing import Any

from streamlink.session.session import Streamlink
from streamlink.exceptions import NoPluginError

HOME = Path.home()
DEFAULT_CONFIG_PATH = HOME / ".config" / "web-dvr" / "config.toml"
DEFAULT_OUTPUT_DIR = HOME / "Movies" / "web-dvr"
DEFAULT_LOG_DIR = HOME / "Library" / "Logs" / "web-dvr"
DEFAULT_FFMPEG = HOME / ".local" / "bin" / "ffmpeg"
DEFAULT_FFPROBE = HOME / ".local" / "bin" / "ffprobe"
DEFAULT_MIN_FREE_GB = 10.0

# launchd のラベルとファイル名に使うので、英小文字・数字・ハイフンに限る
JOB_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
# 録画ファイル名に使うので、パスを壊す文字を禁じる
TITLE_FORBIDDEN = re.compile(r"[/\\:\x00-\x1f]")


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    output_dir: Path
    log_dir: Path
    ffmpeg: Path
    ffprobe: Path
    min_free_gb: float


@dataclass(frozen=True)
class Job:
    id: str
    title: str
    url: str
    quality: str
    dates: tuple[date, ...]
    start: time
    end: time


@dataclass(frozen=True)
class Config:
    path: Path
    settings: Settings
    jobs: tuple[Job, ...]

    def job(self, job_id: str) -> Job:
        for job in self.jobs:
            if job.id == job_id:
                return job
        raise ConfigError(f"job '{job_id}' は設定にありません")


def load_config(path: Path) -> Config:
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"設定ファイルがありません: {path}") from None
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"TOMLとして読めません: {path}: {e}") from None
    return parse_config(raw, path)


def parse_config(raw: dict[str, Any], path: Path) -> Config:
    _reject_unknown_keys(raw, {"settings", "jobs"}, "トップレベル")
    settings = _parse_settings(raw.get("settings", {}))

    jobs_raw = raw.get("jobs", [])
    if not isinstance(jobs_raw, list):
        raise ConfigError("jobs は [[jobs]] の配列で書いてください")
    jobs = tuple(_parse_job(j, i) for i, j in enumerate(jobs_raw))

    ids = [j.id for j in jobs]
    duplicated = sorted({i for i in ids if ids.count(i) > 1})
    if duplicated:
        raise ConfigError(f"id が重複しています: {', '.join(duplicated)}")

    return Config(path=path, settings=settings, jobs=jobs)


def _parse_settings(raw: Any) -> Settings:
    if not isinstance(raw, dict):
        raise ConfigError("[settings] はテーブルで書いてください")
    _reject_unknown_keys(
        raw, {"output_dir", "log_dir", "ffmpeg", "ffprobe", "min_free_gb"}, "[settings]"
    )
    min_free = raw.get("min_free_gb", DEFAULT_MIN_FREE_GB)
    if isinstance(min_free, bool) or not isinstance(min_free, (int, float)) or min_free < 0:
        raise ConfigError("[settings] min_free_gb は0以上の数で書いてください")
    return Settings(
        output_dir=_path(raw, "output_dir", DEFAULT_OUTPUT_DIR),
        log_dir=_path(raw, "log_dir", DEFAULT_LOG_DIR),
        ffmpeg=_path(raw, "ffmpeg", DEFAULT_FFMPEG),
        ffprobe=_path(raw, "ffprobe", DEFAULT_FFPROBE),
        min_free_gb=float(min_free),
    )


def _path(raw: dict[str, Any], key: str, default: Path) -> Path:
    value = raw.get(key)
    if value is None:
        return default
    if not isinstance(value, str) or not value:
        raise ConfigError(f"[settings] {key} は文字列のパスで書いてください")
    p = Path(value).expanduser()
    if not p.is_absolute():
        # launchd から起動すると作業フォルダが不定なので、相対パスは受け付けない
        raise ConfigError(f"[settings] {key} は絶対パス（~ 可）で書いてください: {value}")
    return p


def _parse_job(raw: Any, index: int) -> Job:
    where = f"jobs[{index}]"
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} はテーブルで書いてください")
    _reject_unknown_keys(raw, {"id", "title", "url", "quality", "dates", "start", "end"}, where)

    job_id = _required_str(raw, "id", where)
    where = f"jobs[{index}] ({job_id})"
    if not JOB_ID_PATTERN.match(job_id):
        raise ConfigError(f"{where}: id は英小文字・数字・ハイフンで書いてください")

    title = _required_str(raw, "title", where)
    if TITLE_FORBIDDEN.search(title):
        raise ConfigError(f"{where}: title に / \\ : や制御文字は使えません")

    url = _required_str(raw, "url", where)
    if not url.startswith(("https://", "http://")):
        raise ConfigError(f"{where}: url は http(s):// で始めてください")
    try:
        # プラグインの判定はURLの形だけで行われ、通信はしない
        Streamlink().resolve_url(url)
    except NoPluginError:
        raise ConfigError(f"{where}: streamlink が対応していないURLです: {url}") from None

    quality = _required_str(raw, "quality", where)

    dates_raw = raw.get("dates")
    if not isinstance(dates_raw, list) or not dates_raw:
        raise ConfigError(f"{where}: dates は日付の配列で書いてください（例: [2026-12-11]）")
    dates: list[date] = []
    for d in dates_raw:
        # TOMLの日付リテラル（引用符なし）だけでなく、"2026-12-11" の文字列も受け付ける
        if isinstance(d, date) and not hasattr(d, "hour"):
            dates.append(d)
        elif isinstance(d, str):
            try:
                dates.append(date.fromisoformat(d))
            except ValueError:
                raise ConfigError(f"{where}: 日付として読めません: {d!r}") from None
        else:
            raise ConfigError(f"{where}: 日付として読めません: {d!r}")
    if len(set(dates)) != len(dates):
        raise ConfigError(f"{where}: dates に同じ日付が重複しています")

    start = _time(raw, "start", where)
    end = _time(raw, "end", where)
    if not start < end:
        # 日をまたぐ録画は想定しない（必要になったら設計し直す）
        raise ConfigError(f"{where}: start は end より前の時刻にしてください（日をまたぐ録画は不可）")

    return Job(
        id=job_id,
        title=title,
        url=url,
        quality=quality,
        dates=tuple(sorted(dates)),
        start=start,
        end=end,
    )


def _required_str(raw: dict[str, Any], key: str, where: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: {key} を文字列で書いてください")
    return value.strip()


def _time(raw: dict[str, Any], key: str, where: str) -> time:
    value = raw.get(key)
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)
    if isinstance(value, str):
        try:
            t = time.fromisoformat(value)
        except ValueError:
            pass
        else:
            if t.second == 0 and t.microsecond == 0 and t.tzinfo is None:
                return t
    raise ConfigError(f"{where}: {key} は \"HH:MM\" の形で書いてください")


def _reject_unknown_keys(raw: dict[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ConfigError(f"{where}: 知らないキーがあります: {', '.join(unknown)}")
