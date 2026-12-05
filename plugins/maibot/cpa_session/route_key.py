"""在使用同一会话键作为账号绑定键的网关上按北京时间换日。"""

from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid5


BEIJING = timezone(timedelta(hours=8))


def daily_cache_key(instance: str, phase: str, session_id: str, *, now: datetime | None = None) -> str:
    day = (datetime.now(BEIJING) if now is None else now.astimezone(BEIJING)).date()
    return uuid5(NAMESPACE_URL, f"qqbot:{instance}:{phase}:{session_id}:{day.isoformat()}").hex
