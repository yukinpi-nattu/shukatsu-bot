"""ICSエクスポート。予定をiCalendar形式（RFC 5545）に変換する。

方針:
- 時刻あり予定はJST→UTCに変換して出力（VTIMEZONE同梱不要で全アプリ互換の最安全形式）
- 終了時刻は duration_min（所要時間）から計算。未設定なら1時間と仮定
- 時刻なし予定（ES締切など）は終日イベントとして出力
- UIDをイベントIDで固定 → 再インポート時に同じ予定として扱われ、重複しにくい
"""
import io
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from icalendar import Calendar, Event

from fmt import row_value

JST = ZoneInfo("Asia/Tokyo")
DEFAULT_MINUTES = 60  # 所要時間が不明な予定の仮定値


def build_ics(events) -> tuple[bytes, int]:
    """イベント行の一覧から(icsバイト列, 収録件数)を返す。日時未定はスキップ"""
    cal = Calendar()
    cal.add("prodid", "-//shukatsu-bot//JP")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", "就活")

    count = 0
    for e in events:
        if not e["event_at"]:
            continue  # 日時未定はカレンダーに入れられない
        ev = Event()
        ev.add("uid", f"shukatsu-{e['id']}@shukatsu-bot")
        ev.add("summary", f"{e['company']} {e['title']}")
        ev.add("dtstamp", datetime.now(timezone.utc))
        if len(e["event_at"]) == 16:  # "YYYY-MM-DD HH:MM" = 時刻あり
            start = datetime.strptime(e["event_at"], "%Y-%m-%d %H:%M").replace(tzinfo=JST)
            start_utc = start.astimezone(timezone.utc)
            minutes = int(row_value(e, "duration_min") or DEFAULT_MINUTES)
            ev.add("dtstart", start_utc)
            ev.add("dtend", start_utc + timedelta(minutes=minutes))
        else:  # "YYYY-MM-DD" = 終日イベント
            ev.add("dtstart", date.fromisoformat(e["event_at"][:10]))
        if e["location"]:
            ev.add("location", e["location"])
        if e["memo"]:
            ev.add("description", e["memo"])
        cal.add_component(ev)
        count += 1

    return cal.to_ical(), count


def as_discord_file(ics_bytes: bytes):
    """discord.File化（bot.py側でfile=に渡す用）"""
    import discord
    return discord.File(io.BytesIO(ics_bytes), filename="shukatsu.ics")
