"""把共用聊天配置写入账号清单中的 MaiBot 实例。"""

from collections.abc import Mapping, MutableMapping
from copy import deepcopy
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

import argparse
import json
import sys
import tomllib

import tomlkit
from tomlkit.items import AoT


ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "deployment/maibot/chat-config.toml"


def merge_config(config: MutableMapping[str, Any], values: Mapping[str, Any]) -> None:
    for key, value in values.items():
        if isinstance(value, dict) and isinstance(config.get(key), MutableMapping):
            merge_config(config[key], value)
        elif config.get(key) != value:
            config[key] = value


def plan_update(path: Path, update: Mapping[str, Any], accounts_qq: str = "") -> tuple[bytes, bytes]:
    original = path.read_bytes()
    bom = b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b""
    config = tomlkit.parse(original.decode("utf-8-sig"))
    bot = config.get("bot")
    if accounts_qq and (not isinstance(bot, Mapping) or str(bot.get("qq_account")) != accounts_qq):
        raise ValueError(f"{path.relative_to(ROOT)} 的机器人 QQ 与账号清单不一致")
    merge_config(config, update)
    return original, bom + config.as_string().encode("utf-8")


def plan_model_update(path: Path, policy: Mapping[str, Any]) -> tuple[bytes, bytes]:
    original = path.read_bytes()
    bom = b"\xef\xbb\xbf" if original.startswith(b"\xef\xbb\xbf") else b""
    config = tomlkit.parse(original.decode("utf-8-sig"))
    merge_config(config, policy["model"])
    providers = config["api_providers"]
    models = config["models"]
    if not isinstance(providers, AoT) or not isinstance(models, AoT):
        raise ValueError(f"{path.relative_to(ROOT)} 的 provider 和模型必须使用数组表")
    providers_by_name = {provider["name"]: provider for provider in providers.body}
    model_settings = policy["model_settings"]
    model_name_settings = policy.get("model_name_settings", {})
    provider_settings = policy["provider_settings"]

    models_by_name = {model["name"]: model for model in models.body}
    if "deepseek-flash-reply" in model_name_settings and "deepseek-flash-reply" not in models_by_name:
        base = models_by_name.get("deepseek-flash")
        if base is None or base["api_provider"] not in providers_by_name:
            raise ValueError(f"{path.relative_to(ROOT)} 缺少可用的 deepseek-flash，无法补齐回复别名")
        # 模型条目只引用本机 provider，复制时沿用视觉、串流与其他模型字段。
        reply = deepcopy(base)
        reply["name"] = "deepseek-flash-reply"
        models.append(reply)

    for model in models.body:
        identifier = model["model_identifier"]
        merge_config(model, model_settings.get(identifier, {}))
        merge_config(model, model_name_settings.get(model["name"], {}))
        if identifier in provider_settings:
            merge_config(providers_by_name[model["api_provider"]], provider_settings[identifier])
    return original, bom + config.as_string().encode("utf-8")


def write_config(path: Path, original: bytes, updated: bytes) -> None:
    if path.read_bytes() != original:
        raise ValueError(f"{path.relative_to(ROOT)} 已被其他程序修改，请重新同步")
    with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as file:
        temp_path = Path(file.name)
    try:
        temp_path.write_bytes(updated)
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description="同步四个 MaiBot 实例的共用聊天配置")
    parser.add_argument("--check", action="store_true", help="仅列出与共用配置有差异的文件")
    args = parser.parse_args()
    with POLICY.open("rb") as file:
        policy = tomllib.load(file)
    accounts = json.loads((ROOT / "napcat/accounts.json").read_text(encoding="utf-8-sig"))["accounts"]
    pending = {}
    try:
        bot_account_ids = [account["qq"] for account in accounts if account["framework"]["name"].startswith("maibot-")]
        for account in accounts:
            framework = account["framework"]
            if framework["startScript"] != "scripts/frameworks/start-maibot.ps1":
                continue
            instance = ROOT / framework["root"]
            bot_path = instance / "config/bot_config.toml"
            model_path = instance / "config/model_config.toml"
            bot_qq = account["qq"]
            pending[bot_path] = plan_update(bot_path, policy["bot"], accounts_qq=bot_qq)
            pending[model_path] = plan_model_update(model_path, policy)
            for name, values in policy["plugins"].items():
                if name == "qqbot_common":
                    routing = values["routing"]
                    values = {**values, "routing": {
                        **routing, "bot_account_ids": bot_account_ids,
                        "database_path": (ROOT / routing["database_path"]).as_posix(),
                    }}
                elif name == "qqbot_proactive":
                    proactive = values["proactive"]
                    values = {**values, "proactive": {
                        **proactive, "bot_account_ids": bot_account_ids,
                        "group_share_database_path": (ROOT / proactive["group_share_database_path"]).as_posix(),
                    }}
                elif name == "org_orge-8_better-diary":
                    export = values["export"]
                    workspace = ROOT / "data" / account["target"] / "workspace"
                    values = {**values, "export": {**export, "directory": (workspace / export["directory"]).as_posix()}}
                path = instance / "plugins" / name / "config.toml"
                pending[path] = plan_update(path, values)

        changed = {path: contents for path, contents in pending.items() if contents[0] != contents[1]}
        for path, (_, updated) in changed.items():
            try:
                tomllib.loads(updated.decode("utf-8-sig"))
            except tomllib.TOMLDecodeError:
                raise ValueError(f"{path.relative_to(ROOT)} 的更新结果无法解析") from None
        for path, (original, updated) in changed.items():
            if not args.check:
                write_config(path, original, updated)
            print(path.relative_to(ROOT))
    except (OSError, ValueError, KeyError) as error:
        print(f"同步失败：{error}", file=sys.stderr)
        return 1

    if not changed:
        print("各 MaiBot 实例已与共用聊天配置一致。")
    return int(args.check and bool(changed))


if __name__ == "__main__":
    raise SystemExit(main())
