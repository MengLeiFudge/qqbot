"""共享表情图库的人工审核和队列操作。"""

import hashlib
import json
import logging
import os
import tempfile
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from .policy import (
    ARCHIVE_RULES,
    CATEGORY_QUOTAS,
    DEFAULT_SCORE,
    NORMAL_CATEGORIES,
    NORMAL_REASONS,
    PRIVATE_CATEGORY,
    PRIVATE_LABELS,
    PRIVATE_RULE_CATEGORY,
    SCORE_VERSION,
    canonical_category,
    recency_bonus,
    score_image,
)

LOG = logging.getLogger(__name__)
QUEUE_SUFFIX = ".meta.json"
BUCKETS = {"lib": ("memes", ""), "arc": ("archive", "archive.json"),
           "rev": ("review_queue", "review.json"), "new": ("inbox", "pending.json")}


@dataclass(frozen=True)
class ReviewImage:
    path: Path
    status: str
    manifest: Path | None = None


def valid_component(value: str) -> bool:
    return bool(value and value == value.rstrip(" .") and not any(c in value for c in "/\\:\0"))


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def write_bytes(path: Path, content: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def change_json(path: Path, value, undo: ExitStack) -> None:
    before = path.read_bytes() if path.is_file() else None
    content = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    write_bytes(path, content)
    if before is None:
        undo.callback(path.unlink, missing_ok=True)
    else:
        undo.callback(write_bytes, path, before)


def rename_image(source: Path, target: Path, undo: ExitStack) -> None:
    source.rename(target)
    undo.callback(target.rename, source)


def available_path(directory: Path, filename: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / filename
    while path.exists():
        path = directory / f"{Path(filename).stem}-{uuid4().hex[:8]}{Path(filename).suffix}"
    return path


def manifest_records(path: Path | None) -> list[dict]:
    records = read_json(path, []) if path else []
    if not isinstance(records, list):
        raise ValueError(f"无效的审核清单：{path}")
    return records


def visible_records(path: Path) -> list[dict]:
    try:
        return manifest_records(path)
    except (OSError, ValueError):
        LOG.exception("无法读取审核清单：%s", path)
        return []


def find_entry(records: list, filename: str, category: str | None = None) -> dict:
    return next((entry for entry in records if isinstance(entry, dict) and entry.get("filename") == filename
                 and (category is None or entry.get("category") == category)), {})


class ReviewLibrary:
    def __init__(self, store, audit_log: Path) -> None:
        self.store = store
        self.root = store.root
        self.audit_log = audit_log

    def _image(self, category: str, filename: str, statuses=BUCKETS) -> ReviewImage | None:
        for status in statuses:
            bucket, manifest = BUCKETS[status]
            directory = self.root / bucket / category
            path = directory / filename
            if path.is_file():
                return ReviewImage(path, status, directory / manifest if manifest else None)
        return None

    def image_bytes(self, category: str, filename: str) -> bytes:
        with self.store.transaction():
            image = self._image(category, filename)
            if image is None:
                raise FileNotFoundError(filename)
            return image.path.read_bytes()

    def data(self) -> dict:
        with self.store.transaction():
            index = self.store.load_index()
            items = []
            for status, (bucket, manifest) in BUCKETS.items():
                root = self.root / bucket
                if manifest:
                    batches = ((path.parent.name, visible_records(path))
                               for path in sorted(root.glob(f"*/{manifest}")))
                else:
                    batches = ((None, index["images"]),)
                for directory, records in batches:
                    for record in records:
                        if not isinstance(record, dict):
                            continue
                        category = directory or str(record.get("category") or "")
                        filename = str(record.get("filename") or "")
                        if not valid_component(category) or not valid_component(filename):
                            continue
                        if not (root / category / filename).is_file():
                            continue
                        score = record.get("score")
                        total = int(score.get("total") or 0) if isinstance(score, dict) else 0
                        bonus = recency_bonus(record)
                        items.append({
                            "k": f"{category}/{filename}", "c": canonical_category(category), "f": filename,
                            "t": str(record.get("title") or ""), "s": total, "b": bonus, "rk": round(total + bonus, 1),
                            "st": status, "rule": str(record.get("private_rule" if status in {"lib", "new"} else "rule") or ""),
                            "r": ("risk" if status == "rev" else str(record.get("reason") or "") if status == "arc" else ""),
                        })
            categories = index["categories"]
            return {
                "items": items,
                "review": sum(item["st"] == "rev" or (item["st"] == "arc" and item["r"] not in NORMAL_REASONS)
                              for item in items),
                "library": sum(item["st"] == "lib" for item in items),
                "archive": sum(item["st"] == "arc" for item in items),
                "review_queue": sum(item["st"] == "rev" for item in items),
                "pending": sum(item["st"] == "new" for item in items),
                "categories": list(categories) + sorted(CATEGORY_QUOTAS.keys() - categories.keys()),
                "rules": ARCHIVE_RULES,
                "quotas": {name: CATEGORY_QUOTAS.get(name, 12) for name in categories},
                "labels": {name: str(meta.get("label") or name) for name, meta in categories.items()},
                "private": PRIVATE_CATEGORY,
            }

    def action(self, category: str, filename: str, body: dict) -> str:
        action = str(body.get("action") or "")
        statuses = BUCKETS
        if action == "approve":
            statuses = ("new",)
        elif action == "delete":
            statuses = ("new", "lib", "arc", "rev")
        digest = ""
        with self.store.transaction():
            image = self._image(category, filename, statuses)
            if image is None:
                return "missing"
            index = self.store.load_index()
            records = manifest_records(image.manifest)
            record = find_entry(records, filename)
            entry = find_entry(index["images"], filename, category)
            if action == "caption":
                return self._caption(image, index, records, record if image.manifest else entry, body)
            rule = str(body.get("rule") or "sexual_suggestive")
            target = str(body.get("target") or "")
            if action == "move":
                if not target or target not in CATEGORY_QUOTAS:
                    return "bad-target"
                if target == category:
                    return "same"
            elif action == "private":
                target = PRIVATE_RULE_CATEGORY.get(rule, PRIVATE_CATEGORY)
                if category in {PRIVATE_CATEGORY, target}:
                    return "already-private"
            elif action == "approve":
                target = canonical_category(category)

            with ExitStack() as undo:
                if action == "delete":
                    digest = hashlib.sha256(image.path.read_bytes()).hexdigest() if image.status != "new" else ""
                    destination = image.path.with_name(f".review-delete-{uuid4().hex}.tmp")
                    rename_image(image.path, destination, undo)
                    outcome = "deleted"
                elif action in {"restore", "reclassify"}:
                    queue = "restore_queue" if action == "restore" else "reclass_queue"
                    destination = available_path(self.root / queue / category, filename)
                    metadata = (record or {"title": entry.get("title") or Path(filename).stem, "score": entry.get("score")}
                                if action == "restore" else {"from": category, "entry": entry})
                    change_json(destination.with_name(destination.name + QUEUE_SUFFIX), metadata, undo)
                    rename_image(image.path, destination, undo)
                    outcome = "queued"
                else:
                    destination = available_path(self.store.memes_dir / target, filename)
                    rename_image(image.path, destination, undo)
                    published = self._publish(index, target, destination, entry or record, action)
                    if action == "private":
                        published.update(private_from=category, private_rule=rule)
                    outcome = "approved" if action == "approve" else "moved"

                if image.manifest and record:
                    change_json(image.manifest, [item for item in records if item is not record], undo)
                if entry and image.status != "new" and entry in index["images"]:
                    index["images"].remove(entry)
                if (entry and image.status != "new") or outcome in {"moved", "approved"}:
                    self.store.save_index(index)
                undo.pop_all()
            if action == "delete":
                try:
                    destination.unlink()
                except OSError:
                    LOG.exception("无法清理已删除图片的临时文件 %s", destination.name)
                self._audit(action, image.path, "web-review", digest)
            elif action in {"move", "private"}:
                self._audit(action, image.path, f"-> {target}")
            return outcome

    def _caption(self, image: ReviewImage, index: dict, records: list, record: dict, body: dict) -> str:
        text = str(body.get("text") or "").strip()
        if not text:
            return "empty"
        if not record:
            return "missing"
        record["title"] = text[:80]
        if image.manifest:
            record["content_caption" if image.status == "new" else "caption"] = text[:300]
            write_bytes(image.manifest, (json.dumps(records, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
        else:
            record["content_caption"] = text[:300]
            self.store.save_index(index)
        self._audit("caption", image.path, text[:40])
        return "saved"

    def _publish(self, index: dict, category: str, path: Path, source: dict, action: str) -> dict:
        entry = self.store.image_entry(category, path)
        title = str(source.get("title") or path.stem)[:80]
        caption = str(source.get("content_caption") or source.get("caption") or title)[:300]
        score = source.get("score")
        score = score if isinstance(score, dict) else {}
        entry.update(title=title, content_caption=caption, emotion_tags=[category])
        if action == "private":
            for name in ("use_cases", "emotion_tags", "intensity", "avoid_when", "weight", "phash", "added_at", "score"):
                if name in source:
                    entry[name] = source[name]
        elif action == "restore":
            entry["content_caption"] = title
            score_image(entry, score, version=SCORE_VERSION, defaults=DEFAULT_SCORE)
        elif score and (action == "approve" or score.get("total")):
            entry["content_caption"] = caption if action == "approve" else title
            version = SCORE_VERSION if action == "approve" else int(score.get("version") or SCORE_VERSION)
            score_image(entry, score, version=version)
        if action == "reclassify":
            entry["content_caption"] = title
        if source.get("phash"):
            entry["phash"] = source["phash"]
        if category in PRIVATE_LABELS:
            label, description = PRIVATE_LABELS[category]
            entry.update(audience="owner_only", auto_send_enabled=False)
            index["categories"].setdefault(category, {}).update(
                label=label, description=description, use_cases=[], avoid_when=["群聊", "云栖自动发送"],
                audience="owner_only", auto_send_enabled=False,
            )
        # 目的文件可能已被移除，但旧索引仍在。入库时替换同名索引项。
        index["images"] = [item for item in index["images"]
                           if (item["category"], item["filename"]) != (category, path.name)]
        index["images"].append(entry)
        return entry

    def process_queue(self, action: str, classify, stop) -> None:
        queue = "restore_queue" if action == "restore" else "reclass_queue"
        for meta_path in sorted((self.root / queue).glob(f"*/*{QUEUE_SUFFIX}")):
            if stop.is_set():
                return
            category = meta_path.parent.name
            source = meta_path.with_name(meta_path.name.removesuffix(QUEUE_SUFFIX))
            try:
                use_model = action == "reclassify" or category not in NORMAL_CATEGORIES
                with self.store.transaction():
                    if not meta_path.is_file():
                        continue
                    if not source.is_file():
                        meta_path.unlink()
                        continue
                    metadata = read_json(meta_path, {})
                    content = source.read_bytes() if use_model else b""
                target = category
                if use_model:
                    # 视觉请求可能很慢，队列图片取出后先释放图库锁。
                    target = classify(content) or "see"
                    if action == "reclassify" and target == category:
                        target = "see"
                if stop.is_set():
                    return
                entry = metadata if action == "restore" else metadata.get("entry", {})
                with self.store.transaction(), ExitStack() as undo:
                    if not source.is_file() or not meta_path.is_file():
                        continue
                    index = self.store.load_index()
                    destination = available_path(self.store.memes_dir / target, source.name)
                    rename_image(source, destination, undo)
                    self._publish(index, target, destination, entry, action)
                    self.store.save_index(index)
                    undo.pop_all()
                    meta_path.unlink(missing_ok=True)
                LOG.info("%s %s/%s -> %s", queue, category, source.name, target)
            except (OSError, ValueError, TypeError, AttributeError):
                LOG.exception("审核队列处理失败：%s/%s", queue, meta_path.name)

    def _audit(self, action: str, path: Path, note: str, digest: str = "") -> None:
        try:
            with self.audit_log.open("a", encoding="utf-8") as stream:
                extra = f"\tsha256={digest}" if digest else ""
                stream.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{action}\t{path.parent.name}/{path.name}\t{note}{extra}\n")
        except OSError:
            LOG.exception("无法写入审核日志")
