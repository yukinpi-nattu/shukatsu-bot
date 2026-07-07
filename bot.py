"""Discord受け口。メッセージ → LLM抽出 → intentごとにDB操作して返信。"""
import asyncio
import os
import re

import discord
from dotenv import load_dotenv

load_dotenv()

import db
import ics_export
import reminder
from extractor import extract
from fmt import fmt_dt, fmt_event, fmt_line, row_value

CHANNEL_ID = int(os.getenv("CHANNEL_ID", "0"))  # リマインドの送信先チャンネル

intents = discord.Intents.default()
intents.message_content = True
client = discord.Client(intents=intents)

# 削除/編集の候補が複数あったときの選択待ち状態
# 例: {"action": "delete", "ids": [3, 7], "changes": {}}
pending: dict | None = None

STATUS_ORDER = ["内定", "選考中", "応募検討", "不合格", "辞退"]
STATUS_EMOJI = {"内定": "🎉", "選考中": "🏃", "応募検討": "📝", "不合格": "🙏", "辞退": "👋"}


def parse_choice(text: str) -> int | None:
    """「2」「2番」みたいな番号選択の返信をパース"""
    m = re.fullmatch(r"(\d{1,2})\s*番?", text.strip())
    return int(m.group(1)) if m else None


def current_last_event():
    """「修正」の対象になる予定。metaに永続化したIDを優先し、
    消えていたら最後に登録された予定にフォールバック（bot再起動しても消えない）"""
    v = db.get_meta("last_event_id")
    if v:
        e = db.get_event(int(v))
        if e:
            return e
    return db.latest_event()


def touch(event_id: int):
    """最後に触った予定として記録（再起動をまたいで残る）"""
    db.set_meta("last_event_id", str(event_id))


def find_targets(company: str, title: str | None, target_date: str | None):
    """編集・削除対象の検索。絞りすぎて0件なら条件を緩めて再検索"""
    hits = db.find_events(company=company, title=title, on_date=target_date)
    if not hits and target_date:
        hits = db.find_events(company=company, title=title)
    if not hits and title:
        hits = db.find_events(company=company)
    return hits


def merge_event_at(current: str | None, new: str) -> str:
    """部分的な日時変更を既存値とマージする。
    "17:00"（時刻のみ）→ 既存の日付 + 新時刻
    "2026-07-10"（日付のみ）→ 新日付 + 既存の時刻（あれば維持＝延期対応）
    フル指定はそのまま"""
    new = new.strip()
    if re.fullmatch(r"\d{1,2}:\d{2}", new):  # 時刻のみ
        if current and len(current) >= 10:
            return f"{current[:10]} {new.zfill(5)}"
        return new
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", new):  # 日付のみ
        if current and len(current) == 16:
            return f"{new} {current[11:]}"
        return new
    return new


def apply_edit(event_id: int, changes: dict):
    """変更を適用して(変更前, 変更後)の行を返す"""
    before = db.get_event(event_id)
    if "event_at" in changes:
        changes = {**changes,
                   "event_at": merge_event_at(before["event_at"] if before else None, changes["event_at"])}
    db.update_event(event_id, **changes)
    touch(event_id)
    return before, db.get_event(event_id)


def edit_reply(before, after) -> str:
    """変更確認の返信。日時が変わったときは before → after の差分を見せる
    （抽出ミスで日付が意図せず動いたとき、一目で気づけるように）"""
    old_dt = fmt_dt(before["event_at"], row_value(before, "duration_min")) if before else None
    new_dt = fmt_dt(after["event_at"], row_value(after, "duration_min"))
    dt_line = f"🗓 {old_dt} → {new_dt}" if (old_dt and old_dt != new_dt) else f"🗓 {new_dt}"
    if after["location"]:
        dt_line += f" ／ {after['location']}"
    lines = ["✏️ 変更した", f"**{after['company']}** ／ {after['title']}", dt_line]
    if after["memo"]:
        lines.append(f"📎 {after['memo']}")
    return "\n".join(lines)


@client.event
async def on_ready():
    db.init_db()
    if CHANNEL_ID:
        reminder.setup(client, CHANNEL_ID)
    else:
        print("⚠ CHANNEL_ID未設定。リマインダーは無効（.envに追加して再起動して）")
    print(f"ログイン成功: {client.user}")


@client.event
async def on_message(message):
    global pending
    if message.author.bot:
        return

    # 候補選択の番号返信（LLMを介さないショートカット）
    if pending:
        choice = parse_choice(message.content)
        if choice is not None:
            if 1 <= choice <= len(pending["ids"]):
                eid = pending["ids"][choice - 1]
                if pending["action"] == "delete":
                    e = db.get_event(eid)
                    db.delete_event(eid)
                    await message.channel.send(f"🗑 削除した\n{fmt_event(e)}")
                else:  # edit
                    before, after = apply_edit(eid, pending["changes"])
                    await message.channel.send(edit_reply(before, after))
                pending = None
            else:
                await message.channel.send(f"1〜{len(pending['ids'])}の番号で指定して")
            return
        pending = None  # 番号以外が来たら選択待ちを解除して通常処理へ

    last = current_last_event()
    async with message.channel.typing():
        try:
            # extract()は同期処理なので、イベントループを止めないよう別スレッドで
            data = await asyncio.to_thread(
                extract, message.content, db.company_names(),
                {"company": last["company"], "title": last["title"],
                 "event_at": last["event_at"], "location": last["location"]} if last else None,
            )
        except Exception as e:
            await message.channel.send(f"⚠️ 解析エラー: {e}")
            return

    intent = data.get("intent")

    if intent == "add_event":
        if not data.get("company") or not data.get("title"):
            await message.channel.send("🤔 企業名か内容が読み取れなかった。例：「MBSD 一次面接 7/15 14時」")
            return
        eid = db.add_event(
            data["company"], data["title"],
            data.get("event_at"), data.get("location"), data.get("memo"),
            data.get("duration_min"),
        )
        touch(eid)
        await message.channel.send(f"📝 登録した\n{fmt_event(db.get_event(eid))}\n違ってたら「修正 〜」って送って")

    elif intent == "edit_event":
        changes = {k: data.get(k) for k in ("event_at", "duration_min", "location", "memo") if data.get(k)}
        if data.get("company"):
            # 企業名あり → 狙い撃ち編集（削除と同じ検索ロジック）
            if not changes:
                await message.channel.send("🤔 何をどう変えるか読み取れなかった（新しい日時や場所を入れて送って）")
                return
            hits = find_targets(data["company"], data.get("title"), data.get("target_date"))
            if not hits:
                await message.channel.send(f"🤔 {data['company']}の変更できる予定が見つからない")
            elif len(hits) == 1:
                before, after = apply_edit(hits[0]["id"], changes)
                await message.channel.send(edit_reply(before, after))
            else:
                pending = {"action": "edit", "ids": [e["id"] for e in hits], "changes": changes}
                lines = ["どれを変更する？番号だけ返して"]
                lines += [f"{i}. {fmt_line(e)}" for i, e in enumerate(hits, 1)]
                await message.channel.send("\n".join(lines))
        else:
            # 企業名なし → 直前に登録/編集した予定の訂正
            if data.get("title"):
                changes["title"] = data["title"]  # このモードではtitleも訂正値として扱う
            if last is None:
                await message.channel.send("🤔 修正対象が見つからない（まだ予定が1件もないかも）")
                return
            if not changes:
                await message.channel.send("🤔 何をどう変えるか読み取れなかった")
                return
            before, after = apply_edit(last["id"], changes)
            await message.channel.send(edit_reply(before, after))

    elif intent == "delete_event":
        if not data.get("company"):
            await message.channel.send("🤔 どの企業の予定を消すか読み取れなかった")
            return
        hits = find_targets(data["company"], data.get("title"), data.get("target_date"))
        if not hits:
            await message.channel.send(f"🤔 {data['company']}の消せる予定が見つからない")
        elif len(hits) == 1:
            e = hits[0]
            db.delete_event(e["id"])
            await message.channel.send(f"🗑 削除した\n{fmt_event(e)}")
        else:
            pending = {"action": "delete", "ids": [e["id"] for e in hits], "changes": {}}
            lines = ["どれを消す？番号だけ返して"]
            lines += [f"{i}. {fmt_line(e)}" for i, e in enumerate(hits, 1)]
            await message.channel.send("\n".join(lines))

    elif intent == "update_status":
        if not data.get("company") or not data.get("status"):
            await message.channel.send("🤔 どの企業のステータス変更か読み取れなかった")
            return
        db.update_status(data["company"], data["status"])
        emoji = STATUS_EMOJI.get(data["status"], "🔄")
        await message.channel.send(f"{emoji} **{data['company']}** → {data['status']}")

    elif intent == "query":
        events = db.upcoming_events(days=30)
        if not events:
            await message.channel.send("📅 直近30日の予定はなし")
            return
        lines = ["📅 **直近の予定**"] + [fmt_line(e) for e in events]
        await message.channel.send("\n".join(lines))

    elif intent == "status_list":
        rows = db.all_companies()
        if not rows:
            await message.channel.send("📊 まだ企業が登録されてない")
            return
        groups: dict[str, list[str]] = {}
        for r in rows:
            groups.setdefault(r["status"], []).append(r["name"])
        lines = [f"📊 **選考状況**（全{len(rows)}社）"]
        # 定義済みの順で出し、想定外ステータスがあれば最後に回す
        for st in STATUS_ORDER + [s for s in groups if s not in STATUS_ORDER]:
            if st in groups:
                names = groups[st]
                lines.append(f"{STATUS_EMOJI.get(st, '・')} **{st}**（{len(names)}）: {', '.join(names)}")
        await message.channel.send("\n".join(lines))

    elif intent == "export_calendar":
        # 企業指定があればその企業だけ、なければ全企業の未来の予定
        events = db.find_events(company=data.get("company"))
        ics_bytes, count = ics_export.build_ics(events)
        if count == 0:
            await message.channel.send("📅 カレンダーに入れられる予定（日時あり）がまだない")
            return
        target = f"{data['company']}の" if data.get("company") else ""
        await message.channel.send(
            f"📆 {target}これから先の予定 {count}件分。開いてカレンダーに追加して",
            file=ics_export.as_discord_file(ics_bytes),
        )

    else:  # other
        await message.channel.send("🤔 登録として読み取れなかった。予定なら「企業名＋内容＋日時」で送って")


if __name__ == "__main__":
    client.run(os.getenv("DISCORD_TOKEN"))
