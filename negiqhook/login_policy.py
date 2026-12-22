"""在取码之前判断是否允许继续。策略本身不操作进程或 QQ。"""
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path


@dataclass(frozen=True)
class LoginState:
    qr_used: bool = False
    paused_until: float = 0
    blocked: bool = False

    def transition(self, event: str, now: float) -> tuple[str, 'LoginState']:
        if event in {"restricted", "kicked"}:
            return "stop", LoginState(blocked=True)
        if self.blocked or now < self.paused_until:
            return "stop", self
        if self.paused_until:
            if event == "manual_resume":
                return "ready", LoginState()
            return "stop", self
        if event == "network_loss":
            return "reconnect", self
        if event == "online":
            return "ready", LoginState()
        if event == "need_qr":
            if self.qr_used:
                return "stop", LoginState(True, now + 900)
            return "allow_once", LoginState(True)
        raise ValueError("不支持的登录事件")


def record_event(root: Path, qq: str, event: str, now: float) -> str:
    """将取码额度持久化，重建 Worker 不会自动获得新的额度。"""
    if not qq.isascii() or not qq.isdigit():
        raise ValueError("无效的 QQ 标识")
    directory = root / 'login-pause'
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(root / 'login.sqlite3')) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('CREATE TABLE IF NOT EXISTS login(qq TEXT PRIMARY KEY, used INT, until REAL, blocked INT)')
        row = db.execute('SELECT used, until, blocked FROM login WHERE qq=?', (qq,)).fetchone()
        before = LoginState(*row) if row else LoginState()
        decision, state = before.transition(event, now)
        db.execute('INSERT OR REPLACE INTO login VALUES(?,?,?,?)', (qq, state.qr_used, state.paused_until, state.blocked))
    if state.paused_until > before.paused_until:
        marker = directory / f'{qq}.txt'
        marker.write_text(datetime.fromtimestamp(now).astimezone().isoformat(), encoding='utf-8')
    return decision
