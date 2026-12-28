#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""X6+ 6개 스키장 공식 현황 자동 수집 → data/status.json·data/state.json 갱신

GitHub Actions(.github/workflows/update-x6.yml)에서 매시간 실행한다.
브라우저 없이 urllib HTTP 요청만으로 6곳 공식 페이지를 읽는다.

  1) 6개 스키장 공식 슬로프·리프트 현황, 공지 목록을 수집·정규화
  2) data/state.json 의 직전 스냅샷과 비교 → 실제 변동이 있을 때만
     data/status.json(화면 오버레이용)·data/state.json 을 갱신
  3) 운영 변동(슬로프/리프트 오픈·마감·주야간 변경, 임시 휴장 등)은 status.json 의 last_changes 와
     채팅 알림으로만 전한다 (2026-12-28 사용자 요청으로 ntfy 발송을 꺼 두었다. 워크플로가
     X6_NTFY_TOPIC·X6_NOTIFY 를 넘기지 않아 확정 변동이 있어도 ntfy 는 보내지 않는다)
  4) 대표 웹캠 스트림 URL 6개를 가벼운 GET 으로 확인 → 이상 시 상태 JSON·로그에 기록

2026-12-28 오탐 방어
  - 정상이던 리조트가 stale/빈 표로 돌아오면 덮어쓰지 않고 일시 오류로 보류
  - 변동은 확장(신규 오픈·확대)과 축소·중단·빠짐으로 나눠, 같은 실행 안 재조회로 확인
  - 확장은 재조회까지 같으면 즉시 확정, 축소·중단·빠짐은 pending_diffs 에 기록만 하고
    다음 실행(30분 이상 뒤)에 같은 변동이 또 확인돼야 확정 (그때만 반영)

옵션
  --dry-run     파일을 쓰거나 알림을 보내지 않고 수집 결과만 출력
  --bootstrap   첫 설치 시드(지금 공지 목록 전체를 '이미 본 것'으로 등록) 후 저장
  --verbose     수집 원본 요약 출력
  --no-ntfy     ntfy 발송 비활성
  --no-recheck  변동 재검증(3초 뒤 재조회) 건너뜀 (테스트·수동 확인용)
"""
import argparse
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT / "data"
STATUS_PATH = DATA_DIR / "status.json"
STATE_PATH = DATA_DIR / "state.json"
INDEX_PATH = ROOT / "index.html"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
ACCEPT_HTML = "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
ACCEPT_JSON = "application/json, text/plain, */*"

NTFY_URL = "https://ntfy.sh/"
NTFY_CLICK = "https://x6-ski.github.io/"
RESORT_ORDER = ["yongpyong", "alpensia", "high1", "wellihilli", "elysian", "jisan"]
RESORT_SHORT = {
    "yongpyong": "용평", "alpensia": "알펜시아", "high1": "하이원",
    "wellihilli": "웰리힐리", "elysian": "엘리시안", "jisan": "지산",
}

# ---------------------------------------------------------------------------
# 공통 유틸
# ---------------------------------------------------------------------------
WEEKDAY_KO = ["월", "화", "수", "목", "금", "토", "일"]


def kst_now():
    return datetime.now(KST).replace(microsecond=0)


def iso(dt):
    return dt.astimezone(KST).replace(microsecond=0).isoformat()


def md_hm(dt):
    return "%d/%d(%s) %02d:%02d" % (dt.month, dt.day, WEEKDAY_KO[dt.weekday()], dt.hour, dt.minute)


def md(dt):
    return "%d/%d" % (dt.month, dt.day)


def hm(dt):
    return "%02d:%02d" % (dt.hour, dt.minute)


def log(*a):
    print(*a, flush=True)


def strip_comments(html):
    return re.sub(r"<!--.*?-->", "", html, flags=re.S)


def clean_text(s):
    import html as _html
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = _html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


class Http:
    """작고 반복 안전한 urllib 클라이언트 (사이트별 쿠키 항아리 하나)."""

    def __init__(self):
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))

    def request(self, url, data=None, headers=None, timeout=25, tries=2):
        h = {"User-Agent": UA, "Accept": ACCEPT_HTML, "Accept-Language": "ko-KR,ko;q=0.9"}
        if headers:
            h.update(headers)
        body = None
        if data is not None:
            if isinstance(data, (bytes, bytearray)):
                body = bytes(data)
            else:
                body = urllib.parse.urlencode(data).encode("utf-8")
        last = None
        for attempt in range(tries):
            try:
                req = urllib.request.Request(url, data=body, headers=h)
                with self.opener.open(req, timeout=timeout) as r:
                    raw = r.read()
                    cs = r.headers.get_content_charset()
                    text = None
                    for enc in ([cs] if cs else []) + ["utf-8", "euc-kr"]:
                        try:
                            text = raw.decode(enc)
                            break
                        except Exception:  # noqa: BLE001
                            continue
                    if text is None:
                        text = raw.decode("utf-8", "replace")
                    return r.status, text
            except urllib.error.HTTPError as e:  # 4xx 는 재시도해도 같다
                last = e
                if 400 <= e.code < 500:
                    break
            except Exception as e:  # noqa: BLE001
                last = e
            time.sleep(1.2 * (attempt + 1))
        raise last if last else RuntimeError("request failed: " + url)


def js_unescape(x):
    """JS 문자열(따옴표 안 내용) 이스케이프 해제."""
    out = []
    k = 0
    n = len(x)
    while k < n:
        c = x[k]
        if c == "\\" and k + 1 < n:
            e = x[k + 1]
            if e == "n":
                out.append("\n"); k += 2
            elif e == "r":
                out.append("\r"); k += 2
            elif e == "t":
                out.append("\t"); k += 2
            elif e == "b":
                out.append("\b"); k += 2
            elif e == "f":
                out.append("\f"); k += 2
            elif e == "0":
                out.append("\0"); k += 2
            elif e == "u":
                if x[k + 2:k + 3] == "{":
                    j = x.find("}", k)
                    out.append(chr(int(x[k + 3:j], 16))); k = j + 1
                else:
                    out.append(chr(int(x[k + 2:k + 6], 16))); k += 6
            elif e == "x":
                out.append(chr(int(x[k + 2:k + 4], 16))); k += 4
            elif e in "\\'\" /":
                out.append(e); k += 2
            else:
                out.append(e); k += 2
        else:
            out.append(c); k += 1
    return "".join(out)


# ---------------------------------------------------------------------------
# 웰리힐리 __NUXT__ 전용 — node·quickjs 없이 JS 리터럴 IIFE 를 파이썬으로 평가
#   window.__NUXT__=(function(a,b,...){return { ...obj... }}(null,"N",...));
# ---------------------------------------------------------------------------
class JsLiteral:
    def __init__(self, s, env=None):
        self.s = s
        self.i = 0
        self.n = len(s)
        self.env = env or {}

    def skip(self):
        while self.i < self.n:
            c = self.s[self.i]
            if c in " \t\r\n\xa0":
                self.i += 1
            elif self.s.startswith("//", self.i):
                j = self.s.find("\n", self.i)
                self.i = j + 1 if j >= 0 else self.n
            elif self.s.startswith("/*", self.i):
                j = self.s.find("*/", self.i + 2)
                self.i = j + 2 if j >= 0 else self.n
            else:
                break

    def peek(self):
        self.skip()
        return self.s[self.i] if self.i < self.n else ""

    def expect(self, ch):
        self.skip()
        if not self.s.startswith(ch, self.i):
            raise ValueError("JS literal: expected %r at %d (%r)" % (ch, self.i, self.s[self.i:self.i + 40]))
        self.i += len(ch)

    def parse(self):
        v = self.value()
        self.skip()
        if self.i < self.n:
            raise ValueError("JS literal: trailing %r" % self.s[self.i:self.i + 40])
        return v

    def value(self):
        c = self.peek()
        if c == "{":
            return self.obj()
        if c == "[":
            return self.arr()
        if c in "\"'":
            return self.string(c)
        if c == "-" or c.isdigit():
            return self.number()
        if c.isalpha() or c in "_$":
            return self.ident()
        raise ValueError("JS literal: unexpected %r at %d" % (c, self.i))

    def string(self, q):
        self.expect(q)
        out = []
        while self.i < self.n:
            c = self.s[self.i]
            if c == "\\":
                e = self.s[self.i + 1]
                if e == "n":
                    out.append("\n"); self.i += 2
                elif e == "r":
                    out.append("\r"); self.i += 2
                elif e == "t":
                    out.append("\t"); self.i += 2
                elif e == "b":
                    out.append("\b"); self.i += 2
                elif e == "f":
                    out.append("\f"); self.i += 2
                elif e == "v":
                    out.append("\v"); self.i += 2
                elif e == "0":
                    out.append("\0"); self.i += 2
                elif e == "u":
                    if self.s[self.i + 2:self.i + 3] == "{":
                        j = self.s.find("}", self.i)
                        out.append(chr(int(self.s[self.i + 3:j], 16))); self.i = j + 1
                    else:
                        out.append(chr(int(self.s[self.i + 2:self.i + 6], 16))); self.i += 6
                elif e == "x":
                    out.append(chr(int(self.s[self.i + 2:self.i + 4], 16))); self.i += 4
                elif e in "\\'\"/":
                    out.append(e); self.i += 2
                else:
                    out.append(e); self.i += 2
            elif c == q:
                self.i += 1
                return "".join(out)
            else:
                out.append(c); self.i += 1
        raise ValueError("JS literal: unterminated string")

    def number(self):
        self.skip()
        j = self.i
        if self.s[j] == "-":
            j += 1
        while j < self.n and (self.s[j].isdigit() or self.s[j] in ".eE"):
            j += 1
        tok = self.s[self.i:j]
        self.i = j
        return float(tok) if any(ch in tok for ch in ".eE") else int(tok)

    def ident(self):
        self.skip()
        j = self.i
        while j < self.n and (self.s[j].isalnum() or self.s[j] in "_$"):
            j += 1
        name = self.s[self.i:j]
        self.i = j
        if name == "true":
            return True
        if name == "false":
            return False
        if name in ("null", "undefined", "NaN"):
            return None
        return self.env.get(name)

    def key(self):
        c = self.peek()
        if c in "\"'":
            return self.string(c)
        self.skip()
        j = self.i
        while j < self.n and (self.s[j].isalnum() or self.s[j] in "_$"):
            j += 1
        name = self.s[self.i:j]
        if not name:
            raise ValueError("JS literal: bad key at %d" % self.i)
        self.i = j
        return name

    def obj(self):
        self.expect("{")
        out = {}
        while True:
            if self.peek() == "}":
                self.i += 1
                return out
            k = self.key()
            self.expect(":")
            out[k] = self.value()
            c = self.peek()
            if c == ",":
                self.i += 1
            elif c == "}":
                self.i += 1
                return out
            else:
                raise ValueError("JS literal: bad object at %d" % self.i)

    def arr(self):
        self.expect("[")
        out = []
        while True:
            if self.peek() == "]":
                self.i += 1
                return out
            out.append(self.value())
            c = self.peek()
            if c == ",":
                self.i += 1
            elif c == "]":
                self.i += 1
                return out
            else:
                raise ValueError("JS literal: bad array at %d" % self.i)


def eval_nuxt(html):
    """HTML 안의 window.__NUXT__=(function(...){...}(args)); 를 순수 파이썬으로 평가."""
    m = re.search(r"window\.__NUXT__\s*=\s*", html)
    if not m:
        raise ValueError("__NUXT__ 없음")
    s = html[m.end():]
    end = s.find("</script>")
    if end >= 0:
        s = s[:end]
    s = s.strip().rstrip(";").strip()
    if not s.startswith("(function"):
        return json.loads(s)
    p = JsLiteral(s)
    p.expect("(function")
    p.expect("(")
    params = []
    while True:
        if p.peek() == ")":
            p.i += 1
            break
        p.skip()
        j = p.i
        while j < p.n and (p.s[j].isalnum() or p.s[j] in "_$"):
            j += 1
        params.append(p.s[p.i:j])
        p.i = j
        if p.peek() == ",":
            p.i += 1
    p.expect("{")
    p.expect("return")
    start = p.i
    # 함수 본문을 닫는 '}' 위치를 중괄호·문자열 균형으로 찾는다
    i = start
    depth = 0
    instr = None
    esc = False
    while i < p.n:
        c = p.s[i]
        if instr:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == instr:
                instr = None
        else:
            if c in "\"'":
                instr = c
            elif c in "{([":
                depth += 1
            elif c in "})]":
                depth -= 1
        i += 1
        if not instr and depth < 0:
            break
    body_end = i - 1
    val_text = p.s[start:body_end].strip()
    rest = p.s[body_end + 1:].strip()
    if not rest.startswith("("):
        raise ValueError("__NUXT__ args missing: %r" % rest[:40])
    args_text = rest[1:rest.rfind(")")].strip()
    args = []
    if args_text:
        ap = JsLiteral(args_text)
        while True:
            args.append(ap.value())
            if ap.peek() == ",":
                ap.i += 1
                continue
            break
    env = {pid: (args[k] if k < len(args) else None) for k, pid in enumerate(env_keys(params))}
    return JsLiteral(val_text, env).parse()


def env_keys(params):
    return list(params)


# ---------------------------------------------------------------------------
# 스키장별 수집·정규화
#   반환: {"date": "YYYY-MM-DD"|None, "stale": bool, "slopes": {page_name: {day,night}},
#          "lifts": {page_name: st_code} | None, "hours": {...}, "notices": [...],
#          "observed": "HH:MM"|None, "extra": {...}}
# ---------------------------------------------------------------------------

# page RESORT_SLOPES / RESORT_LIFTS 에 실제로 쓰는 이름 순서 (텍스트 생성용)
YP_SLOPE_ORDER = ["옐로우", "뉴옐로우", "핑크", "메가그린", "레드파라다이스", "뉴레드", "레드",
                  "골드파라다이스", "레인보우파라다이스", "골드환타스틱", "블루", "골드밸리",
                  "레인보우4", "뉴골드", "레인보우1", "레인보우2", "레인보우3", "실버", "실버파라다이스",
                  "드래곤파크"]
YP_LIFT_CABLE = {"발왕산케이블카", "레인보우"}
ALP_SLOPE_ORDER = ["알파", "브라보", "찰리", "델타", "에코", "폭스트롯"]
HIGH1_SLOPE_ORDER = ["제우스 1", "제우스 2", "제우스 3", "제우스 3-1",
                     "아테나 2", "아테나 3", "아테나 3-1",
                     "아폴로 1", "아폴로 2", "아폴로 3", "아폴로 4", "아폴로 5", "아폴로 Ⅵ",
                     "빅토리아 1", "빅토리아 2", "빅토리아 3",
                     "헤라 1", "헤라 2", "헤라 3"]
HIGH1_LIFT_ORDER = ["주피터", "아테나", "아폴로", "제우스", "빅토리아", "헤라", "컨베어벨트"]
HIGH1_GONDOLA_ORDER = ["밸리", "마운틴", "팰리스"]
WELLI_SLOPE_ORDER = ["D1", "B2", "D+", "D2", "B1", "A1", "A2", "A3", "S1", "S2",
                     "C1", "C2", "C3", "C4", "C5", "E1", "E2", "E3"]
# 웰리힐리파크 슬로프 표시용 한글 이름 — 내부 키(WELLI_SLOPE_ORDER·data/state.json·data/status.json 의 slopes 키)는
# 영문 코드 그대로 두고, bar_html·점검 글 같은 화면 문구에만 '델타1 (D1)' 처럼 한글 이름을 먼저 쓴다.
WELLI_SLOPE_LABEL = {
    "A1": "알파1", "A2": "알파2", "A3": "알파3",
    "B1": "브라보1", "B2": "브라보2",
    "C1": "챌린지1", "C2": "챌린지2", "C3": "챌린지3", "C4": "챌린지4", "C5": "챌린지5",
    "D1": "델타1", "D2": "델타2", "D+": "델타+",
    "E1": "에코1", "E2": "에코2", "E3": "에코3",
    "S1": "스타익스프레스1", "S2": "스타익스프레스2",
}


def welli_label(n):
    ko = WELLI_SLOPE_LABEL.get(n)
    return "%s (%s)" % (ko, n) if ko else n
WELLI_LIFT_ORDER = ["델타", "브라보", "패밀리", "알파", "뉴알파", "챌린지", "에코", "관광곤돌라"]
ELY_SLOPE_ORDER = ["팬더", "래빗", "제브라", "드래곤", "호스", "페가수스", "디어", "퓨마", "래퍼드", "재규어"]
ELY_GRADE = {"팬더": "초급", "래빗": "초급", "제브라": "중급", "드래곤": "중급", "호스": "중급",
             "페가수스": "중급", "디어": "중급", "퓨마": "중급", "래퍼드": "최상급", "재규어": "최상급"}
ELY_LIFT_ORDER = ["A1", "A", "썬키드", "B", "C", "D", "E"]
JISAN_SLOPE_ORDER = ["1-1번 (레몬)", "1번 (레몬)", "2번 (오렌지)", "3번 (뉴오렌지)",
                     "7번 (실버)", "5번 (블루)", "6번 (실버)"]
JISAN_LIFT_ORDER = ["레몬", "오렌지", "뉴오렌지", "블루", "실버", "썬키드"]


def st_code(day, night):
    if day and night:
        return "both"
    if day:
        return "day"
    if night:
        return "night"
    return "closed"


def order_dict(d, order):
    out = {}
    for k in order:
        if k in d:
            out[k] = d[k]
    for k, v in d.items():
        if k not in out:
            out[k] = v
    return out


# ---- 1) 모나 용평 -----------------------------------------------------------
def fetch_yongpyong(http, ctx):
    html = http.request("https://www.yongpyong.co.kr/kor/skiNboard/slope/openStatusBoard.do")[1]
    body = strip_comments(html)
    m = re.search(r"슬로프 오픈 현황\s*\((\d{4}-\d{2}-\d{2})\)", body)
    date = m.group(1) if m else None
    hours_list = []
    if "slopeStatus" in body:
        head = body[:body.find("slopeStatus")]
        hours_list = re.findall(r"<th[^>]*>\s*(\d{1,2}:\d{2}\s*~\s*\d{1,2}:\d{2})\s*</th>", head)
    day_hours = hours_list[0].replace(" ", "") if len(hours_list) > 0 else None
    night_hours = hours_list[1].replace(" ", "") if len(hours_list) > 1 else None

    slopes = {}
    m = re.search(r'<tbody id="slopeStatus">(.*?)</tbody>', body, re.S)
    if m:
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1), re.S):
            cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
            if re.match(r"\s*<th", row) and len(cells) >= 4:
                name_raw, d_raw, n_raw = cells[1], cells[2], cells[3]
            elif len(cells) >= 3:
                name_raw, d_raw, n_raw = cells[0], cells[1], cells[2]
            else:
                continue
            name = clean_text(name_raw)
            if not name:
                continue
            slopes[name] = {"day": "OPEN" in clean_text(d_raw).upper(),
                            "night": "OPEN" in clean_text(n_raw).upper()}

    lifts = {}
    m = re.search(r'<tbody id="liftStatus">(.*?)</tbody>', body, re.S)
    if m:
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(1), re.S):
            cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
            if re.match(r"\s*<th", row) and len(cells) >= 4:
                name_raw, d_raw, n_raw = cells[1], cells[2], cells[3]
            elif len(cells) >= 3:
                name_raw, d_raw, n_raw = cells[0], cells[1], cells[2]
            else:
                continue
            name = re.sub(r"\(\s*\d+\s*인승\s*\)", "", clean_text(name_raw)).strip()
            if not name:
                continue
            lifts[name] = st_code("OPEN" in clean_text(d_raw).upper(), "OPEN" in clean_text(n_raw).upper())

    notices = []
    try:
        nh = http.request("https://www.yongpyong.co.kr/kor/guide/notice/list.do",
                          data={"pageIndex": "1", "noticeDvi": "", "searchCnd": "", "searchWrd": ""})[1]
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", nh, re.S):
            mm = re.search(r'href="([^"]*notice/read\.do\?noticeId=(\d+))"[^>]*>(.*?)</a>', tr, re.S)
            if not mm:
                continue
            title = clean_text(mm.group(3))
            dm = re.search(r"(\d{4}-\d{2}-\d{2})", tr)
            notices.append({"id": mm.group(2), "title": title,
                            "date": dm.group(1) if dm else None,
                            "url": "https://www.yongpyong.co.kr" + mm.group(1)})
    except Exception as e:  # noqa: BLE001
        log("  [warn] yongpyong notices:", e)

    return {"date": date, "stale": bool(date and date != ctx["today"]),
            "slopes": order_dict(slopes, YP_SLOPE_ORDER),
            "lifts": order_dict(lifts, [n for n in lifts]),
            "hours": {"day": day_hours, "night": night_hours},
            "notices": notices, "observed": None, "extra": {}}


# ---- 2) 알펜시아 ------------------------------------------------------------
ALP_SEQ = {"알파": 111121, "브라보": 111131, "찰리": 111141, "델타": 111151,
           "에코": 111161, "폭스트롯": 111171}


def fetch_alpensia(http, ctx):
    html = http.request("https://m.alpensia.com/ski/slope-now.do?lang=ko")[1]
    m = re.search(r"var\s+json\s*=\s*\$\.parseJSON\('(.*?)'\);", html, re.S)
    arr = []
    if m:
        try:
            arr = json.loads(js_unescape(m.group(1)))
        except Exception:  # noqa: BLE001
            arr = []
    by = {int(it.get("ski700ConditionStatusSeq")): it for it in arr if it.get("ski700ConditionStatusSeq")}
    today = ctx["today"]

    def val(seq):
        it = by.get(seq)
        return (it.get("ski700ConditionStatusData") or "").strip() if it else ""

    slopes = {}
    for name, base in ALP_SEQ.items():
        d1, d2 = val(base + 1), val(base + 2)
        n1, n2 = val(base + 3), val(base + 4)
        day = bool(d1 and d2 and d1 <= today <= d2)
        night = bool(n1 and n2 and n1 <= today <= n2)
        slopes[name] = {"day": day, "night": night}

    def hours_from(s):
        mm = re.search(r"(\d{1,2}:\d{2})\s*~\s*(\d{1,2}:\d{2})", s)
        return (mm.group(1) + "~" + mm.group(2)) if mm else None

    day_hours = hours_from(val(111111))
    night_hours = hours_from(val(111112))
    sled_hours = None
    sled_txt = val(111111)
    sm = re.search(r"눈썰매장[^0-9]*(\d{1,2}:\d{2})\s*~\s*(\d{1,2}:\d{2})", sled_txt)
    if sm:
        sled_hours = sm.group(1) + "~" + sm.group(2)
    sled_open = False
    if by.get(111182) and by.get(111183):
        sd1, sd2 = val(111182), val(111183)
        sled_open = bool(sd1 and sd2 and sd1 <= today <= sd2)

    notices = []
    try:
        nh = http.request("https://www.alpensia.com/customer/notice/selectBoardList.do",
                          data={"pageIndex": "1", "searchReqType": "SCH",
                                "bbsId": "BBSMSTR_000000000072",
                                "searchCondition": "0", "searchKeyword": ""})[1]
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", nh, re.S):
            mm = re.search(r"detailView\('(\d+)'[^>]*>(.*?)</a>", tr, re.S)
            if not mm:
                continue
            title = clean_text(mm.group(2))
            dm = re.search(r'<td[^>]*nowrap[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</td>', tr)
            notices.append({
                "id": mm.group(1), "title": title,
                "date": dm.group(1) if dm else None,
                "url": "https://m.alpensia.com/customer/notice/selectBoardArticle.do"
                       "?bbsId=BBSMSTR_000000000072&nttId=" + mm.group(1),
            })
    except Exception as e:  # noqa: BLE001
        log("  [warn] alpensia notices:", e)

    return {"date": today, "stale": False,
            "slopes": order_dict(slopes, ALP_SLOPE_ORDER),
            "lifts": None,
            "hours": {"day": day_hours, "night": night_hours},
            "notices": notices, "observed": None,
            "extra": {"sled_hours": sled_hours, "sled_open": sled_open}}


# ---- 3) 하이원 --------------------------------------------------------------
HIGH1_ROMAN = {"Ⅰ": "1", "Ⅱ": "2", "Ⅲ": "3", "Ⅳ": "4", "Ⅴ": "5", "Ⅵ": "6"}
HIGH1_ALIAS = {"아폴로 6": "아폴로 Ⅵ"}


def _high1_arabic(sub):
    s = sub.strip()
    out = ""
    for ch in s:
        out += HIGH1_ROMAN.get(ch, ch)
    return out


def fetch_high1(http, ctx):
    try:
        http.request("https://www.high1.com/")
    except Exception:  # noqa: BLE001
        pass
    html = http.request("https://www.high1.com/ski/slopeView.do?key=748&mode=p")[1]
    body = strip_comments(html)

    slopes = {}
    m = re.search(r"<table[^>]*>\s*<caption>\s*슬로프 오픈현황.*?</table>", body, re.S)
    if not m:
        ms = list(re.finditer(r"<table.*?</table>", body, re.S))
        m = ms[0] if ms else None
    if m:
        tb = m.group(0)
        tm = re.search(r"<tbody[^>]*>(.*?)</tbody>", tb, re.S)
        fam = None
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", tm.group(1) if tm else "", re.S):
            cells = [clean_text(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
            if not cells:
                continue
            if len(cells) >= 4 and "(" in cells[0]:
                fam = re.sub(r"\s*\(.*\)\s*$", "", cells[0]).strip()
                sub, d_raw, n_raw = cells[1], cells[2], cells[3]
            elif len(cells) >= 3:
                sub, d_raw, n_raw = cells[0], cells[1], cells[2]
            else:
                continue
            sub_a = _high1_arabic(sub)
            name = (fam + " " + sub_a).strip() if fam else sub_a
            name = HIGH1_ALIAS.get(name, name)
            slopes[name] = {"day": "OPEN" in d_raw.upper(), "night": "OPEN" in n_raw.upper()}

    lifts = {}
    try:
        lh = strip_comments(http.request("https://www.high1.com/ski/slopeView.do?key=749&mode=g")[1])
        lt = re.search(r"<table.*?</table>", lh, re.S)
        if lt:
            tm = re.search(r"<tbody[^>]*>(.*?)</tbody>", lt.group(0), re.S)
            for row in re.findall(r"<tr[^>]*>(.*?)</tr>", tm.group(1) if tm else "", re.S):
                cells = [clean_text(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)]
                nm = None
                for c in cells[:2]:
                    mm = re.search(r"\(([A-Z][A-Z .]+)\)", c)
                    if mm:
                        nm = c[:mm.start()].strip()
                        break
                if not nm:
                    continue
                flags = [c.upper() for c in cells if c.upper() in ("OPEN", "CLOSE")]
                if len(flags) >= 2:
                    lifts[nm] = st_code(flags[0] == "OPEN", flags[1] == "OPEN")
    except Exception as e:  # noqa: BLE001
        log("  [warn] high1 lifts:", e)

    notices = []
    try:
        nh = http.request("https://www.high1.com/www/selectBbsNttList.do?bbsNo=85&key=611")[1]
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", nh, re.S):
            mm = re.search(r"nttNo=(\d+)[^\"']*\"[^>]*>(.*?)</a>", tr, re.S)
            if not mm:
                continue
            title = clean_text(mm.group(2))
            dm = re.search(r"(\d{4})\.(\d{2})\.(\d{2})", tr)
            notices.append({
                "id": mm.group(1), "title": title,
                "date": "%s-%s-%s" % (dm.group(1), dm.group(2), dm.group(3)) if dm else None,
                "url": "https://www.high1.com/www/selectBbsNttView.do?key=611&bbsNo=85&nttNo=" + mm.group(1),
            })
    except Exception as e:  # noqa: BLE001
        log("  [warn] high1 notices:", e)

    return {"date": ctx["today"], "stale": False,
            "slopes": order_dict(slopes, HIGH1_SLOPE_ORDER),
            "lifts": order_dict(lifts, HIGH1_LIFT_ORDER + HIGH1_GONDOLA_ORDER) if lifts else None,
            "hours": {"day": None, "night": None},
            "notices": notices, "observed": None, "extra": {}}


# ---- 4) 웰리힐리파크 --------------------------------------------------------
def fetch_wellihilli(http, ctx):
    html = http.request("https://www.wellihillipark.com/snowpark/ski-school/schedule/open-slope")[1]
    nuxt = eval_nuxt(html)
    d = (nuxt.get("data") or [{}])[0] if isinstance(nuxt.get("data"), list) else nuxt.get("data") or {}

    slopes = {}
    for _, v in (d.get("slopeStatus") or {}).items():
        name = str(v.get("dtlTp") or "").strip()
        if not name:
            continue
        day = v.get("aftn") == "Y"
        night = v.get("mngt") == "Y"
        slopes[name] = {"day": day, "night": night}
        if v.get("rmrk"):
            slopes[name]["rmrk"] = v.get("rmrk")

    lifts = {}
    for _, v in (d.get("liftStatus") or {}).items():
        name = str(v.get("dtlTp") or "").strip()
        if v.get("rmrk") == "관광곤돌라" or name == "곤돌라":
            name = "관광곤돌라"
        if not name:
            continue
        lifts[name] = st_code(v.get("aftn") == "Y", v.get("mngt") == "Y")

    # 운영 시간 (열린 슬로프·리프트의 시간 문자열에서)
    day_hours = night_hours = None
    for src in list((d.get("slopeStatus") or {}).values()) + list((d.get("liftStatus") or {}).values()):
        if day_hours is None and src.get("aftn") == "Y" and src.get("aftnStrt") and src.get("aftnEnd"):
            day_hours = "%s~%s" % (src["aftnStrt"], src["aftnEnd"])
        if night_hours is None and src.get("mngt") == "Y" and src.get("mngtStrt") and src.get("mngtEnd"):
            night_hours = "%s~%s" % (src["mngtStrt"], src["mngtEnd"])
        if day_hours and night_hours:
            break

    sled = {}
    for _, v in (d.get("sledStatus") or {}).items():
        sled = {"ok": v.get("aftn") == "Y", "rmrk": v.get("rmrk") or "",
                "hours": ("%s~%s" % (v.get("aftnStrt"), v.get("aftnEnd"))
                          if v.get("aftnStrt") and v.get("aftnEnd") else "")}

    # 공식 현황표 재저장 시각 (modYmd+modHis) — 가장 큰 값
    observed = None
    for v in list((d.get("slopeStatus") or {}).values()) + list((d.get("liftStatus") or {}).values()):
        ymd, his = v.get("modYmd"), v.get("modHis")
        if ymd and his and len(str(ymd)) == 8 and len(str(his)) == 6:
            key = str(ymd) + str(his)
            if observed is None or key > observed[0]:
                observed = (key, "%s-%s-%sT%s:%s:%s+09:00" % (
                    str(ymd)[:4], str(ymd)[4:6], str(ymd)[6:8],
                    str(his)[:2], str(his)[2:4], str(his)[4:6]))

    notices = []
    try:
        nh = http.request("https://www.wellihillipark.com/home/customer/notice")[1]
        nn = eval_nuxt(nh)
        nd = (nn.get("data") or [{}])[0] if isinstance(nn.get("data"), list) else {}
        for it in (nd.get("itemList") or []):
            ymd = str(it.get("rgstYmd") or "")
            date = "%s-%s-%s" % (ymd[:4], ymd[4:6], ymd[6:8]) if len(ymd) == 8 else None
            notices.append({
                "id": str(it.get("seq")), "title": clean_text(str(it.get("ttl") or "")),
                "date": date,
                "url": "https://www.wellihillipark.com/home/customer/notice/detail?seq=" + str(it.get("seq")),
            })
    except Exception as e:  # noqa: BLE001
        log("  [warn] wellihilli notices:", e)

    # rmrk 는 슬로프 생태 정보라 슬로프 맵에는 'open' 만 남기도록 복사본 유지
    slope_out = {k: {"day": v["day"], "night": v["night"]} for k, v in slopes.items()}
    rmrks = {k: v["rmrk"] for k, v in slopes.items() if v.get("rmrk")}

    return {"date": ctx["today"], "stale": False,
            "slopes": order_dict(slope_out, WELLI_SLOPE_ORDER),
            "lifts": order_dict(lifts, WELLI_LIFT_ORDER) if lifts else None,
            "hours": {"day": day_hours, "night": night_hours},
            "notices": notices, "observed": observed[1] if observed else None,
            "extra": {"sled": sled, "rmrks": rmrks}}


# ---- 5) 엘리시안 강촌 --------------------------------------------------------
ELY_API = "https://api.elysian.co.kr/api/v1"
ELY_KEY_FALLBACK = "7Ji067mE64OQIOuCmOyLnOuCmOuniA=="
# 슬로프 팝업(공식 안내) 운영 시간 — 09:00~17:00 / 정설 17:00~18:30 / 야간 18:30~23:00 / 심야 23:00~02:00
ELY_DAY_HOURS = "09:00~17:00"
ELY_NIGHT_HOURS = "18:30~23:00"
ELY_LATE_HOURS = "23:00~02:00"


def _elysian_key(http):
    try:
        page = http.request("https://www.elysian.co.kr/about-gangchon/ski")[1]
        m = re.search(r'src="([^"]*entry/index-[0-9a-f]+\.js)"', page)
        if m:
            u = m.group(1)
            if u.startswith("/"):
                u = "https://www.elysian.co.kr" + u
            bundle = http.request(u)[1]
            k = re.search(r'x-api-key"\]\s*=\s*"([^"]+)"', bundle)
            if k:
                return k.group(1)
    except Exception as e:  # noqa: BLE001
        log("  [warn] elysian key extract:", e)
    return ELY_KEY_FALLBACK


def fetch_elysian(http, ctx):
    key = _elysian_key(http)
    hdrs = {"Content-Type": "application/json; charset=utf-8", "Accept": ACCEPT_JSON,
            "x-api-key": key, "Origin": "https://www.elysian.co.kr",
            "Referer": "https://www.elysian.co.kr/"}
    st, txt = http.request(ELY_API + "/resort-Intro/slope-list",
                           data=json.dumps({"ASLOPE_DATE": ctx["today"]}).encode("utf-8"), headers=hdrs)
    rows = []
    try:
        rows = json.loads(txt).get("data") or []
    except Exception:  # noqa: BLE001
        rows = []
    by = {str(r.get("SLOPE") or "").strip(): r for r in rows}

    def flags(name):
        r = by.get(name) or {}
        day = str(r.get("WEEKLY") or "0") == "1"
        night = any(str(r.get(k) or "0") == "1" for k in ("NIGHT_TIME", "LATE_AT_NIGHT", "EARLY_DAWN"))
        return day, night

    def combine(names):
        d = n = False
        for nm in names:
            a, b = flags(nm)
            d = d or a
            n = n or b
        return {"day": d, "night": n}

    slopes = {
        "팬더": combine(["팬더"]),
        "래빗": combine(["래빗"]),
        "제브라": combine(["호스/제브라"]),
        "드래곤": combine(["드래곤/래빗"]),
        "호스": combine(["호스/제브라", "호스/페가수스"]),
        "페가수스": combine(["호스/페가수스"]),
        "디어": combine(["디어"]),
        "퓨마": combine(["퓨마"]),
        "래퍼드": combine(["레퍼드"]),
        "재규어": {"day": False, "night": False},
    }

    mid = ["제브라", "드래곤", "호스", "페가수스", "디어", "퓨마"]
    high = ["래퍼드", "재규어"]
    lifts = {
        "A1": st_code(slopes["팬더"]["day"], slopes["팬더"]["night"]),
        "A": st_code(slopes["래빗"]["day"], slopes["래빗"]["night"]),
        "썬키드": "closed",
        "B": st_code(any(slopes[n]["day"] for n in mid), any(slopes[n]["night"] for n in mid)),
        "C": st_code(any(slopes[n]["day"] for n in mid), any(slopes[n]["night"] for n in mid)),
        "D": st_code(any(slopes[n]["day"] for n in high), any(slopes[n]["night"] for n in high)),
        "E": st_code(any(slopes[n]["day"] for n in high), any(slopes[n]["night"] for n in high)),
    }

    notices = []
    try:
        nh = http.request(ELY_API + "/service-center/home-news-list",
                          data=json.dumps({"location": "gangchon", "limit": "10"}).encode("utf-8"),
                          headers=hdrs)[1]
        for it in (json.loads(nh).get("data") or []):
            div = str(it.get("DIVISION") or "")
            if div == "골프":
                continue  # 골프 공지는 스키장과 무관
            adate = str(it.get("ADATE") or "")
            notices.append({
                "id": str(it.get("ID")), "title": clean_text(str(it.get("TITLE") or "")),
                "date": adate or None,
                "url": "https://www.elysian.co.kr/customer-notice-details/%s?location=gangchon" % it.get("ID"),
            })
    except Exception as e:  # noqa: BLE001
        log("  [warn] elysian notices:", e)

    return {"date": ctx["today"], "stale": False,
            "slopes": order_dict(slopes, ELY_SLOPE_ORDER),
            "lifts": order_dict(lifts, ELY_LIFT_ORDER),
            "hours": {"day": ELY_DAY_HOURS, "night": ELY_NIGHT_HOURS},
            "notices": notices, "observed": None, "extra": {"late_night_hours": ELY_LATE_HOURS}}


# ---- 6) 지산 포레스트 -------------------------------------------------------
JISAN_SLOPE_MAP = {"1-1": "1-1번 (레몬)", "1": "1번 (레몬)", "2": "2번 (오렌지)", "뉴 오렌지": "3번 (뉴오렌지)",
                   "5": "5번 (블루)", "6": "6번 (실버)", "7": "7번 (실버)"}
JISAN_LIFT_MAP = {"썬키드": "썬키드", "레몬": "레몬", "오렌지": "오렌지", "뉴 오렌지": "뉴오렌지",
                  "블루": "블루", "실버": "실버"}


def _jisan_tables(html):
    return re.findall(r'<table class="slope_table[^"]*"[^>]*>(.*?)</table>', html, re.S)


def _jisan_states(tb, name_map, order):
    """Jisan slope_table → {page_name: {"day": bool, "night": bool}} (+ 심야는 별도)"""
    out = {}
    hm = re.search(r"<thead>(.*?)</thead>", tb, re.S)
    if not hm:
        return out
    hrows = re.findall(r"<tr[^>]*>(.*?)</tr>", hm.group(1), re.S)
    if not hrows:
        return out
    headers = [clean_text(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", hrows[0], re.S)][1:]
    bm = re.search(r"<tbody>(.*?)</tbody>", tb, re.S)
    if not bm:
        return out
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", bm.group(1), re.S):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S)
        if not cells:
            continue
        tit = clean_text(cells[0])
        is_day = "주간" in tit
        is_night = "야간" in tit
        is_late = "심야" in tit
        if not (is_day or is_night or is_late):
            continue
        for idx, cell in enumerate(cells[1:]):
            if idx >= len(headers):
                break
            hname = headers[idx]
            page_name = name_map.get(hname)
            if not page_name:
                continue
            im = re.search(r"slope_(open|ready|close)\.png", cell)
            state = im.group(1) if im else "close"
            rec = out.setdefault(page_name, {"day": False, "night": False})
            if state == "open":
                if is_day:
                    rec["day"] = True
                elif is_night or is_late:
                    rec["night"] = True
    return out


def fetch_jisan(http, ctx):
    html = http.request("https://www.jisanresort.co.kr/w/ski/slopes/info.asp")[1]
    # 2026-12-24 시즌 개장 페이지부터 탭 제목이 '2026년 12월 24일 26/27시즌 개장'으로 바뀜
    # → 현재 선택된 탭(<li class="on">)의 날짜를 먼저 읽고, 없으면 예전 문구로 되돌아간다.
    m = re.search(r'<li class="on[^"]*">.*?(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일', html, re.S)
    if not m:
        m = re.search(r"(\d{4})년\s*(\d{1,2})월\s*(\d{1,2})일\s*슬로프 운영안내", html)
    date = None
    if m:
        date = "%04d-%02d-%02d" % (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    stale = not (date and date == ctx["today"])

    slopes = {}
    lifts = {}
    tabs = _jisan_tables(html)
    if tabs:
        try:
            slopes = _jisan_states(tabs[0], JISAN_SLOPE_MAP, JISAN_SLOPE_ORDER)
        except Exception as e:  # noqa: BLE001
            log("  [warn] jisan slopes:", e)
    if len(tabs) > 1:
        try:
            lt = _jisan_states(tabs[1], JISAN_LIFT_MAP, JISAN_LIFT_ORDER)
            lifts = {k: st_code(v["day"], v["night"]) for k, v in lt.items()}
        except Exception as e:  # noqa: BLE001
            log("  [warn] jisan lifts:", e)

    if stale:
        # 지난 시즌 안내 표(예: 2026년 3월 1일 폐장 안내)는 오늘 현황이 아니다 → 덮어쓰지 않는다
        slopes = {}
        lifts = {}

    notices = []
    try:
        nh = http.request("https://www.jisanresort.co.kr/w/event/notice.asp")[1]
        for m2 in re.finditer(r"<li>(.*?)</li>", nh, re.S):
            blk = m2.group(1)
            sm = re.search(r"board_sw=notice,seq=(\d+)", blk)
            if not sm:
                continue
            tm = re.search(r'<p class="tit[^>]*>(.*?)</p>', blk, re.S)
            dm = re.search(r'<p class="date[^>]*>(.*?)</p>', blk, re.S)
            lm = re.search(r'<div class="label[^"]*">\s*(.*?)\s*</div>', blk, re.S)
            label = clean_text(lm.group(1)) if lm else ""
            if label == "골프":
                continue
            d = clean_text(dm.group(1)) if dm else ""
            dm2 = re.search(r"(\d{4})\.(\d{1,2})\.(\d{1,2})", d)
            notices.append({
                "id": sm.group(1), "title": clean_text(tm.group(1)) if tm else "",
                "date": ("%04d-%02d-%02d" % (int(dm2.group(1)), int(dm2.group(2)), int(dm2.group(3))))
                if dm2 else None,
                "url": "https://www.jisanresort.co.kr/w/event/board_view.asp?board_sw=notice&seq=" + sm.group(1),
            })
    except Exception as e:  # noqa: BLE001
        log("  [warn] jisan notices:", e)

    return {"date": date, "stale": stale,
            "slopes": order_dict(slopes, JISAN_SLOPE_ORDER) if slopes else {},
            "lifts": order_dict(lifts, JISAN_LIFT_ORDER) if lifts else None,
            "hours": {"day": "09:00~23:00", "night": None},
            "notices": notices, "observed": None, "extra": {}}


# ---------------------------------------------------------------------------
# 웹캠 대표 스트림 헬스체크 (가벼운 GET 1회씩 — 과도한 요청 금지)
# ---------------------------------------------------------------------------
ELY_CAM_TOKEN = ("eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
                 "eyJwYXRoIjoiL21haW4uc3RyZWFtIiwiZXhwIjoxODI0ODcyNDAwfQ."
                 "ZQxQ30C3ZxdlaA88LHJTN1dhdMhxxjPUAEI1ymZnB1g")
CAMS = {
    "yongpyong": "https://live.yongpyong.co.kr/cam11/index.m3u8",
    "alpensia": "https://i.ytimg.com/vi/mNElgJ0XYTU/hqdefault_live.jpg",
    "high1": ("https://x6-hls-proxy.evaad83-624.workers.dev/?u=" +
              urllib.parse.quote("http://59.30.12.195:1935/live/ch1.stream/playlist.m3u8", safe="")),
    "wellihilli": "https://live.wellihillipark.com/wellihillipark/_definst_/cam02.stream/playlist.m3u8",
    "elysian": "https://webcam01.elysian.co.kr/main.stream/playlist.m3u8?token=" + ELY_CAM_TOKEN,
    "jisan": "https://ant.livecity.co.kr:5443/jisancam/streams/jisan1.m3u8",
}


def check_cams():
    out = {}
    for rk in RESORT_ORDER:
        url = CAMS[rk]
        ok = False
        code = None
        err = None
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            with urllib.request.urlopen(req, timeout=12) as r:
                code = r.status
                first = r.read(256)
                ok = (r.status == 200 and len(first) > 0)
        except Exception as e:  # noqa: BLE001
            err = "%s: %s" % (type(e).__name__, str(e)[:120])
        out[rk] = {"ok": ok, "http": code, "error": err}
    return out


def validate_result(rk, d):
    """일시적인 빈 응답·부분 로딩을 정상 상태로 오인하지 않도록 최소 항목 수를 확인한다."""
    if d.get("stale"):
        return
    mins = {
        "yongpyong": (15, 10), "alpensia": (6, None), "high1": (12, 6),
        "wellihilli": (15, 6), "elysian": (8, 7), "jisan": (5, 4),
    }
    smin, lmin = mins.get(rk, (1, None))
    ns = len(d.get("slopes") or {})
    if ns < smin:
        raise ValueError("슬로프 %d개뿐 (기대 %d개 이상) — 페이지 부분 응답 가능성" % (ns, smin))
    if lmin is not None:
        nl = len(d.get("lifts") or {})
        if nl < lmin:
            raise ValueError("리프트 %d개뿐 (기대 %d개 이상) — 페이지 부분 응답 가능성" % (nl, lmin))


# ---------------------------------------------------------------------------
# 요약 문구(오픈 박스·점검 글) 생성
# ---------------------------------------------------------------------------
def _slope_sets(slopes, order):
    day = [n for n in order if n in slopes and slopes[n].get("day")]
    night = [n for n in order if n in slopes and slopes[n].get("night")]
    return day, night


def _hours_text(hours):
    dh, nh = hours.get("day"), hours.get("night")
    if dh and nh:
        return "(%s·%s)" % (dh, nh)
    if dh:
        return "(%s)" % dh
    if nh:
        return "(야간 %s)" % nh
    return ""


def _lift_phrase(lifts, names, figure=True):
    both = [n for n in names if lifts.get(n) == "both"]
    day = [n for n in names if lifts.get(n) == "day"]
    night = [n for n in names if lifts.get(n) == "night"]
    parts = []
    if both:
        parts.append(("주·야간 " + "·".join(both)) if not figure else ("주·야간 %d기(%s)" % (len(both), "·".join(both))))
    if day:
        parts.append(("주간 " + "·".join(day)) if not figure else ("주간 %d기(%s)" % (len(day), "·".join(day))))
    if night:
        parts.append(("야간 " + "·".join(night)) if not figure else ("야간 %d기(%s)" % (len(night), "·".join(night))))
    return parts


def build_texts(rk, data, now_dt, ctx):
    """(bar_html, routine) — 오픈 요약 박스 + data-routine 점검 글."""
    date_label = md(now_dt)
    hm_s = hm(now_dt)
    ts = iso(now_dt)
    slopes = data.get("slopes") or {}
    lifts = data.get("lifts") or {}
    hours = data.get("hours") or {}
    extra = data.get("extra") or {}
    hour_txt = _hours_text(hours)
    bar_head = "<strong>오픈 (%s):</strong> " % date_label
    stale_note = (ctx.get("scheduled_notes") or {}).get(rk)

    if data.get("stale") and not slopes:
        # 오늘 날짜 현황표가 아직 없는 리조트(예: 개장 전 지산) — 정적 안내 문구를 살린다
        if stale_note:
            bar = bar_head + "26/27 <strong>개장 전</strong> · " + stale_note
            title = "오늘(%s) %s 확인 — 26/27 개장 전" % (date_label, hm_s)
            body = "공식 슬로프 현황표는 아직 지난 시즌 안내 · " + stale_note
        else:
            bar = bar_head + "<strong>오늘 슬로프 현황 없음</strong> — 공식 현황표 갱신 대기"
            title = "오늘(%s) %s 확인 — 공식 슬로프 현황표 갱신 대기" % (date_label, hm_s)
            body = "공식 슬로프 현황표가 아직 지난 시즌 안내예요"
        href = ctx["hrefs"][rk]
        return bar, {"ts": ts, "date": date_label, "title": title, "body": body, "href": href}

    order = {
        "yongpyong": YP_SLOPE_ORDER, "alpensia": ALP_SLOPE_ORDER, "high1": HIGH1_SLOPE_ORDER,
        "wellihilli": WELLI_SLOPE_ORDER, "elysian": ELY_SLOPE_ORDER, "jisan": JISAN_SLOPE_ORDER,
    }[rk]
    day, night = _slope_sets(slopes, order)

    if rk == "yongpyong":
        same = day == night and day
        if same:
            head = "%d면 주·야간" % len(day)
            names = "·".join(day)
        elif day and night:
            head = "주간 %d면·야간 %d면" % (len(day), len(night))
            names = "주간 %s / 야간 %s" % ("·".join(day), "·".join(night))
        elif day:
            head = "주간 %d면" % len(day)
            names = "·".join(day)
        elif night:
            head = "야간 %d면" % len(night)
            names = "·".join(night)
        else:
            head = "오픈 슬로프 없음"
            names = "모든 슬로프 CLOSE"
        ski = [n for n in lifts if n not in YP_LIFT_CABLE]
        lp = _lift_phrase(lifts, ski, figure=True)
        cable = lifts.get("발왕산케이블카")
        cable_txt = ""
        if cable in ("both", "day", "night"):
            cable_txt = "발왕산 관광케이블카 " + ({"both": "주·야간", "day": "주간", "night": "야간"}[cable])
        bar = bar_head + "<strong>%s</strong>%s" % (head, hour_txt)
        if lp:
            bar += " · <strong>리프트 %s</strong>" % ", ".join(
                re.sub(r"주·야간|주간|야간", lambda m: m.group(0), p) for p in lp)
        if cable_txt:
            bar += " · " + cable_txt
        title = "오늘(%s) %s 확인 — %s" % (date_label, hm_s, head)
        body_parts = ["%s" % names]
        if hour_txt:
            body_parts[0] += " (주간 %s · 야간 %s)" % (hours.get("day") or "-", hours.get("night") or "-")
        ldesc = ", ".join(lp) if lp else "리프트 운행 없음"
        body_parts.append("리프트 " + ldesc + (" · " + cable_txt if cable_txt else ""))
        body_parts.append("나머지 면·심야 휴장")
        body = " · ".join(body_parts)

    elif rk == "alpensia":
        if day or night:
            nm = "·".join(dict.fromkeys(day + night))
            if day == night and day:
                head = "%s %d면 주·야간" % (nm, len(day))
            else:
                head = "%s 주간 %d면·야간 %d면" % (nm, len(day), len(night)) if (day and night) else (
                    "%s %s %d면" % (nm, "주간" if day else "야간", len(day or night)))
        else:
            head = "오픈 슬로프 없음"
        bar = bar_head + "<strong>%s</strong>%s" % (head, hour_txt)
        title = "오늘(%s) %s 확인 — %s" % (date_label, hm_s, head)
        body_parts = []
        if day:
            body_parts.append("주간 %s %s" % ("·".join(day), hours.get("day") or ""))
        if night:
            body_parts.append("야간 %s %s" % ("·".join(night), hours.get("night") or ""))
        if extra.get("sled_hours"):
            body_parts.append("눈썰매장 %s%s" % (extra["sled_hours"], "" if extra.get("sled_open") else " (오늘 미운영)"))
        body_parts.append("나머지 면·심야 휴장")
        body = " · ".join(body_parts)

    elif rk == "high1":
        head = "주간 %d면·야간 %d면" % (len(day), len(night))
        bar = bar_head + "<strong>%s</strong>" % head
        lp = _lift_phrase(lifts, HIGH1_LIFT_ORDER, figure=False)
        if lp:
            bar += " · <strong>리프트</strong> " + ", ".join(lp)
        gp = _lift_phrase(lifts, HIGH1_GONDOLA_ORDER, figure=False)
        if gp:
            bar += " · 운탄고도 " + ", ".join(gp)
        title = "오늘(%s) %s 확인 — %s" % (date_label, hm_s, head)
        parts = []
        if day:
            parts.append("주간 " + "·".join(day))
        if night:
            parts.append("야간 " + "·".join(night))
        if lp:
            parts.append("리프트 " + ", ".join(lp))
        if gp:
            parts.append("운탄고도 " + ", ".join(gp))
        body = " · ".join(parts)

    elif rk == "wellihilli":
        if day == night and day:
            nm = "·".join(welli_label(n) for n in day)
            head = "%s %d면" % (nm, len(day))
            head2 = head + (" 주간 %s + 야간 %s" % (hours.get("day"), hours.get("night"))
                            if hours.get("day") and hours.get("night") else "")
        elif day or night:
            nm = "·".join(welli_label(n) for n in dict.fromkeys(day + night))
            head = "%s 주간 %d면·야간 %d면" % (nm, len(day), len(night))
            head2 = head
        else:
            head = "오픈 슬로프 없음"
            head2 = head
        bar = bar_head + "<strong>%s</strong>" % head
        bar += (" " + hour_txt) if hour_txt else ""
        lp = _lift_phrase(lifts, WELLI_LIFT_ORDER, figure=False)
        if lp:
            bar += " · <strong>리프트 %s</strong>" % ", ".join(lp)
        sled = extra.get("sled") or {}
        if sled.get("hours"):
            bar += " · 눈썰매장 %s" % sled["hours"]
        title = "오늘(%s) %s 확인 — %s" % (date_label, hm_s, head2)
        parts = []
        if lp:
            parts.append("리프트 " + ", ".join(lp))
        if sled.get("hours"):
            parts.append("눈썰매장 %s" % sled["hours"])
        for nm2, rmk in (extra.get("rmrks") or {}).items():
            disp = welli_label(nm2)
            pairs = re.findall(r"(\d{1,2}:\d{2})\s*[-~]\s*(\d{1,2}:\d{2})", rmk or "")
            if pairs:
                parts.append("%s 모글 %s" % (disp, "·".join("%s~%s" % p for p in pairs)))
            elif rmk:
                parts.append("%s %s" % (disp, rmk[:40]))
        if not parts:
            parts.append("나머지 면·리프트 미운행")
        body = " · ".join(parts)

    elif rk == "elysian":
        day_grades = {ELY_GRADE.get(n) for n in day} if day else set()
        grade = ""
        if day and len(day_grades) == 1 and None not in day_grades:
            grade = "(%s)" % list(day_grades)[0]
        if day == night and day:
            head = "%s%s 주간·야간" % ("·".join(day), grade)
        elif day and not night:
            head = "%s%s 주간 %s" % ("·".join(day), grade, hours.get("day") or ELY_DAY_HOURS)
        elif night and not day:
            head = "%s%s 야간 %s" % ("·".join(night), grade, hours.get("night") or ELY_NIGHT_HOURS)
        elif day and night:
            head = "%s%s 주간 %d면·야간 %d면" % ("·".join(dict.fromkeys(day + night)), grade, len(day), len(night))
        else:
            head = "오픈 슬로프 없음"
        bar = bar_head + "<strong>%s</strong>" % head
        if night:
            bar += " · 야간 %s" % (hours.get("night") or ELY_NIGHT_HOURS)
        else:
            bar += " · 야간·심야 휴장"
        lp = _lift_phrase(lifts, ELY_LIFT_ORDER, figure=False)
        if lp:
            bar += " · <strong>리프트 %s</strong>" % ", ".join(lp)
        bar += " · 정설 17:00~18:30"
        title = "오늘(%s) %s 확인 — %s" % (date_label, hm_s, head)
        parts = []
        parts.append("정설 17:00~18:30")
        if "팬더" in day:
            parts.append("팬더는 A1 리프트")
        if not night:
            parts.append("야간·심야 휴장")
        body = " · ".join(parts)

    else:  # jisan (오늘 날짜 표가 있는 날)
        if day == night and day:
            head = "%s %d면 주·야간" % ("·".join(day), len(day))
        elif day or night:
            head = "주간 %d면·야간 %d면" % (len(day), len(night))
        else:
            head = "오픈 슬로프 없음"
        bar = bar_head + "<strong>%s</strong>%s" % (head, hour_txt)
        lp = _lift_phrase(lifts, JISAN_LIFT_ORDER, figure=False)
        if lp:
            bar += " · <strong>리프트 %s</strong>" % ", ".join(lp)
        title = "오늘(%s) %s 확인 — %s" % (date_label, hm_s, head)
        parts = []
        if day:
            parts.append("주간 " + "·".join(day))
        if night:
            parts.append("야간 " + "·".join(night))
        if lp:
            parts.append("리프트 " + ", ".join(lp))
        body = " · ".join(parts) if parts else "모든 슬로프 CLOSE"

    return bar, {"ts": ts, "date": date_label, "title": title, "body": body, "href": ctx["hrefs"][rk]}


# ---------------------------------------------------------------------------
# 공지 분류(부대 소식 표시 data-side) — 페이지 티커의 isSkiOpsNews 와 같은 기준의 축약판
# ---------------------------------------------------------------------------
PROMO_RE = re.compile(r"(할인|프로모션|제휴\s*카드|카드\s*(?:결제|사)|객실|패키지|이벤트|모집|특가|쿠폰|무료|코스튬|판매)")
FACILITY_RE = re.compile(r"(뷔페|식당|식음|샬레|베이커리|케이크|카페|디저트|레스토랑|먹거리|맛집|해맞이|일출|불꽃|리워즈|"
                         r"포인트\s*적립|온천|워터파크|수영장|스키버스|셔틀|주차|렌터카|렌탈|락카|락커|보관함|회원권|"
                         r"시즌권|강습|스키스쿨|아카데미|여행\s*코스|풀코스|곤돌라|관광\s*케이블카|숙소|호텔)")
SNOW_SIDE_RE = re.compile(r"(눈썰매|슬라이딩\s*파크|스노우\s*슬레지)")
SKI_SUBJECT_RE = re.compile(r"(슬로프|리프트|스키장|정설|제설|야간\s*(?:운영|개장|스키)|아폴로|제우스|아테나|델타|래빗|팬더|"
                            r"드래곤|제브라|페가수스|레퍼드|퓨마|브라보|찰리|에코|폭스트롯|레드파라다이스|메가그린)")
OPS_RE = re.compile(r"(오픈|개장|재개|재오픈|휴장|폐장|중단|폐쇄|운행|운영\s*(?:변경|재개|중단|시작|종료|연장)|확대|축소|연장)")


def clean_notice_title(t):
    """공지 제목 앞의 [공지]·[스키] 같은 머리표를 떼어 낸다."""
    return re.sub(r"^\s*\[[^\]]{1,10}\]\s*", "", (t or "").strip()).strip()


def notice_side(title):
    t = title or ""
    if PROMO_RE.search(t):
        return True
    if FACILITY_RE.search(t) and not re.search(r"슬로프|리프트", t):
        return True
    if SNOW_SIDE_RE.search(t) and not re.search(r"(스키장|슬로프|리프트)", t):
        return True
    if SKI_SUBJECT_RE.search(t) and OPS_RE.search(t):
        return False
    return True


# ---------------------------------------------------------------------------
# 페이지 보조 정보 (정적 index.html 에서 개장 예정 안내 문구만 읽어 옴)
# ---------------------------------------------------------------------------
def read_scheduled_notes():
    out = {}
    try:
        html = INDEX_PATH.read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001
        return out
    m = re.search(r"const REC_SCHEDULED_OPEN = \{(.*?)\n  \};", html, re.S)
    if not m:
        return out
    blk = m.group(1)
    for rk in RESORT_ORDER:
        mm = re.search(r"\n\s*" + rk + r":\s*\{(.*?)\n\s*\}", blk, re.S)
        if not mm:
            continue
        note = re.search(r"note:\s*'((?:[^'\\]|\\.)*)'", mm.group(1))
        frm = re.search(r"from:\s*'([^']+)'", mm.group(1))
        if note:
            txt = note.group(1).replace("\\'", "'")
            out[rk] = txt
    return out


# ---------------------------------------------------------------------------
# 상태 비교·요약
# ---------------------------------------------------------------------------
def snapshot_of(resort_data):
    sl = {}
    for k, v in (resort_data.get("slopes") or {}).items():
        sl[k] = ("D" if v.get("day") else "") + ("N" if v.get("night") else "")
    lf = dict(resort_data.get("lifts") or {})
    return {"stale": bool(resort_data.get("stale")), "slopes": sl, "lifts": lf}


# ---------------------------------------------------------------------------
# 변동 분류·요약 문장 (2026-12-28: 오탐 방어 + 확정된 변동만 반영/알림)
#   - 확장(신규 오픈·확대) : 같은 실행 안 재조회까지 일치하면 즉시 확정
#   - 축소·중단·빠짐       : 같은 실행 재조회로 한 번 더 확인하고 pending_diffs 에
#                           기록만 한 뒤, 다음 실행(30분 이상 뒤)에 같은 변동이 또
#                           확인(hits >= 2)돼야 확정
# ---------------------------------------------------------------------------
SLOPE_RANK = {"": 0, "D": 1, "N": 1, "DN": 2}
LIFT_RANK = {"closed": 0, "day": 1, "night": 1, "both": 2}
MIN_CONFIRM_GAP_SEC = 30 * 60
RECHECK_DELAY_SEC = 3.0


def change_kind(kind, old_val, new_val):
    """'expand'(확장) 또는 'contract'(축소·중단·빠짐)로 분류."""
    ranks = SLOPE_RANK if kind == "slope" else LIFT_RANK
    if ranks.get(new_val, 0) > ranks.get(old_val, 0):
        return "expand"
    return "contract"


def is_contraction(kind, old_val, new_val):
    return change_kind(kind, old_val, new_val) == "contract"


def _clean_dot(s):
    """사용자에게 보이는 문구에는 가운뎃점을 쓰지 않는다."""
    return (s or "").replace("·", ",")


def item_label(rk, typ, name):
    short = RESORT_SHORT.get(rk, rk)
    if typ == "slope":
        if rk == "wellihilli":
            return "웰리힐리 %s 슬로프" % WELLI_SLOPE_LABEL.get(name, name)
        return "%s %s 슬로프" % (short, name)
    if typ == "lift":
        return "%s %s 리프트" % (short, name)
    return "%s 슬로프 현황표" % short


def classify_diff(old, new):
    """old/new 스냅샷을 비교해 리조트별 변동 항목 목록 {rk: [item, ...]}."""
    out = {}
    for rk in RESORT_ORDER:
        o = old.get(rk) or {}
        n = new.get(rk) or {}
        if not o or not n:
            continue
        items = []
        osl, nsl = o.get("slopes") or {}, n.get("slopes") or {}
        for k in list(osl.keys()) + [k for k in nsl if k not in osl]:
            ov = osl.get(k, "")
            nv = nsl.get(k, "")
            if k in osl and k in nsl:
                if ov == nv:
                    continue
            elif k not in osl:
                if SLOPE_RANK.get(nv, 0) == 0:
                    continue  # 새 키지만 닫힘 상태 → 운영 변동 아님
                ov = ""
            else:
                if SLOPE_RANK.get(ov, 0) == 0:
                    continue  # 닫혀 있던 키가 표에서 빠짐 → 운영 변동 아님
                nv = ""
            items.append({"type": "slope", "name": k, "item_key": "slope:" + k,
                          "from": ov, "to": nv, "kind": change_kind("slope", ov, nv),
                          "label": item_label(rk, "slope", k)})
        olf, nlf = o.get("lifts") or {}, n.get("lifts") or {}
        for k in list(olf.keys()) + [k for k in nlf if k not in olf]:
            ov = olf.get(k, "closed")
            nv = nlf.get(k, "closed")
            if k in olf and k in nlf:
                if ov == nv:
                    continue
            elif k not in olf:
                if LIFT_RANK.get(nv, 0) == 0:
                    continue
                ov = "closed"
            else:
                if LIFT_RANK.get(ov, 0) == 0:
                    continue
                nv = "closed"
            items.append({"type": "lift", "name": k, "item_key": "lift:" + k,
                          "from": ov, "to": nv, "kind": change_kind("lift", ov, nv),
                          "label": item_label(rk, "lift", k)})
        ost, nst = bool(o.get("stale")), bool(n.get("stale"))
        if ost != nst:
            items.append({"type": "stale", "name": "", "item_key": "stale",
                          "from": ost, "to": nst,
                          "kind": "expand" if (ost and not nst) else "contract",
                          "label": item_label(rk, "stale", "")})
        if items:
            out[rk] = items
    return out


def diff_snapshot(old, new):
    """(호환용) classify_diff 결과를 짧은 문자열 목록으로."""
    msgs = []
    for rk, items in classify_diff(old, new).items():
        changes = []
        for it in items:
            if it["type"] == "stale":
                changes.append("슬로프 현황표 %s" % ("오늘 날짜로 갱신" if not it["to"] else "지난 시즌 안내로 바뀜"))
            else:
                changes.append("%s %s %s→%s" % (
                    "슬로프" if it["type"] == "slope" else "리프트",
                    it["name"], it["from"] or "CLOSE", it["to"] or "CLOSE"))
        if changes:
            msgs.append((rk, changes))
    return msgs


def change_sentence(rk, it):
    """확정된 변동 하나를 쉬운 한국어 한 문장으로 (가운뎃점 없이)."""
    typ = it.get("type")
    frm, to = it.get("from"), it.get("to")
    label = item_label(rk, typ, it.get("name") or "")
    if typ == "stale":
        if to:
            return _clean_dot("%s가 지난 시즌 안내로 바뀌었어요." % label)
        return _clean_dot("%s가 오늘 날짜로 갱신됐어요." % label)
    if typ == "slope":
        if to == "DN":
            if frm == "":
                return _clean_dot("%s가 주간과 야간 모두 열렸어요." % label)
            return _clean_dot("%s가 주간과 야간 모두 운영해요." % label)
        if to == "D":
            if frm == "":
                return _clean_dot("%s가 주간에 열렸어요." % label)
            return _clean_dot("%s가 야간에는 쉬고 주간만 운영해요." % label)
        if to == "N":
            if frm == "":
                return _clean_dot("%s가 야간에 열렸어요." % label)
            return _clean_dot("%s가 주간에는 쉬고 야간만 운영해요." % label)
        return _clean_dot("%s 운영이 종료(휴장)됐어요." % label)
    # lift: closed / day / night / both
    if to == "both":
        if frm == "closed":
            return _clean_dot("%s가 주간과 야간 모두 운행하기 시작했어요." % label)
        if frm == "day":
            return _clean_dot("%s가 야간 운행도 시작해 주간과 야간 모두 운행해요." % label)
        if frm == "night":
            return _clean_dot("%s가 주간 운행도 시작해 주간과 야간 모두 운행해요." % label)
        return _clean_dot("%s가 주간과 야간 모두 운행해요." % label)
    if to == "day":
        if frm == "closed":
            return _clean_dot("%s가 주간 운행을 시작했어요." % label)
        return _clean_dot("%s가 야간 운행을 쉬고 주간만 운행해요." % label)
    if to == "night":
        if frm == "closed":
            return _clean_dot("%s가 야간 운행을 시작했어요." % label)
        return _clean_dot("%s가 주간 운행을 쉬고 야간만 운행해요." % label)
    return _clean_dot("%s 운행이 중단됐어요." % label)


def human_change_sentences(rk, items):
    return [change_sentence(rk, it) for it in items]


def _short_title_change(rk, it):
    typ = it.get("type")
    if typ == "stale":
        return "%s 슬로프 현황표 갱신" % RESORT_SHORT.get(rk, rk)
    label = item_label(rk, typ, it.get("name") or "")
    if it.get("kind") == "contract":
        return label + (" 휴장" if typ == "slope" else " 중단")
    return label + " 열림"


def build_ntfy_payload(diffs):
    """확정된 변동만 알림으로 (제목·본문 모두 가운뎃점 금지)."""
    titles = []
    lines = []
    for rk, items in diffs:
        if not items:
            continue
        if isinstance(items[0], str):
            titles.append("%s %s" % (RESORT_SHORT.get(rk, rk), items[0]))
            lines.append("%s: %s" % (RESORT_SHORT.get(rk, rk), " / ".join(items[:4])))
            continue
        titles.append(_short_title_change(rk, items[0]))
        for it in items[:4]:
            lines.append(change_sentence(rk, it))
    title = _clean_dot("[X6+] " + ", ".join(titles))
    if len(title) > 110:
        title = title[:108].rstrip() + "…"
    msg = _clean_dot("\n".join(lines))
    if len(msg) > 350:
        msg = msg[:348].rstrip() + "…"
    return {"title": title, "message": msg + "\n자세히: " + NTFY_CLICK}


def parse_iso(s):
    try:
        dt = datetime.fromisoformat(str(s))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=KST)
        return dt.astimezone(KST)
    except Exception:  # noqa: BLE001
        return None


def _data_for_status(d, snap):
    """status.json 에 실을 리조트 데이터. 보류 중인 항목은 스냅샷의 기존 값(old)을 쓴다."""
    if snap is None:
        return d
    out = dict(d)
    out["stale"] = bool(snap.get("stale"))
    codes = snap.get("slopes") or {}
    src = d.get("slopes") or {}
    sl = {}
    for k in list(src.keys()) + [k for k in codes if k not in src]:
        if k in codes:
            c = codes[k]
            sl[k] = {"day": "D" in c, "night": "N" in c}
    out["slopes"] = sl
    lifts = snap.get("lifts") or {}
    base_lifts = d.get("lifts")
    if base_lifts is None and not lifts:
        out["lifts"] = None
    else:
        lf = {}
        base_keys = list((base_lifts or {}).keys())
        for k in base_keys + [k for k in lifts if k not in base_keys]:
            if k in lifts:
                lf[k] = lifts[k]
        for k, v in lifts.items():
            if k not in lf:
                lf[k] = v
        out["lifts"] = lf
    return out


def send_ntfy(topic, payload):
    body = {
        "topic": topic,
        "title": payload["title"],
        "message": payload["message"],
        "click": NTFY_CLICK,
        "priority": 4,
        "tags": ["ski"],
    }
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(NTFY_URL, data=data,
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    with urllib.request.urlopen(req, timeout=20) as r:
        resp = r.read().decode("utf-8", "replace")
        return r.status, resp[:200]


# ---------------------------------------------------------------------------
# 메인
# ---------------------------------------------------------------------------
def run_update(args, now_dt=None, fetchers=None, check_cams_fn=None,
               status_path=None, state_path=None, data_dir=None, sleep_fn=None):
    status_path = status_path or STATUS_PATH
    state_path = state_path or STATE_PATH
    data_dir = data_dir or DATA_DIR
    sleep_fn = sleep_fn or time.sleep
    if now_dt is None:
        now_dt = kst_now()
    dry_run = bool(getattr(args, "dry_run", False))
    verbose = bool(getattr(args, "verbose", False))
    no_ntfy = bool(getattr(args, "no_ntfy", False))
    no_recheck = bool(getattr(args, "no_recheck", False))
    bootstrap = bool(getattr(args, "bootstrap", False))

    today = now_dt.strftime("%Y-%m-%d")
    ctx = {"today": today, "now": now_dt, "scheduled_notes": read_scheduled_notes(),
           "hrefs": {
               "yongpyong": "https://www.yongpyong.co.kr/kor/skiNboard/slope/openStatusBoard.do",
               "alpensia": "https://m.alpensia.com/ski/slope-now.do?lang=ko",
               "high1": "https://www.high1.com/ski/slopeView.do?key=748&mode=p",
               "wellihilli": "https://www.wellihillipark.com/snowpark/ski-school/schedule/open-slope",
               "elysian": "https://www.elysian.co.kr/about-gangchon/ski",
               "jisan": "https://www.jisanresort.co.kr/w/ski/slopes/info.asp",
           }}

    if fetchers is None:
        fetchers = {
            "yongpyong": fetch_yongpyong, "alpensia": fetch_alpensia, "high1": fetch_high1,
            "wellihilli": fetch_wellihilli, "elysian": fetch_elysian, "jisan": fetch_jisan,
        }
    if check_cams_fn is None:
        check_cams_fn = check_cams

    prev_status_doc = {}
    if status_path.exists():
        try:
            prev_status_doc = json.loads(status_path.read_text(encoding="utf-8")) or {}
        except Exception:  # noqa: BLE001
            prev_status_doc = {}
    prev_status = prev_status_doc.get("resorts") or {}

    results = {}
    errors = {}
    for rk in RESORT_ORDER:
        last_err = None
        for attempt in range(3):
            try:
                t0 = time.time()
                res = fetchers[rk](Http(), ctx)
                validate_result(rk, res)
                results[rk] = res
                d = res
                log("[%s] ok %.1fs | date=%s stale=%s | 슬로프 %d | 리프트 %s | 공지 %d" % (
                    rk, time.time() - t0, d.get("date"), d.get("stale"), len(d.get("slopes") or {}),
                    ("%d" % len(d["lifts"])) if d.get("lifts") else "None", len(d.get("notices") or [])))
                if verbose:
                    for k, v in (d.get("slopes") or {}).items():
                        log("     slope %s: %s" % (k, "DN" if v["day"] and v["night"] else ("D" if v["day"] else ("N" if v["night"] else "0"))))
                    log("     lifts:", json.dumps(d.get("lifts"), ensure_ascii=False))
                    log("     hours:", d.get("hours"), "| observed:", d.get("observed"))
                last_err = None
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                results.pop(rk, None)
                if attempt < 2:
                    log("[%s] 재시도 %d/2: %s: %s" % (rk, attempt + 1, type(e).__name__, str(e)[:120]))
                    sleep_fn(2.5)
        if last_err is not None:
            errors[rk] = "%s: %s" % (type(last_err).__name__, str(last_err)[:200])
            log("[%s] ERROR %s" % (rk, errors[rk]))

    cams = check_cams_fn()
    log("cams:", json.dumps({k: v["ok"] for k, v in cams.items()}, ensure_ascii=False))

    # 과거 상태
    state = None
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            state = None
    if state is None and not bootstrap:
        bootstrap = True
        log("data/state.json 없음 → 첫 실행(bootstrap)으로 시드합니다")

    old_snap = (state or {}).get("snapshot") or {}
    old_pending = {rk: v for rk, v in ((state or {}).get("pending_diffs") or {}).items() if v}
    seen = {rk: set((state or {}).get("seen_notices", {}).get(rk) or []) for rk in RESORT_ORDER}
    auto_notices = {rk: list((state or {}).get("auto_notices", {}).get(rk) or []) for rk in RESORT_ORDER}
    old_cams = (state or {}).get("cams") or {}

    # 1) stale·빈 표 방어: 정상이던 리조트가 stale 또는 빈 표로 돌아오면 일시 오류로 보류한다
    if not bootstrap and old_snap:
        for rk in list(results.keys()):
            old = old_snap.get(rk) or {}
            d = results[rk]
            if old and not old.get("stale") and (old.get("slopes") or {}):
                if d.get("stale") or not (d.get("slopes") or {}):
                    errors[rk] = "stale 전환 보류: 기존 정상 상태 유지"
                    results.pop(rk, None)
                    log("[%s] %s (date=%s, stale=%s, 슬로프 %d개)" % (
                        rk, errors[rk], d.get("date"), d.get("stale"), len(d.get("slopes") or {})))

    new_snap = {}
    new_notices = {}
    for rk in RESORT_ORDER:
        d = results.get(rk)
        if d is None:
            continue
        new_snap[rk] = snapshot_of(d)
        added = []
        for n in (d.get("notices") or []):
            nid = str(n.get("id"))
            if bootstrap:
                seen[rk].add(nid)
                continue
            if nid in seen[rk]:
                continue
            seen[rk].add(nid)
            item = {
                "id": nid, "title": clean_notice_title(n.get("title") or ""), "date": n.get("date"),
                "url": n.get("url") or "",
                "side": bool(notice_side(clean_notice_title(n.get("title") or ""))),
            }
            added.append(item)
            auto_notices[rk].insert(0, item)
        auto_notices[rk] = auto_notices[rk][:8]
        new_notices[rk] = added

    # 2) 변동 판정 + 2단계 재검증
    confirmed_diffs = []   # [(rk, [item, ...])]  확정된 변동만
    pending_out = {}       # {rk: {item_key: pending record}}
    unconfirmed = {}       # {rk: [item, ...]}  스냅샷에서 기존 값(old)을 유지할 항목
    if bootstrap:
        notices_added = {rk: [] for rk in RESORT_ORDER}
        effective_snap = dict(new_snap)
        raw = {}
        visible_changed = True
    else:
        # 실패·보류한 스키장은 직전 스냅샷/공지 상태를 유지한다
        for rk in errors:
            if rk in old_snap:
                new_snap[rk] = old_snap[rk]
        raw = classify_diff(old_snap, new_snap)
        fetch_ok = set(results.keys())
        verified = {}
        recheck_failed = set()
        for rk, items in raw.items():
            if rk not in fetch_ok:
                continue
            snap2 = None
            if no_recheck:
                snap2 = new_snap.get(rk)
            else:
                sleep_fn(RECHECK_DELAY_SEC)
                try:
                    res2 = fetchers[rk](Http(), ctx)
                    validate_result(rk, res2)
                    o = old_snap.get(rk) or {}
                    if o and not o.get("stale") and (o.get("slopes") or {}):
                        if res2.get("stale") or not (res2.get("slopes") or {}):
                            raise ValueError("재조회에서 stale/빈 표")
                    snap2 = snapshot_of(res2)
                except Exception as e:  # noqa: BLE001
                    log("[%s] 재조회 실패 — 변동 보류: %s: %s" % (rk, type(e).__name__, str(e)[:120]))
                    snap2 = None
            if snap2 is None:
                recheck_failed.add(rk)
                if old_pending.get(rk):
                    pending_out[rk] = dict(old_pending[rk])
                continue
            items2 = classify_diff({rk: old_snap.get(rk) or {}}, {rk: snap2}).get(rk, [])
            ok_items = []
            for it in items:
                matched = False
                for it2 in items2:
                    if (it2["item_key"] == it["item_key"] and it2["kind"] == it["kind"]
                            and it2["to"] == it["to"] and it2["from"] == it["from"]):
                        matched = True
                        break
                if matched:
                    ok_items.append(it)
                else:
                    log("[%s] 재조회에서 확인되지 않아 보류: %s (%s→%s)" % (
                        rk, it.get("label") or it["item_key"], it["from"], it["to"]))
            verified[rk] = ok_items

        # 확장은 즉시 확정 / 축소·중단·빠짐은 pending 2회 연속(30분 이상 간격) 확인 후 확정
        confirmed_map = {}
        now_iso = iso(now_dt)
        for rk in RESORT_ORDER:
            ok_items = verified.get(rk) or []
            old_rk_pending = old_pending.get(rk) or {}
            new_rk_pending = {}
            for it in ok_items:
                if it["kind"] == "expand":
                    confirmed_map.setdefault(rk, []).append(it)
                    continue
                key = it["item_key"]
                prev = old_rk_pending.get(key)
                if (prev and prev.get("kind") == "contract" and prev.get("to") == it["to"]
                        and prev.get("from") == it["from"]):
                    first_dt = parse_iso(prev.get("first_seen"))
                    hits = int(prev.get("hits") or 1) + 1
                    gap = (now_dt - first_dt).total_seconds() if first_dt else 0
                    if hits >= 2 and gap >= MIN_CONFIRM_GAP_SEC:
                        confirmed_map.setdefault(rk, []).append(it)
                        continue
                    rec = dict(prev)
                    rec.update({"kind": "contract", "from": it["from"], "to": it["to"],
                                "label": it.get("label") or item_label(rk, it["type"], it["name"]),
                                "last_seen": now_iso, "hits": hits,
                                "first_seen": prev.get("first_seen") or now_iso})
                    new_rk_pending[key] = rec
                else:
                    new_rk_pending[key] = {
                        "kind": "contract", "from": it["from"], "to": it["to"],
                        "label": it.get("label") or item_label(rk, it["type"], it["name"]),
                        "first_seen": now_iso, "last_seen": now_iso, "hits": 1,
                    }
            if rk in fetch_ok and rk not in recheck_failed:
                if new_rk_pending:
                    pending_out[rk] = new_rk_pending
                # new_rk_pending 이 비면 old pending 삭제 (정상 값으로 돌아옴 → 조용히 삭제)
            elif old_rk_pending and rk not in pending_out:
                pending_out[rk] = dict(old_rk_pending)

        confirmed_diffs = [(rk, confirmed_map[rk]) for rk in RESORT_ORDER if confirmed_map.get(rk)]

        # 확정되지 않은 변동은 스냅샷에서 기존 값(old)을 유지한다
        for rk, items in raw.items():
            c_keys = set((it["item_key"], it["to"]) for it in confirmed_map.get(rk, []))
            rest = [it for it in items if (it["item_key"], it["to"]) not in c_keys]
            if rest:
                unconfirmed[rk] = rest
        effective_snap = {}
        for rk in RESORT_ORDER:
            nw = new_snap.get(rk)
            if nw is None:
                continue
            old = old_snap.get(rk)
            if not old or rk not in unconfirmed:
                effective_snap[rk] = nw
                continue
            snap = {"stale": bool(nw.get("stale")),
                    "slopes": dict(nw.get("slopes") or {}),
                    "lifts": dict(nw.get("lifts") or {})}
            for it in unconfirmed[rk]:
                if it["type"] == "slope":
                    if it["name"] in (old.get("slopes") or {}):
                        snap["slopes"][it["name"]] = old["slopes"][it["name"]]
                    else:
                        snap["slopes"].pop(it["name"], None)
                elif it["type"] == "lift":
                    if it["name"] in (old.get("lifts") or {}):
                        snap["lifts"][it["name"]] = old["lifts"][it["name"]]
                    else:
                        snap["lifts"].pop(it["name"], None)
                elif it["type"] == "stale":
                    snap["stale"] = bool(old.get("stale"))
            effective_snap[rk] = snap

        notices_added = {rk: v for rk, v in new_notices.items() if v}
        cam_changed = any((old_cams.get(rk) or {}).get("ok") != cams[rk]["ok"] for rk in RESORT_ORDER)
        visible_changed = bool(confirmed_diffs or notices_added or cam_changed)

    merged_snap = dict(old_snap)
    merged_snap.update(effective_snap)

    pending_changed = (pending_out != old_pending)
    errors_changed = (errors != ((state or {}).get("errors") or {}))

    log("--- 변경:", "있음" if visible_changed else "없음",
        "| 확정 변동 %d곳" % len(confirmed_diffs),
        "| 보류 %d건" % sum(len(v) for v in pending_out.values()),
        "| 새 공지 %d곳" % sum(1 for v in notices_added.values() if v))
    for rk, items in confirmed_diffs:
        for it in items:
            log("   * [확정] %s %s→%s — %s" % (
                it.get("label") or rk, it["from"], it["to"], change_sentence(rk, it)))
    for rk, pd in pending_out.items():
        for key, rec in pd.items():
            log("   ~ [보류 %d회] %s %s→%s" % (rec.get("hits", 1), rec.get("label") or key,
                                              rec.get("from"), rec.get("to")))
    for rk, items in notices_added.items():
        for it in items:
            log("   + 공지 [%s] %s (%s)" % (rk, it["title"], it.get("date")))

    if dry_run:
        log("\n[status.json 미리보기 (resort별 bar/routine)]")
        for rk in RESORT_ORDER:
            d = results.get(rk)
            if not d:
                continue
            eff = _data_for_status(d, effective_snap.get(rk)) if rk in effective_snap else d
            bar, routine = build_texts(rk, eff, now_dt, ctx)
            log("● %s | %s" % (rk, bar))
            log("   routine: %s" % routine["title"])
            log("            %s" % routine["body"])
        log("\n[dry-run] 파일을 쓰지 않고 종료")
        return 0

    if not (visible_changed or pending_changed or errors_changed) and not bootstrap:
        # 바뀐 것이 없으면 status.json·state.json 을 그대로 둔다 (커밋 없음)
        log("변동 없음 — data/ 를 갱신하지 않습니다")
        return 0

    # ---- status.json 작성 (확정 변동·새 공지·캠 변화가 있을 때만) ----
    prev_dt = parse_iso(prev_status_doc.get("updated_at")) if prev_status_doc.get("updated_at") else None
    ops_confirmed = bool(confirmed_diffs)
    if bootstrap or not state or ops_confirmed or prev_dt is None:
        updated_dt = now_dt
    else:
        updated_dt = prev_dt

    status = None
    if visible_changed or bootstrap:
        last_changes = None
        if ops_confirmed:
            sents = []
            for rk, items in confirmed_diffs:
                sents.extend(human_change_sentences(rk, items))
            sents = [s for s in sents if s]
            if sents:
                last_changes = {"id": iso(updated_dt), "label": md_hm(updated_dt), "items": sents}
        if last_changes is None:
            last_changes = prev_status_doc.get("last_changes")
        status = {
            "v": 1,
            "updated_at": iso(updated_dt),
            "checked_at": iso(now_dt),
            "label": md_hm(updated_dt),
            "date_label": md(updated_dt),
            "resorts": {},
            "cams": cams,
        }
        if last_changes:
            status["last_changes"] = last_changes
        for rk in RESORT_ORDER:
            d = results.get(rk)
            if d is None:
                # 수집 실패·보류한 스키장: 직전에 보여 주던 status.json 항목을 그대로 유지한다
                if rk in prev_status:
                    status["resorts"][rk] = prev_status[rk]
                continue
            eff = _data_for_status(d, effective_snap.get(rk)) if rk in effective_snap else d
            bar, routine = build_texts(rk, eff, updated_dt, ctx)
            notices_out = []
            for it in auto_notices.get(rk) or []:
                dd = it.get("date") or ""
                dm = re.match(r"(\d{4})-(\d{2})-(\d{2})", dd)
                label = ("%d/%d 공지" % (int(dm.group(2)), int(dm.group(3)))) if dm else "공지"
                notices_out.append({
                    "id": it["id"], "title": it["title"], "date": dd, "url": it["url"],
                    "label": label, "ts": (dd + "T00:00:00+09:00") if dd else iso(updated_dt),
                    "side": bool(it.get("side")),
                })
            status["resorts"][rk] = {
                "date": eff.get("date"),
                "stale": bool(eff.get("stale")),
                "slopes": eff.get("slopes") or {},
                "lifts": eff.get("lifts"),
                "bar_html": bar,
                "routine": routine,
                "notices": notices_out,
            }

    state_out = {
        "v": 1,
        "updated_at": iso(now_dt),
        "checked_at": iso(now_dt),
        "snapshot": merged_snap,
        "pending_diffs": pending_out,
        "seen_notices": {rk: sorted(seen[rk]) for rk in RESORT_ORDER},
        "auto_notices": auto_notices,
        "cams": cams,
        "errors": errors,
    }

    data_dir.mkdir(parents=True, exist_ok=True)
    if status is not None:
        status_path.write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")
        log("작성: %s" % status_path)
    else:
        log("status.json 유지 (확정 변동 없음) — state.json 만 조용히 갱신")
    state_path.write_text(json.dumps(state_out, ensure_ascii=False, indent=1), encoding="utf-8")
    log("작성: %s" % state_path)

    # ---- ntfy (확정된 운영 변동만·선택) ----
    if confirmed_diffs and not no_ntfy and os.environ.get("X6_NOTIFY", "0") == "1":
        topic = os.environ.get("X6_NTFY_TOPIC", "").strip()
        if not topic:
            log("ntfy 건너뜀: X6_NTFY_TOPIC 비어 있음")
        else:
            payload = build_ntfy_payload(confirmed_diffs)
            try:
                code, body = send_ntfy(topic, payload)
                log("ntfy 발송: HTTP %s %s" % (code, body[:120]))
            except Exception as e:  # noqa: BLE001
                log("ntfy 발송 실패:", e)
    else:
        log("ntfy: 보내지 않음 (확정된 운영 변동 없음 또는 비활성)")

    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--bootstrap", action="store_true")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--no-ntfy", action="store_true")
    ap.add_argument("--no-recheck", action="store_true",
                    help="변동 재검증(3초 뒤 재조회)을 건너뛴다 (테스트·수동 확인용)")
    args = ap.parse_args()
    return run_update(args)


if __name__ == "__main__":
    sys.exit(main())
