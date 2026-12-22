"""生成纯离线 OneBot 配置。没有启动、端口探测、下载或登录操作。"""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TARGETS = {"yunqi", "yelin", "lanling", "fengling"}


def client_profile() -> dict:
    """静态规划不授予登录或写权限，已解包时检查版本和入口是否匹配。"""
    version = "9.9.38-55723"
    directory = "runtime/qq-9.9.38/Files"
    root = ROOT / "negiqhook" / directory
    entry = "./application.asar/app_launcher/index.js"
    if root.exists():
        versions = root / "versions"
        config = json.loads((versions / "config.json").read_text(encoding="utf-8-sig"))
        app = versions / version / "resources/app"
        package = json.loads((app / "package.json").read_text(encoding="utf-8-sig"))
        expected = {"version": version, "main": entry, "platform": "win32", "eleArch": "x64"}
        if config["curVersion"] != version or any(package.get(k) != v for k, v in expected.items()):
            raise ValueError("隔离 QQ 的构建号、平台或入口不匹配")
        for file in (root / "QQ.exe", versions / version / "QQNT.dll", app / "wrapper.node", app / "application.asar"):
            if not file.is_file() or not file.stat().st_size:
                raise ValueError(f"隔离 QQ 文件缺失或为空 {file.name}")
    return {"version": version, "directory": directory, "entry": entry, "available": root.exists(),
            "tested": False, "writesEnabled": False}


def profiles(manifest: Path):
    accounts = json.loads(manifest.read_text(encoding="utf-8-sig"))["accounts"]
    if len(accounts) != len(TARGETS) or {a["target"] for a in accounts} != TARGETS:
        raise ValueError("账号清单与四个目标不一致")
    if len({str(a["qq"]) for a in accounts}) != len(accounts):
        raise ValueError("账号重复")
    ports = [a[k] for a in accounts for k in ("oneBotPort", "napcatWebuiPort")]
    if len(set(ports)) != len(ports) or not all(type(p) is int and 0 < p <= 65535 for p in ports):
        raise ValueError("端口无效或冲突")
    client = client_profile()
    for a in accounts:
        target = a["target"]
        if a["connectionMode"] != "forward-server" or a["framework"]["root"] != f"maibot-{target}":
            raise ValueError(f"{target} 的框架归属或连接方向不匹配")
        yield target, {
            "target": target, "qq": a["qq"], "loginEnabled": False, "client": client.copy(),
            "panel": {"host": "127.0.0.1", "port": a["napcatWebuiPort"]},
            "paths": {name: f"instances/{target}/{name}" for name in ("profile", "data", "user-data", "media")},
            "network": {
                "version": 1, "satori": {"enable": False},
                "onebot": {
                    "enable": True, "messagePostFormat": "array", "reportSelfMessage": False,
                    "heartbeatInterval": 30000,
                    "networks": [{"type": "wsServer", "role": "universal", "name": a["connectionName"],
                                  "host": "127.0.0.1", "port": a["oneBotPort"], "enable": True}],
                },
            },
        }


if __name__ == "__main__":
    out = ROOT / "negiqhook/offline"
    out.mkdir(exist_ok=True)
    for target, profile in profiles(ROOT / "napcat/accounts.json"):
        path = out / f"{target}.json"
        path.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(target, profile["panel"]["port"], profile["network"]["onebot"]["networks"][0]["port"])
