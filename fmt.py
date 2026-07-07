"""表示フォーマット系ヘルパー。bot.py / reminder.py / extractor.py / ics_export.py から共用。"""
from datetime import datetime, timedelta

WEEKDAYS_JA = ["月", "火", "水", "木", "金", "土", "日"]


def row_value(e, key, default=None):
    """sqlite3.Rowから安全に値を取る（列が無い行やdictが混ざっても落ちない）"""
    try:
        return e[key]
    except (IndexError, KeyError):
        return default


def fmt_dt(event_at: str | None, duration_min: int | None = None) -> str:
    """"2026-07-15 14:00" (+30分) → "7/15(水) 14:00〜14:30"（Windowsでも動く手組み）"""
    if not event_at:
        return "日時未定"
    for pat in ("%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            d = datetime.strptime(event_at, pat)
        except ValueError:
            continue
        s = f"{d.month}/{d.day}({WEEKDAYS_JA[d.weekday()]})"
        if "%H" in pat:
            s += f" {d.strftime('%H:%M')}"
            if duration_min:  # 所要時間があれば終了時刻まで表示
                s += f"〜{(d + timedelta(minutes=duration_min)).strftime('%H:%M')}"
        return s
    return event_at  # 想定外フォーマットはそのまま出す


def fmt_event(e) -> str:
    """登録・修正の確認表示用（複数行）"""
    line = f"**{e['company']}** ／ {e['title']}\n🗓 {fmt_dt(e['event_at'], row_value(e, 'duration_min'))}"
    if e["location"]:
        line += f" ／ {e['location']}"
    if e["memo"]:
        line += f"\n📎 {e['memo']}"
    return line


def fmt_line(e) -> str:
    """一覧・通知用の1行表記"""
    line = f"{fmt_dt(e['event_at'], row_value(e, 'duration_min'))} {e['company']} {e['title']}"
    if e["location"]:
        line += f"（{e['location']}）"
    return line
