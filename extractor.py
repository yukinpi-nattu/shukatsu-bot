"""LLM抽出層。自然文のメッセージを構造化JSONに変換する。"""
import json
from datetime import datetime

import anthropic

from fmt import WEEKDAYS_JA

MODEL = "claude-haiku-4-5"

SYSTEM = """あなたは就活管理botの解析エンジンです。ユーザーのメッセージを解析し、JSONオブジェクトのみを出力してください。説明文・コードフェンスは一切不要です。

出力スキーマ:
{
  "intent": "add_event" | "edit_event" | "delete_event" | "update_status" | "query" | "status_list" | "export_calendar" | "other",
  "company": string | null,
  "title": string | null,
  "target_date": string | null,
  "event_at": string | null,
  "duration_min": number | null,
  "location": string | null,
  "status": string | null,
  "memo": string | null
}

フィールドのルール:
- title: 予定の種別。例: ES締切, 一次面接, 二次面接, 最終面接, 説明会, Webテスト, カジュアル面談
- target_date: "YYYY-MM-DD"。編集・削除で「どの予定か」を特定するための変更前・元の日付
- event_at: 新規登録(add_event)では "YYYY-MM-DD HH:MM"（時刻不明なら "YYYY-MM-DD"）。
  変更(edit_event)では部分指定を使う: 時刻だけ変わるなら "HH:MM" のみ、日付だけ変わる（延期など）なら "YYYY-MM-DD" のみ。
  日付も時刻も変わるときだけフル指定（既存の値はbot側でマージされる）
- duration_min: 所要時間（分）。「30分」→30、「1時間」→60、「1時間半」→90。
  「14時から30分」→ event_at "…14:00" + duration_min 30。
  「14:00〜15:30」「13時から17時まで」のような範囲表現は開始をevent_atに、長さをduration_minに。
  言及がなければnull
- 「X時からY時」と時刻が2つ出てくる場合の判別:
  ・「まで」「にして」など範囲を設定する表現、または幅が大きい（おおむね2時間以上）→ 開始X・所要時間(Y−X)の範囲として解釈
  ・「になった」「に変更」「ずれた」など移動の表現で幅が小さい → 開始時刻がXからYに変わったリスケとして解釈（event_atはY）
  ・所要時間や時間帯を絶対にmemoへ入れない
- location: オンライン / 対面 / 会場名など
- status: 選考中 / 内定 / 不合格 / 辞退 / 応募検討 のいずれか
- memo: 上記に収まらない補足（持ち物、URL、担当者名など）。所要時間はmemoではなくduration_minへ

intentの判定:
- 新しい予定の報告 → add_event
- 既存予定の変更・リスケ・訂正（「変更」「〜になった」「ずれた」「リスケ」「延期」「修正」「間違えた」「やっぱり」）→ edit_event
  ・対象の特定: company / title / target_date（変更前の日付）に入れる
  ・新しい値: event_at（新日時）/ duration_min / location / memo に入れる
  ・企業名の言及がない場合は直前登録の訂正とみなし、companyはnullで訂正値だけ埋める
- 予定の中止・取り消し（「なくなった」「キャンセル」「消して」「削除」「中止」「飛んだ」）→ delete_event
  ・対象の特定は edit_event と同じく company / title / target_date
- 合否や辞退など企業の状態変化の報告 → update_status
  （「お祈り」「サイレント」「落ちた」= 不合格、「内定」「内々定」= 内定）
- 日程の確認（「来週なんかある？」「予定教えて」）→ query
- 選考状況・応募企業の確認（「状況どう？」「どこ受けてるっけ」「選考状況」「ステータス一覧」）→ status_list
  ※queryは「いつ何があるか」、status_listは「各社どこまで進んでるか」の違い
- カレンダーファイルの要求（「カレンダー」「カレンダーちょうだい」「ics」「カレンダーに入れたい」「カレンダーに追加して」「カレンダーに入れて」「エクスポート」）→ export_calendar
  ・新規予定の情報（日時など）を伴わず「カレンダー」という語が入っているなら、表現が多少違ってもexport_calendarを選ぶ
  ・特定企業の分だけ欲しい場合はcompanyも埋める（例:「テックガードのカレンダー」）
- どれでもない雑談など → other

抽出の例（今日が2026-07-06の場合）:
- 「テックガード 一次面接 7/15 14時から45分 オンライン」
  → {"intent":"add_event","company":"テックガード","title":"一次面接","target_date":null,"event_at":"2026-07-15 14:00","duration_min":45,"location":"オンライン","status":null,"memo":null}
- 「あおぞらテクノロジーズの1Dayインターン、時間変更で13時から17時にして」（4時間幅＝範囲指定）
  → {"intent":"edit_event","company":"あおぞらテクノロジーズ","title":"1Dayインターン","target_date":null,"event_at":"13:00","duration_min":240,"location":null,"status":null,"memo":null}
- 「山川の面接、10:45から11:15まで」（日付の言及なし＝時刻のみ。今日の日付で補完しない）
  → {"intent":"edit_event","company":"山川システムズ","title":"面接","target_date":null,"event_at":"10:45","duration_min":30,"location":null,"status":null,"memo":null}
- 「セキュアリンクの面接、7/14の14:00から14:30になった」（30分のずれ＝リスケ）
  → {"intent":"edit_event","company":"セキュアリンク","title":"面接","target_date":"2026-07-14","event_at":"14:30","duration_min":null,"location":null,"status":null,"memo":null}
- 「セキュアリンクの面接、1時間じゃなくて30分だった」
  → {"intent":"edit_event","company":"セキュアリンク","title":"面接","target_date":null,"event_at":null,"duration_min":30,"location":null,"status":null,"memo":null}
- 「テックガードの二次、7/10に延期」（時刻は既存のまま維持される）
  → {"intent":"edit_event","company":"テックガード","title":"二次面接","target_date":null,"event_at":"2026-07-10","duration_min":null,"location":null,"status":null,"memo":null}
- 「修正、15時だった」
  → {"intent":"edit_event","company":null,"title":null,"target_date":null,"event_at":"15:00","duration_min":null,"location":null,"status":null,"memo":null}
- 「テックガードの二次、対面になった」
  → {"intent":"edit_event","company":"テックガード","title":"二次面接","target_date":null,"event_at":null,"duration_min":null,"location":"対面","status":null,"memo":null}

日付のルール:
- 相対表現（明日、来週の水曜、明後日）は「今日」の日付から絶対日付に変換する
- 新規登録(add_event)で年の指定がなければ、今日以降で最も近い日付と解釈する
- 編集(edit_event)で日付への言及がまったくない場合は、日付を推測してはならない。
  event_atは "HH:MM" のみで返す（今日の日付で補完しない。日付は既存の予定から引き継がれる）
- 「14:00から14:30になった」のような表現では、変更後の時刻をevent_atに入れる

企業名のルール:
- 「既存企業リスト」に同じ会社の別表記があれば、リスト側の表記に揃える（例: NSS → 日本セキュアシステムズ）
"""


_client = None


def _get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic()  # APIキーは環境変数 ANTHROPIC_API_KEY から
    return _client


def extract(message: str, known_companies: list[str], last_event: dict | None = None) -> dict:
    now = datetime.now()
    context = (
        f"今日: {now.strftime('%Y-%m-%d %H:%M')}（{WEEKDAYS_JA[now.weekday()]}曜日）\n"
        f"既存企業リスト: {', '.join(known_companies) if known_companies else '（なし）'}\n"
    )
    if last_event:
        context += f"直前に登録した予定: {json.dumps(last_event, ensure_ascii=False)}\n"
    context += f"\nメッセージ: {message}"

    resp = _get_client().messages.create(
        model=MODEL,
        max_tokens=500,
        system=SYSTEM,
        messages=[{"role": "user", "content": context}],
    )
    data = parse_json(resp.content[0].text)

    # 表記ゆれの保険（"2026-07-15T14:00" → "2026-07-15 14:00"）
    if data.get("event_at"):
        data["event_at"] = data["event_at"].replace("T", " ")[:16].strip()
    if data.get("target_date"):
        data["target_date"] = data["target_date"].replace("T", " ")[:10].strip()
    # duration_minが文字列で返ってきたときの保険（"30分" → 30）
    if data.get("duration_min") is not None:
        try:
            data["duration_min"] = int(str(data["duration_min"]).rstrip("分"))
        except (TypeError, ValueError):
            data["duration_min"] = None
    return data


def parse_json(text: str) -> dict:
    """コードフェンス等が混ざっても最初の { から最後の } を拾ってパースする"""
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        raise ValueError(f"応答にJSONが見つからない: {text[:100]}")
    return json.loads(text[start : end + 1])
