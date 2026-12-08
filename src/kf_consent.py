"""KF → 主站同意事件/身份映射的 best-effort 客户端。

主站内部接口使用 HMAC 签名；未配置 key/secret 时完全跳过，不影响 KF 主流程。
事件先写入本地 outbox，由后台 worker 发送；失败保留，后续定时/唤醒重试。

可靠性约定：
- Redis 可用时 outbox 为 list + processing list，发送成功后 ACK，进程重启可恢复；
- Redis 不可用时退化为进程内列表（重启会丢未发送事件）；
- 未配置 KF_MAIN_INTERNAL_KEY/SECRET 时不写 outbox，避免 PII 无意义驻留。
"""
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

import httpx

from .ai import store
from .config import config

logger = logging.getLogger(__name__)

_TIMEOUT = 3.0
_OUTBOX_KEY = "kf-consent-outbox"
_OUTBOX_PROCESSING_KEY = "kf-consent-outbox:processing"
_OUTBOX_MAX = 1000
_OUTBOX_TTL = 7 * 24 * 3600
_inmem_outbox: list[str] = []
_outbox_lock = threading.RLock()
_flush_lock = threading.Lock()

_worker_thread: threading.Thread | None = None
_worker_wake = threading.Event()
_worker_stop = threading.Event()


def _configured() -> bool:
    return bool(config.KF_MAIN_INTERNAL_KEY and config.KF_MAIN_INTERNAL_SECRET)


def _headers(
    method: str, path: str, body: bytes, query: str = ""
) -> dict[str, str] | None:
    key = config.KF_MAIN_INTERNAL_KEY
    secret = config.KF_MAIN_INTERNAL_SECRET
    if not key or not secret:
        return None

    timestamp = int(time.time())
    nonce = secrets.token_hex(16)
    body_hash = hashlib.sha256(body).hexdigest()
    payload = f"{method.upper()}|{path}|{query}|{timestamp}|{nonce}|{body_hash}"
    signature = hmac.new(
        secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return {
        "Content-Type": "application/json",
        "X-Internal-API-Key": key,
        "X-Internal-API-Timestamp": str(timestamp),
        "X-Internal-API-Nonce": nonce,
        "X-Internal-API-Signature": signature,
    }


def verify_main_request(headers: Mapping[str, str], path: str, body: bytes) -> bool:
    """校验主站调用 KF 内部接口的 HMAC（主站 PII 删除等）。"""
    key = config.KF_MAIN_INTERNAL_KEY
    secret = config.KF_MAIN_INTERNAL_SECRET
    if not key or not secret:
        return False

    provided_key = headers.get("x-internal-api-key", "")
    timestamp = headers.get("x-internal-api-timestamp", "")
    nonce = headers.get("x-internal-api-nonce", "")
    signature = headers.get("x-internal-api-signature", "")
    if not (
        hmac.compare_digest(provided_key, key)
        and timestamp.isdigit()
        and nonce
        and signature
    ):
        return False
    if abs(int(time.time()) - int(timestamp)) > 300:
        return False

    body_hash = hashlib.sha256(body).hexdigest()
    payload = f"POST|{path}||{timestamp}|{nonce}|{body_hash}"
    expected = hmac.new(
        secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(signature, expected):
        return False
    return store.kv_set_nx(f"kf:main-nonce:{nonce}", "1", 600)


def _post(path: str, payload: dict[str, Any]) -> bool:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    headers = _headers("POST", path, body)
    if not headers:
        return False
    try:
        response = httpx.post(
            f"{config.KF_MAIN_API_BASE}{path}",
            content=body,
            headers=headers,
            timeout=_TIMEOUT,
        )
        if response.status_code >= 300:
            logger.warning(
                "KF consent API failed: path=%s status=%s",
                path,
                response.status_code,
            )
            return False
        return True
    except Exception as exc:
        logger.warning(
            "KF consent API unavailable: path=%s error=%s",
            path,
            type(exc).__name__,
        )
        return False


_LEGAL_CONTENT_HASH_PATH = "/api/internal/legal/content-hash"
_LEGAL_CONTENT_HASH_QUERY = "document=PRIVACY"
_LEGAL_CONTENT_HASH_CACHE_MS = 5 * 60 * 1000
_legal_hash_cache: tuple[str, float] | None = None


def get_legal_content_hash() -> str | None:
    """Read current published privacy content hash. Best effort, never blocks consent."""
    global _legal_hash_cache
    now = time.time() * 1000
    if _legal_hash_cache and _legal_hash_cache[1] > now:
        return _legal_hash_cache[0]

    headers = _headers(
        "GET", _LEGAL_CONTENT_HASH_PATH, b"", _LEGAL_CONTENT_HASH_QUERY
    )
    if not headers:
        return None
    try:
        response = httpx.get(
            f"{config.KF_MAIN_API_BASE}{_LEGAL_CONTENT_HASH_PATH}?{_LEGAL_CONTENT_HASH_QUERY}",
            headers=headers,
            timeout=_TIMEOUT,
        )
        if response.status_code >= 300:
            return None
        body = response.json()
        value = body.get("data", {}).get("contentHash")
        if isinstance(value, str) and value:
            _legal_hash_cache = (value, now + _LEGAL_CONTENT_HASH_CACHE_MS)
            return value
    except Exception as exc:
        logger.warning("[KF consent] legal content hash unavailable: %s", type(exc).__name__)
    return None


def _enqueue(path: str, payload: dict[str, Any]) -> bool:
    if not _configured():
        return False
    raw = json.dumps({"path": path, "payload": payload}, ensure_ascii=False, separators=(",", ":"))
    redis = store._get_redis()
    if redis:
        try:
            redis.rpush(_OUTBOX_KEY, raw)
            redis.ltrim(_OUTBOX_KEY, -_OUTBOX_MAX, -1)
            redis.expire(_OUTBOX_KEY, _OUTBOX_TTL)
            redis.expire(_OUTBOX_PROCESSING_KEY, _OUTBOX_TTL)
            return True
        except Exception as exc:
            logger.warning("KF consent outbox Redis failed: %s", type(exc).__name__)
    # Redis 故障或未配置：退化为内存 outbox（重启丢失，但不阻塞业务流程）
    with _outbox_lock:
        _inmem_outbox.append(raw)
        del _inmem_outbox[:-_OUTBOX_MAX]
    return True


def _deliver_raw(raw: str) -> bool:
    """发送一条 outbox 记录；格式损坏记录直接丢弃，避免永久卡住队列。"""
    try:
        item = json.loads(raw)
        path = item["path"]
        payload = item["payload"]
        if not isinstance(path, str) or not isinstance(payload, dict):
            raise ValueError("invalid outbox item")
    except Exception:
        logger.warning("KF consent outbox item corrupt, dropped")
        return True

    if path == "/api/internal/kf/consent-event" and not payload.get("contentHash"):
        content_hash = get_legal_content_hash()
        if content_hash:
            payload = {**payload, "contentHash": content_hash}
    return _post(path, payload)


def _memory_snapshot() -> list[str]:
    with _outbox_lock:
        return list(_inmem_outbox)


def _memory_remove(raw: str) -> None:
    with _outbox_lock:
        try:
            _inmem_outbox.remove(raw)
        except ValueError:
            pass


def recover_outbox() -> None:
    """把 processing 中上次未 ACK 的事件放回 outbox。"""
    redis = store._get_redis()
    if not redis:
        return
    try:
        moved = 0
        while redis.rpoplpush(_OUTBOX_PROCESSING_KEY, _OUTBOX_KEY):
            moved += 1
        if moved:
            logger.warning("KF consent outbox 恢复 %d 条未确认事件", moved)
    except Exception as exc:
        logger.warning("KF consent outbox recover failed: %s", type(exc).__name__)


def flush_outbox(limit: int = 50) -> int:
    """重试 outbox；返回成功条数。失败项保留，等下一次重试。"""
    if not _configured():
        return 0
    with _flush_lock:
        sent = 0

        # 先处理内存降级期间积压的事件；与 Redis 分开归属，避免删错队列
        for raw in _memory_snapshot()[:limit]:
            if not _deliver_raw(raw):
                break
            _memory_remove(raw)
            sent += 1
        if sent >= limit:
            return sent

        redis = store._get_redis()
        if not redis:
            return sent
        remaining = limit - sent
        for _ in range(remaining):
            try:
                raw = redis.rpoplpush(_OUTBOX_KEY, _OUTBOX_PROCESSING_KEY)
            except Exception as exc:
                logger.warning("KF consent outbox read failed: %s", type(exc).__name__)
                break
            if not raw:
                break
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            if not _deliver_raw(raw):
                # 失败项放回 outbox，保持顺序等待下一轮
                try:
                    redis.rpoplpush(_OUTBOX_PROCESSING_KEY, _OUTBOX_KEY)
                except Exception as exc:
                    logger.warning("KF consent outbox requeue failed: %s", type(exc).__name__)
                break
            try:
                redis.lrem(_OUTBOX_PROCESSING_KEY, 1, raw)
            except Exception as exc:
                logger.warning("KF consent outbox ack failed: %s", type(exc).__name__)
            sent += 1
        return sent


def _outbox_items() -> list[str]:
    items: list[str] = []
    redis = store._get_redis()
    if redis:
        try:
            items.extend(redis.lrange(_OUTBOX_KEY, 0, -1))
            items.extend(redis.lrange(_OUTBOX_PROCESSING_KEY, 0, -1))
        except Exception as exc:
            raise RuntimeError("redis_unavailable") from exc
    elif getattr(store, "_redis_failed", False):
        raise RuntimeError("redis_unavailable")
    items.extend(_memory_snapshot())
    return items


def export_outbox_for_user(open_kfid: str, external_userid: str) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for raw in _outbox_items():
        try:
            item = json.loads(raw)
            payload = item.get("payload")
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        if (
            payload.get("openKfid") == open_kfid
            and payload.get("externalUserId") == external_userid
        ):
            result.append(item)
    return result


def purge_outbox_for_user(open_kfid: str, external_userid: str) -> int:
    items = _outbox_items()
    removed = 0
    redis = store._get_redis()
    if getattr(store, "_redis_failed", False) and redis is None:
        raise RuntimeError("redis_unavailable")
    for raw in items:
        try:
            payload = json.loads(raw).get("payload")
        except Exception:
            continue
        if not isinstance(payload, dict):
            continue
        if (
            payload.get("openKfid") != open_kfid
            or payload.get("externalUserId") != external_userid
        ):
            continue
        if redis:
            try:
                redis.lrem(_OUTBOX_KEY, 0, raw)
                redis.lrem(_OUTBOX_PROCESSING_KEY, 0, raw)
            except Exception as exc:
                raise RuntimeError("redis_unavailable") from exc
        _memory_remove(raw)
        removed += 1
    return removed


def link_identity(open_kfid: str, external_userid: str, user_id: str) -> None:
    if not _configured():
        return
    payload = {
        "openKfid": open_kfid,
        "externalUserId": external_userid,
        "userId": user_id,
        "source": "advisor_report",
    }
    if _enqueue("/api/internal/kf/identity-link", payload):
        _worker_wake.set()


def record_event(open_kfid: str, external_userid: str, action: str, version: str) -> None:
    if not _configured():
        return
    payload = {
        "openKfid": open_kfid,
        "externalUserId": external_userid,
        "action": action,
        "version": version,
        "occurredAt": datetime.now(timezone.utc).isoformat(),
    }
    if _enqueue("/api/internal/kf/consent-event", payload):
        _worker_wake.set()


def _worker_loop() -> None:
    while not _worker_stop.is_set():
        try:
            sent = flush_outbox()
        except Exception as exc:
            logger.warning("KF consent outbox worker failed: %s", type(exc).__name__)
            sent = 0
        if sent:
            continue
        _worker_wake.wait(_OUTBOX_RETRY_INTERVAL)
        _worker_wake.clear()


_OUTBOX_RETRY_INTERVAL = 60


def start_worker() -> None:
    """启动后台 outbox worker（幂等）。"""
    global _worker_thread
    if _worker_thread and _worker_thread.is_alive():
        return
    recover_outbox()
    _worker_stop.clear()
    _worker_thread = threading.Thread(
        target=_worker_loop, name="kf-consent-outbox", daemon=True
    )
    _worker_thread.start()
    logger.info("KF consent outbox worker 已启动")


def stop_worker(timeout: float = 3.0) -> None:
    _worker_stop.set()
    _worker_wake.set()
    thread = _worker_thread
    if thread:
        thread.join(timeout=timeout)
