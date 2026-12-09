"""web-dvr: 設定ファイルに書いた予約どおりに、ライブ配信を録画する。

  web-dvr check              設定ファイルを検査し、これからの予約を表示する
  web-dvr sync               設定ファイルから LaunchAgent を作り直して読み込む
  web-dvr run --job ID       予約1件を録画する（launchd から呼ばれる）
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from . import launchd
from .config import DEFAULT_CONFIG_PATH, Config, ConfigError, load_config
from .recorder import iter_upcoming, run_job


def main() -> None:
    parser = argparse.ArgumentParser(prog="web-dvr")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check", help="設定ファイルを検査し、これからの予約を表示する")
    sub.add_parser("sync", help="設定ファイルから LaunchAgent を作り直して読み込む")
    run = sub.add_parser("run", help="予約1件を録画する")
    run.add_argument("--job", required=True)
    # サブコマンドの後ろにも --config を書けるようにする（launchd の plist はこの形で呼ぶ）
    for p in sub.choices.values():
        p.add_argument("--config", type=Path, default=argparse.SUPPRESS)
    args = parser.parse_args()

    config_path: Path = args.config.expanduser()
    try:
        config = load_config(config_path)
    except ConfigError as e:
        print(f"設定ファイルの誤り: {e}", file=sys.stderr)
        sys.exit(1)

    now = datetime.now()
    if args.command == "check":
        _print_upcoming(config, now)
    elif args.command == "sync":
        result = launchd.sync(config, now)
        for label in result.removed:
            print(f"削除: {label}")
        for job_id, dates in result.loaded:
            print(f"登録: {launchd.LABEL_PREFIX}{job_id}（{len(dates)}回）")
        _print_upcoming(config, now)
    elif args.command == "run":
        try:
            config.job(args.job)
        except ConfigError as e:
            print(e, file=sys.stderr)
            sys.exit(1)
        sys.exit(run_job(config, args.job))


def _print_upcoming(config: Config, now: datetime) -> None:
    print(f"設定ファイル: {config.path}")
    rows = list(iter_upcoming(config, now))
    if not rows:
        print("これからの予約はありません")
        return
    weekdays = "月火水木金土日"
    for job, start, end in rows:
        print(f"  {start:%Y-%m-%d}（{weekdays[start.weekday()]}） {start:%H:%M}〜{end:%H:%M}  {job.title}  [{job.id}]")
