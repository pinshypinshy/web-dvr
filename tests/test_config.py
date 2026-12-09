from datetime import date, datetime, time
from pathlib import Path
from typing import Any

import pytest

from web_dvr.config import ConfigError, parse_config
from web_dvr.launchd import LABEL_PREFIX, build_plist, label_for
from web_dvr.recorder import decide

P = Path("/tmp/config.toml")


def job(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "evening-news",
        "title": "ニュース",
        "url": "https://www.twitch.tv/example_channel",
        "quality": "720p,720p60,best",
        "dates": [date(2026, 12, 11), "2026-12-18"],
        "start": "12:55",
        "end": "15:00",
    }
    base.update(over)
    return base


def test_valid() -> None:
    c = parse_config({"jobs": [job()]}, P)
    j = c.jobs[0]
    assert j.dates == (date(2026, 12, 11), date(2026, 12, 18))
    assert j.start == time(12, 55) and j.end == time(15, 0)


@pytest.mark.parametrize(
    "over",
    [
        {"id": "EveningNews"},              # 大文字
        {"id": "a.b"},                     # launchd のラベルを壊す文字
        {"title": "a/b"},
        {"url": "ftp://example.com"},
        {"url": "https://example.invalid/nothing"},  # streamlink 非対応
        {"dates": []},
        {"dates": ["2026-13-01"]},
        {"dates": ["2026-12-11", "2026-12-11"]},
        {"start": "15:00", "end": "12:55"},
        {"start": "12:55:30"},
        {"extra": 1},                      # 知らないキー
    ],
)
def test_invalid_job(over: dict[str, Any]) -> None:
    with pytest.raises(ConfigError):
        parse_config({"jobs": [job(**over)]}, P)


def test_duplicate_id() -> None:
    with pytest.raises(ConfigError):
        parse_config({"jobs": [job(), job()]}, P)


def test_settings_relative_path_rejected() -> None:
    with pytest.raises(ConfigError):
        parse_config({"settings": {"output_dir": "rel/path"}, "jobs": [job()]}, P)


def test_unknown_top_level_key() -> None:
    with pytest.raises(ConfigError):
        parse_config({"job": [job()]}, P)


def test_plist_only_upcoming_dates() -> None:
    c = parse_config({"jobs": [job()]}, P)
    plist = build_plist(c.jobs[0], c, datetime(2026, 12, 11, 13, 0))
    assert plist is not None
    assert plist["Label"] == LABEL_PREFIX + "evening-news"
    assert plist["StartCalendarInterval"] == [{"Month": 12, "Day": 18, "Hour": 12, "Minute": 55}]
    assert plist["ProgramArguments"][1:4] == ["run", "--job", "evening-news"]


def test_plist_none_when_all_past() -> None:
    c = parse_config({"jobs": [job()]}, P)
    assert build_plist(c.jobs[0], c, datetime(2027, 1, 1)) is None


def test_label_prefix() -> None:
    c = parse_config({"jobs": [job()]}, P)
    assert label_for(c.jobs[0]).startswith(LABEL_PREFIX)


def test_decide() -> None:
    j = parse_config({"jobs": [job()]}, P).jobs[0]
    ok, _, deadline = decide(j, datetime(2026, 12, 11, 12, 55))
    assert ok and deadline == datetime(2026, 12, 11, 15, 0)
    # launchd は年を区別しないので、翌年の同じ日は対象外にする
    assert decide(j, datetime(2027, 12, 11, 12, 55))[0] is False
    # スリープ明けなどで終了時刻の後に起動したら対象外
    assert decide(j, datetime(2026, 12, 11, 15, 0))[0] is False
