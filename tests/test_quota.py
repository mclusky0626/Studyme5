import asyncio
import dataclasses

import pytest

from app.agent import AgentResult
from app.chat import ChatResponder, ShortLine
from app.config import settings as base
from app.memory import MemoryContext, is_memory_question
from app.quota import QuotaStore
from app.tasks import Messenger, TaskManager, TaskStore
from app.tools import ToolError


def quota(owner: int | None = None, **over) -> QuotaStore:
    s = dataclasses.replace(base, chat_daily_limit=3, vip_user_ids=frozenset({777}), **over)

    async def is_owner(uid: int) -> bool:
        return uid == owner

    return QuotaStore(s, lambda: None, owner_check=is_owner)


async def test_chat_limit_for_normal_user():
    q = quota()
    results = [await q.take_chat(1) for _ in range(5)]
    assert [ok for ok, _ in results] == [True, True, True, False, False]
    assert results[3][1] == 4  # 한도+1 번째 → 봇이 안내 메시지를 한 번 보내는 시점
    assert await q.chat_used(1) == 5
    assert (await q.take_chat(2))[0]  # 다른 사람은 별도로 센다


async def test_unlimited_users_are_not_counted():
    q = quota(owner=42)
    await q.add_vip(5, name="친구")
    for uid in (5, 42, 777):  # 등록 유저 · 봇 주인 · .env VIP
        for _ in range(10):
            assert await q.take_chat(uid) == (True, 0)
    assert set(await q.vips()) == {"5", "777"}
    assert await q.remove_vip(5) and not await q.is_unlimited(5)
    assert not await q.remove_vip(5)


async def test_zero_limit_means_unlimited():
    q = quota(**{})
    q.s = dataclasses.replace(q.s, chat_daily_limit=0)
    for _ in range(50):
        assert (await q.take_chat(1))[0]


def make_tasks(unlimited_ids=()):
    s = dataclasses.replace(base, tasks_enabled=True, task_daily_limit=1, task_max_scheduled=5)

    async def unlimited(uid):
        return uid in unlimited_ids

    async def send(*a, **k):
        return 1

    async def edit(*a, **k):
        return None

    async def runner(task, progress, is_cancelled):
        return AgentResult(text="ok")

    return TaskManager(s, TaskStore(lambda: None), Messenger(send=send, edit=edit), runner, unlimited=unlimited)


KW = dict(user_name="u", channel_id=10, group_id="guild-1", is_dm=False, origin_message_id=None)
DAILY = {"repeat": "daily", "time": "08:00"}


async def test_normal_user_one_task_per_day_including_schedules():
    tm = make_tasks()
    await tm.start(goal="첫 번째 조사", user_id=1, **KW)
    await asyncio.sleep(0.05)
    with pytest.raises(ToolError):
        await tm.start(goal="두 번째 조사", user_id=1, **KW)
    with pytest.raises(ToolError):  # 예약 등록도 같은 한도
        await tm.schedule(goal="매일 브리핑", schedule=DAILY, user_id=1, **KW)
    # 예약을 먼저 쓴 사람도 그날은 끝
    await tm.schedule(goal="매일 브리핑", schedule=DAILY, user_id=2, **KW)
    with pytest.raises(ToolError):
        await tm.start(goal="조사", user_id=2, **KW)


async def test_unlimited_user_tasks():
    tm = make_tasks(unlimited_ids={9})
    for i in range(4):
        await tm.start(goal=f"조사 {i}", user_id=9, **KW)
        await asyncio.sleep(0.05)
    for i in range(5):
        await tm.schedule(goal=f"예약 {i}", schedule=DAILY, user_id=9, **KW)
    with pytest.raises(ToolError):  # 예약 개수 상한은 그대로
        await tm.schedule(goal="예약 6", schedule=DAILY, user_id=9, **KW)


def test_memory_question_detection():
    for t in ["또 다른 기억없니?", "나 누군지알아?", "나에 대해 뭐 알아?", "내가 누군지 알아", "뭘 알고 있어?"]:
        assert is_memory_question(t), t
    for t in ["오늘 급식 뭐야", "날씨 어때", "안녕"]:
        assert not is_memory_question(t), t


def test_prompt_marks_alias_as_same_person():
    chat = ChatResponder.__new__(ChatResponder)
    from zoneinfo import ZoneInfo

    chat._tz = ZoneInfo("Asia/Seoul")
    mem = MemoryContext(personal_facts=["배건우는 맥 미니 M4를 가지고 있다."], aliases=["배건우"])
    text = chat.build_user_content([], ShortLine(speaker="fasdads_", text="또 다른 기억없니?"), memory=mem)
    assert "지금 말하는 사람(fasdads_) 본인" in text and "기억 속 이름: 배건우 (같은 사람)" in text


def test_merge_personal_keeps_aliases():
    ctx = MemoryContext()
    ctx.merge_personal(MemoryContext(facts=["A"], aliases=["배건우"]))
    assert ctx.personal_facts == ["A"] and ctx.aliases == ["배건우"]
