"""SQLite層。企業(companies)・予定(events)・状態(meta)の3テーブル構成。"""
import sqlite3
from datetime import datetime
from pathlib import Path

DB_PATH = Path(__file__).parent / "shukatsu.db"
BACKUP_DIR = Path(__file__).parent / "backup"


def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row  # カラム名でアクセスできるように
    return conn


def init_db():
    with get_conn() as conn:
        conn.executescript("""
        CREATE TABLE IF NOT EXISTS companies (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            name       TEXT UNIQUE NOT NULL,
            status     TEXT NOT NULL DEFAULT '選考中',
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE IF NOT EXISTS events (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            company_id   INTEGER NOT NULL REFERENCES companies(id),
            title        TEXT NOT NULL,
            event_at     TEXT,             -- "YYYY-MM-DD HH:MM" または "YYYY-MM-DD"
            duration_min INTEGER,          -- 所要時間（分）。不明ならNULL
            location     TEXT,
            memo         TEXT,
            notified     INTEGER NOT NULL DEFAULT 0,  -- 直前リマインド送信済みフラグ
            created_at   TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
        """)
        # 旧スキーマDB向けマイグレーション（無い列を足していく）
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(events)")}
        if "notified" not in cols:
            conn.execute("ALTER TABLE events ADD COLUMN notified INTEGER NOT NULL DEFAULT 0")
        if "duration_min" not in cols:
            conn.execute("ALTER TABLE events ADD COLUMN duration_min INTEGER")


# ---------- meta（再起動をまたいで残したい状態） ----------

def set_meta(key: str, value: str):
    with get_conn() as conn:
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def get_meta(key: str) -> str | None:
    with get_conn() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None


def backup_db(keep: int = 14) -> Path:
    """SQLiteのオンラインバックアップAPIで安全に複製し、直近keep世代だけ残す。

    単純なファイルコピーだと書き込み途中のDBを壊れた状態で写す恐れがあるため、
    トランザクション整合性が保証されるConnection.backup()を使う。
    """
    BACKUP_DIR.mkdir(exist_ok=True)
    dest = BACKUP_DIR / f"shukatsu_{datetime.now():%Y%m%d}.db"
    src, dst = get_conn(), sqlite3.connect(dest)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    for old in sorted(BACKUP_DIR.glob("shukatsu_*.db"))[:-keep]:
        old.unlink()
    return dest


def get_or_create_company(name: str) -> int:
    with get_conn() as conn:
        row = conn.execute("SELECT id FROM companies WHERE name = ?", (name,)).fetchone()
        if row:
            return row["id"]
        cur = conn.execute("INSERT INTO companies (name) VALUES (?)", (name,))
        return cur.lastrowid


def company_names() -> list[str]:
    """LLMに渡す既存企業リスト（表記ゆれ吸収用）"""
    with get_conn() as conn:
        return [r["name"] for r in conn.execute("SELECT name FROM companies ORDER BY name")]


def all_companies():
    """選考ステータス一覧用"""
    with get_conn() as conn:
        return conn.execute("SELECT name, status FROM companies ORDER BY name").fetchall()


def add_event(company: str, title: str, event_at=None, location=None,
              memo=None, duration_min=None) -> int:
    cid = get_or_create_company(company)
    with get_conn() as conn:
        cur = conn.execute(
            """INSERT INTO events (company_id, title, event_at, location, memo, duration_min)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (cid, title, event_at, location, memo, duration_min),
        )
        return cur.lastrowid


def update_event(event_id: int, **fields):
    """予定の編集。カラム名はホワイトリスト方式（値は必ずプレースホルダ経由）"""
    allowed = {"title", "event_at", "location", "memo", "duration_min"}
    sets = {k: v for k, v in fields.items() if k in allowed and v is not None}
    if not sets:
        return
    if "event_at" in sets:
        sets["notified"] = 0  # 日時が変わったら直前リマインドを打ち直す
    set_clause = ", ".join(f"{col} = ?" for col in sets)  # colはallowed由来なので安全
    with get_conn() as conn:
        conn.execute(f"UPDATE events SET {set_clause} WHERE id = ?", (*sets.values(), event_id))


def get_event(event_id: int):
    with get_conn() as conn:
        return conn.execute(
            """SELECT e.*, c.name AS company
               FROM events e JOIN companies c ON c.id = e.company_id
               WHERE e.id = ?""",
            (event_id,),
        ).fetchone()


def latest_event():
    """最後に登録された予定（metaが指す予定が消えていたときのフォールバック）"""
    with get_conn() as conn:
        return conn.execute(
            """SELECT e.*, c.name AS company
               FROM events e JOIN companies c ON c.id = e.company_id
               ORDER BY e.id DESC LIMIT 1"""
        ).fetchone()


def find_events(company: str | None = None, title: str | None = None,
                on_date: str | None = None, future_only: bool = True):
    """編集・削除・エクスポート対象の検索。titleは部分一致"""
    q = """SELECT e.*, c.name AS company
           FROM events e JOIN companies c ON c.id = e.company_id
           WHERE 1=1"""
    params: list = []
    if company:
        q += " AND c.name = ?"
        params.append(company)
    if title:
        q += " AND e.title LIKE ?"
        params.append(f"%{title}%")
    if on_date:
        q += " AND date(e.event_at) = date(?)"
        params.append(on_date)
    if future_only:
        q += " AND (e.event_at IS NULL OR date(e.event_at) >= date('now', 'localtime'))"
    q += " ORDER BY e.event_at"
    with get_conn() as conn:
        return conn.execute(q, params).fetchall()


def delete_event(event_id: int):
    with get_conn() as conn:
        conn.execute("DELETE FROM events WHERE id = ?", (event_id,))


def update_status(company: str, status: str):
    cid = get_or_create_company(company)
    with get_conn() as conn:
        conn.execute(
            "UPDATE companies SET status = ?, updated_at = datetime('now', 'localtime') WHERE id = ?",
            (status, cid),
        )


def upcoming_events(days: int = 30):
    """まだ終わっていない予定（進行中を含む）。
    時刻あり: 開始＋所要時間（未設定は60分仮定）を過ぎたら一覧から消える
    終日（日付のみ）: その日が終わるまで出る"""
    with get_conn() as conn:
        return conn.execute(
            """SELECT e.*, c.name AS company
               FROM events e JOIN companies c ON c.id = e.company_id
               WHERE e.event_at IS NOT NULL
                 AND date(e.event_at) <= date('now', 'localtime', ?)
                 AND (
                   (length(e.event_at) = 16
                    AND datetime(e.event_at, '+' || COALESCE(e.duration_min, 60) || ' minutes')
                        >= datetime('now', 'localtime'))
                   OR
                   (length(e.event_at) = 10
                    AND date(e.event_at) >= date('now', 'localtime'))
                 )
               ORDER BY e.event_at""",
            (f"+{days} days",),
        ).fetchall()


def events_on(days_ahead: int):
    """今日からちょうどN日後の予定（0=今日、1=明日、3=3日後）。朝ダイジェスト用"""
    with get_conn() as conn:
        return conn.execute(
            """SELECT e.*, c.name AS company
               FROM events e JOIN companies c ON c.id = e.company_id
               WHERE e.event_at IS NOT NULL
                 AND date(e.event_at) = date('now', 'localtime', ?)
               ORDER BY e.event_at""",
            (f"+{days_ahead} days",),
        ).fetchall()


def events_starting_within(minutes: int):
    """今からN分以内に始まる、未通知かつ時刻ありの予定。直前リマインド用"""
    with get_conn() as conn:
        return conn.execute(
            """SELECT e.*, c.name AS company
               FROM events e JOIN companies c ON c.id = e.company_id
               WHERE e.event_at IS NOT NULL AND length(e.event_at) = 16
                 AND e.notified = 0
                 AND datetime(e.event_at) BETWEEN datetime('now', 'localtime')
                                              AND datetime('now', 'localtime', ?)
               ORDER BY e.event_at""",
            (f"+{minutes} minutes",),
        ).fetchall()


def mark_notified(event_id: int):
    with get_conn() as conn:
        conn.execute("UPDATE events SET notified = 1 WHERE id = ?", (event_id,))
