"""内存存储适配器（单进程/降级）。

FastAPI threadpool、队列 worker 和 PII 接口可能并发访问同一份 dict，
因此所有读写都通过共享 RLock；过期数据由周期清理 + 惰性读取共同处理。
"""
import json
import threading
import time

_CLEANUP_INTERVAL = 60.0


class MemoryStorage:
    def __init__(
        self,
        *,
        sessions: dict[str, list[dict]],
        session_ttl: dict[str, float],
        profiles: dict[str, tuple[str, float]],
        privacy: dict[str, float],
        agents: dict[str, tuple[str, float]],
        kv: dict[str, tuple[str, float]],
        msgids: dict[str, float],
        ratelimit: dict[str, list[float]],
    ):
        self._lock = threading.RLock()
        self.sessions = _MemorySessions(sessions, session_ttl, self._lock)
        self.profiles = _MemoryProfiles(profiles, self._lock)
        self.privacy = _MemoryPrivacy(privacy, self._lock)
        self.agents = _MemoryAgents(agents, self._lock)
        self.kv = _MemoryKv(kv, self._lock)
        self.dedup = _MemoryDedup(msgids, self._lock)
        self.ratelimit = _MemoryRateLimit(ratelimit, self._lock)

    def cleanup(self) -> None:
        """定期清理所有过期内存数据（由 store.cleanup_memory 调用）。"""
        self.sessions.cleanup()
        self.profiles.cleanup()
        self.privacy.cleanup()
        self.agents.cleanup()
        self.kv.cleanup()
        self.dedup.cleanup()

    def cleanup_expired(self, table: dict) -> None:
        """兼容旧接口：清理指定表。"""
        now = time.time()
        with self._lock:
            for key in list(table.keys()):
                item = table[key]
                expire_at = item[1] if isinstance(item, tuple) else item
                if expire_at <= now:
                    table.pop(key, None)


class _MemorySessions:
    def __init__(self, sessions: dict[str, list[dict]], ttl: dict[str, float], lock):
        self._sessions = sessions
        self._ttl = ttl
        self._lock = lock
        self._next_cleanup = 0.0

    def cleanup(self) -> None:
        now = time.time()
        with self._lock:
            for uid in list(self._ttl.keys()):
                if self._ttl[uid] <= now:
                    self._sessions.pop(uid, None)
                    self._ttl.pop(uid, None)
            self._next_cleanup = now + _CLEANUP_INTERVAL

    def _maybe_cleanup(self) -> None:
        if time.time() >= self._next_cleanup:
            self.cleanup()

    def get(self, user_id: str) -> list[dict]:
        with self._lock:
            if self._ttl.get(user_id, 0) <= time.time():
                self._sessions.pop(user_id, None)
                self._ttl.pop(user_id, None)
                return []
            self._maybe_cleanup()
            return [dict(m) for m in self._sessions.get(user_id, []) if isinstance(m, dict)]

    def add(self, user_id: str, role: str, content: str, max_msgs: int, ttl: int) -> None:
        with self._lock:
            self._sessions.setdefault(user_id, []).append({"role": role, "content": content})
            self._ttl[user_id] = time.time() + ttl
            if len(self._sessions[user_id]) > max_msgs:
                self._sessions[user_id] = self._sessions[user_id][-max_msgs:]


class _MemoryProfiles:
    def __init__(self, data: dict[str, tuple[str, float]], lock):
        self._data = data
        self._lock = lock
        self._next_cleanup = 0.0

    def cleanup(self) -> None:
        now = time.time()
        with self._lock:
            for key in list(self._data.keys()):
                if self._data[key][1] <= now:
                    self._data.pop(key, None)
            self._next_cleanup = now + _CLEANUP_INTERVAL

    def _maybe_cleanup(self) -> None:
        if time.time() >= self._next_cleanup:
            self.cleanup()

    def get(self, key: str) -> dict:
        with self._lock:
            self._maybe_cleanup()
            item = self._data.get(key)
            if not item:
                return {}
            if item[1] <= time.time():
                self._data.pop(key, None)
                return {}
            try:
                parsed = json.loads(item[0])
            except json.JSONDecodeError:
                self._data.pop(key, None)
                return {}
            if not isinstance(parsed, dict):
                self._data.pop(key, None)
                return {}
            return parsed

    def set(self, key: str, data: dict, ttl: int) -> None:
        with self._lock:
            self._data[key] = (json.dumps(data, ensure_ascii=False), time.time() + ttl)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)


class _MemoryKv:
    def __init__(self, data: dict[str, tuple[str, float]], lock):
        self._data = data
        self._lock = lock

    def cleanup(self) -> None:
        now = time.time()
        with self._lock:
            for key in list(self._data.keys()):
                if self._data[key][1] <= now:
                    self._data.pop(key, None)

    def get(self, key: str) -> str:
        with self._lock:
            item = self._data.get(key)
            if not item:
                return ""
            value, expire_at = item
            if expire_at <= time.time():
                self._data.pop(key, None)
                return ""
            return value

    def set(self, key: str, value: str, ttl: int) -> None:
        with self._lock:
            self._data[key] = (value, time.time() + ttl)

    def set_nx(self, key: str, value: str, ttl: int) -> bool:
        with self._lock:
            item = self._data.get(key)
            now = time.time()
            if item and item[1] > now:
                return False
            self._data[key] = (value, now + ttl)
            return True

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)


class _MemoryPrivacy:
    def __init__(self, data: dict[str, float], lock):
        self._data = data
        self._lock = lock

    def cleanup(self) -> None:
        now = time.time()
        with self._lock:
            for key in list(self._data.keys()):
                if self._data[key] <= now:
                    self._data.pop(key, None)

    def accepted(self, key: str) -> bool:
        with self._lock:
            expire_at = self._data.get(key, 0)
            if expire_at and expire_at <= time.time():
                self._data.pop(key, None)
                return False
            return expire_at > time.time()

    def accept(self, key: str, ttl: int) -> None:
        with self._lock:
            self._data[key] = time.time() + ttl


class _MemoryAgents:
    def __init__(self, data: dict[str, tuple[str, float]], lock):
        self._data = data
        self._lock = lock

    def cleanup(self) -> None:
        now = time.time()
        with self._lock:
            for key in list(self._data.keys()):
                if self._data[key][1] <= now:
                    self._data.pop(key, None)

    def get(self, external_userid: str) -> str:
        with self._lock:
            item = self._data.get(external_userid)
            if not item:
                return ""
            if item[1] <= time.time():
                self._data.pop(external_userid, None)
                return ""
            return item[0]

    def set(self, external_userid: str, agent: str, ttl: int) -> None:
        with self._lock:
            self._data[external_userid] = (agent, time.time() + ttl)


class _MemoryDedup:
    def __init__(self, data: dict[str, float], lock):
        self._data = data
        self._lock = lock
        self._next_cleanup = 0.0

    def cleanup(self) -> None:
        now = time.time()
        with self._lock:
            for msgid in list(self._data.keys()):
                if self._data[msgid] <= now:
                    self._data.pop(msgid, None)
            self._next_cleanup = now + _CLEANUP_INTERVAL

    def _maybe_cleanup(self) -> None:
        if time.time() >= self._next_cleanup:
            self.cleanup()

    def claim(self, msgid: str, ttl: int) -> bool:
        with self._lock:
            self._maybe_cleanup()
            now = time.time()
            if self._data.get(msgid, 0) > now:
                return False
            self._data[msgid] = now + ttl
            return True

    def release(self, msgid: str) -> None:
        with self._lock:
            self._data.pop(msgid, None)


class _MemoryRateLimit:
    def __init__(self, data: dict[str, list[float]], lock):
        self._data = data
        self._lock = lock

    def check(self, user_id: str, send_time: int, max_per_window: int, window_secs: int) -> bool:
        with self._lock:
            now = time.time()
            if send_time and now - send_time > window_secs:
                return False
            timestamps = [t for t in self._data.get(user_id, []) if now - t < window_secs]
            self._data[user_id] = timestamps
            if len(timestamps) >= max_per_window:
                return True
            timestamps.append(send_time or now)
            return False
