"""장기 기억 서비스: Graphiti(FalkorDB + Gemini) 래퍼.

설계 포인트
- FalkorDB 에서 Graphiti 의 group_id 는 "그래프 이름" 이 된다. 즉 서버(guild)/DM 마다
  물리적으로 분리된 그래프가 생겨 기억이 절대 섞이지 않는다.
- group_id 마다 Graphiti 인스턴스를 하나씩 캐시한다. (driver._database == group_id 이면
  Graphiti 가 호출마다 드라이버를 복제하고 인덱스 생성 쿼리를 날리는 낭비를 피할 수 있다.)
- LLM / 임베더 / 리랭커는 모두 Gemini 로 교체 (OpenAI 기본값 사용 안 함).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

from google import genai
from google.genai import types
from graphiti_core import Graphiti
from graphiti_core.driver.falkordb_driver import FalkorDriver
from graphiti_core.embedder.gemini import GeminiEmbedderConfig
from graphiti_core.llm_client.config import LLMConfig
from graphiti_core.nodes import EpisodeType
from graphiti_core.search.search_config import (
    EdgeReranker,
    EdgeSearchConfig,
    EdgeSearchMethod,
    NodeReranker,
    NodeSearchConfig,
    NodeSearchMethod,
    SearchConfig,
)

from .config import Settings
from .gemini_resilience import (
    RateLimiter,
    ResilientGeminiClient,
    ResilientGeminiEmbedder,
    ResilientGeminiReranker,
)

log = logging.getLogger(__name__)

# Redis(FalkorDB) 에 함께 저장하는 봇 메타데이터 키 — 관리 웹이 읽는다.
SPACES_KEY = "memorybot:spaces"
EVENTS_KEY = "memorybot:events"
STATUS_KEY = "memorybot:status"
MAX_EVENTS = 300

_GROUP_RE = re.compile(r"^[a-zA-Z0-9_-]+$")

# 주의: 예전엔 "봇의 일반 설명은 추출하지 마라"였는데, 질문→답변 위주의 서버 대화에서
# 사실(관계)이 거의 다 버려져 엔티티만 쌓였다 (에피소드 24개 중 17개가 관계 0개).
# → 고유명사도 엔티티로 뽑고, 답으로 오간 정보도 대상 사이의 관계로 남기도록 바꿈.
EXTRACTION_HINT = (
    "이 에피소드는 디스코드에서 사람들과 AI 봇이 나눈 대화 기록이다. "
    "대화에 나온 사람뿐 아니라 장소·역·노선·작품·캐릭터·제품·회사·사건 같은 고유명사도 엔티티로 추출하고, "
    "다음 사실들을 관계로 연결하라. "
    "1) 사람에 대한 사실: 취향, 계획, 일정, 경험, 소유물, 사람 사이 관계, 그리고 그 사람이 관심을 보이거나 "
    "질문한 주제 (예: '건우는 기말고사가 12월 14일에 시작한다', 'ZeroIvy는 기누가와 카스미의 말투에 관심이 있다'). "
    "2) 대화에서 답으로 오간 구체적인 정보를 대상들 사이의 관계로 (예: '후쿠토신선은 도부 도조선과 직통 운행한다'). "
    "'AI가 설명했다' 형태가 아니라 대상 사이의 사실로 써라. "
    "인사말·맞장구·감탄·'잠시만요' 같은 형식적인 말은 추출하지 마라. 관계로 연결되지 않는 엔티티는 만들지 마라. "
    "엔티티 이름과 사실은 대화에 쓰인 언어(주로 한국어) 그대로 유지하라."
)


class MemoryUnavailable(RuntimeError):
    """FalkorDB 미연결 — 재시도하지 않고 바로 파일에 보관할 대상."""


def group_id_for(guild_id: int | None, user_id: int) -> str:
    """서버는 guild-<id>. DM 은 그 사람의 개인 기억 공간(user-<id>)을 그대로 쓴다."""
    return f"guild-{guild_id}" if guild_id is not None else user_group_id(user_id)


def user_group_id(user_id: int) -> str:
    """유저별 기억 공간: 서버·DM 어디서 말했든 그 사람에 대한 기억이 모인다."""
    return f"user-{user_id}"


def legacy_dm_group_id(user_id: int) -> str:
    """예전 버전의 DM 기억 공간 (삭제하지 않고 검색에만 계속 사용)."""
    return f"dm-{user_id}"


def user_extraction_hint(name: str) -> str:
    return (
        f"이 에피소드는 사용자 '{name}'와 AI 봇의 대화로, '{name}' 개인의 기억 공간에 저장된다. "
        f"'{name}'을(를) 중심 엔티티로 두고 다음을 관계로 연결하라. "
        f"1) '{name}' 본인에 대한 사실: 취향, 계획, 일정, 경험, 소유물, 성격, 사람 사이 관계. "
        f"2) '{name}'이(가) 관심을 보이거나 질문한 주제 (예: '{name}은(는) RTX 5080 그래픽카드 쿨링 성능에 관심이 있다'). "
        f"3) '{name}'의 계획·관심과 직접 이어지는 구체적인 정보 (예: '{name}이(가) 갈 기누가와온센은 아사쿠사역에서 도부 특급으로 갈 수 있다'). "
        "장소·작품·제품·캐릭터 같은 고유명사도 엔티티로 추출하되, 관계로 연결되지 않는 엔티티는 만들지 마라. "
        "인사말·맞장구·형식적인 말은 추출하지 마라. 이름과 사실은 대화 언어 그대로 유지하라."
    )


def task_extraction_hint(name: str, personal: bool) -> str:
    """작업 결과 에피소드: '누가 무엇을 조사시켰는지' + 결과의 핵심 사실을 남긴다."""
    center = (f"'{name}' 개인의 기억 공간에 저장된다. '{name}'을(를) 중심 엔티티로 두고, " if personal
              else "서버 기억 공간에 저장된다. ")
    return (
        f"이 에피소드는 사용자 '{name}'이(가) AI 봇에게 맡긴 조사 작업(백그라운드·예약 작업)과 그 결과 보고서이며, {center}"
        f"1) '{name}'이(가) 무엇을 조사해 달라고 요청했는지 (예: '{name}은(는) 2026년 개봉 애니 영화 조사를 맡겼다'), "
        "2) 결과 보고서에 나온 핵심 정보(이름·날짜·수치·결론)를 대상들 사이의 관계로 추출하라. "
        "'봇이 조사했다' 형태가 아니라 대상 사이의 사실로 쓰고, 세부 목록은 중요한 것 위주로 골라라. "
        "이름과 사실은 보고서 언어(주로 한국어) 그대로 유지하라."
    )


@dataclass
class Episode:
    group_id: str
    name: str
    body: str
    source_description: str
    reference_time: datetime
    message_count: int
    attempts: int = 0
    extraction_hint: str | None = None

    def to_json(self) -> str:
        data = asdict(self)
        data["reference_time"] = self.reference_time.isoformat()
        return json.dumps(data, ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "Episode":
        data = json.loads(raw)
        data["reference_time"] = datetime.fromisoformat(data["reference_time"])
        return cls(**data)


@dataclass
class MemoryContext:
    facts: list[str] = field(default_factory=list)
    entities: list[str] = field(default_factory=list)
    personal_facts: list[str] = field(default_factory=list)      # 말하는 사람의 개인 기억
    personal_entities: list[str] = field(default_factory=list)
    # 개인 기억 속에서 말하는 사람을 부르는 다른 이름 (예: 디스코드 이름은 fasdads_, 기억 속 이름은 배건우)
    aliases: list[str] = field(default_factory=list)

    def is_empty(self) -> bool:
        return not (self.facts or self.entities or self.personal_facts or self.personal_entities)

    def merge_personal(self, other: "MemoryContext") -> "MemoryContext":
        """other(유저 기억)를 개인 기억 칸으로 합친다. 서버 기억과 겹치는 문장은 뺀다."""
        seen = set(self.facts)
        self.personal_facts += [f for f in other.facts if f not in seen and f not in self.personal_facts]
        seen_e = set(self.entities)
        self.personal_entities += [e for e in other.entities if e not in seen_e and e not in self.personal_entities]
        self.aliases += [a for a in other.aliases if a not in self.aliases]
        return self


# "나에 대해 뭐 기억해?", "또 다른 기억 없어?", "나 누군지 알아?" 처럼 기억 자체를 묻는 말
MEMORY_QUESTION_RE = re.compile(
    r"(기억|나에\s*대해|나에\s*관해|내\s*정보|나\s*누군|내가\s*누군|날\s*알|나를\s*알|"
    r"(뭘|뭐|무엇을|어디까지)\s*알|아는\s*거|remember)", re.I)


def is_memory_question(text: str) -> bool:
    return bool(MEMORY_QUESTION_RE.search(text or ""))


def _fact_line(fact: str, valid_at: Any = None, invalid_at: Any = None, expired_at: Any = None) -> str:
    fact = (fact or "").strip()
    since = _fmt_date(valid_at)
    until = _fmt_date(invalid_at) or _fmt_date(expired_at)
    if until:
        return fact + f" (과거 사실, {since or '?'} ~ {until})"
    if since:
        return fact + f" (since {since})"
    return fact


def _cell(v: Any) -> Any:
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else v


def _fmt_date(value: Any) -> str | None:
    if not value:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError:
            return value[:10]
    return value.strftime("%Y-%m-%d")


class MemoryService:
    def __init__(self, settings: Settings, limiter: RateLimiter) -> None:
        self.s = settings
        self.limiter = limiter
        self._base_driver: FalkorDriver | None = None
        self._graphs: dict[str, Graphiti] = {}
        self._graph_lock = asyncio.Lock()
        self._existing_graphs: set[str] = set()
        self._alias_cache: dict[str, tuple[float, list[str]]] = {}

        # 관리 웹은 키 없이도 조회는 가능하도록 placeholder 로 생성 (검색/수정 호출 시에만 실패)
        genai_client = genai.Client(api_key=settings.gemini_api_key or "missing-api-key")
        retries = settings.gemini_max_retries
        thinking = (
            types.ThinkingConfig(thinking_level=settings.graph_thinking_level)
            if settings.graph_thinking_level
            else None
        )
        # ---- 기본값 오버라이드: LLM / 임베딩 / 리랭커 전부 Gemini ----
        self.llm_client = ResilientGeminiClient(
            config=LLMConfig(
                api_key=settings.gemini_api_key,
                model=settings.llm_model,
                small_model=settings.llm_small_model,
                temperature=0.0,
            ),
            client=genai_client,
            thinking_config=thinking,
            limiter=limiter,
            max_retries=retries,
        )
        self.embedder = ResilientGeminiEmbedder(
            config=GeminiEmbedderConfig(
                api_key=settings.gemini_api_key,
                embedding_model=settings.embedding_model,
            ),
            client=genai_client,
            # graphiti 는 gemini-embedding-001 을 1건씩 호출하도록 하드코딩돼 있으나
            # 실제로는 배치를 지원하므로 요청 수(=RPM 소모)를 크게 줄일 수 있다.
            batch_size=settings.embedding_batch_size,
            limiter=limiter,
            max_retries=retries,
        )
        self.reranker = ResilientGeminiReranker(
            config=LLMConfig(api_key=settings.gemini_api_key, model=settings.reranker_model),
            client=genai_client,
            limiter=limiter,
            max_retries=retries,
        )
        if settings.memory_provider == "openai":
            self._use_openai(settings)

    def _use_openai(self, s: Settings) -> None:
        """MEMORY_PROVIDER=openai: Graphiti 의 OpenAI 클라이언트로 교체.
        OPENAI_BASE_URL 이 있으면 호환 서버(Ollama·LM Studio 등)용 범용 클라이언트를 쓴다.
        주의: 임베딩 모델이 바뀌면 기존 기억의 벡터와 비교가 안 되므로 새 기억 공간에서 쓰는 것을 권장."""
        from graphiti_core.cross_encoder.openai_reranker_client import OpenAIRerankerClient
        from graphiti_core.embedder.openai import OpenAIEmbedder, OpenAIEmbedderConfig
        from graphiti_core.llm_client.openai_client import OpenAIClient
        from graphiti_core.llm_client.openai_generic_client import OpenAIGenericClient

        key = s.openai_api_key or "not-needed"
        cfg = LLMConfig(api_key=key, model=s.openai_model, small_model=s.openai_small_model,
                        base_url=s.openai_base_url, temperature=0.0)
        if s.openai_base_url:
            self.llm_client = OpenAIGenericClient(config=cfg)
        else:
            self.llm_client = OpenAIClient(config=cfg, reasoning=s.openai_reasoning or "low")
        self.embedder = OpenAIEmbedder(config=OpenAIEmbedderConfig(
            api_key=key, embedding_model=s.openai_embedding_model, base_url=s.openai_base_url))
        self.reranker = OpenAIRerankerClient(config=LLMConfig(api_key=key, model=s.openai_small_model,
                                                              base_url=s.openai_base_url))
        log.info("기억 엔진: OpenAI (%s / 임베딩 %s%s)", s.openai_model, s.openai_embedding_model,
                 f" @ {s.openai_base_url}" if s.openai_base_url else "")

    # ------------------------------------------------------------------ lifecycle
    @property
    def available(self) -> bool:
        return self._base_driver is not None

    async def _connect_once(self) -> bool:
        # FalkorDB 클라이언트는 생성자에서 "동기식"으로 접속(클러스터 여부 확인)한다.
        try:
            driver = await asyncio.to_thread(
                FalkorDriver,
                host=self.s.falkordb_host,
                port=self.s.falkordb_port,
                username=self.s.falkordb_username,
                password=self.s.falkordb_password,
            )
            await driver.client.connection.ping()
        except Exception as exc:  # noqa: BLE001
            log.debug("FalkorDB 연결 실패: %s", exc)
            return False
        self._base_driver = driver
        await self.refresh_graph_list()
        log.info("FalkorDB 연결 완료 %s:%s — 기존 기억 공간 %d개",
                 self.s.falkordb_host, self.s.falkordb_port, len(self._existing_graphs))
        return True

    async def start(self, *, required: bool = False) -> bool:
        """FalkorDB 가 늦게 뜨는 경우를 대비해 FALKORDB_WAIT_SECONDS 동안 재시도.
        실패하면 required=False 일 때 장기 기억 없이(단기 기억만) 계속 동작한다."""
        attempts = max(1, int(self.s.falkordb_wait_seconds // 2))
        for attempt in range(1, attempts + 1):
            if await self._connect_once():
                return True
            if attempt < attempts:
                log.info("FalkorDB(%s:%s) 연결 대기 중... %d/%d", self.s.falkordb_host,
                         self.s.falkordb_port, attempt, attempts)
                await asyncio.sleep(2)
        if required:
            raise ConnectionError(f"FalkorDB {self.s.falkordb_host}:{self.s.falkordb_port} 에 연결할 수 없습니다")
        log.warning("⚠️ FalkorDB 에 연결할 수 없어 장기 기억 없이(단기 기억만) 동작합니다. "
                    "저장할 대화는 파일에 보관했다가 DB 가 연결되면 자동으로 반영합니다.")
        return False

    async def try_reconnect(self) -> bool:
        if self.available:
            return True
        return await self._connect_once()

    async def close(self) -> None:
        if self._base_driver is not None:
            await self._base_driver.close()

    @property
    def redis(self):
        assert self._base_driver is not None, "MemoryService.start() 를 먼저 호출해야 합니다"
        return self._base_driver.client.connection

    async def refresh_graph_list(self) -> None:
        try:
            names = await self._base_driver.client.list_graphs()  # type: ignore[union-attr]
            self._existing_graphs = {n.decode() if isinstance(n, bytes) else str(n) for n in names}
        except Exception as exc:  # noqa: BLE001
            log.warning("그래프 목록 조회 실패: %s", exc)

    async def prune_cache(self) -> None:
        """관리 웹에서 삭제된 그래프의 캐시를 버린다 (다시 쓰일 때 인덱스부터 재생성)."""
        if not self.available:
            return
        await self.refresh_graph_list()
        for gid in [g for g in self._graphs if g not in self._existing_graphs]:
            self._graphs.pop(gid, None)
            log.info("[%s] 그래프가 삭제되어 캐시를 비웠습니다.", gid)

    async def delete_group(self, group_id: str) -> bool:
        """기억 공간(그래프) 하나를 통째로 삭제. 없으면 False."""
        if not self.available or not _GROUP_RE.match(group_id):
            return False
        await self.refresh_graph_list()
        if group_id not in self._existing_graphs:
            return False
        await self._base_driver.client.select_graph(group_id).delete()  # type: ignore[union-attr]
        await self.redis.hdel(SPACES_KEY, group_id)
        self.forget_group(group_id)
        log.info("[%s] 기억 공간 삭제", group_id)
        return True

    def forget_group(self, group_id: str) -> None:
        self._graphs.pop(group_id, None)
        self._existing_graphs.discard(group_id)

    async def for_group(self, group_id: str) -> Graphiti:
        """group_id 전용 Graphiti 인스턴스 (드라이버의 기본 DB = group_id)."""
        if not _GROUP_RE.match(group_id):
            raise ValueError(f"잘못된 group_id: {group_id!r}")
        g = self._graphs.get(group_id)
        if g is not None:
            return g
        async with self._graph_lock:
            g = self._graphs.get(group_id)
            if g is None:
                assert self._base_driver is not None
                driver = self._base_driver.clone(database=group_id)
                g = Graphiti(
                    graph_driver=driver,
                    llm_client=self.llm_client,
                    embedder=self.embedder,
                    cross_encoder=self.reranker,
                    max_coroutines=self.s.graphiti_max_coroutines,
                )
                # FalkorDriver 생성자가 이미 인덱스 생성 태스크를 예약해 두므로 그것을 기다린다.
                try:
                    init_task = getattr(driver, "_init_task", None)
                    if init_task is not None:
                        await init_task
                    else:
                        await g.build_indices_and_constraints()
                except Exception as exc:  # noqa: BLE001
                    log.warning("[%s] 인덱스 생성 경고: %s", group_id, exc)
                self._graphs[group_id] = g
        return g

    # ------------------------------------------------------------------ read
    async def search(self, group_id: str, query: str) -> MemoryContext:
        """질문과 관련된 장기 기억(사실 + 엔티티 요약)을 가져온다. 실패해도 빈 결과로 진행."""
        ctx = MemoryContext()
        query = query.strip()
        # 아직 저장된 기억이 없는 공간이면 임베딩 호출 자체를 생략 (토큰/RPM 절약)
        if not query or group_id not in self._existing_graphs:
            return ctx
        config = SearchConfig(
            edge_config=EdgeSearchConfig(
                search_methods=[EdgeSearchMethod.bm25, EdgeSearchMethod.cosine_similarity],
                reranker=EdgeReranker.rrf,  # LLM 리랭킹 없이 RRF → 추가 토큰 0
            ),
            node_config=NodeSearchConfig(
                search_methods=[NodeSearchMethod.bm25, NodeSearchMethod.cosine_similarity],
                reranker=NodeReranker.rrf,
            ),
            limit=max(self.s.memory_search_limit, self.s.memory_node_limit),
        )
        started = time.perf_counter()
        try:
            g = await self.for_group(group_id)
            results = await g.search_(query[:500], config=config, group_ids=[group_id])
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] 장기 기억 검색 실패(무시하고 진행): %s", group_id, exc)
            return ctx

        for edge in results.edges[: self.s.memory_search_limit]:
            if not (edge.fact or "").strip():
                continue
            ctx.facts.append(_fact_line(edge.fact, edge.valid_at, edge.invalid_at, edge.expired_at))
        for node in results.nodes[: self.s.memory_node_limit]:
            summary = (node.summary or "").strip()
            if summary:
                ctx.entities.append(f"{node.name}: {summary[:300]}")
        log.debug("[%s] 기억 검색 %.0fms — 사실 %d, 엔티티 %d", group_id,
                  (time.perf_counter() - started) * 1000, len(ctx.facts), len(ctx.entities))
        return ctx

    async def _ro(self, group_id: str, query: str, params: dict | None = None) -> list[list[Any]]:
        graph = self._base_driver.client.select_graph(group_id)  # type: ignore[union-attr]
        result = await graph.ro_query(query, params or {})
        return [[_cell(v) for v in row] for row in result.result_set]

    async def central_names(self, group_id: str, *, known: set[str] | None = None,
                            ttl: float = 600.0) -> list[str]:
        """개인 기억 공간의 '중심 인물' 이름 (관계가 가장 많이 걸린 엔티티).
        유저 공간은 그 사람과의 대화만 모이므로, 중심 인물은 대개 그 사람 본인이다.
        디스코드 이름과 다르면(예: 실명) 별명으로 알려 줘야 모델이 '다른 사람 얘기'로 착각하지 않는다.
        DB 조회만 하고 모델 호출은 없다 (토큰 0). known 에 이미 있는 이름은 뺀다."""
        if not self.available or group_id not in self._existing_graphs:
            return []
        now = time.monotonic()
        hit = self._alias_cache.get(group_id)
        if hit is None or now - hit[0] > ttl:
            try:
                rows = await self._ro(group_id, """
                    MATCH (n:Entity)-[r:RELATES_TO]-(:Entity)
                    WHERE r.invalid_at IS NULL AND r.expired_at IS NULL
                    RETURN n.name, count(r) AS c ORDER BY c DESC LIMIT 3
                """)
            except Exception as exc:  # noqa: BLE001
                log.debug("[%s] 중심 인물 조회 실패: %s", group_id, exc)
                rows = []
            total = sum(int(c) for _, c in rows) or 1
            # 확실히 중심인 경우만: 관계 3개 이상이고, 상위 3개 중 절반 이상을 차지
            names = [str(n) for n, c in rows[:1] if n and int(c) >= 3 and int(c) * 2 >= total]
            hit = (now, names)
            self._alias_cache[group_id] = hit
        low = {k.lower() for k in (known or set()) if k}
        return [n for n in hit[1] if n.lower() not in low]

    async def profile_facts(self, group_id: str, names: list[str], limit: int = 25) -> list[str]:
        """이 사람(names 중 하나)에 대한 지금 유효한 사실 전체를 최신순으로. 검색어와 무관하게 가져온다."""
        names = [n for n in dict.fromkeys(names) if n]
        if not names or not self.available or group_id not in self._existing_graphs:
            return []
        try:
            rows = await self._ro(group_id, """
                MATCH (a:Entity)-[r:RELATES_TO]->(b:Entity)
                WHERE (a.name IN $names OR b.name IN $names)
                  AND r.invalid_at IS NULL AND r.expired_at IS NULL
                RETURN r.fact, r.valid_at ORDER BY r.created_at DESC LIMIT $limit
            """, {"names": names, "limit": int(limit)})
        except Exception as exc:  # noqa: BLE001
            log.debug("[%s] 프로필 사실 조회 실패: %s", group_id, exc)
            return []
        return list(dict.fromkeys(_fact_line(f, v) for f, v in rows if f))  # 같은 문장의 중복 관계 제거

    # ------------------------------------------------------------------ write
    async def save_episode(self, ep: Episode):
        if not self.available:
            raise MemoryUnavailable("FalkorDB 미연결")
        g = await self.for_group(ep.group_id)
        result = await g.add_episode(
            name=ep.name,
            episode_body=ep.body,
            source_description=ep.source_description,
            reference_time=ep.reference_time,
            source=EpisodeType.message,
            group_id=ep.group_id,
            custom_extraction_instructions=ep.extraction_hint or EXTRACTION_HINT,
        )
        self._existing_graphs.add(ep.group_id)
        self._alias_cache.pop(ep.group_id, None)
        return result

    # ------------------------------------------------------------------ metadata (관리 웹용)
    async def register_space(self, group_id: str, name: str, kind: str) -> None:
        try:
            payload = json.dumps(
                {"name": name, "kind": kind, "updated_at": datetime.now(timezone.utc).isoformat()},
                ensure_ascii=False,
            )
            await self.redis.hset(SPACES_KEY, group_id, payload)
        except Exception as exc:  # noqa: BLE001
            log.debug("공간 메타데이터 기록 실패: %s", exc)

    async def log_event(self, event: dict[str, Any]) -> None:
        try:
            event.setdefault("time", datetime.now(timezone.utc).isoformat())
            await self.redis.lpush(EVENTS_KEY, json.dumps(event, ensure_ascii=False))
            await self.redis.ltrim(EVENTS_KEY, 0, MAX_EVENTS - 1)
        except Exception as exc:  # noqa: BLE001
            log.debug("이벤트 기록 실패: %s", exc)

    async def write_status(self, status: dict[str, Any]) -> None:
        try:
            status["updated_at"] = datetime.now(timezone.utc).isoformat()
            await self.redis.set(STATUS_KEY, json.dumps(status, ensure_ascii=False), ex=90)
        except Exception as exc:  # noqa: BLE001
            log.debug("상태 기록 실패: %s", exc)
