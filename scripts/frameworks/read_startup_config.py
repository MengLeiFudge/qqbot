"""读取当前 MaiBot 实例的启动身份、WebUI 端口与已启用本机服务，不加载框架。"""

from pathlib import Path

import json
import sys
import tomllib


_YUNQI_QQ = "1443944862"
_DSP_INDEX_PORT = 8081


def _load_toml(path: Path) -> dict:
    with path.open("rb") as file:
        return tomllib.load(file)


def _read_local_services(project_root: Path, qq_account: str) -> list[dict]:
    """根据本机已启用插件配置推导必须就绪的回环 HTTP 服务。"""
    services: list[dict] = []

    artifact_path = project_root / "plugins" / "qqbot_artifact" / "config.toml"
    if artifact_path.is_file():
        artifact_cfg = _load_toml(artifact_path)
        if artifact_cfg.get("plugin", {}).get("enabled") is True:
            listener = artifact_cfg.get("listener", {})
            account_self_id = str(listener.get("account_self_id", "")).strip()
            owner_self_id = str(listener.get("owner_self_id", _YUNQI_QQ)).strip()
            if account_self_id and owner_self_id and account_self_id == owner_self_id:
                host = str(listener.get("host", "127.0.0.1")).strip().lower() or "127.0.0.1"
                port = listener.get("port", 8080)
                if type(port) is not int or not 1 <= port <= 65535:
                    raise ValueError(f"{artifact_path}: listener.port 必须为 1–65535 的整数")
                url_host = f"[{host}]" if ":" in host else host
                services.append(
                    {
                        "name": "qqbot_artifact",
                        "port": port,
                        "url": f"http://{url_host}:{port}/healthz",
                        "require_ok": True,
                    }
                )

    dsp_path = project_root / "plugins" / "qqbot_dsp_index" / "config.toml"
    if dsp_path.is_file():
        dsp_cfg = _load_toml(dsp_path)
        if dsp_cfg.get("plugin", {}).get("enabled") is True and qq_account == _YUNQI_QQ:
            services.append(
                {
                    "name": "qqbot_dsp_index",
                    "port": _DSP_INDEX_PORT,
                    "url": f"http://127.0.0.1:{_DSP_INDEX_PORT}/v1/knowledge/dsp/health",
                    "require_ok": False,
                }
            )

    return services


def main() -> None:
    """校验本机启动配置，仅输出启动器需要的非敏感字段。"""
    project_root = Path(sys.argv[1]).resolve()
    path = project_root / "config" / "bot_config.toml"
    config = _load_toml(path)
    bot = config["bot"]
    nickname = bot["nickname"]
    qq_account = str(bot.get("qq_account", "")).strip()
    host_path = project_root / "host" / "config.toml"
    if host_path.is_file():
        host_config = _load_toml(host_path)
        webui = host_config.get("webui", {})
        webui_source = host_path
    else:
        webui = config.get("webui", {})
        webui_source = path
    port = webui["port"]
    if not isinstance(nickname, str) or not nickname.strip():
        raise ValueError(f"{path}: bot.nickname 必须为非空字符串")
    if webui.get("enabled") is not True:
        raise ValueError(f"{webui_source}: 启动器要求 webui.enabled = true")
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError(f"{webui_source}: webui.port 必须为 1–65535 的整数")
    local_services = _read_local_services(project_root, qq_account)
    print(json.dumps({"nickname": nickname, "webui_port": port, "local_services": local_services}))


if __name__ == "__main__":
    main()
