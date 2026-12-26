from dataclasses import replace

import pytest

from app.backends import Step
from app.chat import ChatResponder, ShortLine
from app.config import settings as base_settings
from app.gemini_resilience import RateLimiter
from app.memory import MemoryContext
from app.modelswitch import ModelSwitcher, ModelSwitchError


settings = replace(base_settings, gemini_api_key="test-key", chat_provider="gemini")
A, B = 1, 2


class FakeRedis:
    """실제 redis 처럼 해시의 키·값을 bytes 로 돌려준다."""

    def __init__(self):
        self.h = {}

    async def hset(self, key, field, value):
        self.h.setdefault(key, {})[field.encode()] = value.encode()

    async def hdel(self, key, field):
        self.h.get(key, {}).pop(field.encode(), None)

    async def hgetall(self, key):
        return dict(self.h.get(key, {}))


@pytest.fixture
def ok_step(monkeypatch):
    async def step(self, conv, tools, **kw):
        return Step(text=self.model, calls=[])
    monkeypatch.setattr("app.backends.GeminiBackend.step", step)


async def test_choice_applies_only_to_that_user(ok_step):
    chat = ChatResponder(settings, RateLimiter(0))
    sw = ModelSwitcher(chat, lambda: None)
    default = chat.backend.model
    cur = await sw.set(A, "gemini", "gemini-3.5-flash")
    assert cur["model"] == "gemini-3.5-flash" and cur["overridden"]
    assert sw.current(B)["model"] == default and not sw.current(B)["overridden"]
    assert sw.task_model(A) == ("gemini", "gemini-3.5-flash")
    assert sw.task_model(B) == ("gemini", settings.task_model)

    # 실제 답변도 각자의 모델로 만들어진다
    async def reply(uid):
        return await chat.reply(bot_name="봇", place="서버", history=[], current=ShortLine("유저", "안녕"),
                                memory=MemoryContext(), backend=sw.chat_backend(uid))
    assert await reply(A) == "gemini-3.5-flash"
    assert await reply(B) == default
    await sw.aclose()
    await chat.aclose()


async def test_persist_restore_reset_per_user(ok_step):
    r = FakeRedis()
    chat = ChatResponder(settings, RateLimiter(0))
    sw = ModelSwitcher(chat, lambda: r)
    await sw.set(A, "gemini", "gemini-3.5-flash")
    await sw.set(B, "gemini", "gemini-3.5-pro")
    # 재시작 흉내: 새 전환기 + 저장값 복원
    sw2 = ModelSwitcher(chat, lambda: r)
    await sw2.restore()
    assert sw2.chat_model(A)[1] == "gemini-3.5-flash" and sw2.chat_model(B)[1] == "gemini-3.5-pro"
    back = await sw2.reset(A)
    assert (back["provider"], back["model"]) == sw2.default and not back["overridden"]
    assert sw2.chat_model(B)[1] == "gemini-3.5-pro"  # 다른 사람 선택은 그대로
    sw3 = ModelSwitcher(chat, lambda: r)
    await sw3.restore()
    assert sw3.chat_model(A) == sw3.default and sw3.chat_model(B)[1] == "gemini-3.5-pro"
    await chat.aclose()


async def test_task_model_is_separate(ok_step):
    r = FakeRedis()
    chat = ChatResponder(settings, RateLimiter(0))
    sw = ModelSwitcher(chat, lambda: r)
    # 따로 정하지 않으면 .env 의 TASK_MODEL (채팅이 기본 Gemini 모델일 때)
    assert sw.task_model(A) == ("gemini", settings.task_model) and not sw.current(A)["task_overridden"]

    cur = await sw.set(A, "gemini", "gemini-3.5-flash", target="task")
    assert cur["task_model"] == "gemini-3.5-flash" and cur["task_overridden"]
    assert sw.chat_model(A) == sw.default  # 채팅 모델은 그대로
    assert sw.task_model(B) == ("gemini", settings.task_model)  # 다른 사람 작업도 그대로

    # 재시작해도 작업 모델 유지
    sw2 = ModelSwitcher(chat, lambda: r)
    await sw2.restore()
    assert sw2.task_model(A) == ("gemini", "gemini-3.5-flash") and sw2.chat_model(A) == sw2.default

    # 채팅을 바꿔도 따로 정한 작업 모델은 그대로, 작업을 reset 하면 채팅 모델을 따른다
    await sw2.set(A, "gemini", "gemini-3.5-pro")
    assert sw2.task_model(A) == ("gemini", "gemini-3.5-flash")
    cur = await sw2.reset(A, target="task")
    assert not cur["task_overridden"] and sw2.task_model(A) == ("gemini", "gemini-3.5-pro")
    with pytest.raises(ModelSwitchError):
        await sw2.set(A, "gemini", "x", target="memory")
    await chat.aclose()


async def test_bad_model_is_rejected(monkeypatch):
    async def fail(self, conv, tools, **kw):
        raise RuntimeError("404 model not found")
    monkeypatch.setattr("app.backends.GeminiBackend.step", fail)
    chat = ChatResponder(settings, RateLimiter(0))
    sw = ModelSwitcher(chat, lambda: None)
    with pytest.raises(ModelSwitchError):
        await sw.set(A, "gemini", "gemini-오타")
    assert sw.chat_model(A) == sw.default and sw.chat_backend(A) is chat.backend  # 실패하면 그대로
    with pytest.raises(ModelSwitchError):
        await sw.set(A, "claude", "x")
    await chat.aclose()
