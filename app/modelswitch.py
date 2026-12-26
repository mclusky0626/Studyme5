"""유저별 채팅·작업 모델 전환 (/model). 고른 사람에게만 적용되고, FalkorDB 에 저장돼 재시작 후에도 유지된다.

- target=chat: 그 유저에게 하는 채팅 답변 · 후속 처리 (함수 호출 포함)
- target=task: 그 유저가 맡긴 백그라운드/예약 작업. 따로 정하지 않으면 그 유저의 채팅 모델을 따른다
  (채팅이 .env 기본 Gemini 모델이면 .env 의 TASK_MODEL).
- 고르지 않은 유저는 .env 기본 모델을 쓴다.
기억(Graphiti) 모델은 바꾸면 기존 기억 벡터와 맞지 않아 .env 의 MEMORY_PROVIDER 로만 바꾼다.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .backends import Backend, make_backend

if TYPE_CHECKING:  # pragma: no cover
    from .chat import ChatResponder

log = logging.getLogger(__name__)
USER_KEY = "memorybot:user_models"  # hash: "<user_id>:<chat|task>" -> {"provider", "model"}
TARGETS = ("chat", "task")
PROVIDERS = ("gemini", "openai")
# 채팅용이 아닌 모델 (에이전트 전용·이미지 생성 등)
NOT_CHAT = ("antigravity", "deep-research", "nano-banana", "image", "tts", "embedding", "imagen", "veo",
            "whisper", "dall-e", "moderation", "audio", "realtime", "transcribe")
RECOMMENDED = {
    "gemini-3.5-flash-lite": "기본 · 가장 저렴",
    "gemini-3.5-flash": "더 똑똑함 · 답변당 약 2배 · 자동 캐시 지원",
}
CACHE_SECONDS = 600


class ModelSwitchError(Exception):
    pass


class ModelSwitcher:
    def __init__(self, chat: "ChatResponder", redis_getter: Callable[[], Any | None]) -> None:
        self.chat = chat
        self._redis_getter = redis_getter
        self.default = (chat.backend.provider, chat.backend.model)
        self._chosen: dict[str, tuple[str, str]] = {}            # "<user_id>:<target>" -> (제공자, 모델)
        self._backends: dict[tuple[str, str], Backend] = {}      # 같은 모델을 고른 유저끼리 공유

    def _redis(self):
        try:
            return self._redis_getter()
        except Exception:  # noqa: BLE001
            return None

    # -------------------------------------------------------------- 유저별 조회
    def chat_model(self, user_id: int) -> tuple[str, str]:
        """이 유저의 채팅에 쓸 (제공자, 모델)."""
        return self._chosen.get(f"{user_id}:chat", self.default)

    def chat_backend(self, user_id: int) -> Backend:
        """이 유저의 채팅에 쓸 백엔드. 고르지 않았으면 공용 기본 백엔드."""
        chosen = self.chat_model(user_id)
        if chosen == self.default:
            return self.chat.backend
        be = self._backends.get(chosen)
        if be is None:
            be = make_backend(self.chat.s, self.chat.limiter, provider=chosen[0], model=chosen[1])
            self._backends[chosen] = be
        return be

    def task_model(self, user_id: int) -> tuple[str, str]:
        """이 유저의 작업에 쓸 (제공자, 모델). target:작업 으로 정했으면 그것, 아니면 채팅 모델을 따른다."""
        chosen = self._chosen.get(f"{user_id}:task")
        if chosen:
            return chosen
        provider, model = self.chat_model(user_id)
        s = self.chat.s
        if provider == "gemini" and model == s.chat_model:
            return "gemini", s.task_model
        return provider, model

    def current(self, user_id: int) -> dict[str, Any]:
        provider, model = self.chat_model(user_id)
        tp, tm = self.task_model(user_id)
        return {"provider": provider, "model": model,
                "default_provider": self.default[0], "default_model": self.default[1],
                "overridden": (provider, model) != self.default,
                "task_provider": tp, "task_model": tm, "task_overridden": f"{user_id}:task" in self._chosen}

    def _check_keys(self, provider: str) -> None:
        s = self.chat.s
        if provider == "gemini" and not s.gemini_api_key:
            raise ModelSwitchError("Gemini 키(GEMINI_API_KEY)가 없어 gemini 로 바꿀 수 없습니다.")
        if provider == "openai" and not (s.openai_api_key or s.openai_base_url):
            raise ModelSwitchError("OpenAI 키(OPENAI_API_KEY) 또는 OPENAI_BASE_URL 이 없어 openai 로 바꿀 수 없습니다.")

    @staticmethod
    def _check_target(target: str) -> None:
        if target not in TARGETS:
            raise ModelSwitchError(f"대상은 {', '.join(TARGETS)} 중 하나여야 합니다.")

    # -------------------------------------------------------------- 바꾸기
    async def set(self, user_id: int, provider: str, model: str, *, target: str = "chat") -> dict[str, Any]:
        provider = provider.lower().strip()
        model = model.strip()
        self._check_target(target)
        if provider not in PROVIDERS:
            raise ModelSwitchError(f"제공자는 {', '.join(PROVIDERS)} 중 하나여야 합니다.")
        if not model or len(model) > 100:
            raise ModelSwitchError("모델 이름이 올바르지 않습니다.")
        self._check_keys(provider)
        # 짧은 시험 호출로 이름 오타·권한 문제를 미리 잡는다
        trial = make_backend(self.chat.s, self.chat.limiter, provider=provider, model=model)
        try:
            conv = trial.start("짧게 답하라.", "ping")
            await trial.step(conv, [], max_tokens=32, category="chat")
        except Exception as exc:  # noqa: BLE001
            raise ModelSwitchError(f"'{model}' 시험 호출 실패: {str(exc)[:200]}") from exc
        finally:
            await trial.aclose()
        field = f"{user_id}:{target}"
        r = self._redis()
        if r is not None:
            await r.hset(USER_KEY, field, json.dumps({"provider": provider, "model": model}))
        self._chosen[field] = (provider, model)
        log.info("🔀 유저 %s 의 %s 모델 전환: %s / %s", user_id, target, provider, model)
        return self.current(user_id)

    async def reset(self, user_id: int, target: str = "chat") -> dict[str, Any]:
        self._check_target(target)
        field = f"{user_id}:{target}"
        r = self._redis()
        if r is not None:
            await r.hdel(USER_KEY, field)
        self._chosen.pop(field, None)
        log.info("🔀 유저 %s 의 %s 모델 기본값으로", user_id, target)
        return self.current(user_id)

    async def restore(self) -> None:
        """저장된 유저별 선택을 불러온다 (봇 시작·DB 재연결 시). 쓸 수 없는 항목은 건너뛰고 기본값을 쓴다."""
        r = self._redis()
        if r is None:
            return
        try:
            saved = await r.hgetall(USER_KEY) or {}
        except Exception as exc:  # noqa: BLE001
            log.warning("저장된 유저별 모델을 불러오지 못해 기본값을 씁니다: %s", exc)
            return
        for field, raw in saved.items():
            field = field.decode() if isinstance(field, bytes) else str(field)
            try:
                data = json.loads(raw)
                self._check_keys(data["provider"])
                # DB 가 끊긴 동안 새로 고른 값이 있으면 그쪽이 최신이다
                self._chosen.setdefault(field, (data["provider"], data["model"]))
            except Exception as exc:  # noqa: BLE001
                log.warning("저장된 모델 선택(%s)을 적용하지 못해 기본값을 씁니다: %s", field, exc)

    async def aclose(self) -> None:
        for be in self._backends.values():
            await be.aclose()
        self._backends.clear()

    async def list_models(self, provider: str) -> list[str]:
        """선택 가능한 채팅 모델 이름 (10분 캐시). API 가 목록을 못 주면 빈 목록."""
        import time

        cache = getattr(self, "_list_cache", {})
        self._list_cache = cache
        hit = cache.get(provider)
        if hit and time.monotonic() - hit[0] < CACHE_SECONDS:
            return hit[1]
        names = [n for n in await self._fetch_models(provider) if not any(x in n for x in NOT_CHAT)]
        if names:
            cache[provider] = (time.monotonic(), names)
        return names

    async def _fetch_models(self, provider: str) -> list[str]:
        try:
            if provider == "gemini":
                names = []
                async for m in await self.chat.client.aio.models.list():
                    actions = getattr(m, "supported_actions", None) or []
                    if "generateContent" in actions and "image" not in m.name and "tts" not in m.name:
                        names.append(m.name.removeprefix("models/"))
                return sorted(names)
            if provider == "openai" and self.chat.openai_client is not None:
                page = await self.chat.openai_client.models.list()
                return sorted(m.id for m in page.data
                              if not any(x in m.id for x in ("embedding", "whisper", "tts", "dall-e", "image",
                                                              "moderation", "audio", "realtime", "transcribe")))
        except Exception as exc:  # noqa: BLE001
            log.warning("모델 목록 조회 실패(%s): %s", provider, exc)
        return []
