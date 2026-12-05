from __future__ import annotations

from dataclasses import dataclass
from ipaddress import ip_address
from urllib.parse import urlsplit

import asyncio
import json


@dataclass(frozen=True)
class GameStatus:
    ready: bool
    summary: str


def validate_bridge_url(url: str) -> None:
    if not url:
        return
    parts = urlsplit(url)
    host = parts.hostname
    if (
        parts.scheme != "ws" or host is None or parts.port is None or parts.port == 0
        or parts.username is not None or parts.password is not None
        or parts.path not in ("", "/") or parts.query or parts.fragment
        or not (host == "localhost" or ip_address(host).is_loopback)
    ):
        raise ValueError("bridge_url 须为本机回环 WebSocket 地址，或留空关闭探测")


async def probe_game(url: str, token: str) -> GameStatus:
    """只读取桥连接状态和游戏是否已进入存档。"""
    if not url:
        return GameStatus(True, "桥探测已关闭")
    from websockets.asyncio.client import connect
    from websockets.exceptions import WebSocketException

    try:
        async with asyncio.timeout(4), connect(url, proxy=None, open_timeout=2, close_timeout=0.5,
                                               ping_interval=None, max_size=64 * 1024) as socket:
            hello = {"type": "peer-hello", "protocol": 1, "botId": "qqbot-shapez-autoplay-probe"}
            if token:
                hello["token"] = token
            await socket.send(json.dumps(hello))
            greeting = json.loads(await socket.recv())
            if not isinstance(greeting, dict) or greeting.get("type") != "peer-hello-ok" or greeting.get("protocol") != 1:
                return GameStatus(False, "Shapez 桥未确认握手")

            async def request(payload: dict) -> dict:
                await socket.send(json.dumps(payload))
                while True:
                    message = json.loads(await socket.recv())
                    if not isinstance(message, dict):
                        raise ValueError("桥响应须为对象")
                    if message.get("type") != "peer-response" or message.get("id") != payload["id"]:
                        continue
                    result = message.get("result")
                    if message.get("ok") is not True or not isinstance(result, dict):
                        raise ValueError("桥未返回可用状态")
                    return result

            bridge = await request({"type": "peer-status", "id": 1})
            if bridge.get("connected") is not True:
                return GameStatus(False, "Shapez 游戏未连接到桥")
            game = await request({"type": "peer-call", "id": 2, "method": "status", "timeoutMs": 1500})
            if game.get("hasSave") is not True:
                return GameStatus(False, "Shapez 已连接，等待进入存档")
            return GameStatus(True, "Shapez 已连接并进入存档")
    except (OSError, TimeoutError, ValueError, WebSocketException):
        return GameStatus(False, "Shapez 游戏状态不可用，请检查守护桥、连接与本机配置")
