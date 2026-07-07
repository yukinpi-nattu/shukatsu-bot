"""定期通知とDBバックアップ。

- 毎朝8:00: 今日/明日/3日後のダイジェスト
- 10分ごと: 開始1時間前リマインド
- 毎日3:00: DBバックアップ（起動時にも1回実行）

discord.py内蔵のtasksループを使用。時刻指定はtzinfo必須な点に注意
（naiveなtimeを渡すとUTC扱いになり、日本時間の朝8時が17時になる）。
"""
import datetime as dt
from zoneinfo import ZoneInfo  # Windowsでは pip install tzdata が必要

import discord
from discord.ext import tasks

import db
from fmt import fmt_line

JST = ZoneInfo("Asia/Tokyo")
MORNING = dt.time(hour=8, minute=0, tzinfo=JST)      # ダイジェスト送信時刻
BACKUP_TIME = dt.time(hour=3, minute=0, tzinfo=JST)  # バックアップ時刻
CHECK_INTERVAL_MIN = 10   # 直前リマインドの巡回間隔
LEAD_MINUTES = 60         # 何分前に知らせるか

_started = False


def setup(client: discord.Client, channel_id: int):
    """on_readyから呼ぶ。再接続でon_readyが複数回走っても二重起動しないようガード"""
    global _started
    if _started:
        return
    _started = True

    async def send(text: str):
        channel = client.get_channel(channel_id)
        if channel is None:
            print(f"⚠ 通知チャンネルが見つからない: {channel_id}")
            return
        await channel.send(text)

    @tasks.loop(time=MORNING)
    async def morning_digest():
        # 例外でループが死なないように全体をtry/exceptで包む
        try:
            today, d1, d3 = db.events_on(0), db.events_on(1), db.events_on(3)
            if not (today or d1 or d3):
                return  # 通知疲れ防止で無音。毎日鳴らしたいならここをsend()に変える
            now = dt.datetime.now(JST)
            lines = [f"☀️ おはよう。{now.month}/{now.day} のまとめ"]
            for label, events in (("📌 **今日**", today), ("⚠️ **明日**", d1), ("🔔 **3日後**", d3)):
                if events:
                    lines.append(label)
                    lines += [f"・{fmt_line(e)}" for e in events]
            await send("\n".join(lines))
        except Exception as e:
            print(f"morning_digest error: {e!r}")

    @tasks.loop(minutes=CHECK_INTERVAL_MIN)
    async def hour_before():
        try:
            for e in db.events_starting_within(LEAD_MINUTES):
                await send(f"⏰ まもなく開始\n・{fmt_line(e)}")
                db.mark_notified(e["id"])  # 送信済みにして二重通知を防ぐ
        except Exception as ex:
            print(f"hour_before error: {ex!r}")

    @tasks.loop(time=BACKUP_TIME)
    async def daily_backup():
        try:
            dest = db.backup_db()
            print(f"バックアップ完了: {dest}")
        except Exception as e:
            # バックアップの失敗だけは黙って流すと危険なのでDiscordに知らせる
            await send(f"⚠️ DBバックアップ失敗: {e!r}")

    # 起動時にも1回バックアップ（初回動作確認も兼ねる）
    try:
        print(f"起動時バックアップ: {db.backup_db()}")
    except Exception as e:
        print(f"起動時バックアップ失敗: {e!r}")

    morning_digest.start()
    hour_before.start()
    daily_backup.start()
    print(f"リマインダー起動: 毎朝{MORNING.hour}:{MORNING.minute:02d}ダイジェスト / "
          f"{CHECK_INTERVAL_MIN}分ごと直前チェック / 毎日{BACKUP_TIME.hour}:00バックアップ")
