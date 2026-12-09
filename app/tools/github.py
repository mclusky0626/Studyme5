"""GitHub 도구: 저장소 검색(별·최근 활동·언어 포함)과 저장소 상세(README) 읽기.

웹 검색은 상단 노출 몇 개만 요약해 주므로, 저장소를 찾을 때는 GitHub API 로 직접 여러 후보를 받아
별 수·최근 커밋·설명을 비교할 수 있게 한다. GITHUB_TOKEN 이 있으면 한도가 늘어난다 (없어도 동작).
"""

from __future__ import annotations

import os
from typing import Any

from . import ToolContext, ToolError, tool

_API = "https://api.github.com"
_README_CHARS = 5000


def _headers(raw: bool = False) -> dict[str, str]:
    h = {"Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
         "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "discord-memory-bot/1.0"}
    token = os.getenv("GITHUB_TOKEN")
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


async def _get(ctx: ToolContext, path: str, params: dict[str, Any] | None = None, raw: bool = False):
    r = await ctx.http.get(_API + path, params=params, headers=_headers(raw))
    if r.status_code == 404:
        raise ToolError("GitHub 에서 찾을 수 없습니다 (이름 확인)")
    if r.status_code in (403, 429):
        raise ToolError("GitHub API 요청 한도에 걸렸습니다. 잠시 후 다시 시도하거나 web_search 를 쓰세요")
    if r.status_code == 422:
        raise ToolError("GitHub 검색어가 올바르지 않습니다 (qualifier 문법 확인)")
    r.raise_for_status()
    return r


def _repo_brief(it: dict[str, Any]) -> dict[str, Any]:
    return {
        "name": it.get("full_name"), "url": it.get("html_url"),
        "description": (it.get("description") or "")[:200],
        "stars": it.get("stargazers_count"), "forks": it.get("forks_count"),
        "language": it.get("language"), "topics": (it.get("topics") or [])[:8],
        "last_push": (it.get("pushed_at") or "")[:10],
        "archived": it.get("archived") or None,
        "license": (it.get("license") or {}).get("spdx_id"),
    }


@tool(
    "github_search",
    "GitHub 저장소를 직접 검색해 후보 목록(별 수, 포크, 언어, 마지막 커밋일, 설명, 토픽)을 받는다. "
    "깃허브/오픈소스/라이브러리/프로젝트를 찾아 달라는 요청에는 web_search 대신 이것을 먼저 쓴다. "
    "검색어는 영어 키워드가 잘 맞고 GitHub 문법을 쓸 수 있다 (예: 'discord bot memory language:python stars:>50', "
    "'topic:rag', 'in:readme knowledge graph'). 다른 키워드·정렬로 여러 번 검색해 후보를 넓혀라.",
    {
        "query": {"type": "string", "description": "영어 키워드 + 선택적 qualifier (language:, stars:>, topic:, pushed:>2025-01-01)"},
        "sort": {"type": "string", "enum": ["best", "stars", "updated"],
                 "description": "best=관련도(기본), stars=별 많은 순, updated=최근 활동 순"},
        "limit": {"type": "integer", "description": "결과 수 1~15 (기본 10)"},
    },
    ["query"],
)
async def github_search(args, ctx: ToolContext):
    query = str(args.get("query", "")).strip()[:250]
    if not query:
        raise ToolError("검색어가 비어 있습니다")
    sort = str(args.get("sort") or "best").lower()
    limit = max(1, min(int(args.get("limit") or 10), 15))
    params: dict[str, Any] = {"q": query, "per_page": limit}
    if sort in ("stars", "updated"):
        params["sort"] = sort
        params["order"] = "desc"
    data = (await _get(ctx, "/search/repositories", params)).json()
    items = [_repo_brief(it) for it in data.get("items") or []]
    return {"query": query, "sort": sort, "total_count": data.get("total_count", 0), "repos": items,
            "hint": "유망한 후보는 github_repo 로 README 를 확인해 실제로 요청에 맞는지 판단하라."
            if items else "결과 없음: 키워드를 더 일반적으로 바꾸거나 영어로 다시 검색하라."}


@tool(
    "github_repo",
    "GitHub 저장소 하나의 상세 정보와 README 본문(앞부분)을 읽는다. 후보가 요청에 정말 맞는지, "
    "기능·설치법·활발한지 확인할 때 쓴다. repo 는 'owner/name' 또는 github.com URL.",
    {
        "repo": {"type": "string", "description": "예: openai/openai-python 또는 https://github.com/owner/name"},
        "find": {"type": "string", "description": "README 에서 찾고 싶은 키워드가 있으면 그 주변 위주로 잘라 준다"},
    },
    ["repo"],
)
async def github_repo(args, ctx: ToolContext):
    raw = str(args.get("repo", "")).strip().removesuffix(".git").rstrip("/")
    if "github.com/" in raw:
        raw = raw.split("github.com/", 1)[1]
    parts = [p for p in raw.split("/") if p]
    if len(parts) < 2:
        raise ToolError("repo 는 'owner/name' 형식이어야 합니다")
    full = f"{parts[0]}/{parts[1]}"
    info = (await _get(ctx, f"/repos/{full}")).json()
    out = _repo_brief(info)
    out.update({"open_issues": info.get("open_issues_count"), "created": (info.get("created_at") or "")[:10],
                "homepage": info.get("homepage") or None})
    try:
        readme = (await _get(ctx, f"/repos/{full}/readme", raw=True)).text
    except ToolError:
        readme = ""
    find = str(args.get("find") or "").strip()
    if find and find.lower() in readme.lower():
        i = readme.lower().find(find.lower())
        readme = readme[max(0, i - 1000): i + _README_CHARS - 1000]
    out["readme"] = readme[:_README_CHARS] or "(README 없음)"
    out["readme_truncated"] = len(readme) > _README_CHARS
    return out
