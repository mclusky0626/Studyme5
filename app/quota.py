"""사용 한도: 일반 유저는 하루 대화 N회 · 작업 M회, 등록된 유저(무제한)는 제한 없음.

- 무제한 유저 = 봇 주인 + .env 의 VIP_USER_IDS + /vip add (또는 관리 웹) 로 등록한 사람.
- 카운터는 FalkorDB(Redis)에 날짜(KST)별로 저장 → 재시작해도 유지, 자정에 자동 초기화.
- DB 가 없으면 메모리에서 센다 (재시작하면 초기화).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from .config import Settings

log = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")
VIP_KEY = "memorybot:vip"                          # hash: user_id -> {"name", "added_by", "added_at"}
CHAT_COUNT_KEY = "memorybot:chatcount:{user}:{day}"


def today() -> str:
    return datetime.now(KST).strftime("%Y%m%d")


class QuotaStore:
    def __init__(self, settings: Settings, redis_getter: Callable[[], Any | None],
                 owner_check: Callable[[int], Awaitable[bool]] | None = None) -> None:
        self.s = settings
        self._redis_getter = redis_getter
        self._owner_check = owner_check
        self._local_vip: dict[str, dict] = {}
        self._local_counts: dict[str, int] = {}

    def _redis(self):
        try:
            return self._redis_getter()
        except Exception:  # noqa: BLE001
            return None

    # -------------------------------------------------------------- 무제한 유저
    async def vips(self) -> dict[str, dict]:
        """등록된 무제한 유저 (.env 로 지정한 사람 포함)."""
        r = self._redis()
        raw = (await r.hgetall(VIP_KEY) or {}) if r is not None else self._local_vip
        out: dict[str, dict] = {}
        for k, v in raw.items():
            k = k.decode() if isinstance(k, bytes) else str(k)
            try:
                out[k] = json.loads(v) if isinstance(v, (str, bytes)) else dict(v)
            except Exception:  # noqa: BLE001
                out[k] = {}
        for uid in self.s.vip_user_ids:
            out.setdefault(str(uid), {"name": None, "source": "env"})
        return out

    async def is_vip(self, user_id: int) -> bool:
        if user_id in self.s.vip_user_ids:
            return True
        r = self._redis()
        if r is None:
            return str(user_id) in self._local_vip
        try:
            return bool(await r.hexists(VIP_KEY, str(user_id)))
        except Exception:  # noqa: BLE001
            return False

    async def is_unlimited(self, user_id: int) -> bool:
        if await self.is_vip(user_id):
            return True
        if self._owner_check is not None:
            try:
                return await self._owner_check(user_id)
            except Exception:  # noqa: BLE001
                return False
        return False

    async def add_vip(self, user_id: int, name: str | None = None, added_by: str | None = None) -> None:
        payload = {"name": name, "added_by": added_by, "added_at": datetime.now(timezone.utc).isoformat()}
        r = self._redis()
        if r is None:
            self._local_vip[str(user_id)] = payload
        else:
            await r.hset(VIP_KEY, str(user_id), json.dumps(payload, ensure_ascii=False))
        log.info("⭐ 무제한 유저 등록: %s (%s)", name or user_id, user_id)

    async def remove_vip(self, user_id: int) -> bool:
        r = self._redis()
        if r is None:
            removed = self._local_vip.pop(str(user_id), None) is not None
        else:
            removed = bool(await r.hdel(VIP_KEY, str(user_id)))
        if removed:
            log.info("무제한 유저 해제: %s", user_id)
        return removed

    # -------------------------------------------------------------- 대화 횟수
    async def _incr(self, key: str) -> int:
        r = self._redis()
        if r is None:
            self._local_counts[key] = self._local_counts.get(key, 0) + 1
            return self._local_counts[key]
        n = await r.incr(key)
        await r.expire(key, 2 * 86400)
        return int(n)

    async def chat_used(self, user_id: int) -> int:
        key = CHAT_COUNT_KEY.format(user=user_id, day=today())
        r = self._redis()
        if r is None:
            return self._local_counts.get(key, 0)
        try:
            return int(await r.get(key) or 0)
        except Exception:  # noqa: BLE001
            return 0

    async def take_chat(self, user_id: int) -> tuple[bool, int]:
        """대화 1회를 쓴다. (허용 여부, 오늘 몇 번째 요청인지). 무제한 유저는 세지 않는다 → (True, 0)."""
        limit = self.s.chat_daily_limit
        if limit <= 0 or await self.is_unlimited(user_id):
            return True, 0
        try:
            n = await self._incr(CHAT_COUNT_KEY.format(user=user_id, day=today()))
        except Exception as exc:  # noqa: BLE001 - 카운터가 고장 나도 대화는 막지 않는다
            log.warning("대화 횟수 기록 실패: %s", exc)
            return True, 0
        return n <= limit, n
