"""메일 발송 (Gmail SMTP + 앱 비밀번호 기본).

환경변수
    SMTP_USER          보내는 계정 (예: someone@gmail.com)
    SMTP_APP_PASSWORD  앱 비밀번호 (Gmail: 2단계 인증 후 발급)
    MAIL_TO            받는 주소, 여러 명이면 쉼표로 구분 (없으면 SMTP_USER)
    SMTP_HOST          기본 smtp.gmail.com
    SMTP_PORT          기본 465 (SSL). 587 이면 STARTTLS
"""
from __future__ import annotations

import os
import re
import smtplib
import ssl
from dataclasses import dataclass
from datetime import date
from email.message import EmailMessage
from html import escape
from pathlib import Path

from .dates import dday_label
from .models import Posting, SourceResult

WEEKDAYS = "월화수목금토일"
XLSX_MIME = ("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@dataclass
class MailConfig:
    user: str
    password: str
    to: list[str]
    host: str = "smtp.gmail.com"
    port: int = 465

    @classmethod
    def from_env(cls) -> "MailConfig":
        user = os.environ.get("SMTP_USER", "").strip()
        password = os.environ.get("SMTP_APP_PASSWORD", "").replace(" ", "")
        if not user or not password:
            raise RuntimeError("메일 설정이 없습니다: SMTP_USER, SMTP_APP_PASSWORD 환경변수(GitHub Secrets)를 등록하세요.")
        to = [a.strip() for a in os.environ.get("MAIL_TO", user).split(",") if a.strip()]
        return cls(
            user=user,
            password=password,
            to=to,
            host=os.environ.get("SMTP_HOST", "smtp.gmail.com"),
            port=int(os.environ.get("SMTP_PORT", "465")),
        )


def subject_line(today: date, new_count: int, soon_count: int, *, catch_up: bool = False) -> str:
    day = f"{today.month}/{today.day}({WEEKDAYS[today.weekday()]})"
    if catch_up:
        return f"[울산 강사구인] {day} 보충 신규 {new_count}건"
    return f"[울산 강사구인] {day} 신규 {new_count}건 · 마감임박 {soon_count}건"


def short_name(name: str) -> str:
    """'나라일터 모집공고 (기관명에 '울산' 포함)' → '나라일터 모집공고' (끝의 괄호 설명을 뺌)."""
    return re.sub(r"\s+\([^()]*\)$", "", name)


# 강사잇다 색 (gangsaitda.com 의 --brand·--accent·--ink·--bg·--line)
BRAND, ACCENT, INK, SUB, BG, LINE = "#173072", "#e76310", "#191f28", "#4e5968", "#f2f4f6", "#e5e8eb"
# 나눔스퀘어 네오. Gmail·네이버 메일은 웹 글꼴을 막아서 받는 사람 컴퓨터의 글꼴(없으면 맑은 고딕 등)로 보인다
FONT = "'NanumSquare Neo','NanumSquareNeo','NanumSquare','나눔스퀘어','Apple SD Gothic Neo','Malgun Gothic',sans-serif"
FONT_CSS = "https://hangeul.pstatic.net/hangeul_static/css/nanum-square-neo.css"


def html_body(
    today: date,
    new: list[Posting],
    closing_soon: list[Posting],
    active: list[Posting] | int,
    results: list[SourceResult],
    limit: int = 30,
    *,
    catch_up: bool = False,
    backup: bool = False,
    attachment_note: str = "전체 목록은 첨부 엑셀을 확인하세요.",
) -> str:
    """데일리 리포트 (표와 인라인 스타일만 써서 Gmail·네이버 메일에서도 같게 보인다).

    active: 마감 전 공고 목록 (지역·기관 유형 막대그래프에 씀). 개수만 주면 그래프는 뺀다.
    catch_up: 접속 안 된 사이트만 다시 읽은 보충 메일. backup: 오늘 메일을 보낸 뒤 예비 실행에서 찾은 보충 메일.
    """
    active_list = active if isinstance(active, list) else []
    active_count = len(active) if isinstance(active, list) else active
    problems = [r for r in results if r.is_problem]
    unreachable = [r for r in results if r.is_unreachable]
    day = f"{today.year}년 {today.month}월 {today.day}일 ({WEEKDAYS[today.weekday()]})"
    supplement = catch_up or backup

    parts = [
        "<html><head><meta charset='utf-8'>"
        f"<link rel='stylesheet' href='{FONT_CSS}'>"
        f"<style>body,table,td,div,a,span{{font-family:{FONT}}}</style></head>"
        f"<body style=\"margin:0;padding:24px 12px;background:{BG};font-family:{FONT};color:{INK}\">"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0'"
        f" style='max-width:680px;margin:0 auto;background:#ffffff;border-top:6px solid {ACCENT}'>",
        "<tr><td style='padding:28px 32px 8px;text-align:center'>"
        f"<div style='font-size:13px;font-weight:700;letter-spacing:2px;color:{ACCENT}'>강사잇다 · DAILY REPORT</div>"
        f"<div style='font-size:26px;font-weight:800;color:{BRAND};margin-top:6px'>"
        f"울산 강사 공고 데일리 리포트{' · 보충' if supplement else ''}</div>"
        f"<div style='font-size:15px;font-weight:700;color:{SUB};margin-top:6px'>{day}</div></td></tr>",
    ]
    if catch_up:
        lead = (f"앞선 수집 때 접속되지 않은 사이트 {len(results)}곳을 다른 수집 서버에서 다시 읽어"
                f" 새로 찾은 공고 <b>{len(new)}</b>건입니다.")
    elif backup:
        lead = f"오늘 메일을 보낸 뒤 예비 수집에서 새로 찾은 공고 <b>{len(new)}</b>건입니다."
    else:
        lead = ""
    if lead:
        parts.append(f"<tr><td style='padding:4px 32px;text-align:center;font-size:14px;color:{SUB}'>{lead}</td></tr>")

    boxes = [("신규 공고", len(new), ACCENT)]
    if not supplement:
        boxes += [("모집 중 공고", active_count, BRAND), ("3일 안 마감", len(closing_soon), BRAND)]
    cells = "".join(
        f"<td width='{100 // len(boxes)}%' style='background:{BG};padding:14px 16px;border-right:4px solid #ffffff'>"
        f"<div style='font-size:13px;color:{SUB}'>{label}</div>"
        f"<div style='font-size:26px;font-weight:800;color:{color}'>{n}<span style='font-size:15px'>건</span></div></td>"
        for label, n, color in boxes
    )
    parts.append(
        "<tr><td style='padding:16px 32px 8px'><table role='presentation' width='100%' cellpadding='0' cellspacing='0'"
        f" style='border-top:3px solid {BRAND}'><tr>{cells}</tr></table></td></tr>"
    )

    if problems:
        items = "".join(f"<li>{escape(short_name(r.name))}: {escape(r.error[:200])}</li>" for r in problems)
        parts.append(
            "<tr><td style='padding:8px 32px 0'><div style='background:#fdecea;border-left:4px solid #d93025;"
            f"padding:10px 14px;font-size:13px'><b>⚠ 확인이 필요한 사이트 {len(problems)}곳</b>"
            f" (사이트 개편 등으로 공고를 놓쳤을 수 있음)<ul style='margin:4px 0'>{items}</ul></div></td></tr>"
        )
    if unreachable:
        names = " · ".join(escape(short_name(r.name)) for r in unreachable)
        parts.append(
            f"<tr><td style='padding:8px 32px 0'><div style='background:{BG};border-left:4px solid {SUB};"
            f"padding:10px 14px;font-size:13px;color:{SUB}'><b>접속 안 된 사이트 {len(unreachable)}곳</b>"
            " — 수집 서버(해외)의 접속을 막거나 일시 장애인 곳입니다. 다른 서버와 다음 실행에서 다시 수집하므로"
            f" 따로 할 일은 없습니다.<div style='margin-top:4px'>{names}</div></div></td></tr>"
        )

    parts.append(_new_table(new, limit))
    if closing_soon:
        parts.append(_closing_list(closing_soon, today, limit))
    if active_list:
        parts.append(_distribution(active_list))
    if not supplement:
        parts.append(_status_table(results))

    memo = []
    if not supplement:
        ok = sum(1 for r in results if r.state == "정상")
        memo.append(f"{len(results)}곳 모두 정상 수집" if ok == len(results) else f"정상 수집 {ok}곳 / 전체 {len(results)}곳")
    memo += ["공고 제목을 누르면 원문 공고가 열려요", escape(attachment_note)]
    bullet = f"<span style='font-family:Arial,sans-serif;color:{ACCENT}'>•</span> "
    parts.append(
        f"<tr><td style='padding:22px 32px 28px'><div style='background:#fdf0e7;border-left:4px solid {ACCENT};"
        "padding:14px 18px;font-size:13px;line-height:1.7'>"
        f"<div style='font-weight:800;color:{BRAND};margin-bottom:4px'>오늘의 메모</div>"
        + "<br>".join(bullet + m for m in memo)
        + "</div></td></tr>"
    )
    parts.append(
        f"<tr><td style='background:{BRAND};color:#c9d1e6;font-size:12px;text-align:center;padding:14px'>"
        "강사잇다 · gangsaitda.com &nbsp;|&nbsp; 매일 아침 자동 발송</td></tr></table></body></html>"
    )
    return "".join(parts)


def _section(title: str, color: str = BRAND) -> str:
    return f"<div style='background:{color};color:#ffffff;font-size:15px;font-weight:700;padding:9px 14px'>{title}</div>"


def _title_link(p: Posting) -> str:
    title = escape(p.title)
    if not p.url:
        return title
    return (
        f"<a href='{escape(p.url, quote=True)}' target='_blank' style='color:{INK};text-decoration:none;"
        f"border-bottom:1px solid #c9d1e6'>{title}</a> <span style='color:{ACCENT};font-size:11px'>원문 ↗</span>"
    )


def _district(p: Posting) -> str:
    d = re.sub(r"^울산(광역시)?\s*", "", p.district or "").strip()
    return "울산전체" if d in ("", "전체") else d


def _md(d: date | None) -> str:
    return f"{d.month}/{d.day}" if d else ""


def _new_table(postings: list[Posting], limit: int) -> str:
    td = f"padding:9px 6px;border-bottom:1px solid {LINE}"
    th = f"padding:10px 6px;border-bottom:2px solid {BRAND}"
    if not postings:
        body = f"<tr><td colspan='4' style='{td};color:{SUB}'>오늘은 새 공고가 없어요.</td></tr>"
    else:
        body = "".join(
            f"<tr><td style='{td};color:{SUB}'>{escape(p.org_name or p.org_type)}</td>"
            f"<td style='{td}'>{_title_link(p)}</td>"
            f"<td style='{td};white-space:nowrap'>{escape(_district(p))}</td>"
            f"<td style='{td};text-align:right;white-space:nowrap'>"
            + (_md(p.deadline) or f"<span style='color:#8b95a1'>원문 확인</span>")
            + "</td></tr>"
            for p in postings[:limit]
        )
    more = (
        f"<div style='font-size:13px;color:{SUB};padding:8px 6px'>…외 {len(postings) - limit}건 (첨부 엑셀 참고)</div>"
        if len(postings) > limit else ""
    )
    return (
        f"<tr><td style='padding:18px 32px 0'>{_section(f'🆕 신규 공고 {len(postings)}건')}"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='font-size:13px;border-collapse:collapse'>"
        f"<tr style='color:{BRAND};font-weight:700'><td style='{th}'>기관</td><td style='{th}'>공고</td>"
        f"<td style='{th};white-space:nowrap'>지역</td><td style='{th};text-align:right;white-space:nowrap'>마감</td></tr>"
        f"{body}</table>{more}</td></tr>"
    )


def _closing_list(postings: list[Posting], today: date, limit: int) -> str:
    td = f"padding:9px 6px;border-bottom:1px solid {LINE}"
    rows = []
    for p in postings[:limit]:
        label = dday_label(p.deadline, today)
        left = (p.deadline - today).days if p.deadline else 99
        style = (f"background:{ACCENT};color:#fff" if left <= 1
                 else f"background:#fde3d2;color:{ACCENT}" if left == 2 else f"background:{BG};color:{SUB}")
        rows.append(
            f"<tr><td style='{td};width:62px'><span style='{style};font-weight:700;padding:2px 7px;border-radius:10px'>"
            f"{escape(label)}</span></td><td style='{td}'><span style='color:{SUB}'>{escape(p.org_name or p.org_type)}</span>"
            f" · {_title_link(p)}</td><td style='{td};text-align:right;white-space:nowrap'>{_md(p.deadline)}</td></tr>"
        )
    return (
        f"<tr><td style='padding:22px 32px 0'>{_section(f'⏰ 3일 안에 마감 {len(postings)}건', ACCENT)}"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='font-size:13px;border-collapse:collapse'>"
        + "".join(rows) + "</table></td></tr>"
    )


def _bars(title: str, counts: list[tuple[str, int]], color: str, label_width: int) -> str:
    top = max((n for _, n in counts), default=1) or 1
    rows = "".join(
        f"<tr><td style='width:{label_width}px;padding:4px 6px 4px 0;font-size:13px;white-space:nowrap'>{escape(name)}</td>"
        f"<td style='padding:4px 0'><div style='background:{color};height:14px;width:{max(round(n * 100 / top), 3)}%'></div></td>"
        f"<td style='width:28px;text-align:right;font-size:13px'>{n}</td></tr>"
        for name, n in counts
    )
    return (
        f"<div style='font-weight:700;color:{BRAND};margin-bottom:6px'>{title}</div>"
        f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0'>{rows}</table>"
    )


def _top(values: list[str], n: int = 6) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for v in values:
        counts[v] = counts.get(v, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: -kv[1])
    if len(ranked) > n:
        ranked = ranked[: n - 1] + [("기타", sum(c for _, c in ranked[n - 1:]))]
    return ranked


def _distribution(active: list[Posting]) -> str:
    regions = _bars("지역별", _top([_district(p) for p in active]), BRAND, 58)
    types = _bars("기관 유형별", _top([p.org_type or "기타" for p in active]), ACCENT, 100)
    return (
        f"<tr><td style='padding:22px 32px 0'>{_section(f'📊 모집 중 공고 {len(active)}건 한눈에 보기')}"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='font-size:13px;margin-top:10px'><tr>"
        f"<td width='50%' valign='top' style='padding-right:12px'>{regions}</td>"
        f"<td width='50%' valign='top' style='padding-left:12px'>{types}</td></tr></table></td></tr>"
    )


def _status_table(results: list[SourceResult]) -> str:
    groups: dict[str, list[SourceResult]] = {}
    for r in results:
        groups.setdefault(r.org_type or "기타", []).append(r)
    td = f"padding:8px 6px;border-bottom:1px solid {LINE}"
    th = f"padding:10px 6px;border-bottom:2px solid {BRAND}"
    rows = []
    for name, rs in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        new = sum(r.new for r in rs)
        ok = sum(1 for r in rs if r.state == "정상")
        rows.append(
            f"<tr><td style='{td}'>{escape(name)}</td><td style='{td};text-align:right'>{len(rs)}</td>"
            f"<td style='{td};text-align:right{'' if ok == len(rs) else ';color:#d93025;font-weight:700'}'>{ok}</td>"
            f"<td style='{td};text-align:right" + (f";color:{ACCENT};font-weight:700" if new else "") + f"'>{new}</td></tr>"
        )
    total_ok = sum(1 for r in results if r.state == "정상")
    return (
        f"<tr><td style='padding:22px 32px 0'>{_section('🔎 수집 현황')}"
        "<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='font-size:13px;border-collapse:collapse'>"
        f"<tr style='color:{BRAND};font-weight:700'><td style='{th}'>구분</td><td style='{th};text-align:right'>수집처</td>"
        f"<td style='{th};text-align:right'>정상</td><td style='{th};text-align:right'>신규</td></tr>"
        + "".join(rows)
        + f"<tr style='font-weight:700'><td style='padding:9px 6px'>합계</td><td style='padding:9px 6px;text-align:right'>{len(results)}</td>"
        f"<td style='padding:9px 6px;text-align:right;color:{BRAND}'>{total_ok}</td>"
        f"<td style='padding:9px 6px;text-align:right;color:{ACCENT}'>{sum(r.new for r in results)}</td></tr>"
        "</table></td></tr>"
    )


def text_body(today: date, new: list[Posting], attachment_note: str = "전체 목록은 첨부 엑셀을 확인하세요.") -> str:
    lines = [f"울산 강사 구인공고 {today.isoformat()} - 신규 {len(new)}건", ""]
    for p in new:
        lines.append(f"- [{dday_label(p.deadline, today)}] {p.org_name} | {p.title}\n  {p.url}")
    lines.append("\n" + attachment_note)
    return "\n".join(lines)


def build_message(cfg: MailConfig, subject: str, html: str, text: str, attachment: Path | None) -> EmailMessage:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.user
    msg["To"] = ", ".join(cfg.to)
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    if attachment is not None:
        msg.add_attachment(
            attachment.read_bytes(), maintype=XLSX_MIME[0], subtype=XLSX_MIME[1], filename=attachment.name
        )
    return msg


def send(cfg: MailConfig, msg: EmailMessage) -> None:
    context = ssl.create_default_context()
    if cfg.port == 465:
        with smtplib.SMTP_SSL(cfg.host, cfg.port, context=context, timeout=60) as smtp:
            smtp.login(cfg.user, cfg.password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(cfg.host, cfg.port, timeout=60) as smtp:
            smtp.starttls(context=context)
            smtp.login(cfg.user, cfg.password)
            smtp.send_message(msg)
