"""답변 생성: 단기 기억 + 장기 기억 + (필요 시) 함수 호출 도구 → Gemini."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from google import genai
from google.genai import types

from .config import Settings
from .gemini_resilience import RateLimiter, call_with_retry
from .memory import MemoryContext
from .persona import DEFAULT_PERSONA
from .backends import Backend, make_backend
from .tools import ToolContext, run_tool, schemas
from .usage import tracker

log = logging.getLogger(__name__)

# "잠시만요, 찾아볼게요" 처럼 나중을 약속하고 끝내는 답변 감지 (봇은 한 번 답하면 후속 메시지를 못 보냄)
DEFERRING_TOOLS = {"start_background_task", "schedule_task", "set_reminder"}  # 실제로 나중 처리가 예약된 경우
PROMISE_RE = re.compile(
    r"(잠시만|잠깐만|기다려\s*주|기다려줘|"
    # '살펴볼게', '찾아볼게요', '알아봐 줄게', '확인해 올게', '검색해 보고 올게' …
    r"(살펴|찾아|알아|검색해|확인해|조사해|읽어|들여다|체크해|훑어|뒤져)\s*(보고\s*)?(볼|봐\s*줄|봐\s*드릴|올|와\s*줄)\s*(게|께|테니)|"
    r"(찾아|알아|검색해|확인해|조사해)\s*(볼|보고|올)|"
    # '정리해서 보여드릴게', '가져다 줄게', '곧 알려줄게' …
    r"(정리해|준비해|모아|찾아|가져)\s*(서|다)?\s*(보여|알려|드릴|줄|전해)|"
    r"(곧|금방|바로|이따)\s*(보여|알려|정리|가져|찾아|전해|살펴))"
)
PROMISE_TAIL = 160  # 답변 끝부분만 본다 ("몇 가지 전해줄게.\n• …" 처럼 뒤에 내용이 있으면 약속이 아님)
# "링크를 공유해 주면 확인해 줄게" 처럼 사용자의 행동을 조건으로 건 말은 약속이 아니다 (사용자 답을 기다려야 함)
CONDITIONAL_RE = re.compile(r"(다면|으면|주면|있으면|줄래\s*\?|줄\s*수\s*있어\s*\?|있을까\s*\?)")


def is_unfulfilled_promise(text: str, used_tools: list[str] | None = None) -> bool:
    """'살펴볼게' 처럼 할 일을 말만 하고 끝난 답변인지. 실제로 예약 도구를 썼으면 약속이 아니다."""
    if not text or any(n in DEFERRING_TOOLS for n in (used_tools or [])):
        return False
    tail = text.strip()[-PROMISE_TAIL:]
    if not PROMISE_RE.search(tail):
        return False
    # 마지막 두 문장 안에 조건·되묻기가 있으면 사용자 답을 기다리는 것
    last = " ".join(re.split(r"(?<=[.!?~])\s+", tail)[-2:])
    return not CONDITIONAL_RE.search(last)
NUDGE = (
    "[시스템] 방금 답변은 '잠시만요/찾아볼게요/정리해서 보여드릴게요' 같은 약속으로 끝났다. "
    "너는 이 답변 이후에 메시지를 보낼 수 없다. 정보가 더 필요하면 지금 도구를 호출하고, "
    "아니면 지금 가진 정보로 요청된 내용을 이 답변 안에서 끝까지 완성하라. 약속하는 문장은 쓰지 마라."
)

TOOL_GUIDE = """[도구 사용]
- 필요할 때만 함수를 호출하고, 결과를 바탕으로 자연스럽게 답한다. 도구 이름이나 JSON 을 그대로 보여 주지 마라.
- 한 번의 검색으로 부족하면 검색어를 바꿔 여러 번 호출해도 된다. 정리·예문·비교처럼 자세한 자료가 필요하면 web_search 의 detail="detailed".
- 숫자 계산은 암산하지 말고 calculate. 날씨는 get_weather(영문 도시명). 환율은 convert_currency.
- 뉴스·시세·경기 결과·영업시간처럼 최신 정보가 필요하거나 확실하지 않은 사실은 web_search 로 확인한다.
- "~분 뒤/~시에 알려줘" 는 set_reminder. 고르기·주사위·제비뽑기는 random_pick. D-day·요일은 date_calc.
- 검색 결과를 쓸 때는 끝에 (출처: 사이트명) 처럼 짧게 밝힌다.
- 찾아 달라·추천해 달라·비교해 달라는 요청은 검색 한 번의 상단 결과만 옮기지 마라. 키워드·관점을 바꿔
  2~3번 검색해 후보를 넓히고, 유망한 후보는 원문(web_search 결과의 url 을 fetch_url, 저장소는 github_repo)으로
  요청 조건에 맞는지 확인한 뒤, 고른 이유(인기·최근 활동·기능 차이·단점)와 함께 여러 후보를 제시한다.
- GitHub 저장소·오픈소스·라이브러리 찾기는 github_search(영어 키워드, 필요하면 sort=stars/updated, language:/topic:)
  를 먼저 쓰고, 상위 후보 2~3개는 github_repo 로 README 를 읽어 실제로 맞는지 확인한다.
  오래 방치(마지막 커밋이 수년 전)·archived 저장소는 그렇다고 밝힌다.
- 검색·페이지 읽기를 여러 번 해야 하는 깊은 조사나 "조사해서 나중에 알려줘"는 start_background_task 로 맡기고,
  "작업 #id 로 시작했다, 끝나면 여기에 올리겠다"고 짧게 답한다. 이 경우만 나중에 결과가 자동으로 올라간다.
- "매일/매주/특정 시각에 ~해줘"(그때 조사·요약이 필요한 일)는 schedule_task. 단순 알림 문구는 set_reminder."""


@dataclass
class ShortLine:
    speaker: str
    text: str
    is_bot: bool = False


class ChatResponder:
    def __init__(self, settings: Settings, limiter: RateLimiter) -> None:
        self.s = settings
        self.limiter = limiter
        # 채팅·백그라운드 작업용 모델 (CHAT_PROVIDER=gemini|openai)
        self.backend = make_backend(settings, limiter)
        # 웹 검색 도구용 클라이언트 (SEARCH_PROVIDER)
        self.client = genai.Client(api_key=settings.gemini_api_key or "missing-api-key")
        self.openai_client = None
        if settings.search_provider == "openai" or settings.chat_provider == "openai":
            from openai import AsyncOpenAI

            self.openai_client = AsyncOpenAI(api_key=settings.openai_api_key or "not-needed",
                                             base_url=settings.openai_base_url or None)
        self.http = httpx.AsyncClient(timeout=12.0, headers={"User-Agent": "discord-memory-bot/1.0"})
        self._sem = asyncio.Semaphore(max(1, settings.max_concurrent_chats))
        self._tz = ZoneInfo("Asia/Seoul")

    async def aclose(self) -> None:
        await self.http.aclose()
        await self.backend.aclose()
        if self.openai_client is not None:
            await self.openai_client.close()

    def tool_context(self, **kwargs: Any) -> ToolContext:
        """메시지별 도구 컨텍스트 (공용 서비스 + 채널/사용자 정보)."""
        return ToolContext(settings=self.s, genai_client=self.client, limiter=self.limiter,
                           http=self.http, openai_client=self.openai_client, **kwargs)

    # ------------------------------------------------------------------ 프롬프트 (캐시 친화적 배치)
    # Gemini 는 요청의 "앞부분"이 이전 요청과 똑같으면 자동 캐시(약 90% 할인)한다.
    # 그래서 매번 같은 것(도구 정의 → 페르소나·규칙·도구 안내)은 시스템 프롬프트에,
    # 매번 바뀌는 것(현재 시각, 장소, 장기 기억, 최근 대화)은 모두 뒤쪽 사용자 메시지에 둔다.
    def build_system_prompt(self, *, bot_name: str, persona: str | None = None, with_tools: bool = False,
                            place: str | None = None, memory: MemoryContext | None = None) -> str:
        """정적 부분만 (place·memory 인자는 호환용으로 받기만 하고 쓰지 않는다)."""
        parts = [
            f"너는 디스코드에서 활동하는 AI '{bot_name}'이다.",
            "",
            "[페르소나 — 말투와 성격은 이것을 따른다]",
            persona or DEFAULT_PERSONA,
            "",
            "규칙:",
            "- 사용자 메시지 맨 앞의 [상황]에 현재 시각과 장소가, [장기 기억]·[개인 기억]에 과거 대화에서 추출한 사실이 있다. "
            "지금 대화와 관련 있을 때만 자연스럽게 활용하라.",
            "- '데이터베이스에 따르면', '기억 목록에 의하면' 같은 기계적인 표현은 쓰지 마라.",
            "- 기억과 현재 대화가 충돌하면 현재 대화를 우선하고, '과거 사실'로 표시된 것은 지금은 유효하지 않을 수 있다.",
            "- [개인 기억]은 지금 말하는 사람 전용 기억 공간에서 서버·DM을 통틀어 가져온 것이다. 그 안의 중심 인물은 "
            "디스코드 이름과 달라도(실명·별명) 지금 말하는 사람 본인이다. 다른 사람도 보는 서버에서는 "
            "건강·연애·주소·금전 같은 민감한 개인 기억을 먼저 꺼내지 마라.",
            "- '나에 대해 뭐 기억해?', '또 다른 기억 없어?' 같은 질문에는 [개인 기억]에 있는 것을 빠짐없이 골고루 "
            "알려 줘라 (위의 민감한 것만 빼고). 기억이 있는데 '없다'고 하지 마라.",
            "- 모르는 것은 지어내지 말고 솔직하게 물어봐라.",
            "- 너는 메시지당 답장을 한 번만 보낼 수 있다. '잠시만요', '찾아볼게요', '정리해서 보여드릴게요'처럼 "
            "나중을 약속하는 말로 끝내지 말고, 필요한 도구는 지금 호출해서 이 답변 안에서 완성하라.",
            "- 일상 대화는 1~4문장으로 짧게. 단, 정리·목록·예문·비교·자세한 설명을 요청받으면 요청한 분량을 "
            "끝까지 채워서 답하라 (긴 답변은 자동으로 나눠 전송된다). 디스코드 마크다운(굵게, 목록, 제목)을 써도 된다. "
            "단, 디스코드는 표(| 칸 |)를 지원하지 않으므로 표 대신 목록으로 정리하라.",
        ]
        if with_tools:
            parts += ["", TOOL_GUIDE]
        return "\n".join(parts)

    def build_user_content(self, history: list[ShortLine], current: ShortLine, *,
                           memory: MemoryContext | None = None, place: str | None = None) -> str:
        """매번 바뀌는 부분: 상황(시각·장소) → 기억 → 최근 대화 → 지금 메시지."""
        now = datetime.now(self._tz).strftime("%Y-%m-%d (%a) %H:%M KST")
        memory = memory or MemoryContext()
        lines = ["[상황]", f"- 현재 시각: {now}"]
        if place:
            lines.append(f"- 장소: {place}")
        if memory.facts or memory.entities:
            lines += ["", "[장기 기억 — 이 공간에서 기억하는 관련 사실]", *(f"- {f}" for f in memory.facts)]
            lines += [f"- {e}" for e in memory.entities]
        if memory.personal_facts or memory.personal_entities:
            alias = (f" · 기억 속 이름: {', '.join(memory.aliases)} (같은 사람)" if memory.aliases else "")
            lines += ["", f"[개인 기억 — 지금 말하는 사람({current.speaker}) 본인에 대해{alias}]",
                      *(f"- {f}" for f in memory.personal_facts)]
            lines += [f"- {e}" for e in memory.personal_entities]
        if memory.is_empty():
            lines += ["", "[장기 기억] (이 질문과 관련된 기억 없음)"]
        lines.append("")
        if history:
            lines.append("[최근 대화]")
            lines += [f"{h.speaker}{' (너)' if h.is_bot else ''}: {h.text}" for h in history]
            lines.append("")
        lines.append("[방금 받은 메시지 — 여기에 답하라]")
        lines.append(f"{current.speaker}: {current.text}")
        return "\n".join(lines)

    async def reply(
        self,
        *,
        bot_name: str,
        place: str,
        history: list[ShortLine],
        current: ShortLine,
        memory: MemoryContext,
        persona: str | None = None,
        tool_ctx: ToolContext | None = None,
        backend: Backend | None = None,
    ) -> str:
        """backend: 말하는 유저가 /model 로 고른 모델. 없으면 기본 모델."""
        tools = schemas(tool_ctx) if tool_ctx is not None else []
        system_prompt = self.build_system_prompt(bot_name=bot_name, persona=persona, with_tools=bool(tools))
        user_text = self.build_user_content(history, current, memory=memory, place=place)
        be = backend or self.backend
        conv = be.start(system_prompt, user_text)

        async with self._sem:
            step = None
            max_steps = max(0, self.s.chat_max_tool_steps) if tools else 0
            nudged = False
            n = 0
            while True:
                last = n >= max_steps
                step = await be.step(conv, tools, allow_tools=not last,
                                     max_tokens=self.s.chat_max_output_tokens, category="chat")
                if not step.calls:
                    deferred = tool_ctx is not None and any(x in DEFERRING_TOOLS for x in tool_ctx.used)
                    # 약속만 하고 끝난 답변이면 한 번 더 기회를 준다
                    if not nudged and not deferred and step.text and PROMISE_RE.search(step.text[-PROMISE_TAIL:]):
                        log.info("약속형 답변 감지 → 완성 요청: %s", step.text[-120:].replace("\n", " "))
                        nudged = True
                        be.add_model_turn(conv, step)
                        be.add_user(conv, NUDGE)
                        n += 1
                        continue
                    break
                if last:
                    break
                n += 1
                be.add_model_turn(conv, step)
                results = await asyncio.gather(*(run_tool(c.name, c.args, tool_ctx) for c in step.calls))
                be.add_tool_results(conv, list(zip(step.calls, results)))

        text = step.text if step is not None else ""
        return text or "음... 지금은 뭐라고 답해야 할지 모르겠어요. 다시 한 번 말해 주실래요?"
