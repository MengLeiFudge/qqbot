"""分类、审核原因与历史类别兼容。"""

import time

SCORE_VERSION = 1
DEFAULT_SCORE = {"cute": 20, "expressive": 15, "quality": 12, "usable": 15}
NORMAL_REASONS = {"over_quota", "replaced_by_new", "lost_to_library", "lost_boundary_rank"}

PRIVATE_RULE_CATEGORY = {
    "sexual_suggestive": "private_flirt",
    "undress_meme": "private_intimate",
    "sexual_explicit": "private_explicit",
}
PRIVATE_CATEGORY = "private_flirt"
PRIVATE_LABELS = {
    "private_flirt": ("暧昧调情", "调情、眼神、贴身但没露的图，适合发给对象；只能在跟主人聊天时发。"),
    "private_intimate": ("亲密接触", "睡衣、躺床、贴很近、脱衣梗这类亲密图；只能在跟主人聊天时发。"),
    "private_explicit": ("露点裸露", "明确露点或裸露；只能在跟主人聊天时发。"),
}

ARCHIVE_RULES = {
    "sexual_explicit": "露点或裸露",
    "sexual_suggestive": "性行为或强性暗示",
    "undress_meme": "脱衣、内衣或暴露梗",
    "gore": "恐怖血腥",
    "real_person": "真人照片",
    "screenshot": "聊天、评论或工作界面截图",
    "personal_info": "个人资料、证件或二维码",
    "ad": "广告或引流",
    "watermark": "水印盖住主体",
    "unrecognizable": "看不出情绪或糊到认不出",
    "low_quality": "画质低或压缩糊",
    "wrong_category": "分类不合适或不像表情包",
    "duplicate": "与库里已有图重复",
    "mockery": "嘲讽、阴阳怪气或内涵他人，不适合机器人用",
}

CATEGORY_QUOTAS = {
    "happy_cheer": 20,
    "angry_dislike": 20,
    "sad_cry": 20,
    "confused_stunned": 20,
    "awkward_silence": 20,
    "affection_kiss": 20,
    "see": 20,
    "confused_question": 12,
    "shocked_surprise": 12,
    "shy_flirt": 12,
    "fear_panic": 12,
    "disgust": 12,
    "tired_defeated": 12,
    "reject_no": 12,
    "agreement_yes": 12,
    "boss_worship": 6,
    "apology_sorry": 6,
    "private_flirt": 20,
    "private_intimate": 20,
    "private_explicit": 20,
}
NORMAL_CATEGORIES = tuple(name for name in CATEGORY_QUOTAS if name not in PRIVATE_LABELS)

CATEGORY_MERGES = {
    "angry": "angry_dislike",
    "confused": "confused_question",
    "surprised": "shocked_surprise",
    "sad": "sad_cry",
    "happy": "happy_cheer",
    "sigh": "tired_defeated",
    "shy": "shy_flirt",
    "sleep": "tired_defeated",
    "morning": "tired_defeated",
    "sleep_rest": "tired_defeated",
    "rest": "tired_defeated",
    "meow": "affection_kiss",
    "cute_begging_trade": "affection_kiss",
    "touch_rua": "affection_kiss",
    "polite_awkward_smile": "awkward_silence",
    "rhythm_game_pressure": "tired_defeated",
    "slap_warning": "angry_dislike",
    "food_eat": "see",
    "funny_laugh": "happy_cheer",
    "troll_funny": "happy_cheer",
    "no_need": "reject_no",
    "game_invite": "see",
    "self_noob": "see",
    "fear": "fear_panic",
    "angry_sulk": "angry_dislike",
    "like": "affection_kiss",
    "fool": "self_noob",
    "baka": "self_noob",
    "boss_feed": "boss_worship",
    "hug_comfort": "touch_rua",
    "cpu": "confused_question",
}


def canonical_category(category: str) -> str:
    while category in CATEGORY_MERGES:
        category = CATEGORY_MERGES[category]
    return category if category in CATEGORY_QUOTAS else "see"


def recency_bonus(entry: dict) -> float:
    added_at = float(entry.get("added_at") or 0)
    if not added_at:
        return 0.0
    age_days = max(0.0, (time.time() - added_at) / 86400)
    return round(max(0.0, 15.0 - 0.5 * age_days), 1)


def score_image(entry: dict, score: dict, *, version: int, defaults: dict | None = None) -> None:
    fallback = defaults or {}
    parts = {name: int(score.get(name) or fallback.get(name, 0)) for name in DEFAULT_SCORE}
    now = int(time.time())
    entry.setdefault("added_at", now)
    entry["score"] = {"total": sum(parts.values()), **parts, "version": version, "at": now}
