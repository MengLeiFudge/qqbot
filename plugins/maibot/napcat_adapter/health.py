"""四台 OneBot 实例共享的掉线记录与主人私聊告警。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import time
import tomllib
from contextlib import closing
from datetime import datetime
from pathlib import Path

GRACE = 90
RECOVERY = 60
COOLDOWN = 1800
EXT_BOOT_GRACE = 180
EXT_STALE_SEC = 150
EXT_HEAL_COOLDOWN = 600
EXT_HEAL_MAX_PER_HOUR = 3
NAMES = {"yunqi": "云栖", "yelin": "夜凛", "lanling": "蓝铃", "fengling": "风铃"}
REASONS = {
    "lost": "OneBot 连接持续中断",
    "stale": "未收到在线心跳，可能是框架或协议端停止",
    "offline": "QQ 心跳报告离线",
    "notice": "协议端通知 QQ 已下线",
    "kicked": "协议端提示被踢或强制下线",
    "restricted": "协议端提示账号疑似受限",
    "pause": "扫码已暂停，请人工检查",
}
URGENT = {"notice", "kicked", "restricted", "pause"}


def signal(payload: dict) -> str:
    if payload.get("post_type") == "meta_event" and payload.get("meta_event_type") == "heartbeat":
        status = payload.get("status")
        if isinstance(status, dict):
            if status.get("online") is False:
                return "offline"
            if status.get("online") is True and status.get("good", True) is True:
                return "ok"
    if payload.get("post_type") == "notice" and payload.get("notice_type") in {"bot_offline", "offline"}:
        # 原始提示可能携带隐私数据，只使用固定分类生成私聊文案。
        info = " ".join(str(payload.get(k, "")) for k in ("info", "reason", "message", "sub_type")).lower()
        if any(word in info for word in ("冻结", "限制", "封禁", "违规", "frozen")):
            return "restricted"
        if any(word in info for word in ("被踢", "强制", "顶号", "其他设备", "kick")):
            return "kicked"
        return "notice"
    return ""


class HealthStore:
    def __init__(self, root: Path, accounts: dict[str, str]):
        self.root = root
        self.accounts = accounts
        self.path = root / "data/shared/bot_health.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS health (
                target TEXT PRIMARY KEY, last_ok REAL DEFAULT 0, down REAL DEFAULT 0,
                reason TEXT DEFAULT '', recovery REAL DEFAULT 0, pause REAL DEFAULT 0,
                claimed TEXT DEFAULT '', last_claim REAL DEFAULT 0, result TEXT DEFAULT '')""")

    def _pauses(self, now: float):
        for target, qq in self.accounts.items():
            for provider in ("napcat", "negiqhook"):
                marker = self.root / provider / "data/login-pause" / f"{qq}.txt"
                try:
                    stamp = datetime.fromisoformat(marker.read_text(encoding="utf-8-sig").strip()).timestamp()
                except (OSError, ValueError, OverflowError):
                    continue
                if 0 <= now - stamp < 900:
                    yield target, stamp, "pause"

    def tick(self, target: str, events: list[tuple[float, str]], now: float, can_send: bool):
        updates = list(self._pauses(now)) + [(target, stamp, kind) for stamp, kind in events]
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN IMMEDIATE")
            for key, stamp, kind in sorted(updates, key=lambda event: event[1]):
                db.execute("INSERT OR IGNORE INTO health(target) VALUES (?)", (key,))
                row = db.execute("SELECT * FROM health WHERE target=?", (key,)).fetchone()
                if stamp < row["last_ok"] or stamp < row["down"] or stamp < row["pause"]:
                    continue
                if kind == "ok":
                    db.execute("UPDATE health SET last_ok=? WHERE target=?", (stamp, key))
                    if row["down"]:
                        since = row["recovery"] or stamp
                        if stamp - row["last_ok"] >= GRACE:
                            since = stamp
                        if stamp - since >= RECOVERY or (not row["claimed"] and row["reason"] not in URGENT):
                            db.execute("UPDATE health SET down=0, reason='', recovery=0, claimed='', result='' WHERE target=?", (key,))
                        else:
                            db.execute("UPDATE health SET recovery=? WHERE target=?", (since, key))
                    continue
                if kind == "pause":
                    if stamp <= row["pause"]:
                        continue
                    db.execute("UPDATE health SET pause=? WHERE target=?", (stamp, key))
                if (row["reason"] == "restricted" or
                        (row["reason"] == "kicked" and kind != "restricted") or
                        (row["reason"] in URGENT and kind not in URGENT) or
                        (row["reason"] and kind == "lost")):
                    kind = row["reason"]
                db.execute("UPDATE health SET down=?, reason=?, recovery=0 WHERE target=?",
                           (row["down"] or stamp, kind, key))

            # 框架进程消失时没有断连回调，幸存端从最后一条真实心跳推断。
            db.execute("""UPDATE health SET down=last_ok, reason='stale'
                          WHERE down=0 AND last_ok>0 AND last_ok<=?""", (now - GRACE,))
            if not can_send:
                return None
            sender = db.execute("SELECT * FROM health WHERE target=?", (target,)).fetchone()
            if not sender or sender["down"] or not 0 <= now - sender["last_ok"] < GRACE:
                return None
            for row in db.execute("SELECT * FROM health WHERE down>0 AND claimed='' ORDER BY down"):
                key = row["target"]
                if key == target or key not in self.accounts or (row["last_claim"] and now - row["last_claim"] < COOLDOWN):
                    continue
                if row["reason"] not in URGENT and now - row["down"] < GRACE:
                    continue
                # 提交认领后才尝试网络发送。超时和进程崩溃都不能证明对方未收到。
                db.execute("UPDATE health SET claimed=?, last_claim=?, result='unknown' WHERE target=?",
                           (target, now, key))
                when = datetime.fromtimestamp(row["down"]).strftime("%Y-%m-%d %H:%M:%S")
                label = "最后在线" if row["reason"] == "stale" else "首次异常"
                reason = REASONS[row["reason"]]
                if row["reason"] != "pause" and row["pause"] >= row["down"]:
                    reason += "，扫码已暂停"
                text = f"掉线提醒：{NAMES[key]}（{self.accounts[key]}）\n{label}：{when}\n原因：{reason}"
                return key, text
        return None

    def finish(self, key: str, stamp: float, result: str) -> None:
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            if result == "not_started":
                db.execute("UPDATE health SET claimed='', last_claim=0, result='' WHERE target=? AND last_claim=?",
                           (key, stamp))
            else:
                db.execute("UPDATE health SET result=? WHERE target=? AND last_claim=?", (result, key, stamp))


class ExtRunnerWatchdog:
    """在核心插件组内监视本机扩展插件组存活状态，失联时仅重启 MaiBot 后端不碰 QQ/NegiQhook。"""

    def __init__(self, instance: Path, target: str, logger):
        self.instance = instance
        self.root = instance.parent
        self.target = target
        self.logger = logger
        self.started_at = time.time()
        self.heartbeat_path = instance / ".runtime" / "ext_runner.heartbeat"
        self.heal_state_path = instance / ".runtime" / "ext_heal.json"
        self.alerted_outage = False
        self.last_trigger = 0.0

    def _read_heartbeat(self) -> float:
        try:
            return float(self.heartbeat_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return 0.0

    def _recent_heals(self, now: float) -> list[float]:
        try:
            data = json.loads(self.heal_state_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [float(t) for t in data if isinstance(t, (int, float)) and 0 <= now - float(t) < 3600]
        except (OSError, ValueError, TypeError):
            pass
        return []

    def _record_heal(self, history: list[float], now: float) -> None:
        self.heal_state_path.parent.mkdir(parents=True, exist_ok=True)
        self.heal_state_path.write_text(json.dumps([*history, now]), encoding="utf-8")

    def _spawn_maibot_restart(self) -> bool:
        script = self.root / "scripts" / "frameworks" / "start-maibot.ps1"
        if not script.is_file():
            self.logger.error(f"扩展组自愈失败：缺少启动脚本 {script}")
            return False
        ps_cmd = (
            "$s = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly; "
            f"$c = 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File \"{script}\" -ProjectRoot \"{self.instance}\" -ForceRestart -SkipInstall'; "
            "Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ "
            f"CommandLine = $c; CurrentDirectory = '{self.root}'; ProcessStartupInformation = $s "
            "} | Out-Null"
        )
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
            capture_output=True,
            timeout=15,
            creationflags=creationflags,
        )
        return proc.returncode == 0

    def check(self, now: float, online: bool) -> str | None:
        if now - self.started_at < EXT_BOOT_GRACE:
            return None
        last_hb = self._read_heartbeat()
        if last_hb > 0 and now - last_hb <= EXT_STALE_SEC:
            self.alerted_outage = False
            return None
        if not online or now - self.last_trigger < EXT_HEAL_COOLDOWN:
            return None
        history = self._recent_heals(now)
        if history and now - history[-1] < EXT_HEAL_COOLDOWN:
            return None
        if len(history) >= EXT_HEAL_MAX_PER_HOUR:
            if self.alerted_outage:
                return None
            self.alerted_outage = True
            return (
                f"异常提醒：{NAMES[self.target]} 扩展插件组持续失联，1 小时内已达自动重启上限"
                f"（{EXT_HEAL_MAX_PER_HOUR} 次），当前 QQ 在线但无法回复，请人工检查。"
            )
        self.last_trigger = now
        self._record_heal(history, now)
        self.logger.warning(
            f"{NAMES[self.target]} 扩展插件组心跳超时（超过 {EXT_STALE_SEC}s），"
            "自动触发 MaiBot 后端重启以恢复（不重启 QQ/NegiQhook）"
        )
        if not self._spawn_maibot_restart():
            if not self.alerted_outage:
                self.alerted_outage = True
                return f"异常提醒：{NAMES[self.target]} 扩展插件组失联且自动重启拉起失败，请人工检查。"
        return None


class HealthMonitor:
    def __init__(self, transport, logger):
        self.transport = transport
        self.logger = logger
        self.events = []
        self.online = False
        self.qq = ""
        self.task = None

    def start(self, server) -> None:
        instance = Path(__file__).resolve().parents[2]
        target = instance.name.removeprefix("maibot-")
        if target not in NAMES or instance.name != f"maibot-{target}" or server.host != "127.0.0.1":
            return
        self.qq = ""
        self.events = [(time.time(), "lost")]
        self.online = False
        self.task = asyncio.create_task(self._run(instance, target, server), name="onebot.health")

    def observe(self, payload: dict) -> None:
        kind = signal(payload)
        if not kind or not self.task or self.task.done():
            return
        if not self.qq or str(payload.get("self_id", "")) != self.qq:
            self.online = False
            return
        self.online = kind == "ok"
        self.events.append((time.time(), kind))

    def disconnected(self) -> None:
        self.online = False
        if self.task and (not self.events or self.events[-1][1] != "lost"):
            self.events.append((time.time(), "lost"))

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        self.online = False

    async def _run(self, instance, target, server):
        root = instance.parent
        try:
            manifest = json.loads((root / "napcat/accounts.json").read_text(encoding="utf-8-sig"))
            accounts = {a["target"]: a for a in manifest["accounts"] if a["target"] in NAMES}
            if server.connection_id != target or accounts[target]["oneBotPort"] != server.port:
                raise ValueError("账号端口不一致")
            ids = {key: str(a["qq"]) for key, a in accounts.items()}
            self.qq = ids[target]
            store = await asyncio.to_thread(HealthStore, root, ids)
        except Exception as exc:
            self.logger.error(f"掉线监控初始化失败：{type(exc).__name__}")
            return
        warned = False
        ext_watchdog = ExtRunnerWatchdog(instance, target, self.logger)
        while True:
            try:
                owner = self._owner(instance, ids)
                if not owner and not warned:
                    self.logger.warning("主人身份未配置或无效，仅记录 OneBot 状态")
                    warned = True
                now = time.time()
                pending = self.events[:]
                alert = await asyncio.to_thread(store.tick, target, pending, now, bool(owner and self.online))
                del self.events[:len(pending)]
                if alert and not self.online:
                    await asyncio.to_thread(store.finish, alert[0], now, "not_started")
                elif alert:
                    key, text = alert
                    response = await self.transport.call_action("send_private_msg", {
                        "user_id": int(owner), "message": [{"type": "text", "data": {"text": text}}],
                    })
                    ok = response.get("status") == "ok" and response.get("retcode", 0) == 0
                    await asyncio.to_thread(store.finish, key, now, "sent" if ok else "rejected")
                    if not ok:
                        self.logger.warning(f"{NAMES[key]}的掉线提醒被协议端拒绝")
                ext_alert = await asyncio.to_thread(ext_watchdog.check, now, self.online)
                if ext_alert and owner and self.online:
                    await self.transport.call_action("send_private_msg", {
                        "user_id": int(owner), "message": [{"type": "text", "data": {"text": ext_alert}}],
                    })
            except Exception as exc:
                self.logger.warning(f"掉线监控或通知失败：{type(exc).__name__}")
            await asyncio.sleep(5)

    @staticmethod
    def _owner(instance, ids) -> str:
        try:
            path = instance / "plugins/qqbot_identity/config.toml"
            config = tomllib.loads(path.read_text(encoding="utf-8-sig"))
            owner = str(config["identity"]["owner_qq"]).strip()
            if owner.isascii() and owner.isdigit() and not owner.startswith("0") and owner not in ids.values():
                return owner
        except (OSError, KeyError, ValueError, TypeError):
            pass
        return ""
