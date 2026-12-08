"""用户级存储 key 的单一来源。

所有按 (open_kfid, external_userid) 键控的 key 必须在这里生成，
PII 导出/删除和业务写入共用同一套构造函数，避免 key 漂移导致漏删/漏导出。
"""

SESSION_PREFIX = "sess:"
PROFILE_PREFIX = "profile:"
PRIVACY_PREFIX = "privacy:"
PRIVACY_DECLINED_PREFIX = "privacy-declined:"
PRIVACY_REVOKED_PREFIX = "privacy-revoked:"
PRIVACY_NOTICE_SENT_PREFIX = "privacy-notice-sent:"
PRIVACY_REMINDER_SENT_PREFIX = "privacy-reminder-sent:"
ORDER_FLOW_PREFIX = "orderflow:"
TRANSFERRED_PREFIX = "kf:transferred:"
WELCOME_SENT_PREFIX = "welcome-sent:"
WELCOME_FALLBACK_PREFIX = "welcome-fallback:"
REVIEW_DUE_PREFIX = "review-due:"
KF_USER_PREFIX = "kf-user:"
PENDING_ENTER_SESSION_PREFIX = "kf:pending-enter-session:"
AGENT_PREFIX = "agent:"
RATE_LIMIT_PREFIX = "rl:"
MSGID_PREFIX = "kf:msgid:"
CURSOR_PREFIX = "kf:cursor:"


def session(open_kfid: str, external_userid: str) -> str:
    return f"{SESSION_PREFIX}{open_kfid}:{external_userid}"


def profile(open_kfid: str, external_userid: str) -> str:
    return f"{PROFILE_PREFIX}{open_kfid}:{external_userid}"


def privacy(open_kfid: str, external_userid: str, version: str) -> str:
    return f"{PRIVACY_PREFIX}{version}:{open_kfid}:{external_userid}"


def legacy_privacy(open_kfid: str, external_userid: str) -> str:
    return f"{PRIVACY_PREFIX}{open_kfid}:{external_userid}"


def privacy_declined(open_kfid: str, external_userid: str) -> str:
    return f"{PRIVACY_DECLINED_PREFIX}{open_kfid}:{external_userid}"


def privacy_revoked(open_kfid: str, external_userid: str) -> str:
    return f"{PRIVACY_REVOKED_PREFIX}{open_kfid}:{external_userid}"


def privacy_notice_sent(open_kfid: str, external_userid: str) -> str:
    return f"{PRIVACY_NOTICE_SENT_PREFIX}{open_kfid}:{external_userid}"


def privacy_reminder_sent(open_kfid: str, external_userid: str) -> str:
    return f"{PRIVACY_REMINDER_SENT_PREFIX}{open_kfid}:{external_userid}"


def orderflow(open_kfid: str, external_userid: str) -> str:
    return f"{ORDER_FLOW_PREFIX}{open_kfid}:{external_userid}"


def transferred(open_kfid: str, external_userid: str) -> str:
    return f"{TRANSFERRED_PREFIX}{open_kfid}:{external_userid}"


def welcome_sent(open_kfid: str, external_userid: str) -> str:
    return f"{WELCOME_SENT_PREFIX}{open_kfid}:{external_userid}"


def welcome_fallback(open_kfid: str, external_userid: str, scene_param: str) -> str:
    return f"{WELCOME_FALLBACK_PREFIX}{open_kfid}:{external_userid}:{scene_param}"


def review_due(open_kfid: str, external_userid: str, follow_date: str) -> str:
    return f"{REVIEW_DUE_PREFIX}{open_kfid}:{external_userid}:{follow_date}"


def kf_user(open_kfid: str, external_userid: str) -> str:
    return f"{KF_USER_PREFIX}{open_kfid}:{external_userid}"


def pending_enter_session(open_kfid: str, external_userid: str) -> str:
    return f"{PENDING_ENTER_SESSION_PREFIX}{open_kfid}:{external_userid}"


def last_agent(external_userid: str) -> str:
    return f"{AGENT_PREFIX}{external_userid}"


def ratelimit(external_userid: str) -> str:
    return f"{RATE_LIMIT_PREFIX}{external_userid}"


def msgid(msg_id: str) -> str:
    return f"{MSGID_PREFIX}{msg_id}"


def cursor(open_kfid: str) -> str:
    return f"{CURSOR_PREFIX}{open_kfid}"
