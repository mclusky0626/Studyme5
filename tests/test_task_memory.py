"""작업 결과가 단기·장기 기억에 남는지."""

import asyncio
import dataclasses
from collections import defaultdict, deque
from types import SimpleNamespace

from app.agent import AgentResult
from app.bot import MemoryBot
from app.config import settings as base
from app.tasks import Messenger, TaskManager, TaskStore

KW = dict(user_id=1, user_name="건우", channel_id=10, group_id="guild-5", is_dm=False, origin_message_id=None)


async def test_task_manager_reports_result_to_hook():
    got = []

    async def runner(task, progress, is_cancelled):
        return AgentResult(text="2026년 개봉 애니: A, B, C", steps=3)

    async def send(*a, **k):
        return 1

    async def edit(*a, **k):
        return None

    async def on_result(task, text):
        got.append((task["goal"], text))

    s = dataclasses.replace(base, tasks_enabled=True, task_daily_limit=5)
    tm = TaskManager(s, TaskStore(lambda: None), Messenger(send=send, edit=edit), runner, on_result=on_result)
    await tm.start(goal="애니 영화 조사", **KW)
    for _ in range(50):
        await asyncio.sleep(0.01)
        if got:
            break
    assert got == [("애니 영화 조사", "2026년 개봉 애니: A, B, C")]


async def test_failed_task_is_not_remembered():
    got = []

    async def runner(task, progress, is_cancelled):
        raise RuntimeError("boom")

    async def noop(*a, **k):
        return None

    async def on_result(task, text):
        got.append(text)

    s = dataclasses.replace(base, tasks_enabled=True, task_daily_limit=5)
    tm = TaskManager(s, TaskStore(lambda: None), Messenger(send=noop, edit=noop), runner, on_result=on_result)
    await tm.start(goal="실패할 작업", **KW)
    await asyncio.sleep(0.1)
    assert got == []


def fake_bot(**over):
    submitted, spaces = [], []

    async def persona_get():
        return "라스페치아", ""

    async def ensure(gid, name, kind):
        spaces.append((gid, name, kind))

    bot = SimpleNamespace(
        s=dataclasses.replace(base, **({"task_memory": True, "task_memory_chars": 500, "user_memory": True} | over)),
        persona=SimpleNamespace(get=persona_get),
        short_term=defaultdict(lambda: deque(maxlen=10)),
        batcher=SimpleNamespace(submit=submitted.append),
        _ensure_space=ensure,
    )
    return bot, submitted, spaces


async def test_result_goes_to_short_term_and_both_memories():
    bot, submitted, spaces = fake_bot()
    task = dict(KW, id="abc123", goal="애니 영화 조사", kind="background")
    await MemoryBot._remember_task_result(bot, task, "결과 " * 400)

    line = bot.short_term[10][-1]
    assert line.is_bot and "작업 #abc123 결과" in line.text
    assert [e.group_id for e in submitted] == ["guild-5", "user-1"]
    ep = submitted[0]
    assert "건우: (백그라운드 작업 요청) 애니 영화 조사" in ep.body and "(작업 #abc123 결과)" in ep.body
    assert len(ep.body) < 700  # TASK_MEMORY_CHARS 로 잘림
    assert "개인의 기억 공간" in submitted[1].extraction_hint and "개인의" not in submitted[0].extraction_hint
    assert spaces == [("user-1", "👤 건우", "user")]  # 서버 공간 이름은 건드리지 않는다


async def test_dm_task_saved_once_and_can_be_disabled():
    bot, submitted, _ = fake_bot()
    task = dict(KW, id="d1", goal="조사", group_id="user-1", is_dm=True)
    await MemoryBot._remember_task_result(bot, task, "결과")
    assert [e.group_id for e in submitted] == ["user-1"]

    bot, submitted, _ = fake_bot(task_memory=False)
    await MemoryBot._remember_task_result(bot, task, "결과")
    assert submitted == [] and not bot.short_term
