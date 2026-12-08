"""内存模式下的档案/隐私/接待人绑定与 PII 覆盖。"""

import time

from src.ai import store


class TestMemoryProfilePrivacyAgent:
    def test_profile_roundtrip_and_delete(self, monkeypatch):
        monkeypatch.setattr(store, "_get_redis", lambda: None)
        monkeypatch.setattr(store, "_memory_mode_warned", True)
        kfid, euid = "wkMem", "uMemProfile"
        try:
            store.profile_update(kfid, euid, {"肤质": "干性"})
            store.profile_update(kfid, euid, {"诉求": "泛红"})
            assert store.profile_get(kfid, euid) == {"肤质": "干性", "诉求": "泛红"}

            store.profile_delete_keys(kfid, euid, ["肤质"])
            assert store.profile_get(kfid, euid) == {"诉求": "泛红"}

            store.profile_replace_report_keys(kfid, euid, ["诉求"], {"肤质": "油性"})
            assert store.profile_get(kfid, euid) == {"肤质": "油性"}
        finally:
            store._inmem_profiles.pop(f"profile:{kfid}:{euid}", None)

    def test_privacy_roundtrip(self, monkeypatch):
        monkeypatch.setattr(store, "_get_redis", lambda: None)
        monkeypatch.setattr(store, "_memory_mode_warned", True)
        kfid, euid = "wkMem", "uMemPrivacy"
        try:
            assert store.privacy_notice_accepted(kfid, euid) is False
            store.privacy_notice_accept(kfid, euid)
            assert store.privacy_notice_accepted(kfid, euid) is True
        finally:
            store._inmem_privacy.pop(store._privacy_key(kfid, euid), None)

    def test_legacy_privacy_key_does_not_count_as_current_consent(self, monkeypatch):
        monkeypatch.setattr(store, "_get_redis", lambda: None)
        monkeypatch.setattr(store, "_memory_mode_warned", True)
        kfid, euid = "wkMem", "uMemLegacyPrivacy"
        legacy_key = store._legacy_privacy_key(kfid, euid)
        try:
            store._inmem_privacy[legacy_key] = time.time() + 3600
            assert store.privacy_notice_accepted(kfid, euid) is False

            store.privacy_notice_accept(kfid, euid)
            assert store.privacy_notice_accepted(kfid, euid) is True
        finally:
            store._inmem_privacy.pop(legacy_key, None)
            store._inmem_privacy.pop(store._privacy_key(kfid, euid), None)

    def test_cleanup_memory_removes_expired_privacy_and_agent(self, monkeypatch):
        monkeypatch.setattr(store, "_get_redis", lambda: None)
        monkeypatch.setattr(store, "_memory_mode_warned", True)
        kfid, euid = "wkMem", "uMemExpire"
        privacy_key = store._privacy_key(kfid, euid)
        try:
            store._inmem_privacy[privacy_key] = time.time() - 1
            store._inmem_last_agent[euid] = ("agent01", time.time() - 1)
            store.cleanup_memory()
            assert privacy_key not in store._inmem_privacy
            assert euid not in store._inmem_last_agent
        finally:
            store._inmem_privacy.pop(privacy_key, None)
            store._inmem_last_agent.pop(euid, None)

    def test_pii_export_and_delete_cover_notice_reminder_keys(self, monkeypatch):
        """隐私告知/提醒去重键也必须进入 PII 导出与删除。"""
        monkeypatch.setattr(store, "_get_redis", lambda: None)
        monkeypatch.setattr(store, "_memory_mode_warned", True)
        from src import keys as keyfmt

        kfid, euid = "wkMem", "uMemNotice"
        notice = keyfmt.privacy_notice_sent(kfid, euid)
        reminder = keyfmt.privacy_reminder_sent(kfid, euid)
        try:
            store.kv_set(notice, "1", 600)
            store.kv_set(reminder, "1", 600)
            data = store.export_user_data(kfid, euid)
            assert data["kv"][notice] == "1"
            assert data["kv"][reminder] == "1"

            deleted = store.delete_user_data(kfid, euid)
            assert notice in deleted
            assert reminder in deleted
            assert store.kv_get(notice) == ""
            assert store.kv_get(reminder) == ""
        finally:
            store._inmem_kv.pop(notice, None)
            store._inmem_kv.pop(reminder, None)

    def test_export_fails_closed_when_redis_down(self, monkeypatch):
        monkeypatch.setattr(store, "_get_redis", lambda: None)
        monkeypatch.setattr(store, "_redis_failed", True)
        import pytest

        with pytest.raises(RuntimeError, match="redis_unavailable"):
            store.export_user_data("wkDown", "uDown")

    def test_last_agent_roundtrip(self, monkeypatch):
        monkeypatch.setattr(store, "_get_redis", lambda: None)
        monkeypatch.setattr(store, "_memory_mode_warned", True)
        euid = "uMemAgent"
        try:
            assert store.get_last_agent(euid) == ""
            store.set_last_agent(euid, "agent01")
            assert store.get_last_agent(euid) == "agent01"
        finally:
            store._inmem_last_agent.pop(euid, None)

    def test_pii_export_and_delete_cover_memory_data(self, monkeypatch):
        monkeypatch.setattr(store, "_get_redis", lambda: None)
        monkeypatch.setattr(store, "_memory_mode_warned", True)
        kfid, euid = "wkMem", "uMemPii"
        uid = f"{kfid}:{euid}"
        try:
            store.session_add(uid, "user", "hi")
            store.profile_update(kfid, euid, {"肤质": "干性"})
            store.privacy_notice_accept(kfid, euid)
            store.set_last_agent(euid, "agent01")
            data = store.export_user_data(kfid, euid)
            assert data["session"][0]["content"] == "hi"
            assert data["profile"] == {"肤质": "干性"}
            assert data["privacy_notice_accepted"] is True
            assert data["last_agent"] == "agent01"

            deleted = store.delete_user_data(kfid, euid)
            assert f"profile:{kfid}:{euid}" in deleted
            assert store._privacy_key(kfid, euid) in deleted
            assert f"agent:{euid}" in deleted
            again = store.export_user_data(kfid, euid)
            assert again["profile"] is None
            assert again["privacy_notice_accepted"] is False
            assert again["last_agent"] is None
        finally:
            store._inmem_sessions.pop(uid, None)
            store._inmem_session_ttl.pop(uid, None)
            store._inmem_profiles.pop(f"profile:{kfid}:{euid}", None)
            store._inmem_privacy.pop(store._privacy_key(kfid, euid), None)
            store._inmem_last_agent.pop(euid, None)
