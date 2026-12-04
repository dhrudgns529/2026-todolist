"""Chat API RPM(분당 요청 수) 제한 프로브 — 실제로 호출해서 제한이 어떻게 걸리는지 확인한다.

doc-preprocessor의 `src/qa_tester/chat_client.py` 호출 규약(공통 인증 헤더 / 200·responseCode 2단계 성공판정)을
그대로 따르되, 제한 동작을 그대로 관찰해야 하므로 **429 재시도는 하지 않는다.**

시나리오 (RPM_LIMIT=60 기준):
  1. 버스트      — 61개를 동시에 보낸다. 기대: 60개 OK, 1개 429
  2. 균등 분산    — 1초에 1개씩 70초 동안 보낸다. 기대: 전부 OK
  3. 회복 확인    — 61개 버스트로 한도를 소진하고 1초/10초/60초 뒤에 PROBE개를 보내 몇 개가 통과하는지 본다
                   token bucket: 약 대기초×RPM/60개 통과 / fixed window: 분이 바뀌면 전부, 아니면 0
                   sliding window: 60초 전엔 0, 60초 후 전부
  4. 경계 테스트  — 매분 58초에 60개, 다음 분 2초에 60개를 보낸다
                   두 번째도 거의 다 통과 → fixed window / 약 4개 → token bucket / 0개 → sliding window

실행 예:
    python chat_rpm_probe.py 1
    python chat_rpm_probe.py all     # 1→2→3→4 순서, 시나리오 사이에 COOLDOWN_SECONDS 대기

주의:
  - 실제 API를 호출한다. all 기준 약 500회 호출, 소요 약 9분.
  - 시나리오를 하나씩 따로 돌릴 땐 이전 실행 후 1분 이상 지나서 돌려야 결과가 깨끗하다.
  - 4번은 로컬 시계 기준이라 서버 시계와 몇 초 어긋날 수 있다(그래서 59/1초 대신 58/2초를 쓴다).

접속 정보는 .env를 읽지 않고 파일 상단 상수에 직접 채워 쓴다.
"""

from __future__ import annotations

import argparse
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

import requests

# ===========================================================================
# ▼▼▼ 실행 전 반드시 채워야 하는 값 (.env를 읽지 않고 여기서 직접 정의해서 쓴다) ▼▼▼
# ===========================================================================
BASE_URL = ""        # [필수] 예: https://xxx.example.com (경로 /openapi/chat/v1/messages는 코드가 붙인다)
MODEL_IDS = [""]     # [필수] 요청 body의 modelIds
API_CLIENT = ""      # [필수] 헤더 x-generative-ai-client
API_TOKEN = ""       # [필수] 헤더 x-openapi-token
API_USER_EMAIL = ""  # [필수] 헤더 x-generative-ai-user-email
# ===========================================================================
# ▲▲▲ 여기까지 5개 값 채우기 ▲▲▲
# ===========================================================================

# 검증할 분당 한도. (.env.example 주석상 플랫폼 제한은 '토큰별 분당 59회' — 실제 값에 맞게 수정)
RPM_LIMIT = 60

COOLDOWN_SECONDS = 65            # all 실행 시 시나리오 사이 대기(이전 호출 영향 제거)
SCENARIO2_DURATION_SECONDS = 70  # 시나리오 2: 60/RPM_LIMIT초 간격으로 이 시간 동안 보냄
SCENARIO3_WAITS = [1, 10, 60]    # 시나리오 3: 버스트 후 대기 시간(초)
SCENARIO3_PROBE_SIZE = 20        # 시나리오 3: 대기 후 보내는 요청 수
SCENARIO4_FIRST_SECOND = 58      # 시나리오 4: 첫 번째 웨이브를 쏘는 초(:58)
SCENARIO4_SECOND_SECOND = 2      # 시나리오 4: 두 번째 웨이브를 쏘는 초(다음 분 :02)
TIMEOUT_SECONDS = 60.0

# 제한 테스트가 목적이라 응답은 최대한 짧게 받는다.
SYSTEM_PROMPT = "한 단어로만 답하세요."
CONTENT = "안녕"
LLM_CONFIG = {
    "max_new_tokens": 8,
    "seed": None,
    "top_k": 14,
    "top_p": 0.94,
    "temperature": 0.4,
    "repetition_penalty": 1.04,
}

_SUCCESS_CODE_RE = re.compile(r"^R2000[0-9]$")
_POOL = ThreadPoolExecutor(max_workers=200)
_PRINT_LOCK = threading.Lock()


@dataclass
class CallResult:
    idx: int
    sent_at: float  # time.time()
    elapsed: float
    status_code: Optional[int]
    response_code: str = ""
    retry_after: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status_code == 200 and bool(_SUCCESS_CODE_RE.match(self.response_code))

    @property
    def label(self) -> str:
        if self.status_code is None:
            return "EXCEPTION"
        if self.ok:
            return "OK"
        return f"{self.status_code}/{self.response_code or '-'}"


def _fmt_ts(t: float) -> str:
    return datetime.fromtimestamp(t).strftime("%H:%M:%S.%f")[:-3]


def _log(msg: str = "") -> None:
    with _PRINT_LOCK:
        print(msg, flush=True)


def call(idx: int) -> CallResult:
    """Chat API 1회 호출. 429여도 재시도하지 않고 그대로 돌려준다."""
    url = f"{BASE_URL.rstrip('/')}/openapi/chat/v1/messages"
    headers = {
        "Content-Type": "application/json",
        "x-generative-ai-client": API_CLIENT,
        "x-openapi-token": API_TOKEN,
        "x-generative-ai-user-email": API_USER_EMAIL,
    }
    body = {
        "modelIds": MODEL_IDS,
        "contents": [CONTENT],
        "isStream": False,
        "llmConfig": dict(LLM_CONFIG),
        "systemPrompt": SYSTEM_PROMPT,
    }

    sent_at = time.time()
    start = time.perf_counter()
    try:
        r = requests.post(url, headers=headers, json=body, timeout=TIMEOUT_SECONDS)
    except requests.exceptions.RequestException as exc:
        return CallResult(idx, sent_at, time.perf_counter() - start, None, error=str(exc)[:200])
    elapsed = time.perf_counter() - start

    result = CallResult(
        idx, sent_at, elapsed, r.status_code, retry_after=r.headers.get("Retry-After", "")
    )
    if r.status_code != 200:
        result.error = r.text[:200]
        return result
    try:
        raw = r.json()
    except ValueError:
        raw = None
    if isinstance(raw, dict):
        result.response_code = str(raw.get("responseCode", ""))
    else:
        result.error = r.text[:200]
    return result


def fire(n: int, start_idx: int = 0) -> list[Future]:
    """n개를 동시에 발사한다(완료를 기다리지 않음)."""
    return [_POOL.submit(call, start_idx + i) for i in range(n)]


def gather(futures: list[Future]) -> list[CallResult]:
    return [f.result() for f in futures]


def count_ok(results: list[CallResult]) -> int:
    return sum(1 for r in results if r.ok)


def summarize(title: str, results: list[CallResult]) -> None:
    counts = Counter(r.label for r in results)
    detail = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    _log(f"  {title}: 총 {len(results)}개 => {detail}")
    failed = [r for r in results if not r.ok]
    if failed:
        sample = failed[0]
        _log(
            f"    실패 예시 #{sample.idx} [{sample.label}] retry-after={sample.retry_after or '-'} "
            f"body={sample.error!r}"
        )


def _sleep_until(target_perf: float) -> float:
    delay = target_perf - time.perf_counter()
    if delay > 0:
        time.sleep(delay)
    return time.perf_counter()


def _sleep_until_second(second: int) -> None:
    """로컬 시계 기준으로 다음에 오는 `:second`초까지 대기."""
    now = datetime.now()
    target = now.replace(second=second, microsecond=0)
    if target <= now:
        target += timedelta(minutes=1)
    _log(f"  {target.strftime('%H:%M:%S')}까지 대기 ({(target - now).total_seconds():.1f}초)")
    time.sleep((target - now).total_seconds())


# ---------------------------------------------------------------------------
# 시나리오
# ---------------------------------------------------------------------------
def scenario1() -> None:
    n = RPM_LIMIT + 1
    _log(f"\n[시나리오 1] 버스트 - {n}개 동시 요청")
    results = gather(fire(n))
    summarize("결과", results)
    _log(f"  => 기대: OK {RPM_LIMIT}개 / 실제: OK {count_ok(results)}개")


def scenario2() -> None:
    interval = 60.0 / RPM_LIMIT
    total = int(SCENARIO2_DURATION_SECONDS / interval)
    _log(f"\n[시나리오 2] 균등 분산 - {interval:.2f}초 간격으로 {total}개")

    def on_done(f: Future) -> None:
        r = f.result()
        _log(f"  #{r.idx:3d} {_fmt_ts(r.sent_at)} {r.label:12s} {r.elapsed:.2f}s")

    t0 = time.perf_counter()
    futures = []
    for i in range(total):
        # 응답을 기다리지 않고 정해진 시각에 발사해야 간격이 응답 지연에 밀리지 않는다.
        _sleep_until(t0 + i * interval)
        fut = _POOL.submit(call, i)
        fut.add_done_callback(on_done)
        futures.append(fut)
    results = gather(futures)
    summarize("결과", results)
    _log(f"  => 기대: 전부 OK ({total}개) / 실제: OK {count_ok(results)}개")
    _log("    (한도에 딱 맞춘 속도라 네트워크 지터로 1~2개 429가 날 수는 있다)")


def scenario3() -> None:
    _log(
        f"\n[시나리오 3] 회복 확인 - {RPM_LIMIT + 1}개 버스트 후 "
        f"{SCENARIO3_WAITS}초 뒤 각각 {SCENARIO3_PROBE_SIZE}개"
    )
    for wait in SCENARIO3_WAITS:
        _log(f"\n  -- 대기 {wait}초 --")
        burst_start = time.time()
        t0 = time.perf_counter()
        burst = fire(RPM_LIMIT + 1)
        # 버스트 응답을 기다리지 않고 발사 시점 기준으로 정확히 wait초 뒤에 쏜다.
        actual_wait = _sleep_until(t0 + wait) - t0
        probe_start = time.time()
        probe = fire(SCENARIO3_PROBE_SIZE, start_idx=1000)

        burst_res = gather(burst)
        probe_res = gather(probe)
        summarize("소진용 버스트", burst_res)
        summarize(f"{actual_wait:.1f}초 뒤 프로브", probe_res)

        minute_crossed = (
            datetime.fromtimestamp(burst_start).minute != datetime.fromtimestamp(probe_start).minute
        )
        expected_bucket = min(SCENARIO3_PROBE_SIZE, int(actual_wait * RPM_LIMIT / 60))
        _log(
            f"  => 프로브 OK {count_ok(probe_res)}/{SCENARIO3_PROBE_SIZE} | "
            f"token bucket이면 ~{expected_bucket}개, "
            f"fixed window면 {'전부' if minute_crossed else '0개'}(분 경계 {'넘음' if minute_crossed else '안 넘음'}), "
            f"sliding window면 {'전부' if actual_wait >= 60 else '0개'}"
        )


def scenario4() -> None:
    gap = (60 - SCENARIO4_FIRST_SECOND) + SCENARIO4_SECOND_SECOND
    _log(
        f"\n[시나리오 4] 경계 테스트 - :{SCENARIO4_FIRST_SECOND:02d}에 {RPM_LIMIT}개, "
        f"다음 분 :{SCENARIO4_SECOND_SECOND:02d}에 {RPM_LIMIT}개 (간격 {gap}초)"
    )
    _sleep_until_second(SCENARIO4_FIRST_SECOND)
    first = fire(RPM_LIMIT)
    _sleep_until_second(SCENARIO4_SECOND_SECOND)
    second = fire(RPM_LIMIT, start_idx=1000)

    first_res = gather(first)
    second_res = gather(second)
    summarize("첫 번째 웨이브", first_res)
    summarize("두 번째 웨이브", second_res)
    _log(
        f"  => 두 번째 OK {count_ok(second_res)}/{RPM_LIMIT} | "
        f"fixed window면 ~{RPM_LIMIT}개, token bucket이면 ~{gap * RPM_LIMIT // 60}개, "
        f"sliding window면 0개"
    )


SCENARIOS = {"1": scenario1, "2": scenario2, "3": scenario3, "4": scenario4}


def main() -> int:
    parser = argparse.ArgumentParser(description="Chat API RPM 제한 프로브")
    parser.add_argument("scenario", choices=[*SCENARIOS, "all"], help="실행할 시나리오 번호 또는 all")
    args = parser.parse_args()

    missing = [
        name
        for name, value in [
            ("BASE_URL", BASE_URL),
            ("MODEL_IDS", any(MODEL_IDS)),
            ("API_CLIENT", API_CLIENT),
            ("API_TOKEN", API_TOKEN),
            ("API_USER_EMAIL", API_USER_EMAIL),
        ]
        if not value
    ]
    if missing:
        print(f"파일 상단 상수를 먼저 채우세요: {', '.join(missing)}", file=sys.stderr)
        return 1

    keys = list(SCENARIOS) if args.scenario == "all" else [args.scenario]
    _log(f"RPM_LIMIT={RPM_LIMIT}, 시작 {datetime.now().strftime('%H:%M:%S')}")
    for i, key in enumerate(keys):
        if i > 0:
            _log(f"\n(다음 시나리오 전 {COOLDOWN_SECONDS}초 대기)")
            time.sleep(COOLDOWN_SECONDS)
        SCENARIOS[key]()
    _POOL.shutdown()
    return 0


if __name__ == "__main__":
    sys.exit(main())
