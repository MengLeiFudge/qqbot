"""在 127.0.0.1:8799 提供实时表情审核。"""

import argparse
import base64
import json
import logging
import socket
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from urllib.error import URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4

from PIL import Image

from .library import ReviewLibrary, read_json, valid_component
from .policy import NORMAL_CATEGORIES

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / "data" / "local" / "meme-review"
LIBRARY = ROOT / "data" / "shared" / "meme_manager"
PAGE = Path(__file__).with_name("index.html")
HOST, PORT = "127.0.0.1", 8799
URL = f"http://{HOST}:{PORT}"
ACTIONS = {"approve", "delete", "private", "caption", "move", "reclassify", "restore"}
LOG = logging.getLogger(__name__)


def open_library() -> ReviewLibrary:
    # 直接加载独立的存储模块，复用机器人正在使用的索引锁协议。
    path = ROOT / "plugins" / "maibot" / "qqbot_meme" / "storage.py"
    spec = spec_from_file_location("qqbot_meme_storage", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载表情库存储模块：{path}")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    if not (LIBRARY / "meme_index.json").is_file():
        raise FileNotFoundError(f"共享图库索引不存在：{LIBRARY}")
    return ReviewLibrary(module.MemeStore(LIBRARY), STATE / "review_applied.log")


def jpeg(content: bytes, size: int, quality: int) -> bytes:
    with Image.open(BytesIO(content)) as image, image.convert("RGB") as rgb:
        rgb.thumbnail((size, size))
        with BytesIO() as output:
            rgb.save(output, format="JPEG", quality=quality)
            return output.getvalue()


class Classifier:
    def __init__(self, library: ReviewLibrary, config: dict) -> None:
        self.library = library
        self.base, self.key, self.model = (str(config.get(field) or "") for field in ("base_url", "api_key", "model"))

    def __call__(self, content: bytes) -> str:
        if not (self.base and self.key and self.model):
            return ""
        labels = self.library.store.categories()
        options = [f"{name}={labels[name]['label']}" if labels.get(name, {}).get("label") else name
                   for name in NORMAL_CATEGORIES]
        question = "给这张表情包选最合适的分类，只能从下面选一个，只回复分类代码：\n" + "\n".join(options)
        encoded = base64.b64encode(jpeg(content, 384, 75)).decode("ascii")
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": question},
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}},
            ]}],
            "max_tokens": 200,
            "temperature": 0,
        }
        request = Request(
            self.base.rstrip("/") + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.key}",
                "x-opencode-session": f"qqbot:meme-review:{uuid4().hex}",
                "User-Agent": "QQBot-MemeReview/1.0",
            },
            method="POST",
        )
        for _ in range(2):
            try:
                with urlopen(request, timeout=45) as response:
                    body = json.load(response)
                text = str((body.get("choices") or [{}])[0].get("message", {}).get("content") or "")
            except (URLError, OSError, ValueError, TypeError, AttributeError) as exc:
                LOG.warning("图片分类请求失败：%s", type(exc).__name__)
                continue
            for name in NORMAL_CATEGORIES:
                if name in text:
                    return name
        return ""


def item_key(value: object) -> tuple[str, str] | None:
    if isinstance(value, str):
        category, _, filename = value.partition("/")
        if valid_component(category) and valid_component(filename):
            return category, filename
    return None


class ReviewServer(ThreadingHTTPServer):
    allow_reuse_address = False

    def __init__(self, library: ReviewLibrary) -> None:
        self.library = library
        super().__init__((HOST, PORT), Handler)

    def server_bind(self) -> None:
        if sys.platform == "win32":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


class Handler(BaseHTTPRequestHandler):
    @property
    def library(self) -> ReviewLibrary:
        assert isinstance(self.server, ReviewServer)
        return self.server.library

    def log_message(self, format, *args) -> None:
        pass

    def _send(self, code: int, body: bytes, content_type: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, body: dict, code: int = 200) -> None:
        self._send(code, json.dumps(body, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        try:
            if url.path in ("/", "/index.html"):
                self._send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            elif url.path == "/data":
                self._json(self.library.data())
            elif url.path in ("/thumb", "/img"):
                key = item_key((parse_qs(url.query).get("k") or [""])[0])
                if key is None:
                    self.send_error(400, "bad key")
                    return
                content = self.library.image_bytes(*key)
                if url.path == "/thumb":
                    self._send(200, jpeg(content, 420, 78), "image/jpeg")
                else:
                    self._send(200, content, "application/octet-stream")
            else:
                self.send_error(404)
        except FileNotFoundError:
            self.send_error(404)
        except (OSError, ValueError, TypeError):
            LOG.exception("读取审核数据失败")
            self.send_error(500)

    def do_POST(self) -> None:
        if urlsplit(self.path).path != "/action":
            self.send_error(404)
            return
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if host not in {f"{HOST}:{PORT}", f"localhost:{PORT}"} or (origin and origin != f"http://{host}"):
            self.send_error(403)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_error(415)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 64 * 1024:
                raise ValueError("bad body length")
            body = json.loads(self.rfile.read(length))
            if not isinstance(body, dict):
                raise ValueError("bad body")
        except (ValueError, UnicodeError):
            self.send_error(400, "bad body")
            return
        key = item_key(body.get("k"))
        action = body.get("action")
        if key is None or not isinstance(action, str) or action not in ACTIONS:
            self.send_error(400, "bad action or key")
            return
        try:
            outcome = self.library.action(*key, body)
        except Exception as exc:
            LOG.exception("执行审核动作失败：%s", action)
            outcome = f"error:{type(exc).__name__}"
        self._json({"outcome": outcome, "target": "后台分类中" if action == "restore" else ""})


def run_queue(library: ReviewLibrary, classify: Classifier, stop: threading.Event) -> None:
    while not stop.wait(5):
        for action in ("restore", "reclassify"):
            library.process_queue(action, classify, stop)


def main() -> None:
    parser = argparse.ArgumentParser(description="启动本机表情审核网页")
    parser.add_argument("--no-browser", action="store_true", help="启动后不打开浏览器")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    STATE.mkdir(parents=True, exist_ok=True)
    library = open_library()
    config = read_json(STATE / "vision.json", {})
    if not isinstance(config, dict):
        raise ValueError("图片分类配置应为 JSON 对象")
    classify = Classifier(library, config)
    stop = threading.Event()
    with ReviewServer(library) as server:
        LOG.info("表情审核已启动 %s", URL)
        worker = threading.Thread(target=run_queue, args=(library, classify, stop))
        worker.start()
        if not args.no_browser:
            threading.Thread(target=webbrowser.open, args=(URL,), daemon=True).start()
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            worker.join()


if __name__ == "__main__":
    main()
