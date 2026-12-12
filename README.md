# web-dvr

設定ファイルに書いた予約どおりに、ライブ配信を録画してこのマシンに保存する。設計は [docs/design.md](docs/design.md) にある。

## 使い方

予約は `~/.config/web-dvr/config.toml` に書く（git では管理しない。書き方は [config.example.toml](config.example.toml)）。変えたら次を実行する。

```sh
~/dev/web-dvr/.venv/bin/web-dvr check   # 設定ファイルを検査し、これからの予約を表示する
~/dev/web-dvr/.venv/bin/web-dvr sync    # LaunchAgent を作り直して読み込む
```

`sync` は、予約1件につき LaunchAgent `com.yuki.web-dvr.<id>` を1つ作る。録画する日が残っていない予約や、設定から消した予約の LaunchAgent は消す。

| 場所 | 中身 |
|---|---|
| `~/Movies/web-dvr/<title>/<日付>_<title>.mp4` | 録画 |
| `~/Movies/web-dvr/.parts/` | mp4 にまとめるのに失敗したときに残る部分ファイル |
| `~/Library/Logs/web-dvr/runs.log` | 1回につき1行（日時・id・結果・長さ・サイズ・理由・保存先・ログのファイル名。タブ区切り） |
| `~/Library/Logs/web-dvr/<日時>_<id>.log` | 実行ごとの詳しいログ（streamlink と ffmpeg の出力を含む） |
| `~/Library/Logs/web-dvr/launchd-<id>.log` | Python が起動する前に落ちたときの出力 |

結果は次のどれか。

| 結果 | 意味 |
|---|---|
| 成功 | mp4 を保存した |
| 配信なし | 終了時刻までに配信が始まらなかった（休講・URLの誤りなど） |
| 失敗 | 事前確認（空き容量・ffmpeg）、mp4 へのまとめ、想定外のエラーのどれか。理由は runs.log と実行ごとのログにある |
| 対象外 | 予約の日付ではない（launchd は年を区別しないので、翌年の同じ月日にも起動する）、または終了時刻の後に起動した |

## 開発

```sh
cd ~/dev/web-dvr
~/.local/bin/uv sync
~/.local/bin/uv run mypy     # 型検査（strict）
~/.local/bin/uv run pytest   # テスト
```

## セットアップ（このマシンで実施済み）

1. uv を `~/.local/bin` に入れる：`curl -LsSf https://astral.sh/uv/install.sh -o uv-install.sh` で取得して中身を確かめ、`UV_NO_MODIFY_PATH=1 sh uv-install.sh`
2. ffmpeg と ffprobe を `~/.local/bin` に入れる：https://evermeet.cx/ffmpeg/ から Intel 用の zip を取得して展開する
3. `uv sync` で `.venv` を作る（Python 3.13 と streamlink が入る）
4. `~/.config/web-dvr/config.toml` を書き、`web-dvr sync` を実行する

## 動作確認の記録

- 2026-12-09：Twitch のライブ配信を74秒録画した。720p30（1280×720・30fps）、音声 AAC 48kHz、8.1MB。終了時刻に止まり、mp4 にまとまった
- 2026-12-09：HLS の公開テスト配信で、つなぎ直し（部分ファイル2個）と mp4 へのまとめを確かめた
- 2026-12-09：launchd の予定の時刻から起動し、`~/Movies` に保存できることを確かめた
- 2026-12-11：予約の時刻から起動し、配信が始まるまで約14分待ってから録画した。配信が終わった後も終了時刻までつなぎ直しを待ち、1時間23分39秒（720p30、706MB）を1つの mp4 に保存した
