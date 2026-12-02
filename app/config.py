"""환경변수 기반 설정.

- 로컬 실행 시 프로젝트 루트의 `.env` 를 자동으로 읽는다.
- `TOKEN =값` 처럼 키 뒤에 공백이 있는 형식도 허용한다.
- 기존 `.env` 의 `TOKEN` / `API` 키 이름을 별칭으로 지원한다.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

# Graphiti 는 기본적으로 익명 텔레메트리를 전송한다. import 전에 꺼 둔다.
os.environ.setdefault("GRAPHITI_TELEMETRY_ENABLED", "false")

try:  # 로컬 실행 편의용 (Docker 에서는 env_file 로 주입됨)
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
except ImportError:  # pragma: no cover
    pass


def _env(*names: str, default: str | None = None) -> str | None:
    """여러 후보 이름 중 처음으로 값이 있는 환경변수를 반환한다."""
    stripped = None
    for name in names:
        value = os.environ.get(name)
        if value is None:
            # "TOKEN =값" 형식 대응: 키 이름에 공백이 붙어 들어온 경우
            if stripped is None:
                stripped = {k.strip(): v for k, v in os.environ.items()}
            value = stripped.get(name)
        if value is not None and value.strip() != "":
            return value.strip().strip('"').strip("'")
    return default


def _scalar(name: str) -> str | None:
    """숫자/불리언 값: `8   # 설명` 처럼 인라인 주석이 남아 있어도 안전하게 파싱."""
    value = _env(name)
    if value is None:
        return None
    value = value.split("#", 1)[0].strip()
    return value or None


def _int(name: str, default: int) -> int:
    value = _scalar(name)
    return int(value) if value is not None else default


def _float(name: str, default: float) -> float:
    value = _scalar(name)
    return float(value) if value is not None else default


def _bool(name: str, default: bool) -> bool:
    value = _scalar(name)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "y", "on"}


def _ids(name: str) -> frozenset[int]:
    """쉼표·공백으로 구분한 디스코드 ID 목록."""
    return frozenset(int(x) for x in re.split(r"[,\s]+", _env(name) or "") if x.isdigit())


def _user_mode() -> str:
    """USER_MEMORY_MODE=full|lite|off. 예전 설정 USER_MEMORY=false 는 off 로 취급."""
    mode = (_env("USER_MEMORY_MODE") or "").lower()
    if mode in {"full", "lite", "off"}:
        return mode
    return "full" if _bool("USER_MEMORY", True) else "off"


def _provider(name: str) -> str:
    """gemini | openai. 지정이 없으면 Gemini 키가 있으면 gemini, 없고 OpenAI 키만 있으면 openai."""
    value = (_env(name) or _env("LLM_PROVIDER") or "").lower()
    if value in {"gemini", "openai"}:
        return value
    if not _env("GEMINI_API_KEY", "GOOGLE_API_KEY", "API") and (_env("OPENAI_API_KEY") or _env("OPENAI_BASE_URL")):
        return "openai"
    return "gemini"


@dataclass(frozen=True)
class Settings:
    # --- 비밀값 ---
    discord_token: str | None
    gemini_api_key: str | None
    openai_api_key: str | None

    # --- 제공자 선택 (gemini | openai) ---
    chat_provider: str          # 채팅 답변·백그라운드 작업 (함수 호출 포함)
    memory_provider: str        # Graphiti 기억 추출·임베딩 (바꾸면 기존 기억과 벡터가 섞이지 않게 주의)
    search_provider: str        # web_search 도구
    openai_base_url: str | None # OpenAI 호환 서버(Ollama, LM Studio 등) 주소
    openai_model: str
    openai_small_model: str
    openai_embedding_model: str
    openai_reasoning: str | None
    openai_price_input_per_m: float
    openai_price_output_per_m: float
    openai_price_cached_per_m: float
    openai_price_embed_per_m: float

    # --- 모델 (기본값 오버라이드: OpenAI 대신 전부 Gemini) ---
    llm_model: str
    llm_small_model: str
    reranker_model: str
    chat_model: str
    embedding_model: str
    embedding_batch_size: int
    graph_thinking_level: str | None
    chat_thinking_level: str | None
    chat_temperature: float
    tools_enabled: str
    chat_max_tool_steps: int
    chat_max_output_tokens: int

    # --- FalkorDB ---
    falkordb_host: str
    falkordb_port: int
    falkordb_username: str | None
    falkordb_password: str | None
    falkordb_wait_seconds: float

    # --- 메모리 동작 ---
    short_term_size: int
    batch_max_messages: int
    batch_max_chars: int
    batch_idle_seconds: float
    min_message_chars: int
    capture_all_messages: bool
    memory_search_limit: int
    memory_node_limit: int
    user_memory: bool           # off 가 아니면 True
    user_memory_mode: str       # full | lite | off
    user_lite_batch_messages: int
    user_lite_idle_seconds: float
    user_lite_bot_chars: int

    # --- 백그라운드 / 예약 작업 (조사 한도) ---
    tasks_enabled: bool
    task_model: str
    task_max_steps: int
    task_max_seconds: int
    task_max_tokens: int
    task_max_concurrent: int
    task_daily_limit: int
    task_max_scheduled: int
    task_memory: bool           # 작업 결과를 단기·장기 기억에 남길지
    task_memory_chars: int      # 장기 기억에 넣을 결과 길이 (추출 토큰 절약)

    # --- 사용 한도 (일반 유저) / 무제한 유저 ---
    chat_daily_limit: int       # 일반 유저 하루 대화 수 (0 = 무제한)
    vip_user_ids: frozenset[int]  # .env 로 지정하는 무제한 유저 (봇 주인은 항상 무제한)
    bot_admin_ids: frozenset[int]  # 봇 관리 계정: /vip 관리 · DM 에서 /model·/usage · 무제한

    # --- 사용량 / 추정 비용 (USD) ---
    price_input_per_m: float
    price_output_per_m: float
    price_cached_per_m: float
    price_embed_per_m: float
    price_search_per_1k: float
    search_free_per_month: int
    usd_krw: float

    # --- 안정성 / 429 방어 ---
    max_concurrent_episodes: int
    max_concurrent_chats: int
    graphiti_max_coroutines: int
    gemini_rpm: int
    gemini_max_retries: int
    episode_max_retries: int

    # --- 봇 ---
    bot_persona: str | None
    bot_name: str | None
    persona_file: Path
    dev_guild_id: int | None
    data_dir: Path
    log_level: str

    # --- 관리 웹 ---
    admin_host: str
    admin_port: int
    admin_user: str
    admin_password: str | None

    @classmethod
    def load(cls) -> "Settings":
        base_model = _env("GEMINI_MODEL", default="gemini-3.5-flash-lite")
        dev_guild = _env("DEV_GUILD_ID")
        return cls(
            discord_token=_env("DISCORD_TOKEN", "DISCORD_BOT_TOKEN", "TOKEN"),
            gemini_api_key=_env("GEMINI_API_KEY", "GOOGLE_API_KEY", "API"),
            openai_api_key=_env("OPENAI_API_KEY"),
            chat_provider=_provider("CHAT_PROVIDER"),
            memory_provider=_provider("MEMORY_PROVIDER"),
            search_provider=_provider("SEARCH_PROVIDER"),
            openai_base_url=_env("OPENAI_BASE_URL"),
            openai_model=_env("OPENAI_MODEL", default="gpt-6-luna"),
            openai_small_model=_env("OPENAI_SMALL_MODEL", default=_env("OPENAI_MODEL", default="gpt-6-luna")),
            openai_embedding_model=_env("OPENAI_EMBEDDING_MODEL", default="text-embedding-3-small"),
            openai_reasoning=_env("OPENAI_REASONING", default="low"),
            openai_price_input_per_m=_float("OPENAI_PRICE_INPUT_PER_M", 0.0),
            openai_price_output_per_m=_float("OPENAI_PRICE_OUTPUT_PER_M", 0.0),
            openai_price_cached_per_m=_float("OPENAI_PRICE_CACHED_PER_M", 0.0),
            openai_price_embed_per_m=_float("OPENAI_PRICE_EMBED_PER_M", 0.02),
            llm_model=base_model,
            llm_small_model=_env("GEMINI_SMALL_MODEL", default=base_model),
            reranker_model=_env("GEMINI_RERANKER_MODEL", default=base_model),
            chat_model=_env("CHAT_MODEL", default=base_model),
            # 임베딩은 생성형 모델(flash-lite)로 만들 수 없으므로 전용 임베딩 모델을 쓴다.
            embedding_model=_env("GEMINI_EMBEDDING_MODEL", default="gemini-embedding-001"),
            embedding_batch_size=_int("EMBEDDING_BATCH_SIZE", 100),
            graph_thinking_level=_env("GRAPH_THINKING_LEVEL", default="minimal"),
            chat_thinking_level=_env("CHAT_THINKING_LEVEL", default="low"),
            chat_temperature=_float("CHAT_TEMPERATURE", 0.8),
            tools_enabled=_env("TOOLS_ENABLED", default="all"),
            chat_max_tool_steps=_int("CHAT_MAX_TOOL_STEPS", 5),
            chat_max_output_tokens=_int("CHAT_MAX_OUTPUT_TOKENS", 8192),
            falkordb_host=_env("FALKORDB_HOST", default="localhost"),
            falkordb_port=_int("FALKORDB_PORT", 6379),
            falkordb_username=_env("FALKORDB_USERNAME"),
            falkordb_password=_env("FALKORDB_PASSWORD"),
            falkordb_wait_seconds=_float("FALKORDB_WAIT_SECONDS", 120.0),
            short_term_size=_int("SHORT_TERM_SIZE", 10),
            batch_max_messages=_int("BATCH_MAX_MESSAGES", 8),
            batch_max_chars=_int("BATCH_MAX_CHARS", 6000),
            batch_idle_seconds=_float("BATCH_IDLE_SECONDS", 90.0),
            min_message_chars=_int("MIN_MESSAGE_CHARS", 10),
            capture_all_messages=_bool("CAPTURE_ALL_MESSAGES", False),
            memory_search_limit=_int("MEMORY_SEARCH_LIMIT", 8),
            memory_node_limit=_int("MEMORY_NODE_LIMIT", 4),
            user_memory=_user_mode() != "off",
            user_memory_mode=_user_mode(),
            user_lite_batch_messages=_int("USER_LITE_BATCH_MESSAGES", 16),
            user_lite_idle_seconds=_float("USER_LITE_IDLE_SECONDS", 600.0),
            user_lite_bot_chars=_int("USER_LITE_BOT_CHARS", 120),
            tasks_enabled=_bool("TASKS_ENABLED", True),
            task_model=_env("TASK_MODEL", default=base_model),
            task_max_steps=_int("TASK_MAX_STEPS", 12),
            task_max_seconds=_int("TASK_MAX_SECONDS", 600),
            task_max_tokens=_int("TASK_MAX_TOKENS", 150_000),
            task_max_concurrent=_int("TASK_MAX_CONCURRENT", 1),
            task_daily_limit=_int("TASK_DAILY_LIMIT", 1),
            task_max_scheduled=_int("TASK_MAX_SCHEDULED", 5),
            task_memory=_bool("TASK_MEMORY", True),
            task_memory_chars=_int("TASK_MEMORY_CHARS", 3000),
            chat_daily_limit=_int("CHAT_DAILY_LIMIT", 20),
            vip_user_ids=_ids("VIP_USER_IDS"),
            bot_admin_ids=_ids("BOT_ADMIN_IDS"),
            price_input_per_m=_float("PRICE_INPUT_PER_M", 0.30),
            price_output_per_m=_float("PRICE_OUTPUT_PER_M", 2.50),
            price_cached_per_m=_float("PRICE_CACHED_PER_M", 0.03),
            price_embed_per_m=_float("PRICE_EMBED_PER_M", 0.15),
            price_search_per_1k=_float("PRICE_SEARCH_PER_1K", 14.0),
            search_free_per_month=_int("SEARCH_FREE_PER_MONTH", 5000),
            usd_krw=_float("USD_KRW", 0.0),
            max_concurrent_episodes=_int("MAX_CONCURRENT_EPISODES", 1),
            max_concurrent_chats=_int("MAX_CONCURRENT_CHATS", 4),
            graphiti_max_coroutines=_int("GRAPHITI_MAX_COROUTINES", 4),
            gemini_rpm=_int("GEMINI_RPM", 0),
            gemini_max_retries=_int("GEMINI_MAX_RETRIES", 5),
            episode_max_retries=_int("EPISODE_MAX_RETRIES", 4),
            bot_persona=_env("BOT_PERSONA"),
            bot_name=_env("BOT_NAME"),
            persona_file=Path(_env("PERSONA_FILE", default=str(Path(__file__).resolve().parent.parent / "config" / "persona.md"))),
            dev_guild_id=int(dev_guild) if dev_guild else None,
            data_dir=Path(_env("DATA_DIR", default=str(Path(__file__).resolve().parent.parent / "data"))),
            log_level=_env("LOG_LEVEL", default="INFO").upper(),
            admin_host=_env("ADMIN_HOST", default="0.0.0.0"),
            admin_port=_int("ADMIN_PORT", 8000),
            admin_user=_env("ADMIN_USER", default="admin"),
            admin_password=_env("ADMIN_PASSWORD"),
        )

    def require_providers(self) -> None:
        """선택한 제공자에 필요한 키가 있는지 확인."""
        need = {self.chat_provider, self.memory_provider, self.search_provider}
        missing = []
        if "gemini" in need and not self.gemini_api_key:
            missing.append("GEMINI_API_KEY (또는 API)")
        if "openai" in need and not (self.openai_api_key or self.openai_base_url):
            missing.append("OPENAI_API_KEY (또는 OPENAI_BASE_URL)")
        if missing:
            raise SystemExit(f"[설정 오류] 선택한 제공자에 필요한 키가 없습니다: {', '.join(missing)} "
                             f"(CHAT={self.chat_provider}, MEMORY={self.memory_provider}, SEARCH={self.search_provider})")

    @property
    def active_chat_model(self) -> str:
        return self.openai_model if self.chat_provider == "openai" else self.chat_model

    def require(self, *fields: str) -> None:
        missing = [f for f in fields if not getattr(self, f)]
        if missing:
            hints = {
                "discord_token": "DISCORD_TOKEN (또는 TOKEN)",
                "gemini_api_key": "GEMINI_API_KEY (또는 API)",
            }
            names = ", ".join(hints.get(f, f) for f in missing)
            raise SystemExit(f"[설정 오류] 환경변수가 비어 있습니다: {names}")


settings = Settings.load()
