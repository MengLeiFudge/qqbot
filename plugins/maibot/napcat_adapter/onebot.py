"""仅在显式选择 qqproto 时转换 OneBot 线上的动作名和字段。"""

ALIASES = {
    "delete_group_file": "del_group_file",
    "delete_group_folder": "delete_group_file_folder",
    "_del_group_notice": "del_group_notice",
    "_send_group_notice": "send_group_notice",
    "_get_group_notice": "get_group_notice",
    "delete_essence_msg": "unset_essence_msg",
}


def adapt_action(provider: str, action: str, params: dict) -> tuple[str, dict]:
    if provider != "negiqhook":
        return action, params
    if action in {"send_group_forward_msg", "send_private_forward_msg"} and "message" in params:
        params = params.copy()
        params.setdefault("messages", params.pop("message"))
    # 入站 forward 段的 id 是资源标识。qqproto 的 message_id 则指本地消息序号。
    if action == "get_forward_msg" and "message_id" in params and not {"id", "forward_id"}.intersection(params):
        params = params.copy()
        params["id"] = params.pop("message_id")
    return ALIASES.get(action, action), params


def adapt_response(provider: str, action: str, response: dict, now: float) -> dict:
    """qqproto 返回禁言剩余秒数，MaiBot 按 Unix 到期时间处理。"""
    if provider != 'negiqhook' or response.get('status') != 'ok':
        return response
    if action not in {'get_group_member_info', 'get_group_member_list'}:
        return response
    data = response.get('data')
    for member in data if isinstance(data, list) else [data]:
        if isinstance(member, dict):
            seconds = member.get('shut_up_remaining')
            if type(seconds) is int and seconds >= 0:
                member['shut_up_timestamp'] = int(now) + seconds if seconds else 0
    return response
