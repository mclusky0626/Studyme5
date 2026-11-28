"""장기 기억을 모델이 직접 다시 찾아볼 수 있게 하는 도구.

답변마다 질문 기준으로 기억을 자동 주입하지만, 대화 도중 다른 주제의 기억이 필요할 때
(예: "내가 전에 말한 그 책 제목 뭐였지?") 모델이 검색어를 바꿔 한 번 더 찾을 수 있다.
"""

from __future__ import annotations

import asyncio

from . import ToolContext, tool


def _has_memory(ctx: ToolContext) -> bool:
    return ctx.memory is not None and ctx.group_id is not None and ctx.memory.available


@tool(
    "search_memory",
    "장기 기억(이 서버의 기억 + 지금 말하는 사람의 개인 기억)을 다른 검색어로 더 찾아본다. "
    "[장기 기억]·[개인 기억]에 원하는 내용이 없을 때 사용.",
    {"query": {"type": "string", "description": "찾을 내용. 예: 건우가 읽고 있다던 책"}},
    ["query"],
    available=_has_memory,
)
async def search_memory(args, ctx: ToolContext):
    from ..memory import legacy_dm_group_id, user_group_id

    mem = ctx.memory
    query = str(args.get("query", ""))
    spaces = [ctx.group_id]
    if ctx.user_id is not None and (ctx.is_dm or ctx.settings.user_memory):
        spaces += [user_group_id(ctx.user_id), legacy_dm_group_id(ctx.user_id)]
    spaces = list(dict.fromkeys(s for s in spaces if s))
    results = await asyncio.gather(*(mem.search(g, query) for g in spaces))  # type: ignore[union-attr]
    server = results[0] if not ctx.is_dm else None
    personal_facts, personal_entities = [], []
    for r in results[0 if ctx.is_dm else 1:]:
        personal_facts += [f for f in r.facts if f not in personal_facts]
        personal_entities += [e for e in r.entities if e not in personal_entities]
    found = bool(personal_facts or personal_entities or (server and not server.is_empty()))
    return {"server_facts": server.facts if server else [], "server_entities": server.entities if server else [],
            "personal_facts": personal_facts, "personal_entities": personal_entities,
            "note": "personal_* 는 지금 말하는 사람 본인에 대한 기억 (실명 등 다른 이름으로 적혀 있을 수 있음)",
            "found": found}
