"""提取精读片段的音轨，并在四台实例间复用官网 ASR 的转写。"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp

ASR_ENDPOINT = "https://api.deepseek.com/v1/tools/asr"
MAX_WAV_BYTES = int(7.8 * 1024 * 1024)
TTL_SECONDS = 7 * 86400
AUDIO_BUDGET = 150


class AudioTranscriber:
    def __init__(self, path: Path) -> None:
        self.path = path

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS asr_results (
                digest TEXT PRIMARY KEY, owner TEXT, text TEXT, expires REAL NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS asr_expiry ON asr_results(expires)")
            db.execute("DELETE FROM asr_results WHERE expires<=?", (time.time(),))

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=2)

    def _claim(self, digest: str, owner: str, lease: float) -> tuple[str | None, bool]:
        with closing(self._connect()) as db, db:
            now = time.time()
            row = db.execute("SELECT text FROM asr_results WHERE digest=? AND expires>?", (digest, now)).fetchone()
            if row is not None:
                return row[0], False
            db.execute("BEGIN IMMEDIATE")
            now = time.time()
            db.execute("DELETE FROM asr_results WHERE expires<=?", (now,))
            claimed = db.execute("INSERT OR IGNORE INTO asr_results VALUES (?, ?, NULL, ?)",
                                 (digest, owner, now + lease)).rowcount == 1
            row = db.execute("SELECT text FROM asr_results WHERE digest=?", (digest,)).fetchone()
            return row[0] if row else None, claimed

    def _finish(self, digest: str, owner: str, text: str | None) -> None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if text is None:
                db.execute("DELETE FROM asr_results WHERE digest=? AND owner=?", (digest, owner))
            else:
                db.execute("UPDATE asr_results SET owner=NULL,text=?,expires=? WHERE digest=? AND owner=?",
                           (text, time.time() + TTL_SECONDS, digest, owner))

    async def _chunk(self, client: aiohttp.ClientSession, endpoint: str, wav: bytes, timeout: float) -> str:
        digest = sha256(wav).hexdigest()
        owner = uuid4().hex
        while True:
            probe = asyncio.create_task(asyncio.to_thread(self._claim, digest, owner, timeout + 15))
            try:
                cached, claimed = await asyncio.shield(probe)
            except asyncio.CancelledError:
                outcome = (await asyncio.gather(probe, return_exceptions=True))[0]
                if isinstance(outcome, tuple) and outcome[1]:
                    await asyncio.to_thread(self._finish, digest, owner, None)
                raise
            if cached is not None:
                return cached
            if claimed:
                break
            await asyncio.sleep(0.4)
        text = None
        try:
            form = aiohttp.FormData()
            form.add_field("file", wav, filename="audio.wav", content_type="audio/wav")
            async with client.post(endpoint, data=form, allow_redirects=False) as response:
                if response.status != 200:
                    raise RuntimeError(f"官网 ASR 返回 HTTP {response.status}")
                payload = await response.json()
                result = payload.get("text") if isinstance(payload, dict) else None
                if not isinstance(result, str) and isinstance(payload, dict) and isinstance(payload.get("data"), dict):
                    result = payload["data"].get("text")
                if not isinstance(result, str):
                    raise RuntimeError("官网 ASR 未返回转写文本")
                text = result.strip()
                return text
        finally:
            await asyncio.to_thread(self._finish, digest, owner, text)

    async def transcribe(
        self, video: Path, folder: Path, ffmpeg: str, start: float, end: float,
        command: Callable[..., Awaitable[bytes]], *, endpoint: str, api_key: str,
        chunk_seconds: int, max_chunks: int, timeout: float,
    ) -> str:
        # 官网密钥只交给 HTTPS 官网，且请求禁用重定向与环境代理。
        try:
            url = urlsplit(endpoint)
            if (url.scheme != "https" or url.netloc.lower() not in {"api.deepseek.com", "api.deepseek.com:443"}
                    or url.path != "/v1/tools/asr" or url.query or url.fragment):
                return "ASR 地址须为 DeepSeek 官网语音识别接口。"
        except ValueError:
            return "ASR 地址格式无效。"
        lines: list[str] = []
        at = start
        try:
            async with asyncio.timeout(AUDIO_BUDGET), aiohttp.ClientSession(
                trust_env=False, timeout=aiohttp.ClientTimeout(total=timeout),
                headers={"Authorization": f"Bearer {api_key}"},
            ) as client:
                for index in range(max_chunks):
                    if at >= end:
                        break
                    stop = min(at + chunk_seconds, end)
                    label = f"[{at:.3f}–{stop:.3f} 秒]"
                    output = folder / f"audio-{index}.wav"
                    try:
                        await command([
                            ffmpeg, "-v", "error", "-nostdin", "-protocol_whitelist", "file,pipe",
                            "-ss", f"{at:.6f}", "-i", str(video), "-t", f"{stop - at:.6f}",
                            "-map", "0:a:0", "-vn", "-sn", "-ac", "1", "-ar", "16000",
                            "-sample_fmt", "s16", "-c:a", "pcm_s16le", "-f", "wav", str(output),
                        ], timeout=20)
                        if not 44 < output.stat().st_size <= MAX_WAV_BYTES:
                            raise RuntimeError("音频块为空或超过 7.8 MiB")
                        text = await self._chunk(client, endpoint, output.read_bytes(), timeout)
                        lines.append(f"{label} {text or '未识别到语音'}")
                    except RuntimeError as exc:
                        lines.append(f"{label} 未转写（{exc}）")
                        at = stop
                        break
                    except (OSError, ValueError, aiohttp.ClientError, sqlite3.Error, TimeoutError) as exc:
                        lines.append(f"{label} 未转写（{type(exc).__name__}）")
                        at = stop
                        break
                    finally:
                        output.unlink(missing_ok=True)
                    at = stop
        except TimeoutError:
            lines.append("已达到本次音频转写时间上限。")
        if at < end:
            lines.append(f"[{at:.3f}–{end:.3f} 秒] 未转写。")
        return "\n".join(lines)
