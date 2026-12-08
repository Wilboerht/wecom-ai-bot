import hashlib
import hmac
import json
import time

from src import kf_consent
from src.config import config


class _Response:
    status_code = 200


import pytest


@pytest.fixture(autouse=True)
def _clean_outbox(monkeypatch):
    """所有用例强制内存 outbox，避免真实 Redis/.env 影响断言。"""
    monkeypatch.setattr(kf_consent.store, "_get_redis", lambda: None)
    monkeypatch.setattr(kf_consent.store, "_redis_failed", False, raising=False)
    kf_consent._inmem_outbox.clear()
    yield
    kf_consent._inmem_outbox.clear()


def test_link_identity_posts_signed_request(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_KEY", "kf-key")
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_SECRET", "s" * 32)
    monkeypatch.setattr(config, "KF_MAIN_API_BASE", "http://main.test")
    monkeypatch.setattr(
        kf_consent.httpx,
        "post",
        lambda url, **kwargs: calls.append((url, kwargs)) or _Response(),
    )

    kf_consent.link_identity("wk1", "wm1", "user-1")
    assert kf_consent.flush_outbox() == 1

    assert calls
    url, kwargs = calls[0]
    assert url == "http://main.test/api/internal/kf/identity-link"
    assert kwargs["headers"]["X-Internal-API-Key"] == "kf-key"
    payload = json.loads(kwargs["content"])
    assert payload["userId"] == "user-1"


def test_record_event_posts_to_main(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_KEY", "kf-key")
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_SECRET", "s" * 32)
    monkeypatch.setattr(config, "KF_MAIN_API_BASE", "http://main.test")
    monkeypatch.setattr(kf_consent, "get_legal_content_hash", lambda: "privacy-hash")
    monkeypatch.setattr(
        kf_consent.httpx,
        "post",
        lambda url, **kwargs: calls.append((url, kwargs)) or _Response(),
    )

    kf_consent.record_event("wk1", "wm1", "GRANTED", "2026-11-19")
    assert kf_consent.flush_outbox() == 1

    assert calls
    url, kwargs = calls[0]
    assert url == "http://main.test/api/internal/kf/consent-event"
    payload = json.loads(kwargs["content"])
    assert payload["action"] == "GRANTED"
    assert payload["contentHash"] == "privacy-hash"


def test_record_event_omits_unavailable_content_hash(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_KEY", "kf-key")
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_SECRET", "s" * 32)
    monkeypatch.setattr(config, "KF_MAIN_API_BASE", "http://main.test")
    monkeypatch.setattr(kf_consent, "get_legal_content_hash", lambda: None)
    monkeypatch.setattr(
        kf_consent.httpx,
        "post",
        lambda url, **kwargs: calls.append((url, kwargs)) or _Response(),
    )

    kf_consent.record_event("wk1", "wm1", "GRANTED", "2026-11-19")
    assert kf_consent.flush_outbox() == 1

    payload = json.loads(calls[0][1]["content"])
    assert "contentHash" not in payload


def test_no_key_skips_request(monkeypatch):
    calls = []
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_KEY", "")
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_SECRET", "")
    monkeypatch.setattr(
        kf_consent.httpx,
        "post",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    kf_consent.record_event("wk1", "wm1", "GRANTED", "2026-11-19")
    assert calls == []
    assert kf_consent._inmem_outbox == []


def test_failed_event_is_queued_and_flushed(monkeypatch):
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_KEY", "kf-key")
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_SECRET", "s" * 32)
    monkeypatch.setattr(kf_consent, "_post", lambda path, payload: False)
    monkeypatch.setattr(kf_consent, "get_legal_content_hash", lambda: None)

    kf_consent.record_event("wk1", "wm1", "GRANTED", "2026-11-19")
    assert len(kf_consent._inmem_outbox) == 1
    assert kf_consent.flush_outbox() == 0
    assert len(kf_consent._inmem_outbox) == 1

    monkeypatch.setattr(kf_consent, "_post", lambda path, payload: True)
    assert kf_consent.flush_outbox() == 1
    assert kf_consent._inmem_outbox == []


def test_verify_main_request_accepts_valid_signature(monkeypatch):
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_KEY", "kf-key")
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_SECRET", "s" * 32)
    path = "/api/internal/pii/delete"
    body = json.dumps({"openKfid": "wk1", "externalUserId": "wm1"}).encode()
    timestamp = str(int(time.time()))
    nonce = "nonce"
    body_hash = hashlib.sha256(body).hexdigest()
    signature = hmac.new(
        ("s" * 32).encode(),
        f"POST|{path}||{timestamp}|{nonce}|{body_hash}".encode(),
        hashlib.sha256,
    ).hexdigest()
    headers = {
        "x-internal-api-key": "kf-key",
        "x-internal-api-timestamp": timestamp,
        "x-internal-api-nonce": nonce,
        "x-internal-api-signature": signature,
    }
    assert kf_consent.verify_main_request(headers, path, body) is True


def test_verify_main_request_rejects_replayed_nonce(monkeypatch):
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_KEY", "kf-key")
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_SECRET", "s" * 32)
    path = "/api/internal/pii/delete"
    body = b"{}"
    timestamp = str(int(time.time()))
    nonce = "nonce-replay-1"
    body_hash = hashlib.sha256(body).hexdigest()
    signature = hmac.new(
        ("s" * 32).encode(),
        f"POST|{path}||{timestamp}|{nonce}|{body_hash}".encode(),
        hashlib.sha256,
    ).hexdigest()
    headers = {
        "x-internal-api-key": "kf-key",
        "x-internal-api-timestamp": timestamp,
        "x-internal-api-nonce": nonce,
        "x-internal-api-signature": signature,
    }
    assert kf_consent.verify_main_request(headers, path, body) is True
    assert kf_consent.verify_main_request(headers, path, body) is False


def test_verify_main_request_rejects_bad_signature(monkeypatch):
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_KEY", "kf-key")
    monkeypatch.setattr(config, "KF_MAIN_INTERNAL_SECRET", "s" * 32)
    body = b"{}"
    headers = {
        "x-internal-api-key": "kf-key",
        "x-internal-api-timestamp": str(int(time.time())),
        "x-internal-api-nonce": "n",
        "x-internal-api-signature": "bad",
    }
    assert kf_consent.verify_main_request(headers, "/api/internal/pii/delete", body) is False


class TestOutboxRedis:
    """Redis outbox 的原子 claim / requeue / processing 恢复。"""

    @staticmethod
    def _setup(monkeypatch):
        import fakeredis

        client = fakeredis.FakeRedis(decode_responses=True)
        monkeypatch.setattr(kf_consent.store, "_get_redis", lambda: client)
        monkeypatch.setattr(kf_consent.store, "_redis_failed", False, raising=False)
        monkeypatch.setattr(config, "KF_MAIN_INTERNAL_KEY", "kf-key")
        monkeypatch.setattr(config, "KF_MAIN_INTERNAL_SECRET", "s" * 32)
        monkeypatch.setattr(kf_consent, "get_legal_content_hash", lambda: None)
        return client

    def test_flush_claims_and_acks(self, monkeypatch):
        client = self._setup(monkeypatch)
        calls = []
        monkeypatch.setattr(kf_consent, "_post", lambda path, payload: calls.append(path) or True)

        kf_consent.record_event("wk1", "wm1", "GRANTED", "v1")
        assert client.llen(kf_consent._OUTBOX_KEY) == 1
        assert kf_consent.flush_outbox() == 1
        assert calls == ["/api/internal/kf/consent-event"]
        assert client.llen(kf_consent._OUTBOX_KEY) == 0
        assert client.llen(kf_consent._OUTBOX_PROCESSING_KEY) == 0

    def test_failed_item_requeued(self, monkeypatch):
        client = self._setup(monkeypatch)
        monkeypatch.setattr(kf_consent, "_post", lambda path, payload: False)

        kf_consent.record_event("wk1", "wm1", "GRANTED", "v1")
        assert kf_consent.flush_outbox() == 0
        assert client.llen(kf_consent._OUTBOX_KEY) == 1
        assert client.llen(kf_consent._OUTBOX_PROCESSING_KEY) == 0

    def test_recover_processing(self, monkeypatch):
        client = self._setup(monkeypatch)
        raw = json.dumps({"path": "/api/internal/kf/identity-link", "payload": {"openKfid": "wk1"}})
        client.rpush(kf_consent._OUTBOX_PROCESSING_KEY, raw)
        kf_consent.recover_outbox()
        assert client.llen(kf_consent._OUTBOX_PROCESSING_KEY) == 0
        assert client.llen(kf_consent._OUTBOX_KEY) == 1

    def test_purge_removes_from_processing(self, monkeypatch):
        client = self._setup(monkeypatch)
        raw = json.dumps(
            {
                "path": "/api/internal/kf/consent-event",
                "payload": {"openKfid": "wk1", "externalUserId": "wm1"},
            },
            ensure_ascii=False,
        )
        client.rpush(kf_consent._OUTBOX_PROCESSING_KEY, raw)
        assert kf_consent.purge_outbox_for_user("wk1", "wm1") == 1
        assert client.llen(kf_consent._OUTBOX_PROCESSING_KEY) == 0

    def test_concurrent_flush_does_not_duplicate(self, monkeypatch):
        import threading

        client = self._setup(monkeypatch)
        calls = []
        monkeypatch.setattr(kf_consent, "_post", lambda path, payload: calls.append(path) or True)
        for i in range(10):
            kf_consent.record_event("wk1", "wm1", "GRANTED", f"v{i}")

        threads = [threading.Thread(target=kf_consent.flush_outbox) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert len(calls) == 10
        assert client.llen(kf_consent._OUTBOX_KEY) == 0
        assert client.llen(kf_consent._OUTBOX_PROCESSING_KEY) == 0
