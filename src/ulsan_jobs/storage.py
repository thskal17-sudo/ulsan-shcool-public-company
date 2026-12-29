"""SQLite 저장소: 한 번 본 공고를 기억해서 '신규'를 판정하고, 수집 이력을 남긴다.

신규 판정은 '처음 본 시각'이 아니라 '아직 메일로 보내지 않았는가(reported_at IS NULL)'로 한다.
메일 발송이 실패하면 다음 실행 때 다시 신규로 잡혀서 공고를 놓치지 않는다.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from .models import Posting, SourceResult

SCHEMA = """
CREATE TABLE IF NOT EXISTS postings (
    uid           TEXT PRIMARY KEY,
    source_id     TEXT NOT NULL,
    post_key      TEXT,
    org_name      TEXT,
    org_type      TEXT,
    district      TEXT,
    title         TEXT NOT NULL,
    url           TEXT NOT NULL,
    posted_date   TEXT,
    deadline      TEXT,
    category      TEXT,
    status        TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at  TEXT NOT NULL,
    reported_at   TEXT,
    info          TEXT
);
CREATE INDEX IF NOT EXISTS idx_postings_reported ON postings(reported_at);
CREATE TABLE IF NOT EXISTS source_runs (
    run_at    TEXT NOT NULL,
    source_id TEXT NOT NULL,
    state     TEXT NOT NULL,
    fetched   INTEGER NOT NULL,
    matched   INTEGER NOT NULL,
    new       INTEGER NOT NULL,
    error     TEXT
);
-- 보낸 메일 (kind: 정기 = 그날의 전체 메일, 보충 = 새 공고만 더 알린 메일)
CREATE TABLE IF NOT EXISTS mail_log (
    sent_at   TEXT NOT NULL,
    kind      TEXT NOT NULL,
    new       INTEGER NOT NULL
);
-- 나이스에서 찾은 학교 → 구·군 (school_district.py). 여러 구면 '남구,북구', '' = 찾지 못함 (다시 묻지 않음)
CREATE TABLE IF NOT EXISTS school_districts (
    school     TEXT PRIMARY KEY,
    district   TEXT NOT NULL,
    checked_at TEXT NOT NULL
);
"""


CLOSED = "결과발표"  # 결과공고가 올라와 모집이 끝난 공고
EXCLUDED = "제외"  # 모집공고로 저장했지만 지금 규칙으로는 강사 공고가 아닌 글


def _d(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


class Store:
    def __init__(self, path: Path | str):
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        columns = {r["name"] for r in self.conn.execute("PRAGMA table_info(postings)")}
        if "info" not in columns:  # 강사잇다 양식용 칸이 생기기 전의 DB
            self.conn.execute("ALTER TABLE postings ADD COLUMN info TEXT")
        self._fix_stored_future_years()

    def _fix_stored_future_years(self) -> None:
        """처음 본 날보다 300일 넘게 뒤인 마감일은 학교가 연도를 한 해 뒤로 적은 것 (dates.fix_future_year 와 같은 기준).
        보정을 넣기 전에 저장돼 목록에서 이미 내려간 글도 고친다 (범서고 대체인력 '2027-12-28', 2026-12-19). 고친 뒤에는 다시 안 걸린다."""
        self.conn.execute(
            """UPDATE postings SET deadline = date(deadline, '-1 year')
               WHERE deadline > date(substr(first_seen_at, 1, 10), '+300 days')
                 AND date(deadline, '-1 year') >= date(substr(first_seen_at, 1, 10), '-300 days')"""
        )

    def close(self) -> None:
        self.conn.commit()
        self.conn.close()

    def title_of(self, uid: str) -> str | None:
        row = self.conn.execute("SELECT title FROM postings WHERE uid = ?", (uid,)).fetchone()
        return row[0] if row else None

    def upsert(self, p: Posting, now: datetime) -> bool:
        """저장하고, 처음 보는 공고면 True."""
        ts = now.isoformat(timespec="seconds")
        row = self.conn.execute("SELECT uid FROM postings WHERE uid = ?", (p.uid,)).fetchone()
        if row is None:
            self.conn.execute(
                """INSERT INTO postings (uid, source_id, post_key, org_name, org_type, district, title, url,
                       posted_date, deadline, category, status, first_seen_at, last_seen_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (p.uid, p.source_id, p.post_key, p.org_name, p.org_type, p.district, p.title, p.url,
                 _iso(p.posted_date), _iso(p.deadline), p.category, p.status, ts, ts),
            )
            return True
        self.conn.execute(
            """UPDATE postings SET title = ?, url = ?, category = ?, last_seen_at = ?,
                   status = CASE WHEN status = ? THEN status ELSE ? END,
                   org_name = COALESCE(NULLIF(?, ''), org_name),
                   posted_date = COALESCE(posted_date, ?),
                   deadline = COALESCE(?, deadline)
               WHERE uid = ?""",
            (p.title, p.url, p.category, ts, CLOSED, p.status, p.org_name, _iso(p.posted_date), _iso(p.deadline),
             p.uid),
        )
        return False

    def open_postings(self, source_id: str, since: date) -> list[Posting]:
        """아직 모집중으로 알고 있는 이 소스의 최근 공고."""
        rows = self.conn.execute(
            """SELECT * FROM postings WHERE source_id = ? AND status = '모집중'
                 AND COALESCE(posted_date, substr(first_seen_at, 1, 10)) >= ?""",
            (source_id, since.isoformat()),
        )
        return [_to_posting(r) for r in rows]

    def mark_closed(self, uid: str) -> None:
        """결과공고가 올라와 모집이 끝난 공고로 표시 (신규·진행중에서 빠진다)."""
        self.conn.execute("UPDATE postings SET status = ? WHERE uid = ?", (CLOSED, uid))

    def close_if_open(self, uid: str, status: str = CLOSED) -> str | None:
        """전에 모집공고로 저장했지만 지금 규칙으로는 결과공고(또는 강사 공고가 아닌 글)인 글을 닫는다.
        닫았으면 그 제목. 규칙이 다시 바뀌어 모집공고로 판정되면 upsert 가 '모집중'으로 되돌린다 (결과발표 제외)."""
        row = self.conn.execute("SELECT title FROM postings WHERE uid = ? AND status = '모집중'", (uid,)).fetchone()
        if row is None:
            return None
        self.conn.execute("UPDATE postings SET status = ? WHERE uid = ?", (status, uid))
        return row[0]

    def detail_state(self, uid: str) -> tuple[date | None, dict | None, str]:
        """저장된 마감일·공고문 정보·상태 (정보가 None 이면 아직 공고문을 안 봄)."""
        row = self.conn.execute("SELECT deadline, info, status FROM postings WHERE uid = ?", (uid,)).fetchone()
        if row is None:
            return None, None, ""
        return _d(row["deadline"]), json.loads(row["info"]) if row["info"] else None, row["status"] or ""

    def set_info(self, uid: str, info: dict) -> None:
        self.conn.execute("UPDATE postings SET info = ? WHERE uid = ?", (json.dumps(info, ensure_ascii=False), uid))

    def set_title(self, uid: str, title: str) -> None:
        self.conn.execute("UPDATE postings SET title = ? WHERE uid = ?", (title, uid))

    def set_deadline(self, uid: str, deadline: date) -> None:
        self.conn.execute("UPDATE postings SET deadline = ? WHERE uid = ?", (_iso(deadline), uid))

    def set_posted(self, uid: str, posted: date) -> None:
        self.conn.execute("UPDATE postings SET posted_date = ? WHERE uid = ?", (_iso(posted), uid))

    def unreported(self) -> list[Posting]:
        rows = self.conn.execute("SELECT * FROM postings WHERE reported_at IS NULL ORDER BY first_seen_at")
        return [_to_posting(r) for r in rows]

    def mark_reported(self, uids: list[str], now: datetime) -> None:
        ts = now.isoformat(timespec="seconds")
        self.conn.executemany("UPDATE postings SET reported_at = ? WHERE uid = ?", [(ts, u) for u in uids])

    def active(self, today: date, max_age_days: int, statuses: tuple[str, ...] = ("모집중",)) -> list[Posting]:
        """마감 전이거나, 마감일을 모르지만 최근 게시된 공고."""
        cutoff = (today - timedelta(days=max_age_days)).isoformat()
        marks = ",".join("?" for _ in statuses)
        rows = self.conn.execute(
            f"""SELECT * FROM postings
                WHERE status IN ({marks})
                  AND (deadline >= ?
                       OR (deadline IS NULL AND COALESCE(posted_date, substr(first_seen_at, 1, 10)) >= ?))""",
            (*statuses, today.isoformat(), cutoff),
        )
        return [_to_posting(r) for r in rows]

    def log_runs(self, results: list[SourceResult], now: datetime) -> None:
        ts = now.isoformat(timespec="seconds")
        self.conn.executemany(
            "INSERT INTO source_runs VALUES (?, ?, ?, ?, ?, ?, ?)",
            [(ts, r.source_id, r.state, r.fetched, r.matched, r.new, r.error) for r in results],
        )

    def log_mail(self, now: datetime, kind: str, new: int) -> None:
        self.conn.execute("INSERT INTO mail_log VALUES (?, ?, ?)", (now.isoformat(timespec="seconds"), kind, new))

    def mailed_on(self, day: date) -> bool:
        """그날(KST) 정기 메일을 이미 보냈는가."""
        row = self.conn.execute(
            "SELECT 1 FROM mail_log WHERE kind = '정기' AND substr(sent_at, 1, 10) = ? LIMIT 1", (day.isoformat(),)
        ).fetchone()
        return row is not None

    def school_district(self, school: str) -> str | None:
        """나이스에서 찾아 둔 학교의 구·군 (여러 구면 '남구,북구'). 물어본 적 없으면 None, 찾지 못했으면 ''."""
        row = self.conn.execute("SELECT district FROM school_districts WHERE school = ?", (school,)).fetchone()
        return None if row is None else row["district"]

    def set_school_district(self, school: str, district: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO school_districts VALUES (?, ?, ?)",
            (school, district, datetime.now().isoformat(timespec="seconds")),
        )

    def commit(self) -> None:
        self.conn.commit()


def _to_posting(r: sqlite3.Row) -> Posting:
    return Posting(
        source_id=r["source_id"],
        title=r["title"],
        url=r["url"],
        post_key=r["post_key"] or "",
        org_name=r["org_name"] or "",
        org_type=r["org_type"] or "",
        district=r["district"] or "",
        posted_date=_d(r["posted_date"]),
        deadline=_d(r["deadline"]),
        category=r["category"] or "",
        status=r["status"] or "",
        info=json.loads(r["info"]) if r["info"] else None,
    )
