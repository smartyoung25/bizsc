#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
기업지원정보·공공기관 공고/공모 수집 + 클러스터링 스크립트.

수집 출처
  1) 기업마당(bizinfo.go.kr)  : BIZINFO_API_KEY 가 있으면 공식 API, 없으면 목록 페이지(HTML) 파싱
  2) K-Startup(창업진흥원)     : data.go.kr '창업진흥원_K-Startup 사업공고' API
                                 (KSTARTUP_SERVICE_KEY, 없으면 G2B_SERVICE_KEY 로 시도)
  3) 공공기관 홈페이지 게시판  : institutions.json 의 '공고게시판URL'(사업·공모 공고)과
                                 '게시판URL'(입찰 공고)을 범용 파서로 읽음

결과
  data/notices.json      : 공고 목록 (분야 클러스터·유형·지역·유사공고 묶음 포함)
  data/notices_meta.json : 수집 시각, 출처별 성공/실패, 클러스터 요약

실행
  python scripts/collect_notices.py            # 수집 + 기존 데이터와 병합
  python scripts/collect_notices.py --seed     # 저장소의 기업마당 엑셀·pub_items.json 으로 초기 데이터 생성
  python scripts/collect_notices.py --offline  # 네트워크 수집 없이 기존 데이터만 재클러스터링
"""

import argparse
import glob
import hashlib
import html as htmllib
import http.client
import json
import os
import random
import re
import socket
import ssl
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import notice_cluster as nc  # noqa: E402

KST = timezone(timedelta(hours=9))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
NOTICES_PATH = os.path.join(DATA_DIR, "notices.json")
META_PATH = os.path.join(DATA_DIR, "notices_meta.json")
INSTITUTIONS_PATH = os.path.join(ROOT, "institutions.json")

RETENTION_DAYS = 150          # 게시일 기준 보관 기간
CLOSED_KEEP_DAYS = 45         # 마감일이 이만큼 지난 공고는 정리
BIZINFO_MAX_PAGES = 30        # 기업마당 HTML 목록 최대 페이지 (15건/페이지)
BOARD_MAX_ROWS = 40           # 기관 게시판 1곳당 최대 건수
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36")

DATE_RE = re.compile(r"(20\d{2})\s*[.\-/년]\s*(\d{1,2})\s*[.\-/월]\s*(\d{1,2})")


def now_kst():
    return datetime.now(KST)


def log(*a):
    print(*a, file=sys.stderr, flush=True)


# ---------------- HTTP ----------------
# GitHub 해외 러너에서 국내 공공기관 사이트·API 로의 연결이 간헐적으로 응답 없음(timeout)·
# 연결 끊김(RemoteDisconnected)·HTTP 5xx 로 실패한다. 한 번의 장애가 수 분 이어지기도 해서
# 개별 요청을 지수 백오프 + 지터로 다시 시도하고, 원인을 밝혀 로그·notices_meta.json에 남긴다.
REQUEST_TIMEOUT_SEC = 25
RENDER_TIMEOUT_MS = 30000
# 재시도 횟수별 기본 대기 시간(초). 실제 대기 = base × 0.8~1.2 지터
RETRY_BASE_SLEEPS = [2, 6, 15]
# 타임아웃은 한 번 시도에 25~30초를 잡아먹어 재시도 비용이 크고, 응답이 안 오는 사이트는
# 몇 초 뒤에도 대개 그대로다. 그래서 타임아웃은 1회만 더 시도하고, 연결 끊김·HTTP 429/5xx 처럼
# 빨리 실패하는 일시 오류는 3회까지 재시도한다.
TIMEOUT_MAX_RETRIES = 1
RETRY_TIMEOUT_SEC = 20            # 재시도 때 쓰는 짧은 HTTP 타임아웃
API_RETRY_TIMEOUT_SEC = 30        # 재시도 때 쓰는 짧은 API 타임아웃
RENDER_RETRY_TIMEOUT_MS = 25000   # 재시도 때 쓰는 짧은 렌더링 타임아웃
# 일시적 오류로 보고 재시도할 HTTP 상태 코드 (400~499 중 408·425·429만)
RETRY_HTTP_CODES = {408, 425, 429, 500, 502, 503, 504}
MAX_RETRY_AFTER_SEC = 60
# 워크플로 작업 제한(40분)에 걸려 강제 취소되면 그때까지 모은 데이터까지 잃는다.
# 수집 단계 전체에 시간 예산(초)을 두고, 남은 시간이 적으면 재시도를 건너뛰고 다음 대상으로 넘어간다.
RUN_BUDGET_SEC = 34 * 60
_START_AT = None
_DEADLINE = None
RETRY_STATS = {"retries": 0, "recovered": 0, "failed": 0}


def _start_budget(seconds=None):
    global _START_AT, _DEADLINE
    _START_AT = time.monotonic()
    _DEADLINE = _START_AT + (RUN_BUDGET_SEC if seconds is None else float(seconds))


def _budget_left():
    return float("inf") if _DEADLINE is None else _DEADLINE - time.monotonic()


def _retries_allowed():
    """실행 뒷부분에는 재시도를 접어 남은 기관을 최소 한 번씩은 시도할 수 있게 한다."""
    return _START_AT is None or (time.monotonic() - _START_AT) < RUN_BUDGET_SEC * 0.6


class PermanentHTTPError(RuntimeError):
    """재시도해도 소용없는 오류 (SSL 인증서 검증 실패·DNS 없음·HTTP 4xx 등)."""

    def __init__(self, message, dns=False):
        super().__init__(message)
        self.dns = dns


class TransientHTTPError(RuntimeError):
    """재시도할 가치가 있는 일시 오류 (타임아웃·연결 끊김·SSL 핸드셰이크 실패·HTTP 429/5xx)."""

    def __init__(self, message, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after


class _DnsNotFoundError(RuntimeError):
    """DNS 조회 실패 — 'www.' 를 붙인 주소로 한 번 더 시도해 볼 수 있게 따로 구분한다."""


_SECRET_PARAM_RE = re.compile(r"(?i)\b(crtfcKey|serviceKey|service_key|api_?key)=([^&\s'\"]+)")


def redact_secrets(text) -> str:
    """로그·오류 문구에 서비스키가 섞이지 않도록 가린다."""
    s = _SECRET_PARAM_RE.sub(r"\1=***", str(text))
    for name in ("BIZINFO_API_KEY", "KSTARTUP_SERVICE_KEY", "G2B_SERVICE_KEY"):
        v = os.environ.get(name, "").strip()
        if v and len(v) >= 4:
            s = s.replace(v, "***").replace(urllib.parse.quote_plus(v), "***").replace(urllib.parse.quote(v, safe=""), "***")
    return s


def _short(e, limit=100) -> str:
    return redact_secrets(re.sub(r"\s+", " ", str(e))).strip()[:limit]


def _ssl_cert_reason(e) -> str:
    detail = str(getattr(e, "verify_message", "") or e)
    low = detail.lower()
    if "hostname mismatch" in low or "ip address mismatch" in low:
        return "인증서 호스트명 불일치"
    if "self-signed" in low or "self signed" in low:
        return "자기서명 인증서"
    if "unable to get local issuer" in low:
        return "루트 인증서 확인 불가(중간 인증서 누락)"
    if "expired" in low:
        return "인증서 만료"
    return _short(detail, 80)


def classify_http_error(e, timeout=None):
    """예외 → (재시도 여부, 사람이 읽는 원인 문구, Retry-After 초)."""
    if isinstance(e, urllib.error.HTTPError):
        retry_after = None
        try:
            ra = e.headers.get("Retry-After") if e.headers else None
            if ra:
                retry_after = int(str(ra).strip())
        except (TypeError, ValueError, AttributeError):
            retry_after = None
        extra = f" (Retry-After {retry_after}초)" if retry_after else ""
        msg = re.sub(r"\s+", " ", f"HTTP {e.code} {e.reason or ''}{extra}").strip()
        if e.code in RETRY_HTTP_CODES:
            return True, msg, retry_after
        if 400 <= e.code < 500:
            return False, f"{msg} — 서버가 요청을 거부함(재시도 대상 아님)", None
        return False, f"{msg} — 재시도 대상 아님", None
    reason = getattr(e, "reason", None)
    cand = reason if isinstance(reason, BaseException) else e
    if isinstance(cand, ssl.SSLCertVerificationError):
        return False, f"SSL 인증서 검증 실패 — {_ssl_cert_reason(cand)} (재시도 대상 아님)", None
    if isinstance(cand, ssl.SSLError):
        return True, f"SSL 오류 — {_short(cand)}", None
    if isinstance(cand, socket.gaierror):
        return False, f"DNS 조회 실패 — {_short(cand)}", None
    if isinstance(cand, (TimeoutError, socket.timeout)):
        if getattr(cand, "errno", None) is not None:
            return True, f"연결 시간 초과 (Errno {cand.errno}: {cand.strerror or _short(cand)})", None
        return True, (f"응답 시간 초과 ({float(timeout):g}초 무응답)" if timeout else "응답 시간 초과"), None
    if isinstance(cand, http.client.RemoteDisconnected):
        return True, "연결 끊김 — 서버가 응답 없이 연결을 닫음(RemoteDisconnected)", None
    if isinstance(cand, ConnectionRefusedError):
        return True, "연결 거부 — Connection refused", None
    if isinstance(cand, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return True, f"연결 끊김 — {type(cand).__name__}", None
    if isinstance(cand, http.client.HTTPException):
        return True, f"HTTP 응답 오류 — {type(cand).__name__}: {_short(cand)}", None
    if isinstance(cand, OSError):
        return True, f"네트워크 오류 — {type(cand).__name__}: {_short(cand)}", None
    return False, f"{type(cand).__name__}: {_short(cand)}", None


def _retry_delay(attempt, retry_after=None):
    """지수 백오프 + 지터(0.8~1.2배). 서버가 Retry-After 를 주면 그 이상 기다린다."""
    base = RETRY_BASE_SLEEPS[min(attempt, len(RETRY_BASE_SLEEPS) - 1)]
    delay = base * random.uniform(0.8, 1.2)
    if retry_after:
        delay = max(delay, min(float(retry_after), MAX_RETRY_AFTER_SEC))
    return round(delay, 1)


def _ssl_ctx(legacy=False):
    ctx = ssl.create_default_context()
    if legacy:
        # 일부 공공기관 사이트는 구형 TLS 설정을 사용 → 보안수준을 낮춘 컨텍스트로 재시도
        try:
            ctx.set_ciphers("DEFAULT@SECLEVEL=1")
        except ssl.SSLError:
            pass
        ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0)
    return ctx


def _opener(legacy):
    # 쿠키를 받아야 목록을 보여주는 사이트(예: 국토교통부 — 쿠키 없이 요청하면 307 무한 리다이렉트)를 위해
    # 요청마다 쿠키 저장소를 가진 opener를 쓴다.
    import http.cookiejar
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()),
        urllib.request.HTTPSHandler(context=_ssl_ctx(legacy)),
    )


def _open_once(url, timeout):
    """한 번의 GET 요청. SSL 핸드셰이크 실패면 보안수준을 낮춘 컨텍스트로 한 번 더 시도한다.

    실패하면 TransientHTTPError(재시도 대상) 또는 PermanentHTTPError(영구 오류)를 올린다."""
    last = None
    for legacy in (False, True):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ko-KR,ko;q=0.9",
                                                   "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"})
            with _opener(legacy).open(req, timeout=timeout) as r:
                raw = r.read()
                ctype = r.headers.get("Content-Type", "")
                return decode_body(raw, ctype), r.geturl()
        except urllib.error.HTTPError as e:
            transient, msg, retry_after = classify_http_error(e, timeout)
            try:
                e.close()
            except Exception:  # noqa: BLE001
                pass
            if transient:
                raise TransientHTTPError(msg, retry_after) from None
            raise PermanentHTTPError(msg) from None
        except (ssl.SSLError, urllib.error.URLError, http.client.HTTPException, OSError) as e:
            transient, msg, retry_after = classify_http_error(e, timeout)
            if not transient:
                raise PermanentHTTPError(msg, dns=msg.startswith("DNS 조회 실패")) from None
            last = TransientHTTPError(msg, retry_after)
            # SSL 핸드셰이크 실패는 구형 TLS 설정을 쓰는 사이트일 수 있어 보안수준을 낮춰 한 번 더 시도
            is_ssl = isinstance(e, ssl.SSLError) or isinstance(getattr(e, "reason", None), ssl.SSLError)
            if is_ssl and not legacy:
                continue
            raise last from None
    raise last


def http_get(url, timeout=REQUEST_TIMEOUT_SEC, retries=None):
    """GET 요청.
    - 일시적 오류(타임아웃·연결 끊김·SSL 핸드셰이크 실패·HTTP 408/425/429/5xx)는 지수 백오프+지터로 재시도
    - 영구 오류(SSL 인증서 검증 실패·DNS 없음·HTTP 4xx)는 재시도하지 않고 원인을 밝혀 바로 실패
    - 'www.' 없는 도메인이 DNS에서 안 잡히면 'www.' 를 붙인 주소로 한 번 더 시도
    """
    try:
        return _http_get(url, timeout, retries)
    except _DnsNotFoundError:
        host = urllib.parse.urlsplit(url).hostname or ""
        if host and not host.startswith("www."):
            log(f"  [DNS] {host} 주소를 찾지 못해 'www.{host}' 로 한 번 더 시도")
            return _http_get(url.replace(host, "www." + host, 1), timeout, retries)
        raise


def _http_get(url, timeout=REQUEST_TIMEOUT_SEC, retries=None):
    host = urllib.parse.urlsplit(url).hostname or "(호스트 없음)"
    if retries is None:
        max_retries = len(RETRY_BASE_SLEEPS) if _retries_allowed() else 0
    else:
        max_retries = max(0, int(retries))
    cap = max_retries
    last_msg = "알 수 없는 오류"
    tries = 0
    for attempt in range(max_retries + 1):
        remaining = _budget_left()
        if remaining <= 3:
            if not tries:
                raise RuntimeError(f"전체 실행 시간 예산({RUN_BUDGET_SEC // 60}분) 소진으로 시도 중단")
            raise RuntimeError(f"{last_msg} — 전체 실행 시간 예산({RUN_BUDGET_SEC // 60}분) 소진으로 중단")
        base_timeout = float(timeout) if attempt == 0 else min(float(timeout), RETRY_TIMEOUT_SEC)
        eff_timeout = max(3.0, min(base_timeout, remaining - 2))
        tries += 1
        try:
            res = _open_once(url, eff_timeout)
            if attempt:
                RETRY_STATS["recovered"] += 1
                log(f"  [복구] {host}: {attempt}회 재시도 끝에 응답 수신")
            return res
        except PermanentHTTPError as e:
            RETRY_STATS["failed"] += 1
            if e.dns:
                raise _DnsNotFoundError(str(e)) from None
            raise RuntimeError(str(e)) from None
        except TransientHTTPError as e:
            last_msg = str(e)
            if "시간 초과" in last_msg:
                cap = min(cap, TIMEOUT_MAX_RETRIES)
            if attempt >= cap:
                break
            wait = _retry_delay(attempt, e.retry_after)
            if _budget_left() - wait <= 3:
                break
            RETRY_STATS["retries"] += 1
            log(f"  [재시도 {attempt + 1}/{cap}] {host}: {last_msg} → {wait}초 후 다시 시도")
            time.sleep(wait)
    RETRY_STATS["failed"] += 1
    suffix = f" (재시도 {tries - 1}회 포함 총 {tries}회 시도 후 실패)" if tries > 1 else ""
    raise RuntimeError(f"{last_msg}{suffix}")


def http_get_json(url, timeout=REQUEST_TIMEOUT_SEC, retries=None):
    """JSON API 요청. HTTP 단계 재시도에 더해, 응답이 JSON이 아니면(게이트웨이 오류 페이지 등) 다시 시도한다."""
    host = urllib.parse.urlsplit(url).hostname or "(호스트 없음)"
    if retries is None:
        max_retries = len(RETRY_BASE_SLEEPS) if _retries_allowed() else 0
    else:
        max_retries = max(0, int(retries))
    cap = max_retries
    last_msg = "알 수 없는 오류"
    tries = 0
    for attempt in range(max_retries + 1):
        tries += 1
        req_timeout = float(timeout) if attempt == 0 else min(float(timeout), API_RETRY_TIMEOUT_SEC)
        try:
            body, _ = http_get(url, req_timeout, retries=0)
        except RuntimeError as e:
            last_msg = str(e)
        else:
            try:
                data = json.loads(body)
            except ValueError:
                last_msg = "JSON이 아닌 응답 (게이트웨이 오류 페이지일 수 있음)"
            else:
                if attempt:
                    RETRY_STATS["recovered"] += 1
                    log(f"  [복구] {host}: {attempt}회 재시도 끝에 JSON 응답 수신")
                return data
        if "시간 초과" in last_msg:
            cap = min(cap, TIMEOUT_MAX_RETRIES)
        if attempt >= cap:
            break
        if "재시도 대상 아님" in last_msg or last_msg.startswith("DNS 조회 실패"):
            break
        wait = _retry_delay(attempt)
        if _budget_left() - wait <= 3:
            break
        RETRY_STATS["retries"] += 1
        log(f"  [재시도 {attempt + 1}/{cap}] {host}: {last_msg} → {wait}초 후 다시 시도")
        time.sleep(wait)
    raise RuntimeError(f"{last_msg} (총 {tries}회 시도 후 실패)")


def decode_body(raw: bytes, ctype: str = "") -> str:
    m = re.search(r"charset=([\w-]+)", ctype, re.I) or re.search(rb"charset=[\"']?([\w-]+)", raw[:3000], re.I)
    enc = m.group(1) if m else "utf-8"
    if isinstance(enc, bytes):
        enc = enc.decode("ascii", "ignore")
    enc = enc.lower()
    if enc in ("euc-kr", "ks_c_5601-1987", "ksc5601"):
        enc = "cp949"
    for e in (enc, "utf-8", "cp949"):
        try:
            return raw.decode(e)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def strip_tags(s: str) -> str:
    s = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", s or "", flags=re.I)
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", htmllib.unescape(s)).strip()


def norm_date(s: str) -> str:
    m = DATE_RE.search(s or "")
    if not m:
        return ""
    y, mo, d = m.groups()
    try:
        dt = datetime(int(y), int(mo), int(d))
    except ValueError:
        return ""
    # 게시판 상단 고정글에 쓰이는 2099-12-31 같은 가짜 날짜는 버린다 (내년 말 이후)
    if dt.year > datetime.now().year + 1:
        return ""
    return dt.strftime("%Y-%m-%d")


def period_dates(period: str):
    ds = [f"{y}-{int(m):02d}-{int(d):02d}" for y, m, d in DATE_RE.findall(period or "")]
    start = ds[0] if ds else ""
    end = ds[-1] if len(ds) >= 2 else ""
    return start, end


def make_id(source: str, key: str) -> str:
    return source[:2] + "-" + hashlib.md5(f"{source}|{key}".encode("utf-8")).hexdigest()[:12]


def item(source, title, url, org="", ministry="", field="", period="", posted="", deadline="",
         summary="", type_hint="", key=None):
    title = re.sub(r"\s+", " ", title or "").strip()
    if not deadline:
        _, deadline = period_dates(period)
    return {
        "id": make_id(source, key or url or title),
        "source": source,
        "title": title,
        "url": url,
        "org": org.strip(),
        "ministry": ministry.strip(),
        "field": field.strip(),
        "period": period.strip(),
        "posted": posted,
        "deadline": deadline,
        "summary": summary.strip()[:160],
        "type_hint": type_hint,
    }


# ---------------- 1) 기업마당 ----------------
BIZINFO_LIST = "https://www.bizinfo.go.kr/sii/siia/selectSIIA200View.do"
BIZINFO_DETAIL = "https://www.bizinfo.go.kr/sii/siia/selectSIIA200Detail.do?pblancId="
BIZINFO_API = "https://www.bizinfo.go.kr/uss/rss/bizinfoApi.do"


def collect_bizinfo_api(key):
    q = urllib.parse.urlencode({"crtfcKey": key, "dataType": "json", "searchCnt": "1000"})
    data = http_get_json(f"{BIZINFO_API}?{q}", timeout=60)
    arr = data.get("jsonArray") or data.get("items") or []
    out = []
    for r in arr:
        pid = r.get("pblancId", "")
        url = r.get("pblancUrl") or (BIZINFO_DETAIL + pid if pid else "")
        if url.startswith("/"):
            url = "https://www.bizinfo.go.kr" + url
        out.append(item(
            "기업마당", r.get("pblancNm", ""), url,
            org=r.get("excInsttNm", "") or r.get("jrsdInsttNm", ""),
            ministry=r.get("jrsdInsttNm", ""),
            field=r.get("pldirSportRealmLclasCodeNm", ""),
            period=r.get("reqstBeginEndDe", ""),
            posted=norm_date(r.get("creatPnttm", "")),
            summary=strip_tags(r.get("bsnsSumryCn", "")),
            key=pid or url,
        ))
    return out


def _bizinfo_parse(html):
    tb = re.search(r"<tbody>([\s\S]*?)</tbody>", html)
    if not tb:
        return []
    rows = []
    for tr in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", tb.group(1)):
        tds = re.findall(r"<td[^>]*>([\s\S]*?)</td>", tr)
        if len(tds) < 7:
            continue
        tm = re.search(r'title="([^"]*?)\s*페이지 이동"', tds[2])
        title = htmllib.unescape(tm.group(1)) if tm else strip_tags(tds[2])
        im = re.search(r"pblancId=([^&\"']+)", tds[2])
        pid = im.group(1) if im else ""
        rows.append(item(
            "기업마당", title, BIZINFO_DETAIL + pid if pid else BIZINFO_LIST,
            org=strip_tags(tds[5]), ministry=strip_tags(tds[4]), field=strip_tags(tds[1]),
            period=strip_tags(tds[3]), posted=norm_date(strip_tags(tds[6])), key=pid or title,
        ))
    return rows


def collect_bizinfo_html():
    out = []
    for cpage in range(1, BIZINFO_MAX_PAGES + 1):
        q = urllib.parse.urlencode({"rows": "15", "cpage": str(cpage), "schEndAt": "N",
                                    "condition": "searchPblancNm", "condition1": "AND"})
        try:
            html, _ = http_get(f"{BIZINFO_LIST}?{q}")
        except Exception as e:  # noqa: BLE001
            if out:
                # 중간 페이지가 계속 실패해도 앞서 모은 공고는 버리지 않는다
                log(f"[기업마당] {cpage}페이지 실패 — 앞서 모은 {len(out)}건으로 진행: {e}")
                break
            raise
        rows = _bizinfo_parse(html)
        if not rows:
            break
        out.extend(rows)
        if len(rows) < 15:
            break
        time.sleep(0.4)
    return out


# ---------------- 2) K-Startup ----------------
KSTARTUP_API = "https://apis.data.go.kr/B552735/kisedKstartupService01/getAnnouncementInformation01"


def collect_kstartup(key):
    key_part = key if "%" in key else urllib.parse.quote_plus(key)
    out = []
    for page in range(1, 11):
        q = urllib.parse.urlencode({"page": page, "perPage": 100, "returnType": "json",
                                    "cond[rcrt_prgs_yn::EQ]": "Y"})
        try:
            data = http_get_json(f"{KSTARTUP_API}?serviceKey={key_part}&{q}", timeout=40)
        except Exception as e:  # noqa: BLE001
            if out:
                # 중간 페이지가 계속 실패해도 앞서 모은 공고는 버리지 않는다
                log(f"[K-Startup] {page}페이지 실패 — 앞서 모은 {len(out)}건으로 진행: {e}")
                break
            raise
        arr = data.get("data") or []
        for r in arr:
            sn = str(r.get("pbanc_sn", ""))
            url = r.get("detl_pg_url") or (
                f"https://www.k-startup.go.kr/web/contents/bizpbanc-ongoing.do?schM=view&pbancSn={sn}")
            b, e = r.get("pbanc_rcpt_bgng_dt", ""), r.get("pbanc_rcpt_end_dt", "")
            fmt = lambda s: f"{s[:4]}-{s[4:6]}-{s[6:8]}" if re.fullmatch(r"\d{8}", s or "") else (s or "")
            out.append(item(
                "K-Startup", r.get("biz_pbanc_nm") or r.get("intg_pbanc_biz_nm", ""), url,
                org=r.get("pbanc_ntrp_nm", "") or r.get("sprv_inst", ""),
                ministry=r.get("sprv_inst", ""),
                field=f"창업 {r.get('supt_biz_clsfc', '')}",
                period=f"{fmt(b)} ~ {fmt(e)}" if b or e else "",
                posted=fmt(b), deadline=fmt(e),
                summary=strip_tags(r.get("pbanc_ctnt", "")), key=sn or url,
            ))
        if len(arr) < 100:
            break
    return out


# ---------------- 3) 공공기관 게시판 (범용 파서) ----------------
NAV_WORDS = ("로그인", "회원가입", "사이트맵", "개인정보", "이전", "다음", "처음", "마지막", "목록", "검색", "바로가기")


def _resolve_href(a_tag, base):
    hm = re.search(r'href\s*=\s*["\']([^"\']*)["\']', a_tag, re.I)
    href = htmllib.unescape(hm.group(1)).strip() if hm else ""
    if href and not href.lower().startswith(("javascript", "#")):
        return urllib.parse.urljoin(base, href)
    return ""


TITLE_CUT = re.compile(r"\s+(담당부서|담당자|공고번호|신청기간|접수기간|첨부파일|등록일|작성일|조회수?|작성자)\b.*$")
TITLE_TAIL = re.compile(r"(\.(pdf|hwpx?|docx?|xlsx?|zip|pptx?))?\s*(다운로드|내려받기|상세\s*보기|자세히\s*보기|새로운\s*게시글|새글|new|N|첨부파일)?\s*$", re.I)
POSTED_LABEL = re.compile(r"(등록일|작성일|게시일|공고일|등록)\s*[:：]?\s*(20\d{2}\s*[.\-/년]\s*\d{1,2}\s*[.\-/월]\s*\d{1,2})")
RANGE_RE = re.compile(r"(20\d{2}[.\-/]\d{1,2}[.\-/]\d{1,2})[^0-9]{0,12}~\s*(20\d{2}[.\-/]\d{1,2}[.\-/]\d{1,2})")


TITLE_HEAD = re.compile(r"^\s*(새\s*글|새로운\s*게시글|NEW|new|N|공지)\s*(-+>|→|:|\|)?\s*")
# 공고가 아닌 글(보도자료 등)은 기관 게시판 수집에서 제외
NOT_NOTICE = re.compile(r"보도\s*자료|보도\s*참고|보도\s*해명|설명\s*자료|카드\s*뉴스|채용\s*공고|인사\s*발령")


def clean_title(t: str) -> str:
    t = TITLE_CUT.sub("", t).strip()
    t = TITLE_HEAD.sub("", t).strip()
    for _ in range(3):  # "공고.pdf 다운로드", "모집 새로운게시글 N" 처럼 꼬리가 겹친 경우
        t2 = TITLE_TAIL.sub("", t).strip()
        if t2 == t:
            break
        t = t2
    return t


def block_dates(text: str):
    """블록 텍스트에서 (게시일, 신청기간 문자열)을 뽑는다. 신청기간 범위의 날짜는 게시일로 쓰지 않는다."""
    m = POSTED_LABEL.search(text)
    rng = RANGE_RE.search(text)
    period = f"{norm_date(rng.group(1))} ~ {norm_date(rng.group(2))}" if rng else ""
    if m:
        return norm_date(m.group(2)), period
    rest = text[:rng.start()] + " " + text[rng.end():] if rng else text
    posted = norm_date(rest) or (norm_date(rng.group(1)) if rng else "")
    return posted, period


def _rows_from_blocks(blocks, base_url, limit):
    out, seen = [], set()
    for b in blocks:
        text = strip_tags(b)
        date, period = block_dates(text)
        if not date:
            continue
        best = None
        for a in re.finditer(r"(<a\b[^>]*>)([\s\S]*?)</a>", b, re.I):
            t = clean_title(strip_tags(a.group(2)))
            tm = re.search(r'title\s*=\s*["\']([^"\']{8,})["\']', a.group(1))
            if tm:
                tt = clean_title(re.sub(r"\s*(새창|새 창|페이지 이동|바로가기)\s*$", "", strip_tags(tm.group(1))))
                if len(tt) > len(t):
                    t = tt
            if len(t) >= 8 and not any(t.startswith(w) for w in NAV_WORDS) and not DATE_RE.fullmatch(t):
                if not best or len(t) > len(best[0]):
                    best = (t, a.group(1))
        if not best:
            continue
        title = best[0]
        url = _resolve_href(best[1], base_url) or base_url
        k = (title, date)
        if k in seen:
            continue
        seen.add(k)
        out.append((title, url, date, period))
        if len(out) >= limit:
            break
    return out


def _anchor_blocks(html):
    """표·목록 구조가 아닌 <div> 카드형 게시판용: 긴 링크 하나와 그 주변(다음 링크 전까지)을 한 블록으로 본다.
    날짜는 링크 뒤쪽을 우선 쓰고, 뒤에 없을 때만 앞쪽 200자를 본다."""
    blocks = []
    for m in re.finditer(r"<a\b[^>]*>[\s\S]{8,}?</a>", html, re.I):
        after = html[m.end():m.end() + 600]
        nxt = re.search(r"<a\b", after, re.I)
        if nxt:
            after = after[:nxt.start()]
        link = html[m.start():m.end()]
        if DATE_RE.search(strip_tags(after)):
            blocks.append(link + after)
        else:
            before = html[max(0, m.start() - 200):m.start()].split("</a>")[-1]
            ds = list(DATE_RE.finditer(before))
            if ds:  # 앞쪽에 날짜가 여러 개면 링크에 가장 가까운 것만 남긴다
                before = before[ds[-1].start():]
            blocks.append(before + link)
    return blocks


def parse_board(html, base_url, limit=BOARD_MAX_ROWS):
    """게시판 목록 HTML에서 (제목, 링크, 게시일)을 뽑는다.
    표(<tr>) → 목록(<li>) → 링크 주변 텍스트 순으로 시도해 '날짜가 있고 충분히 긴 링크'를 게시글로 본다."""
    html = re.sub(r"<(script|style)[\s\S]*?</\1>", " ", html, flags=re.I)
    for finder in (
        lambda h: re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", h, re.I),
        lambda h: re.findall(r"<li[^>]*>([\s\S]*?)</li>", h, re.I),
        lambda h: re.findall(r"<dl[^>]*>([\s\S]*?)</dl>", h, re.I),
        _anchor_blocks,
    ):
        rows = _rows_from_blocks(finder(html), base_url, limit)
        if len(rows) >= 2:
            return rows
    return []


SKIP_FOLLOW = re.compile(r"login|logout|sso|search|member|join|sitemap|\.(css|js|png|jpe?g|gif)(\?|$)", re.I)


def find_followups(html, base_url):
    """목록이 iframe이나 자바스크립트 이동 뒤에 있는 경우 따라갈 주소 후보."""
    cands = []
    for pat in (r'<iframe[^>]+src=["\']([^"\']+)["\']',
                r'http-equiv=["\']refresh["\'][^>]*url=([^"\'>\s]+)',
                r'location(?:\.href)?\s*=\s*["\']([^"\']+)["\']'):
        for u in re.findall(pat, html, re.I):
            u = htmllib.unescape(u).strip()
            if u and not u.lower().startswith(("javascript", "about:", "#")) and not SKIP_FOLLOW.search(u):
                cands.append(urllib.parse.urljoin(base_url, u))
    return list(dict.fromkeys(cands))[:3]


def board_diag(html):
    """0건일 때 원인 파악용 요약 (로그·notices_meta.json에 기록)."""
    title = strip_tags((re.search(r"<title[^>]*>([\s\S]*?)</title>", html, re.I) or [None, ""])[1])[:60]
    ajax = re.findall(r'(?:url|action|href)\s*[:=]\s*["\']([^"\']*(?:[Ll]ist|ajax|Ajax|json|\.do|select)[^"\']*)["\']', html)
    return {
        "bytes": len(html), "title": title,
        "tr": len(re.findall(r"<tr\b", html, re.I)), "li": len(re.findall(r"<li\b", html, re.I)),
        "dates": len(DATE_RE.findall(strip_tags(html))),
        "long_links": len(re.findall(r"<a\b[^>]*>[^<]{8,}</a>", html, re.I)),
        "ajax_candidates": list(dict.fromkeys(ajax))[:8],
        "followups": find_followups(html, ""),
    }


HOMEPAGE_LABEL = "홈페이지 최신 공지"
# 메뉴 링크 문구 → 우선순위 (낮을수록 먼저 시도)
_MORE = r"(\s*(더보기|바로가기|목록|more|MORE|\+|>|›))?"
BOARD_MENU = [
    (re.compile(r"^(사업\s*공고|지원\s*사업\s*공고|사업\s*공모|공모\s*사업|사업\s*안내\s*공고|모집\s*공고|공고\s*/\s*모집|사업\s*공고\s*/\s*모집)" + _MORE + "$"), 0),
    (re.compile(r"^(공고|공고\s*사항|공고\s*게시판|공고\s*/?\s*공지|공지\s*/?\s*공고|알림\s*공고|공고\s*안내)" + _MORE + "$"), 1),
    (re.compile(r"^(지원\s*사업|사업\s*신청|사업\s*안내|사업\s*소개)" + _MORE + "$"), 2),
    (re.compile(r"^(공지\s*사항|공지|새소식|알림\s*마당|알림\s*소식|소식\s*알림|기관\s*소식)" + _MORE + "$"), 3),
    (re.compile(r"^(입찰\s*공고|입찰\s*정보|입찰)" + _MORE + "$"), 4),
]
MENU_HINT = re.compile(r"공고|공지|모집|공모|지원사업|사업신청|입찰|알림")


def _same_site(a: str, b: str) -> bool:
    a, b = a.removeprefix("www."), b.removeprefix("www.")
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def discover_board(html, base_url, max_tries=4):
    """홈페이지에서 공고 게시판 메뉴 링크를 찾아 목록을 읽어 본다. 성공하면 (주소, 공고성 행 목록)."""
    cands = []
    host = urllib.parse.urlsplit(base_url).hostname or ""
    for m in re.finditer(r"(<a\b[^>]*>)([\s\S]{1,80}?)</a>", html, re.I):
        text = re.sub(r"\s+", " ", strip_tags(m.group(2))).strip()
        for pat, prio in BOARD_MENU:
            if pat.match(text):
                href = _resolve_href(m.group(1), base_url)
                if not href or SKIP_FOLLOW.search(href):
                    break
                h2 = urllib.parse.urlsplit(href).hostname or ""
                # 같은 기관 도메인만 (외부 포털 링크 제외)
                if h2 and host and not _same_site(h2, host):
                    break
                cands.append((prio, href))
                break
    seen = []
    for _, href in sorted(cands):
        if href in seen:
            continue
        seen.append(href)
        if len(seen) > max_tries:
            break
        try:
            h, final = http_get(href, retries=0)
        except Exception:  # noqa: BLE001
            continue
        rows = [r for r in parse_board(h, final) if NOTICE_WORDS.search(r[0])][:20]
        if len(rows) >= 2:
            return final, rows
        time.sleep(0.3)
    return None
NOTICE_WORDS = re.compile(r"공고|모집|공모|입찰|선정|신청|접수|지원사업|수요조사|참여기업|설명회|제안요청")


# ---------------- 브라우저 렌더링 (자바스크립트로 그리는 사이트용) ----------------
class Renderer:
    """Playwright(헤드리스 Chromium)로 페이지를 띄워 자바스크립트가 그린 뒤의 HTML을 얻는다.
    playwright가 설치돼 있지 않으면 조용히 비활성화된다 (로컬 실행 등)."""

    def __init__(self):
        self._pw = self._browser = None
        self.available = None

    def _start(self):
        if self.available is not None:
            return self.available
        try:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            # PW_CHROMIUM_PATH: 미리 설치된 Chromium을 쓸 때 (Actions에서는 비워 두면 playwright가 설치한 것을 사용)
            self._browser = self._pw.chromium.launch(executable_path=os.environ.get("PW_CHROMIUM_PATH") or None)
            self.available = True
        except Exception as e:  # noqa: BLE001
            log(f"[렌더링] 사용 불가 ({type(e).__name__}) — 정적 수집만 진행")
            self.available = False
        return self.available

    def _page(self):
        ctx = self._browser.new_context(user_agent=UA, locale="ko-KR", ignore_https_errors=False)
        page = ctx.new_page()
        page.set_default_timeout(20000)
        return ctx, page

    @staticmethod
    def _settle(page):
        try:
            page.wait_for_load_state("networkidle", timeout=12000)
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(1200)

    @staticmethod
    def _render_error(e, timeout_ms):
        """Playwright 예외 → 사람이 읽는 원인 문구."""
        if e is None:
            return "렌더링 실패"
        text = str(e)
        m = re.search(r"net::(ERR_[A-Z_0-9]+)", text)
        if m:
            code = m.group(1)
            if code in ("ERR_EMPTY_RESPONSE", "ERR_CONNECTION_RESET", "ERR_CONNECTION_CLOSED",
                        "ERR_CONNECTION_REFUSED", "ERR_CONNECTION_FAILED", "ERR_TIMED_OUT",
                        "ERR_CONNECTION_TIMED_OUT"):
                return f"렌더링 연결 실패 — {code}"
            return f"렌더링 오류 — {code}"
        if "Timeout" in text and "exceeded" in text:
            return f"렌더링 응답 시간 초과 ({int(round(timeout_ms / 1000))}초 무응답)"
        clean = re.sub(r"\s+", " ", text)[:120]
        return f"{type(e).__name__}: {clean}"

    @staticmethod
    def _render_error_is_permanent(e):
        """인증서·DNS 오류처럼 다시 열어도 안 바뀌는 오류인지."""
        code = (re.search(r"net::(ERR_[A-Z_0-9]+)", str(e)) or [None, ""])[1]
        return code.startswith(("ERR_NAME_NOT_RESOLVED", "ERR_CERT_", "ERR_SSL_CERTIFICATE", "ERR_INVALID_URL",
                                "ERR_SSL_VERSION_OR_CIPHER_MISMATCH", "ERR_UNSAFE_PORT"))

    def _goto(self, page, url, timeout=None):
        """page.goto 를 일시적 오류(타임아웃·빈 응답·연결 끊김)에 한해 지수 백오프로 재시도한다."""
        timeout = timeout or RENDER_TIMEOUT_MS
        host = urllib.parse.urlsplit(url).hostname or "(호스트 없음)"
        max_retries = len(RETRY_BASE_SLEEPS) if _retries_allowed() else 0
        cap = max_retries
        last_msg = "렌더링 실패"
        tries = 0
        for attempt in range(max_retries + 1):
            remaining = _budget_left()
            if remaining <= 3:
                if not tries:
                    raise RuntimeError("전체 실행 시간 예산 소진으로 렌더링 중단")
                break
            base_timeout = float(timeout) if attempt == 0 else min(float(timeout), RENDER_RETRY_TIMEOUT_MS)
            eff = int(max(5000.0, min(base_timeout, (remaining - 2) * 1000)))
            tries += 1
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=eff)
                if attempt:
                    RETRY_STATS["recovered"] += 1
                    log(f"  [복구] {host}: 렌더링 {attempt}회 재시도 끝에 페이지 열림")
                return
            except Exception as e:  # noqa: BLE001
                last_msg = self._render_error(e, eff)
                if self._render_error_is_permanent(e):
                    last_msg += " (재시도 대상 아님)"
                    break
                if "시간 초과" in last_msg:
                    cap = min(cap, TIMEOUT_MAX_RETRIES)
                if attempt >= cap:
                    break
                wait = _retry_delay(attempt)
                if _budget_left() - wait <= 5:
                    break
                RETRY_STATS["retries"] += 1
                log(f"  [재시도 {attempt + 1}/{cap}] {host}: {last_msg} → {wait}초 후 다시 시도")
                time.sleep(wait)
        RETRY_STATS["failed"] += 1
        suffix = f" (총 {tries}회 시도 후 실패)" if tries > 1 else ""
        raise RuntimeError(f"{last_msg}{suffix}")

    def get(self, url):
        if not self._start():
            raise RuntimeError("렌더링 사용 불가")
        ctx, page = self._page()
        try:
            self._goto(page, url)
            self._settle(page)
            return page.content(), page.url
        finally:
            ctx.close()

    LINKS_JS = """() => Array.from(document.querySelectorAll('a')).map((a, i) => ({
        i, text: (a.innerText || a.textContent || '').replace(/\\s+/g, ' ').trim(),
        href: a.getAttribute('href') || '', abs: a.href || ''}))"""
    # 날짜가 들어 있는 '가장 작은' 목록 상자를 찾아 텍스트와 첫 링크를 돌려준다 (<a> 없이 카드로 된 목록용)
    CARDS_JS = """() => {
      const re = /20\\d{2}\\s*[.\\-\\/년]\\s*\\d{1,2}\\s*[.\\-\\/월]\\s*\\d{1,2}/;
      const els = Array.from(document.querySelectorAll('li, tr, dl, article, div, a'));
      const hits = els.filter(e => { const t = (e.innerText || '').trim();
        return t.length >= 12 && t.length <= 400 && re.test(t); });
      const minimal = hits.filter(e => !hits.some(o => o !== e && e.contains(o)));
      return minimal.slice(0, 80).map(e => { const a = e.closest('a') || e.querySelector('a');
        return {text: e.innerText, href: a ? a.href : ''}; });
    }"""

    def _rows(self, page):
        rows = [r for r in parse_board(page.content(), page.url) if NOTICE_WORDS.search(r[0])][:20]
        if len(rows) >= 2:
            return rows
        try:
            cards = page.evaluate(self.CARDS_JS)
        except Exception:  # noqa: BLE001
            return rows
        out, seen = [], set()
        for c in cards:
            text = c.get("text") or ""
            date, period = block_dates(text)
            lines = [clean_title(x.strip()) for x in text.split("\n")]
            lines = [x for x in lines if len(x) >= 8 and not DATE_RE.fullmatch(x) and not RANGE_RE.search(x)]
            if not date or not lines:
                continue
            title = max(lines, key=len)[:200]
            href = c.get("href") or ""
            if not href or href.lower().startswith("javascript") or href.endswith("#"):
                href = page.url
            if (title, date) in seen or not NOTICE_WORDS.search(title):
                continue
            seen.add((title, date))
            out.append((title, href, date, period))
        return out[:20] if len(out) > len(rows) else rows

    def get_rows(self, url):
        """렌더링 후 목록 행을 돌려준다 (렌더링=true 게시판 수집용)."""
        if not self._start():
            raise RuntimeError("렌더링 사용 불가")
        ctx, page = self._page()
        try:
            self._goto(page, url)
            self._settle(page)
            return self._rows(page), page.url
        finally:
            ctx.close()

    def _go(self, page, home_url, ln):
        """메뉴 링크로 이동: 일반 주소는 goto, 'javascript:함수()'는 홈에서 그 코드를 실행, 그 외는 클릭."""
        href = ln["href"].strip()
        if href.lower().startswith("javascript:") and len(href) > 12:
            self._goto(page, home_url)
            self._settle(page)
            try:
                page.evaluate("code => { (0, eval)(code); }", urllib.parse.unquote(href[11:]))
            except Exception:  # noqa: BLE001  (이동하면서 실행 컨텍스트가 사라지는 경우)
                pass
        elif ln["abs"] and not href.startswith("#") and ln["abs"].split("#")[0] != home_url.split("#")[0]:
            self._goto(page, ln["abs"])
        else:
            self._goto(page, home_url)
            self._settle(page)
            page.locator("a").nth(ln["i"]).click(timeout=8000, force=True)
        self._settle(page)

    def discover(self, url, max_tries=6):
        """렌더링된 홈페이지에서 공고 메뉴를 찾아 (링크 이동·자바스크립트 실행·클릭으로) 들어가 목록을 읽는다."""
        if not self._start():
            return None
        ctx, page = self._page()
        try:
            self._goto(page, url)
            self._settle(page)
            home_url = page.url
            links = page.evaluate(self.LINKS_JS)
            if len(links) < 25:
                # 인트로·랜딩 페이지: 같은 사이트의 본 페이지로 한 번 더 들어간다
                host = urllib.parse.urlsplit(home_url).hostname or ""
                enter = [ln for ln in links if "//" in ln["abs"] and not SKIP_FOLLOW.search(ln["abs"])
                         and _same_site(urllib.parse.urlsplit(ln["abs"]).hostname or "", host)
                         and ln["abs"].split("#")[0] != home_url.split("#")[0]]
                enter.sort(key=lambda ln: 0 if re.search(r"메인|홈|바로가기|입장|들어가기|ENTER|enter|main|Main", ln["text"] + ln["abs"]) else 1)
                for ln in enter[:2]:
                    try:
                        self._goto(page, ln["abs"])
                        self._settle(page)
                        more = page.evaluate(self.LINKS_JS)
                    except Exception:  # noqa: BLE001
                        continue
                    if len(more) > len(links):
                        home_url, links = page.url, more
                        break
            host = urllib.parse.urlsplit(home_url).hostname or ""
            cands = []
            for ln in links:
                for pat, prio in BOARD_MENU:
                    if pat.match(ln["text"]):
                        absu = ln["abs"]
                        if absu.startswith("http") and not ln["href"].lower().startswith("javascript") and (
                                SKIP_FOLLOW.search(absu) or not _same_site(urllib.parse.urlsplit(absu).hostname or "", host)):
                            break
                        cands.append((prio, ln))
                        break
            tried = set()
            for prio, ln in sorted(cands, key=lambda c: c[0]):
                key = ln["href"] if ln["href"] and not ln["href"].startswith("#") else f"#{ln['i']}"
                if key in tried:
                    continue
                tried.add(key)
                if len(tried) > max_tries:
                    break
                try:
                    self._go(page, home_url, ln)
                except Exception:  # noqa: BLE001
                    continue
                rows = self._rows(page)
                if len(rows) >= 2:
                    return page.url, rows
            # 못 찾았으면 사람이 고를 수 있게 공고 관련 메뉴 후보를 로그로 남긴다
            hints = [f"{ln['text'][:20]}|{(ln['abs'] or ln['href'])[:120]}" for ln in links
                     if ln["text"] and len(ln["text"]) <= 20 and MENU_HINT.search(ln["text"])][:25]
            log(f"  [메뉴 진단] {url} (최종 {home_url}, 링크 {len(links)}개, 시도 {len(tried)}개): " + " ; ".join(hints))
            return None
        except Exception:  # noqa: BLE001
            return None
        finally:
            ctx.close()

    def close(self):
        try:
            if self._browser:
                self._browser.close()
            if self._pw:
                self._pw.stop()
        except Exception:  # noqa: BLE001
            pass


RENDERER = Renderer()


def collect_boards(institutions, status):
    out = []
    for inst in institutions:
        if not inst.get("활성화", True):
            continue
        targets = []
        if inst.get("공고게시판URL"):
            targets.append((inst["공고게시판URL"], "", "사업·공모 공고"))
        elif inst.get("홈페이지"):
            # 공고 게시판 주소를 모르는 기관은 홈페이지 첫 화면의 최신글 목록에서 공고성 글만 수집
            home = inst["홈페이지"]
            home = home if home.startswith("http") else "https://" + home
            targets.append((home, "", HOMEPAGE_LABEL))
        if inst.get("게시판URL"):
            targets.append((inst["게시판URL"], "입찰·용역", "입찰 공고"))
        for url, type_hint, label in targets:
            name = f"{inst['기관명']} · {label}"
            is_home = label == HOMEPAGE_LABEL
            try:
                use_render = bool(inst.get("렌더링")) and label != "입찰 공고"
                if use_render and not is_home:
                    rows, final = RENDERER.get_rows(url)
                    html = ""
                else:
                    html, final = RENDERER.get(url) if use_render else http_get(url)
                    rows = parse_board(html, final, limit=60 if is_home else BOARD_MAX_ROWS)
                if is_home:
                    rows = [r for r in rows if NOTICE_WORDS.search(r[0])][:20]
                    discovered = ""
                    if len(rows) < 3:
                        # 첫 화면에 공고가 거의 없으면 '사업공고·공고·공지사항' 메뉴 링크를 찾아 들어가 본다
                        found = discover_board(html, final)
                        if found:
                            discovered, brows = found
                            rows = brows
                            log(f"  [게시판 자동탐색] {name}: {discovered} → {len(rows)}건")
                    rendered = False
                    if len(rows) < 3 and not use_render:
                        # 그래도 없으면 브라우저로 띄워서(자바스크립트 실행 후) 다시 찾는다
                        try:
                            rh, rf = RENDERER.get(url)
                            rrows = [r for r in parse_board(rh, rf, limit=60) if NOTICE_WORDS.search(r[0])][:20]
                            if len(rrows) > len(rows):
                                rows, rendered = rrows, True
                            if len(rows) < 3:
                                found = RENDERER.discover(url)
                                if found:
                                    discovered, rows = found
                                    rendered = True
                                    log(f"  [게시판 자동탐색·렌더링] {name}: {discovered} → {len(rows)}건")
                        except Exception as e:  # noqa: BLE001
                            log(f"  [렌더링] {name}: 실패 - {redact_secrets(e)[:160]}")
                    st = {"source": name, "url": url, "ok": True, "count": len(rows)}
                    if rendered:
                        st["rendered"] = True
                    if discovered:
                        st["discovered_board"] = discovered
                    elif not rows:
                        st["note"] = "첫 화면에 공고성 최신글 없음"
                    status.append(st)
                    log(f"  [홈페이지] {name}: {len(rows)}건")
                    for title, link, date, period in rows:
                        out.append(item("기관 홈페이지", title, link, org=inst["기관명"], field=inst.get("분야", ""),
                                        posted=date, period=period, key=f"{inst['기관명']}|{title}|{date}"))
                    time.sleep(0.5)
                    continue
                if rows and inst.get("공고필터"):
                    rows = [r for r in rows if NOTICE_WORDS.search(r[0])]
                if not rows:
                    for nxt in find_followups(html, final):
                        try:
                            h2, f2 = http_get(nxt)
                        except Exception:  # noqa: BLE001
                            continue
                        rows = parse_board(h2, f2)
                        if rows:
                            log(f"  [게시판] {name}: 연결 페이지에서 목록 발견 → {nxt}")
                            break
                if not rows and not use_render:
                    try:
                        rows, _ = RENDERER.get_rows(url)
                        if rows and inst.get("공고필터"):
                            rows = [r for r in rows if NOTICE_WORDS.search(r[0])]
                        if rows:
                            log(f"  [게시판] {name}: 렌더링으로 목록 확인 (institutions.json에 렌더링=true 권장)")
                    except Exception:  # noqa: BLE001
                        pass
                if not rows:
                    diag = board_diag(html)
                    log(f"  [게시판 진단] {name}: {json.dumps(diag, ensure_ascii=False)}")
                    status.append({"source": name, "url": url, "ok": False, "count": 0,
                                   "error": "목록을 찾지 못함 (자바스크립트로 불러오는 게시판일 수 있음)",
                                   "diag": diag})
                    # 게시판을 못 읽으면 홈페이지 첫 화면 최신글로 대신 수집 (예: 한국연구재단 — 목록을 JS로 불러옴)
                    if label == "사업·공모 공고" and inst.get("홈페이지"):
                        home = inst["홈페이지"]
                        targets.append((home if home.startswith("http") else "https://" + home, "", HOMEPAGE_LABEL))
                    time.sleep(0.5)
                    continue
                for title, link, date, period in rows:
                    out.append(item(
                        "기관 홈페이지", title, link, org=inst["기관명"], field=inst.get("분야", ""),
                        posted=date, period=period, type_hint=type_hint, key=f"{inst['기관명']}|{title}|{date}",
                    ))
                status.append({"source": name, "url": url, "ok": True, "count": len(rows)})
                log(f"  [게시판] {name}: {len(rows)}건")
            except Exception as e:  # noqa: BLE001
                msg = redact_secrets(e)
                status.append({"source": name, "url": url, "ok": False, "count": 0, "error": msg[:200]})
                log(f"  [게시판] {name}: 실패 - {msg[:200]}")
            time.sleep(0.5)
    # 보도자료·채용 등 공고가 아닌 글 제외
    return [o for o in out if not NOT_NOTICE.search(o["title"])]


# ---------------- 시드 (저장소 내 로컬 자료) ----------------
def seed_from_repo():
    out = []
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        log("openpyxl 미설치 → 엑셀 시드 생략")
        openpyxl = None
    if openpyxl:
        import openpyxl as ox
        for f in sorted(glob.glob(os.path.join(ROOT, "bizinfo_*.xlsx"))):
            ws = ox.load_workbook(f, read_only=True).worksheets[0]
            rows = list(ws.iter_rows(values_only=True))
            hdr = [str(h or "") for h in rows[0]]
            for r in rows[1:]:
                d = dict(zip(hdr, [("" if v is None else str(v)) for v in r]))
                url = d.get("url", "")
                pid = (re.search(r"pblancId=([^&]+)", url) or [None, url])[1]
                out.append(item(
                    "기업마당", d.get("지원사업명", ""), url, org=d.get("사업수행기관", ""),
                    ministry=d.get("소관부처·지자체", ""), field=d.get("지원분야", ""),
                    period=d.get("신청기간", ""), posted=norm_date(d.get("등록일", "")),
                    deadline=norm_date(d.get("마감일자", "")), summary=d.get("내용요약", ""), key=pid,
                ))
    pub_path = os.path.join(DATA_DIR, "pub_items.json")
    if os.path.exists(pub_path):
        snap = json.load(open(os.path.join(DATA_DIR, "meta.json"), encoding="utf-8")).get("pub_snapshot_date", "")
        for p in json.load(open(pub_path, encoding="utf-8")):
            src = "기업마당" if "bizinfo" in p["link"] else ("K-Startup" if "k-startup" in p["link"] else "기관 홈페이지")
            pid = (re.search(r"pblancId=([^&]+)", p["link"]) or [None, p["link"]])[1]
            out.append(item(src, p["title"], p["link"], org=p.get("org", ""), field=p.get("tag", ""),
                            period=p.get("period", ""), posted=snap, key=pid))
    return out


# ---------------- 병합·정리 ----------------
def sanitize_board_items(items):
    """기관 게시판에서 온 항목의 제목 꼬리(첨부파일명·'새로운게시글'·담당부서/등록일 등)를 정리하고
    제목 안에 섞여 있던 등록일·신청기간을 게시일·마감일로 옮긴다. id도 정리된 제목 기준으로 다시 만든다."""
    out = {}
    for it in items:
        if it.get("source") == "기관 홈페이지":
            raw = it["title"]
            posted, period = block_dates(raw)
            if POSTED_LABEL.search(raw):
                it["posted"] = posted
            if period and not it.get("period"):
                it["period"] = period
                it["deadline"] = period_dates(period)[1]
            it["title"] = clean_title(raw)
            if NOT_NOTICE.search(it["title"]):
                continue
            if it.get("posted") and not norm_date(it["posted"]):
                it["posted"] = it.get("first_seen", "")
            # 목록에 마감일만 있는 게시판: 미래 날짜가 '게시일'로 잡히면 마감일로 옮긴다
            if it.get("posted", "") > now_kst().strftime("%Y-%m-%d"):
                if not it.get("deadline"):
                    it["deadline"] = it["posted"]
                it["posted"] = it.get("first_seen", "")
            it["id"] = make_id("기관 홈페이지", f"{it['org']}|{it['title']}|{it.get('posted', '')}")
        out[it["id"]] = it
    return list(out.values())



def merge(old, new):
    by_id = {o["id"]: o for o in old}
    for n in new:
        prev = by_id.get(n["id"])
        if prev:
            n["first_seen"] = prev.get("first_seen") or n.get("first_seen")
            for k in ("summary", "posted", "deadline", "period"):
                if not n.get(k) and prev.get(k):
                    n[k] = prev[k]
        by_id[n["id"]] = n
    return list(by_id.values())


def prune(items):
    today = now_kst().date()
    keep = []
    for it in items:
        if not it.get("title") or not it.get("url"):
            continue
        posted = it.get("posted") or it.get("first_seen", "")
        if posted:
            try:
                if (today - datetime.strptime(posted, "%Y-%m-%d").date()).days > RETENTION_DAYS:
                    continue
            except ValueError:
                pass
        dl = it.get("deadline", "")
        if dl:
            try:
                if (today - datetime.strptime(dl, "%Y-%m-%d").date()).days > CLOSED_KEEP_DAYS:
                    continue
            except ValueError:
                pass
        keep.append(it)
    return keep


def main():
    _start_budget()
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", action="store_true", help="저장소 내 기업마당 엑셀·pub_items.json으로 시드")
    ap.add_argument("--offline", action="store_true", help="네트워크 수집 없이 재클러스터링만")
    ap.add_argument("--only", default=os.environ.get("NOTICE_ONLY", ""),
                    help="쉼표로 구분한 기관명만 시험 수집(저장하지 않음). 게시판 탐색 점검용")
    args = ap.parse_args()

    old = []
    if os.path.exists(NOTICES_PATH):
        old = json.load(open(NOTICES_PATH, encoding="utf-8"))
    prev_meta = json.load(open(META_PATH, encoding="utf-8")) if os.path.exists(META_PATH) else {}

    insts = json.load(open(INSTITUTIONS_PATH, encoding="utf-8"))["기관목록"]
    org_fields = {i["기관명"]: i.get("분야", "") for i in insts}
    if args.only.strip():
        names = [n.strip() for n in args.only.split(",") if n.strip()]
        sel = [i for i in insts if any(n in i["기관명"] for n in names)]
        log(f"[시험 수집] {len(sel)}개 기관: {', '.join(i['기관명'] for i in sel)} (결과는 저장하지 않음)")
        st = []
        try:
            rows = collect_boards(sel, st)
        finally:
            RENDERER.close()
        for x in st:
            log(f"  결과: {x['source']} → {'성공' if x['ok'] else '실패'} {x['count']}건"
                + (f" | 찾은 게시판 {x['discovered_board']}" if x.get("discovered_board") else "")
                + (f" | {x.get('error', '')}" if not x["ok"] else ""))
        for r in rows[:60]:
            log(f"    - [{r['org']}] {r['title'][:60]} ({r['posted']})")
        return

    status, new = [], []
    stamp = now_kst().strftime("%Y-%m-%d")

    if args.seed:
        s = seed_from_repo()
        new.extend(s)
        status.append({"source": "저장소 스냅샷(기업마당 엑셀·pub_items.json)", "ok": True, "count": len(s)})

    if not args.offline and not args.seed:
        # 1) 기업마당
        bkey = os.environ.get("BIZINFO_API_KEY", "").strip()
        try:
            rows = collect_bizinfo_api(bkey) if bkey else collect_bizinfo_html()
            new.extend(rows)
            status.append({"source": "기업마당" + (" (API)" if bkey else " (목록 페이지)"), "ok": True, "count": len(rows)})
            log(f"[기업마당] {len(rows)}건")
        except Exception as e:  # noqa: BLE001
            msg = redact_secrets(e)
            status.append({"source": "기업마당", "ok": False, "count": 0, "error": msg[:200]})
            log(f"[기업마당] 실패 - {msg[:200]}")
        # 2) K-Startup
        kkey = (os.environ.get("KSTARTUP_SERVICE_KEY") or os.environ.get("G2B_SERVICE_KEY") or "").strip()
        if kkey:
            try:
                rows = collect_kstartup(kkey)
                new.extend(rows)
                status.append({"source": "K-Startup (data.go.kr API)", "ok": True, "count": len(rows)})
                log(f"[K-Startup] {len(rows)}건")
            except Exception as e:  # noqa: BLE001
                msg = redact_secrets(e)
                hint = " (인증키 문제라면 data.go.kr에서 'K-Startup 사업공고' 활용신청 확인)" if "HTTP 4" in msg else ""
                status.append({"source": "K-Startup (data.go.kr API)", "ok": False, "count": 0,
                               "error": msg[:200] + hint})
                log(f"[K-Startup] 실패 - {msg[:200]}")
        else:
            status.append({"source": "K-Startup (data.go.kr API)", "ok": False, "count": 0, "error": "서비스키 없음"})
        # 3) 공공기관 게시판
        try:
            new.extend(collect_boards(insts, status))
        finally:
            RENDERER.close()

    for n in new:
        n.setdefault("first_seen", stamp)

    old = sanitize_board_items(old)
    items = prune(merge(old, new))
    for it in items:  # 재분류를 위해 이전 계산 필드 제거
        for k in ("cluster", "type", "region", "group", "group_size"):
            it.pop(k, None)
    nc.enrich(items, org_fields)
    items.sort(key=lambda r: (r.get("posted") or r.get("first_seen") or ""), reverse=True)

    with open(NOTICES_PATH, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, separators=(",", ":"))

    if args.offline:
        status = prev_meta.get("sources", [])
    meta = {
        "collected_at": now_kst().isoformat(timespec="seconds") if not args.offline else prev_meta.get("collected_at", ""),
        "mode": "seed" if args.seed else ("offline" if args.offline else "live"),
        "total": len(items),
        "groups": len({i["group"] for i in items}),
        "sources": status,
        "clusters": nc.build_cluster_summary(items),
        "network": dict(RETRY_STATS),
    }
    with open(META_PATH, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    log(f"완료: {len(items)}건, 유사묶음 {meta['groups']}개, 클러스터 {len(meta['clusters'])}개")
    log(f"[네트워크] 재시도 {RETRY_STATS['retries']}회 시도, 재시도 끝 복구 {RETRY_STATS['recovered']}건, 최종 실패 {RETRY_STATS['failed']}건")

    if not args.offline and not args.seed and not new:
        log("[실패] 이번 실행에서 수집한 공고가 하나도 없습니다 — 네트워크·수집원 상태를 확인하세요. 기존 데이터는 그대로 보존했습니다.")
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except BaseException:
        log("예상치 못한 오류로 중단되었습니다:")
        traceback.print_exc()
        sys.stderr.flush()
        sys.exit(1)
