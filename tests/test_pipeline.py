import shutil
from datetime import date, datetime
from pathlib import Path

import pytest
from openpyxl import load_workbook

from ulsan_jobs import pipeline
from ulsan_jobs.collectors import COLLECTORS, Collector
from ulsan_jobs.models import KST, Posting
from ulsan_jobs.storage import Store

ROOT = Path(__file__).resolve().parent.parent

SOURCES_YAML = """
max_phase: 1
sources:
  - id: fake
    name: 가짜 게시판
    org_type: 교육청·학교
    district: 울산전체
    collector: fake
    url: https://example.org/list
    keyword_filter: true
    phase: 1
    enabled: true
  - id: broken
    name: 고장난 게시판
    org_type: 지자체
    collector: fake_broken
    url: https://example.org/broken
    phase: 1
    enabled: true
  - id: later
    name: 다음 단계 게시판
    collector: fake
    url: https://example.org/later
    phase: 2
    enabled: true
"""

POSTS = [
    # 신규·마감 전
    Posting("fake", "방과후 독서논술 강사 모집", "https://example.org/1", "1", "척과초등학교", deadline=date(2026, 10, 1)),
    # 마감임박
    Posting("fake", "수영 강사 모집", "https://example.org/2", "2", "울산시설공단", deadline=date(2026, 9, 28)),
    # 이미 마감 → 신규 아님
    Posting("fake", "늘봄 강사 모집", "https://example.org/3", "3", "남목초등학교", deadline=date(2026, 9, 20)),
    # 강사 공고 아님
    Posting("fake", "기간제 교원 채용", "https://example.org/4", "4", "대현중학교"),
]


class FakeCollector(Collector):
    def collect(self):
        return [Posting(**{**p.__dict__}) for p in POSTS]


class BrokenCollector(Collector):
    def collect(self):
        raise ConnectionError("접속 실패")


@pytest.fixture
def env(tmp_path, monkeypatch):
    config = tmp_path / "config"
    config.mkdir()
    (config / "sources.yaml").write_text(SOURCES_YAML, encoding="utf-8")
    shutil.copy(ROOT / "config" / "keywords.yaml", config / "keywords.yaml")
    monkeypatch.setitem(COLLECTORS, "fake", FakeCollector)
    monkeypatch.setitem(COLLECTORS, "fake_broken", BrokenCollector)
    sent = []
    monkeypatch.setattr(pipeline, "send", lambda cfg, msg: sent.append(msg))
    monkeypatch.setenv("SMTP_USER", "me@example.org")
    monkeypatch.setenv("SMTP_APP_PASSWORD", "abcd efgh")
    return tmp_path, config, sent


NOW = datetime(2026, 9, 26, 7, 0, tzinfo=KST)


def run(tmp_path, config, send_mail, now=NOW):
    return pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=send_mail, config_dir=config, now=now
    )


def test_run_builds_report_and_mails(env):
    tmp_path, config, sent = env
    outcome = run(tmp_path, config, send_mail=True)

    states = {r.source_id: r.state for r in outcome.results}
    assert states == {"fake": "정상", "broken": "오류"}  # phase 2 소스는 수집하지 않음
    assert [p.title for p in outcome.new] == ["수영 강사 모집", "방과후 독서논술 강사 모집"]  # 마감 빠른 순
    assert [p.title for p in outcome.closing_soon] == ["수영 강사 모집"]
    assert outcome.mailed and len(sent) == 1

    msg = sent[0]
    assert "신규 2건" in msg["Subject"] and "마감임박 1건" in msg["Subject"]
    # 메일에는 강사잇다 올리기 양식만 붙는다 (마감 전 공고 전부)
    [attachment] = list(msg.iter_attachments())
    assert attachment.get_filename() == "강사잇다_울산_2026-09-26.xlsx"
    assert "강사잇다 올리기 양식입니다 (마감 전 공고 2건)" in msg.get_body(("html",)).get_content()
    upload = load_workbook(outcome.upload_path)["공고"]
    assert [upload.cell(row=r, column=1).value for r in (2, 3)] == ["수영 강사 모집", "방과후 독서논술 강사 모집"]
    assert upload["D2"].value == "2026-09-28"

    wb = load_workbook(outcome.report_path)
    assert wb.sheetnames == ["신규 (2)", "마감임박 (1)", "진행중 전체 (2)", "수집현황"]
    ws = wb["신규 (2)"]
    assert ws["F2"].value == "수영 강사 모집"
    assert ws["F2"].hyperlink.target == "https://example.org/2"
    assert ws["I2"].value == "D-2"
    status = wb["수집현황"]
    assert status["C3"].value == "오류"


def test_second_run_has_no_new_after_mail(env):
    tmp_path, config, sent = env
    run(tmp_path, config, send_mail=True)
    outcome = run(tmp_path, config, send_mail=True, now=datetime(2026, 9, 27, 7, 0, tzinfo=KST))
    assert outcome.new == []
    assert len(sent) == 2  # 신규가 없어도 확인용 메일은 보냄


def test_unsent_postings_stay_new(env):
    # 메일을 보내지 않은(또는 실패한) 실행 뒤에는 다음 실행에서 다시 신규로 잡혀야 한다
    tmp_path, config, sent = env
    run(tmp_path, config, send_mail=False)
    outcome = run(tmp_path, config, send_mail=True)
    assert len(outcome.new) == 2


def test_missing_mail_settings_fail_loudly(env, monkeypatch):
    tmp_path, config, _ = env
    monkeypatch.delenv("SMTP_APP_PASSWORD")
    with pytest.raises(RuntimeError, match="SMTP_APP_PASSWORD"):
        run(tmp_path, config, send_mail=True)


class FlakyCollector(Collector):
    calls = 0

    def collect(self):
        FlakyCollector.calls += 1
        if FlakyCollector.calls == 1:
            raise ConnectionError("일시 장애")
        return [Posting(**{**p.__dict__}) for p in POSTS]


def test_failed_source_is_retried_once(env, monkeypatch):
    # 관공서 서버의 일시 장애: 처음 실패한 소스는 끝에서 한 번 더 시도한다
    tmp_path, config, _ = env
    FlakyCollector.calls = 0
    monkeypatch.setitem(COLLECTORS, "fake", FlakyCollector)
    outcome = run(tmp_path, config, send_mail=False)
    states = {r.source_id: r.state for r in outcome.results}
    assert states == {"fake": "정상", "broken": "오류"}
    assert FlakyCollector.calls == 2
    assert len(outcome.new) == 2


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class _RecordingHttp:
    def __init__(self):
        self.forgets = 0

    def forget_unreachable(self):
        self.forgets += 1


def _collect(tmp_path, config, clock, http):
    from ulsan_jobs.config import load_rules, load_settings
    from ulsan_jobs.storage import Store

    sources = pipeline.select_sources(load_settings(config).sources, None, 1)  # fake, broken
    store = Store(tmp_path / "db.sqlite")
    try:
        return pipeline.collect_all(sources, load_rules(config), store, http, NOW, time_limit=20 * 60, clock=clock)
    finally:
        store.close()


def test_retry_pass_forgets_unreachable_hosts(env):
    # 끝의 재시도에서는 앞에서 접속 실패한 서버도 한 번 더 기다려 본다
    tmp_path, config, _ = env
    http = _RecordingHttp()
    results = _collect(tmp_path, config, _Clock(), http)
    assert [r.state for r in results] == ["정상", "오류"]
    assert http.forgets == 1


def test_time_limit_skips_remaining_sources_and_retries(env, monkeypatch):
    # 접속 안 되는 서버가 많아 수집이 오래 걸리면 남은 소스·재시도를 건너뛰고 메일을 보낼 수 있게 한다
    tmp_path, config, _ = env
    clock = _Clock()
    broken_calls = []

    class SlowCollector(FakeCollector):
        def collect(self):
            clock.now += 25 * 60
            return super().collect()

    class CountingBroken(BrokenCollector):
        def collect(self):
            broken_calls.append(1)
            return super().collect()

    monkeypatch.setitem(COLLECTORS, "fake", SlowCollector)
    monkeypatch.setitem(COLLECTORS, "fake_broken", CountingBroken)
    http = _RecordingHttp()
    fake, broken = _collect(tmp_path, config, clock, http)

    assert fake.state == "정상"
    assert broken.state == "시간초과" and "20분을 넘겨 건너뜀" in broken.error
    assert broken.needs_other_server  # 보충 수집 대상
    assert broken_calls == [] and http.forgets == 0


# ─────────────────────────────── 실패 설명 · 보충 수집


def test_failure_descriptions_are_plain():
    import requests
    from urllib3.exceptions import MaxRetryError, NewConnectionError

    from ulsan_jobs.http import HostUnreachable

    def http_error(code):
        resp = requests.Response()
        resp.status_code = code
        return requests.exceptions.HTTPError(response=resp)

    refused = requests.exceptions.ConnectionError(MaxRetryError(None, "/", NewConnectionError(None, "refused")))
    cases = {
        requests.exceptions.ConnectTimeout("timed out"): "접속불가",
        refused: "접속불가",
        HostUnreachable("x"): "접속불가",
        http_error(500): "오류",
        requests.exceptions.ReadTimeout("slow"): "오류",
        ValueError("표 모양이 다름"): "오류",
    }
    for exc, state in cases.items():
        got_state, message = pipeline.describe_failure(exc)
        assert got_state == state, exc
        assert "HTTPSConnectionPool" not in message and "Traceback" not in message
    assert "HTTP 500" in pipeline.describe_failure(http_error(500))[1]
    assert "해외 접속 차단" in pipeline.describe_failure(requests.exceptions.ConnectTimeout("t"))[1]


def test_dropped_or_slow_connections_go_to_the_other_server():
    # 연결이 도중에 끊기거나 응답이 느린 실패는 수집 서버 지역 탓일 수 있어 보충 수집 대상 (울산시청 서버, 2026-10-12)
    import requests
    from http.client import RemoteDisconnected
    from urllib3.exceptions import ProtocolError

    from ulsan_jobs.models import SourceResult

    dropped = requests.exceptions.ConnectionError(ProtocolError("Connection aborted.", RemoteDisconnected("closed")))
    assert pipeline.describe_failure(dropped) == ("오류", "연결이 도중에 끊김")
    assert pipeline.is_network_failure(dropped)
    assert pipeline.is_network_failure(requests.exceptions.ReadTimeout("slow"))
    resp = requests.Response()
    resp.status_code = 400
    assert not pipeline.is_network_failure(requests.exceptions.HTTPError(response=resp))
    assert not pipeline.is_network_failure(requests.exceptions.SSLError("certificate has expired"))
    assert not pipeline.is_network_failure(ValueError("표 모양이 다름"))

    assert SourceResult("a", "A", state="오류", retry_elsewhere=True).needs_other_server
    assert not SourceResult("b", "B", state="오류").needs_other_server


class UnreachableCollector(Collector):
    calls = 0

    def collect(self):
        import requests

        UnreachableCollector.calls += 1
        raise requests.exceptions.ConnectTimeout("timed out")


def test_unreachable_source_is_retried_and_listed_for_other_server(env, monkeypatch, tmp_path):
    # 접속 안 되는 소스는 끝에서 한 번 더 시도하고, 그래도 안 되면 다른 서버에서 다시 수집할 목록에 오른다
    from ulsan_jobs.__main__ import main

    _, config, _ = env
    UnreachableCollector.calls = 0
    monkeypatch.setitem(COLLECTORS, "fake_broken", UnreachableCollector)
    retry_file = tmp_path / "retry.txt"
    code = main([
        "--config", str(config), "run", "--no-mail",
        "--db", str(tmp_path / "db.sqlite"), "--out", str(tmp_path / "out"), "--retry-list", str(retry_file),
    ])
    assert code == 0
    assert UnreachableCollector.calls == 2
    assert retry_file.read_text(encoding="utf-8") == "broken"


class DroppedCollector(Collector):
    calls = 0

    def collect(self):
        import requests
        from http.client import RemoteDisconnected
        from urllib3.exceptions import ProtocolError

        DroppedCollector.calls += 1
        raise requests.exceptions.ConnectionError(ProtocolError("Connection aborted.", RemoteDisconnected("closed")))


def test_dropped_source_is_listed_for_other_server(env, monkeypatch, tmp_path):
    # 연결이 끊긴 소스도 끝에서 한 번 더 시도하고, 그래도 안 되면 다른 서버 보충 수집 목록에 오른다 (상태는 '오류' 그대로)
    from ulsan_jobs.__main__ import main

    _, config, _ = env
    DroppedCollector.calls = 0
    monkeypatch.setitem(COLLECTORS, "fake_broken", DroppedCollector)
    retry_file = tmp_path / "retry.txt"
    code = main([
        "--config", str(config), "run", "--no-mail",
        "--db", str(tmp_path / "db.sqlite"), "--out", str(tmp_path / "out"), "--retry-list", str(retry_file),
    ])
    assert code == 0
    assert DroppedCollector.calls == 2
    assert retry_file.read_text(encoding="utf-8") == "broken"


def test_catch_up_mails_only_when_something_new(env):
    tmp_path, config, sent = env
    # 아침 실행: 'fake' 공고 2건을 메일로 보냄
    run(tmp_path, config, send_mail=True)
    assert len(sent) == 1

    # 보충 실행: 같은 소스를 다시 읽어도 새 공고가 없으면 메일을 보내지 않는다
    outcome = pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=True, config_dir=config,
        now=NOW, only=["fake"], catch_up=True,
    )
    assert outcome.new == [] and not outcome.mailed and len(sent) == 1


def test_catch_up_mail_has_only_the_new_postings(env):
    tmp_path, config, sent = env
    # 아침에 'fake' 가 접속 안 됐다고 치고, 보충 실행에서 처음 읽음
    outcome = pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=True, config_dir=config,
        now=NOW, only=["fake"], catch_up=True,
    )
    assert outcome.mailed and len(sent) == 1
    msg = sent[0]
    assert "보충 신규 2건" in msg["Subject"] and "마감임박" not in msg["Subject"]
    assert next(msg.iter_attachments()).get_filename() == "강사잇다_울산_2026-09-26_보충.xlsx"
    html = msg.get_body(("html",)).get_content()
    assert "다른 수집 서버에서 다시 읽어" in html and "<h3>마감임박" not in html


def test_mail_separates_unreachable_sites_from_real_problems():
    from ulsan_jobs.mailer import html_body
    from ulsan_jobs.models import SourceResult

    results = [
        SourceResult("gojobs", "나라일터 모집공고 (기관명에 '울산' 포함)", state="접속불가", error="서버가 응답하지 않음"),
        SourceResult("junggu", "중구청 채용공고(새올)", state="접속불가", error="서버가 응답하지 않음"),
        SourceResult("uic", "울산시설공단 - 강습위탁", state="0건", error="목록에서 글을 하나도 읽지 못함"),
        SourceResult("ok", "울산도서관 - 공지사항"),
    ]
    html = html_body(date(2026, 9, 26), [], [], 0, results)
    assert "확인이 필요한 사이트 1곳" in html and "울산시설공단 - 강습위탁: 목록에서 글을 하나도 읽지 못함" in html
    assert "접속 안 된 사이트 2곳" in html and "나라일터 모집공고 · 중구청 채용공고(새올)" in html
    assert "기관명에" not in html and "울산도서관" not in html


def run_scheduled(tmp_path, config, now, send_mail=True):
    return pipeline.run(
        db_path=tmp_path / "db.sqlite", out_dir=tmp_path / "out", send_mail=send_mail, config_dir=config,
        now=now, once_daily=True,
    )


class MorePostsCollector(Collector):
    def collect(self):
        extra = Posting("fake", "늘봄 코딩 강사 모집", "https://example.org/5", "5", "성안초등학교",
                        deadline=date(2026, 10, 5))
        return [Posting(**{**p.__dict__}) for p in POSTS] + [extra]


def test_backup_run_sends_nothing_when_nothing_new(env):
    # 새벽 실행이 정기 메일을 보냈으면, 예비 실행은 새 공고가 없을 때 메일을 보내지 않는다
    tmp_path, config, sent = env
    first = run_scheduled(tmp_path, config, datetime(2026, 9, 26, 5, 10, tzinfo=KST))
    assert first.mailed and not first.already_mailed and len(sent) == 1
    assert "마감임박 1건" in sent[0]["Subject"]

    backup = run_scheduled(tmp_path, config, datetime(2026, 9, 26, 8, 20, tzinfo=KST))
    assert backup.already_mailed and backup.new == [] and not backup.mailed and len(sent) == 1


def test_backup_run_mails_only_new_postings_as_supplement(env, monkeypatch):
    tmp_path, config, sent = env
    run_scheduled(tmp_path, config, datetime(2026, 9, 26, 5, 10, tzinfo=KST))
    monkeypatch.setitem(COLLECTORS, "fake", MorePostsCollector)

    backup = run_scheduled(tmp_path, config, datetime(2026, 9, 26, 8, 20, tzinfo=KST))
    assert backup.mailed and [p.title for p in backup.new] == ["늘봄 코딩 강사 모집"] and len(sent) == 2
    msg = sent[1]
    assert "보충 신규 1건" in msg["Subject"] and "마감임박" not in msg["Subject"]
    assert next(msg.iter_attachments()).get_filename() == "강사잇다_울산_2026-09-26_보충.xlsx"
    html = msg.get_body(("html",)).get_content()
    assert "예비 수집에서 새로 찾은 공고 <b>1</b>건" in html and "<h3>마감임박" not in html


def test_backup_run_sends_the_daily_mail_when_the_first_run_did_not(env):
    # 새벽 실행이 통째로 빠졌거나 메일을 못 보냈으면 예비 실행이 정기 메일을 보낸다
    tmp_path, config, sent = env
    run_scheduled(tmp_path, config, datetime(2026, 9, 26, 5, 10, tzinfo=KST), send_mail=False)
    backup = run_scheduled(tmp_path, config, datetime(2026, 9, 26, 8, 20, tzinfo=KST))
    assert backup.mailed and not backup.already_mailed and len(sent) == 1
    assert "신규 2건 · 마감임박 1건" in sent[0]["Subject"]


def test_daily_mail_is_sent_again_the_next_day(env):
    tmp_path, config, sent = env
    run_scheduled(tmp_path, config, datetime(2026, 9, 26, 5, 10, tzinfo=KST))
    next_day = run_scheduled(tmp_path, config, datetime(2026, 9, 27, 5, 10, tzinfo=KST))
    assert next_day.mailed and not next_day.already_mailed and len(sent) == 2
    assert "보충" not in sent[1]["Subject"]


def test_manual_run_always_sends_the_full_mail(env):
    # 손으로 돌린 실행(once_daily 없음)은 오늘 이미 보냈어도 전체 메일을 보낸다
    tmp_path, config, sent = env
    run_scheduled(tmp_path, config, datetime(2026, 9, 26, 5, 10, tzinfo=KST))
    run(tmp_path, config, send_mail=True, now=datetime(2026, 9, 26, 14, 0, tzinfo=KST))
    assert len(sent) == 2 and "보충" not in sent[1]["Subject"]


DECIDED = Posting(
    "fake", "[남부청소년수련관] 주말 수영 강사(긴급) 위·수탁 대상 결정 공고", "https://example.org/9", "9", "울주군시설관리공단"
)


class DecidedCollector(Collector):
    def collect(self):
        return [Posting(**{**p.__dict__}) for p in POSTS] + [Posting(**{**DECIDED.__dict__})]


def test_posting_stored_before_a_new_result_word_is_closed(env, monkeypatch):
    # '대상 결정 공고'를 결과공고로 보기 전에 모집공고로 저장된 글은 다음 수집 때 닫혀 진행중에서 빠진다
    tmp_path, config, sent = env
    store = Store(tmp_path / "db.sqlite")
    store.upsert(Posting(**{**DECIDED.__dict__}), NOW)
    store.close()
    monkeypatch.setitem(COLLECTORS, "fake", DecidedCollector)

    outcome = run(tmp_path, config, send_mail=False)
    assert DECIDED.title not in [p.title for p in outcome.active + outcome.new]
    assert [p.title for p in outcome.new] == ["수영 강사 모집", "방과후 독서논술 강사 모집"]


VOLUNTEER = Posting("fake", "2026학년도 늘봄학교 자원봉사자 모집 공고", "https://example.org/10", "10", "구영초등학교")


class VolunteerCollector(Collector):
    def collect(self):
        return [Posting(**{**p.__dict__}) for p in POSTS] + [Posting(**{**VOLUNTEER.__dict__})]


def test_posting_stored_before_a_new_exclude_word_is_dropped(env, monkeypatch):
    # '봉사자'를 제외 낱말로 넣기 전에 모집공고로 저장된 글은 다음 수집 때 진행중에서 빠진다
    tmp_path, config, sent = env
    store = Store(tmp_path / "db.sqlite")
    store.upsert(Posting(**{**VOLUNTEER.__dict__}), NOW)
    store.close()
    monkeypatch.setitem(COLLECTORS, "fake", VolunteerCollector)

    outcome = run(tmp_path, config, send_mail=False)
    assert VOLUNTEER.title not in [p.title for p in outcome.active + outcome.new]
    store = Store(tmp_path / "db.sqlite")
    assert store.detail_state(VOLUNTEER.uid)[2] == "제외"
    store.close()


def test_daily_report_layout_links_and_charts():
    from ulsan_jobs.mailer import html_body
    from ulsan_jobs.models import SourceResult

    today = date(2026, 12, 5)
    new = [Posting("a", "체육센터 시간강사 모집", "https://example.org/v?a=1&b=2", "1", "북구시설관리공단",
                   org_type="공단(체육시설)", district="울산 북구", deadline=date(2026, 12, 16))]
    soon = [Posting("b", "방과후 강사 채용", "https://example.org/2", "2", "상진초", org_type="교육청·학교",
                    district="울산", deadline=date(2026, 12, 6))]
    results = [SourceResult("a", "북구시설관리공단", org_type="공단(체육시설)", new=1), SourceResult("b", "상진초", org_type="교육청·학교")]
    html = html_body(today, new, soon, new + soon, results)
    assert "2026년 12월 5일 (토)" in html and "#173072" in html and "NanumSquare" in html
    assert "href='https://example.org/v?a=1&amp;b=2'" in html and "원문 ↗" in html  # 제목을 누르면 원문
    assert ">북구<" in html and ">울산전체<" in html  # '울산 북구' → 북구, '울산' → 울산전체
    assert "D-1" in html and "3일 안에 마감 1건" in html and "모집 중 공고 2건 한눈에 보기" in html
    assert "2곳 모두 정상 수집" in html


def test_excel_drops_control_characters():
    # 새 게시판 제목에 섞여 온 제어 문자 때문에 엑셀 저장이 통째로 실패했다 (2026-12-13)
    from ulsan_jobs.report_excel import excel_safe

    assert excel_safe("강사\x02 모집\x0b") == "강사 모집" and excel_safe(3) == 3


TYPO_YEAR = Posting(
    "fake", "2027학년도 호계중학교 학교스포츠클럽 강사 채용", "https://example.org/20", "20", "호계중학교",
    posted_date=date(2025, 9, 22), deadline=date(2025, 9, 27), detail_url="https://example.org/20",
)
OLD_POST = Posting(
    "fake", "2025학년도 겨울방학 방과후 강사 모집", "https://example.org/21", "21", "삼산초등학교",
    posted_date=date(2025, 9, 20), deadline=date(2025, 9, 25), detail_url="https://example.org/21",
)


class TypoYearCollector(Collector):
    def collect(self):
        return [Posting(**{**p.__dict__}) for p in POSTS + [TYPO_YEAR, OLD_POST]]

    def fetch_detail(self, p):
        from bs4 import BeautifulSoup
        year = 2026 if p.post_key == "20" else 2025
        return BeautifulSoup(f"<div>가. 접수기간 : {year}. 9. 23.(수) ~ {year}. 9. 30.(수) 16:00까지</div>", "html.parser")


def test_list_dates_a_year_behind_are_fixed_from_the_body(env, monkeypatch):
    # 목록에는 지난해 날짜를 적고 본문에는 올해 날짜를 적은 새 글은 본문을 믿는다. 본문도 지난해면 정말 지난 글.
    tmp_path, config, sent = env
    monkeypatch.setitem(COLLECTORS, "fake", TypoYearCollector)
    monkeypatch.setattr(pipeline, "_attachment_text", lambda *a, **k: None)
    outcome = run(tmp_path, config, send_mail=False)
    new = {p.title: p for p in outcome.new}
    assert new[TYPO_YEAR.title].deadline == date(2026, 9, 30)
    assert new[TYPO_YEAR.title].posted_date == date(2026, 9, 22)
    assert OLD_POST.title not in new


def test_stored_deadline_a_year_too_late_is_fixed_on_open(tmp_path):
    # 보정을 넣기 전에 저장돼 목록에서 내려간 글도 DB 를 열 때 고친다 (범서고 '2027-12-28')
    db = tmp_path / "db.sqlite"
    store = Store(db)
    store.upsert(Posting("fake", "대체인력 채용 공고", "https://example.org/30", "30", "범서고등학교", deadline=date(2026, 12, 20)), NOW)
    store.upsert(Posting("fake", "강사 모집", "https://example.org/31", "31", "삼산초등학교", deadline=date(2026, 11, 2)), NOW)
    store.set_deadline(_uid(store, "30"), date(2027, 9, 28))
    store.close()

    store = Store(db)
    assert store.detail_state(_uid(store, "30"))[0] == date(2026, 9, 28)
    assert store.detail_state(_uid(store, "31"))[0] == date(2026, 11, 2)
    store.close()


def _uid(store, key):
    return store.conn.execute("SELECT uid FROM postings WHERE post_key = ?", (key,)).fetchone()[0]
