"""KF 消息可靠队列。

背景：FastAPI BackgroundTasks 只存在于进程内，进程重启会丢任务。这里用
Redis list + processing list 做最小可靠队列：
- enqueue: LPUSH 待处理列表；
- worker: BRPOPLPUSH 到 processing 列表，并写入租约 zset；
- 成功: LREM processing + ZREM 租约；
- 失败: 放回待处理列表（attempts+1），超过上限进 dead letter；
- 启动/周期性回收过期租约的 processing 任务（至少一次语义）。

未配置/连不上 Redis 时退化为进程内 queue.Queue；此时重启仍会丢任务，
但不会阻塞消息接收。真正的多 worker 扩容需要把 processing list 的回收
做成多消费者可见性超时（当前 PM2 instances=1）。
"""
import json
import logging
import queue
import threading
import time
from typing import Callable

from . import metrics

logger = logging.getLogger(__name__)

QUEUE_KEY = "kf:jobs"
PROCESSING_KEY = "kf:jobs:processing"
DEAD_KEY = "kf:jobs:dead"
LEASE_KEY = "kf:jobs:leases"
MAX_ATTEMPTS = 3
VISIBILITY_TIMEOUT = 300.0
RECLAIM_INTERVAL = 30.0


class ReliableQueue:
    def __init__(
        self,
        redis_getter: Callable,
        processor: Callable[[dict], None],
        *,
        queue_key: str = QUEUE_KEY,
        processing_key: str = PROCESSING_KEY,
        dead_key: str = DEAD_KEY,
        lease_key: str = LEASE_KEY,
        max_attempts: int = MAX_ATTEMPTS,
        poll_timeout: int = 2,
        visibility_timeout: float = VISIBILITY_TIMEOUT,
    ):
        self._redis_getter = redis_getter
        self._processor = processor
        self._queue_key = queue_key
        self._processing_key = processing_key
        self._dead_key = dead_key
        self._lease_key = lease_key
        self._max_attempts = max_attempts
        self._poll_timeout = poll_timeout
        self._visibility_timeout = visibility_timeout
        self._last_reclaim = 0.0
        self._memory: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _redis(self):
        return self._redis_getter()

    def enqueue(self, job: dict) -> None:
        payload = json.dumps(job, ensure_ascii=False)
        r = self._redis()
        if r:
            try:
                r.lpush(self._queue_key, payload)
                metrics.inc(metrics.KF_QUEUE_ENQUEUED)
                return
            except Exception as e:
                logger.error("KF 队列写入 Redis 失败，降级内存队列: %s", type(e).__name__)
        self._memory.put(job)
        metrics.inc(metrics.KF_QUEUE_ENQUEUED)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self.recover()
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="kf-queue", daemon=True)
        self._thread.start()
        logger.info("KF 可靠队列已启动")

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _reclaim_expired(self, include_legacy: bool = False) -> int:
        """只回收租约已过期的 processing 任务；legacy 无租约项按启动场景处理。"""
        r = self._redis()
        if not r:
            return 0
        try:
            now = time.time()
            moved = 0
            for raw in r.lrange(self._processing_key, 0, -1):
                payload = raw.decode("utf-8") if isinstance(raw, bytes) else raw
                score = r.zscore(self._lease_key, payload)
                if score is not None and score > now:
                    continue
                if score is None and not include_legacy:
                    continue
                if r.lrem(self._processing_key, 1, payload) > 0:
                    r.lpush(self._queue_key, payload)
                    r.zrem(self._lease_key, payload)
                    moved += 1
            return moved
        except Exception as e:
            logger.error("KF 队列租约回收失败: %s", type(e).__name__)
            return 0

    def recover(self) -> None:
        """启动时回收过期租约；无租约的历史项也放回队列。"""
        moved = self._reclaim_expired(include_legacy=True)
        if moved:
            logger.warning("KF 队列恢复 %d 条未确认任务", moved)

    def _dequeue(self) -> tuple[str | None, dict | None]:
        r = self._redis()
        if r:
            payload = None
            try:
                payload = r.brpoplpush(self._queue_key, self._processing_key, timeout=self._poll_timeout)
                if payload:
                    if isinstance(payload, bytes):
                        payload = payload.decode("utf-8")
                    job = json.loads(payload)
                    if not isinstance(job, dict):
                        raise ValueError("job_not_dict")
                    if not isinstance(job.get("token"), str) or not isinstance(job.get("open_kfid"), str):
                        raise ValueError("job_missing_fields")
                    r.zadd(
                        self._lease_key,
                        {payload: time.time() + self._visibility_timeout},
                    )
                    return payload, job
            except json.JSONDecodeError as e:
                logger.error("KF 队列任务 JSON 损坏，已丢弃: %s", e)
                self._ack(payload)
                self._dead_letter({"error": "invalid_json"})
                return None, None
            except ValueError as e:
                logger.error("KF 队列任务结构非法，已丢弃: %s", e)
                self._ack(payload)
                self._dead_letter({"error": str(e)})
                return None, None
            except Exception as e:
                logger.error("KF 队列 Redis 读取失败，降级内存队列: %s", type(e).__name__)
        try:
            job = self._memory.get(timeout=self._poll_timeout)
            if not isinstance(job, dict):
                logger.error("KF 内存队列任务结构非法，已丢弃: type=%s", type(job).__name__)
                self._dead_letter({"error": "invalid_memory_job"})
                return None, None
            return None, job
        except queue.Empty:
            return None, None

    def depth(self) -> int:
        """当前积压（待处理 + processing）。"""
        r = self._redis()
        if r:
            try:
                return int(r.llen(self._queue_key)) + int(r.llen(self._processing_key))
            except Exception:
                pass
        return self._memory.qsize()

    def dead_depth(self) -> int:
        r = self._redis()
        if r:
            try:
                return int(r.llen(self._dead_key))
            except Exception:
                pass
        return 0

    def _ack(self, payload: str | None) -> None:
        if payload is None:
            return
        r = self._redis()
        if not r:
            return
        for attempt in range(3):
            try:
                pipe = r.pipeline()
                pipe.lrem(self._processing_key, 1, payload)
                pipe.zrem(self._lease_key, payload)
                pipe.execute()
                return
            except Exception as e:
                if attempt == 2:
                    logger.error("KF 队列 ACK 失败: %s", type(e).__name__)
                else:
                    time.sleep(0.1)

    def _run(self) -> None:
        while not self._stop.is_set():
            if time.time() - self._last_reclaim >= RECLAIM_INTERVAL:
                self._reclaim_expired()
                self._last_reclaim = time.time()
            payload, job = self._dequeue()
            if job is None:
                continue
            try:
                self._processor(job)
            except Exception as e:
                attempts = int(job.get("attempts", 0)) + 1
                job["attempts"] = attempts
                logger.error(
                    "KF 队列任务处理失败: open_kfid=%s attempts=%d err=%s",
                    job.get("open_kfid", ""), attempts, type(e).__name__,
                )
                # 先写回队列/死信，再 ACK；崩溃窗口最多重复，不丢任务。
                if attempts < self._max_attempts:
                    metrics.inc(metrics.KF_QUEUE_RETRIED)
                    self.enqueue(job)
                else:
                    metrics.inc(metrics.KF_QUEUE_DEAD)
                    self._dead_letter(job)
                self._ack(payload)
            else:
                metrics.inc(metrics.KF_QUEUE_PROCESSED)
                self._ack(payload)

    def _dead_letter(self, job: dict) -> None:
        # dead letter 只保留诊断字段，不保留短期 sync token
        dead = {k: v for k, v in job.items() if k != "token"}
        payload = json.dumps(dead, ensure_ascii=False)
        r = self._redis()
        if r:
            try:
                r.lpush(self._dead_key, payload)
                return
            except Exception as e:
                logger.error("KF 死信写入 Redis 失败: %s", type(e).__name__)
        logger.error("KF 任务进入死信（内存队列无持久化）: %s", payload[:200])

    def run_once(self, timeout: float = 1.0) -> bool:
        """测试/运维用：同步消费一条任务；返回是否处理了任务。"""
        payload, job = self._dequeue()
        if job is None:
            return False
        try:
            self._processor(job)
        except Exception:
            attempts = int(job.get("attempts", 0)) + 1
            job["attempts"] = attempts
            if attempts < self._max_attempts:
                self.enqueue(job)
            else:
                self._dead_letter(job)
            self._ack(payload)
            raise
        self._ack(payload)
        return True
