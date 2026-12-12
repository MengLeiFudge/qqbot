from contextlib import closing
from pathlib import Path
import sqlite3


class GroupSilence:
    """四台按最后一条真人发言的 QQ 时间共用一个发送额度。"""

    def __init__(self, path: Path) -> None:
        self._path = path

    def prepare(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self._path, timeout=2.0)) as conn, conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS group_silence (
                    group_id TEXT PRIMARY KEY,
                    human_at INTEGER NOT NULL,
                    shared INTEGER NOT NULL DEFAULT 0
                )
            """)

    def observe_human(self, group_id: str, human_at: int) -> None:
        with closing(sqlite3.connect(self._path, timeout=0.5)) as conn, conn:
            conn.execute("""
                INSERT INTO group_silence (group_id, human_at) VALUES (?, ?)
                ON CONFLICT(group_id) DO UPDATE SET human_at = excluded.human_at, shared = 0
                WHERE excluded.human_at > group_silence.human_at
            """, (group_id, human_at))

    def claim_share(self, group_id: str, human_at: int) -> bool:
        # 发送结果可能未知，先持久占用。只有下一次真人发言才重新开放额度。
        with closing(sqlite3.connect(self._path, timeout=0.5)) as conn, conn:
            result = conn.execute("""
                UPDATE group_silence SET shared = 1
                WHERE group_id = ? AND human_at = ? AND shared = 0
            """, (group_id, human_at))
            return result.rowcount == 1
