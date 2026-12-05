from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TypeGuard

import json
import math
import os


MIN_INTERVAL = 15
MAX_INTERVAL = 3600
MAX_CYCLES = 1000
MAX_GOAL_LENGTH = 500
MAX_REASON_LENGTH = 160


def timestamp(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0


@dataclass(frozen=True)
class AutoplayState:
    enabled: bool = False
    allow_final_cycle: bool = False
    run_id: str = ""
    stream_id: str = ""
    owner_qq: str = ""
    goal: str = ""
    interval_seconds: int = 45
    max_cycles: int = 40
    cycles_run: int = 0
    last_trigger_at: float = 0
    next_retry_at: float = 0
    last_game_status: str = "尚未探测"
    probe_failures: int = 0
    reason: str = ""

    @classmethod
    def load(cls, path: Path) -> AutoplayState:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return cls()
        if not isinstance(raw, dict):
            raise ValueError("挂机状态须为对象")
        state = cls(**raw)
        if (
            type(state.enabled) is not bool or type(state.allow_final_cycle) is not bool
            or not all(isinstance(value, str) for value in (
                state.stream_id, state.owner_qq, state.goal, state.last_game_status, state.reason, state.run_id,
            ))
            or bool(state.stream_id) != bool(state.owner_qq)
            or (state.owner_qq and not state.owner_qq.isdecimal())
            or ((state.enabled or state.allow_final_cycle) and (not state.stream_id or not state.goal or not state.run_id))
            or (state.allow_final_cycle and (state.enabled or state.cycles_run != state.max_cycles))
            or len(state.goal) > MAX_GOAL_LENGTH
            or len(state.reason) > MAX_REASON_LENGTH
            or type(state.interval_seconds) is not int or not MIN_INTERVAL <= state.interval_seconds <= MAX_INTERVAL
            or type(state.max_cycles) is not int or not 1 <= state.max_cycles <= MAX_CYCLES
            or type(state.cycles_run) is not int or not 0 <= state.cycles_run <= state.max_cycles
            or type(state.probe_failures) is not int or state.probe_failures < 0
            or not timestamp(state.last_trigger_at) or not timestamp(state.next_retry_at)
        ):
            raise ValueError("挂机状态字段无效")
        return state

    def save(self, path: Path) -> None:
        """先写完同目录临时文件，再原子发布给重载后的实例。"""
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = None
        try:
            with NamedTemporaryFile(dir=path.parent, prefix=".autoplay-", suffix=".tmp", mode="w",
                                    encoding="utf-8", delete=False) as file:
                temporary = Path(file.name)
                json.dump(asdict(self), file, ensure_ascii=False, allow_nan=False)
                file.flush()
                os.fsync(file.fileno())
            temporary.replace(path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


def resting_until(path: Path, now: float) -> float:
    """读取主动联系插件已发布的休息状态，休息到期后恢复检查。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    if not isinstance(raw, dict) or type(raw.get("resting")) is not bool:
        raise ValueError("无法核对休息状态")
    if not raw["resting"]:
        return 0
    expires_at = raw.get("expires_at")
    if not timestamp(expires_at) or expires_at == 0:
        raise ValueError("休息恢复时间无效")
    return expires_at if expires_at > now else 0
