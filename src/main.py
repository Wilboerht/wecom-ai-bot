"""
NIHPLOD 旎柏 AI 智能客服 — FastAPI 服务入口

启动: uvicorn src.main:app --host 0.0.0.0 --port 8080
"""
import hmac
import json
import logging
import re
import threading
import time
import traceback
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, Header, Request, Query
from fastapi.responses import JSONResponse, PlainTextResponse, Response, RedirectResponse
from starlette.concurrency import run_in_threadpool
from .config import config
from .wecom.crypto import WXBizMsgCrypt
from .core import handle_callback, process_kf_messages
from .links import load_links, get_target
from .ai import store
from . import metrics
from .log_utils import mask_id, sanitize_log_value
from .queue_service import ReliableQueue

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL.upper(), logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


def _key_matches(provided: str, expected: str) -> bool:
    """Constant-time 内部 key 比较；未配置 expected 时一律拒绝。"""
    if not expected:
        return False
    return hmac.compare_digest(
        provided.encode("utf-8", "ignore"), expected.encode()
    )

# 可靠队列：Redis list + processing list；无 Redis 时退化为进程内队列
kf_queue = ReliableQueue(
    # 动态解析，保证测试/运行期替换 store._get_redis 后仍然生效
    redis_getter=lambda: store._get_redis(),
    processor=lambda job: process_kf_messages(job["token"], job["open_kfid"]),
)


_memory_cleanup_stop = threading.Event()


def _memory_cleanup_loop() -> None:
    while not _memory_cleanup_stop.wait(300):
        try:
            store.cleanup_memory()
        except Exception:
            logger.exception("内存过期数据清理失败")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from . import kf_consent

    kf_queue.start()
    kf_consent.start_worker()
    _memory_cleanup_stop.clear()
    threading.Thread(target=_memory_cleanup_loop, name="memory-cleanup", daemon=True).start()
    try:
        yield
    finally:
        _memory_cleanup_stop.set()
        kf_consent.stop_worker()
        kf_queue.stop()


app = FastAPI(title="NIHPLOD AI 客服", docs_url=None, redoc_url=None, lifespan=lifespan)

load_links()

# 未配置 Redis 时去重/限流/会话全部落在进程内存，多 worker 部署下各进程状态不一致
if not config.REDIS_URL:
    logger.warning(
        "未配置 REDIS_URL：去重/限流/会话/档案/隐私授权为进程内存模式，"
        "仅适用于单 worker 部署且重启会丢失数据；生产建议配置 Redis"
    )

if config.NON_KF_AUTO_REPLY_ENABLED:
    logger.warning(
        "NON_KF_AUTO_REPLY_ENABLED=1：公众号/企微应用普通消息已开启 AI 自动回复；"
        "该路径已接入隐私声明/限流/被动回复截断，请确认文案与政策一致"
    )

if not config.INTERNAL_API_KEY:
    logger.warning("INTERNAL_API_KEY 未配置：/api/kf-link 与测肤报告联动将不可用")
if not config.PII_INTERNAL_API_KEY:
    logger.warning("PII_INTERNAL_API_KEY 未配置：/api/pii/* 导出/删除接口将返回 401")
if not (config.KF_MAIN_INTERNAL_KEY and config.KF_MAIN_INTERNAL_SECRET):
    logger.warning("KF_MAIN_INTERNAL_KEY/SECRET 未配置：同意事件与身份映射不会发送到主站")
for _kfid, _account in getattr(config, "_accounts", {}).items():
    if _account.get("advisor_report") and not (config.INTERNAL_API_KEY and config.ADVISOR_REPORT_API_URL):
        logger.warning("账号 %s 开启 advisor_report，但缺少 INTERNAL_API_KEY/ADVISOR_REPORT_API_URL", _kfid)


# code 写入日志前清洗：URL 解码后可含换行/控制字符，防止伪造日志行
_LOG_SAFE_RE = re.compile(r"[^0-9A-Za-z_-]")


def _sanitize_log_code(code: str) -> str:
    """日志用 code 清洗：非白名单字符替换为 ?，并截断 64 字符"""
    return _LOG_SAFE_RE.sub("?", code)[:64]


@app.get("/l/{code}")
def short_link(code: str, request: Request):
    """短链跳转: /l/{code} → 真实购买链接"""
    url = get_target(code)
    safe_code = _sanitize_log_code(code)
    if not url:
        logger.info("短链未命中: code=%s", safe_code)
        return Response(content="链接不存在", status_code=404)
    # 转化统计：只记 code 与 UA，不记 IP 等 PII（nginx 已做 real_ip）
    logger.info(
        "短链点击: code=%s ua=%s",
        safe_code,
        sanitize_log_value(request.headers.get("user-agent", "-"), 200),
    )
    return RedirectResponse(url=url, status_code=302)

crypto_wecom = WXBizMsgCrypt(
    token=config.WECOM_TOKEN,
    encoding_aes_key=config.WECOM_ENCODING_AES_KEY,
    corp_id=config.WECOM_CORP_ID,
)

crypto_wx = None
if config.WX_APP_ID:
    crypto_wx = WXBizMsgCrypt(
        token=config.WX_TOKEN,
        encoding_aes_key=config.WX_ENCODING_AES_KEY,
        corp_id=config.WX_APP_ID,
    )


# 只有回调路由允许 200 空响应（防企微/微信重试风暴）；其他路由异常必须暴露真实 5xx
_CALLBACK_PATHS = {"/callback", "/wx-callback"}


@app.middleware("http")
async def catch_errors(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception:
        logger.error("未处理异常: %s", traceback.format_exc())
        return Response(content="", status_code=500 if request.url.path not in _CALLBACK_PATHS else 200)
    if request.url.path.startswith("/api/"):
        # PII / 内部链接接口不允许被浏览器或中间代理缓存
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/health")
async def health():
    storage = store.redis_state()
    return {
        "status": "ok",
        "storage": storage,
        "degraded": storage == "degraded",
        "queue_pending": kf_queue.depth(),
        "queue_dead": kf_queue.dead_depth(),
    }


@app.get("/metrics")
async def metrics_endpoint(x_internal_key: str = Header("", alias="x-internal-key")):
    """业务指标（接待量/AI失败率/转人工率/限流命中/orderflow转化等），x-internal-key 鉴权"""
    # 同 /api/kf-link：encode 防非 ASCII key 抛 TypeError
    if not _key_matches(x_internal_key, config.INTERNAL_API_KEY):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    data = metrics.summary()
    data["storage"] = store.redis_state()
    data["queue"] = {
        "pending": kf_queue.depth(),
        "dead": kf_queue.dead_depth(),
    }
    return data


# 定期把指标汇总打一行日志（METRICS_LOG_INTERVAL 秒，0 关闭）；不必翻日志即可看趋势
metrics.start_periodic_logger(config.METRICS_LOG_INTERVAL)


# ---- 客服链接生成（供 advisor 子站服务端代理调用） ----
# 官方要求：scene_param 必须拼接在「获取客服账号链接」接口返回的 url 之后，
# 返回的链接不允许修改或复制参数到其他链接使用。
# key 含 scene：scene 变化不能返回旧链接；加锁防并发首次请求重复调 add_contact_way
_kf_link_cache: dict[tuple[str, str], str] = {}
_kf_link_cache_time: dict[tuple[str, str], float] = {}
_kf_link_lock = threading.Lock()
_KF_LINK_TTL = 12 * 3600


def _get_advisor_link(open_kfid: str, scene: str) -> str:
    key = (open_kfid, scene)
    now = time.time()
    with _kf_link_lock:
        cached = _kf_link_cache.get(key)
        if cached and now - _kf_link_cache_time.get(key, 0) < _KF_LINK_TTL:
            return cached

        from .wecom.wxkf import get_account_link

        url = get_account_link(config.WECOM_CORP_ID, config.WECOM_SECRET, open_kfid, scene)
        if not url:
            raise RuntimeError("get_account_link 返回空链接")
        _kf_link_cache[key] = url
        _kf_link_cache_time[key] = now
        return url


@app.get("/api/kf-link")
def advisor_kf_link(
    x_session_id: str = Header("", alias="x-session-id"),
    x_internal_key: str = Header("", alias="x-internal-key"),
):
    """生成带 scene_param 的护肤顾问客服链接（x-internal-key 校验，仅供服务端间调用）

    sessionId 必须通过 x-session-id 请求头传递，避免进入 Nginx/Cloudflare 访问日志。
    """
    # encode 为 bytes 再比较：非 ASCII 的 key 直接 compare_digest(str) 会抛 TypeError 被中间件吞成空 200
    if not _key_matches(x_internal_key, config.INTERNAL_API_KEY):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    session_id = x_session_id.strip()
    if not re.fullmatch(r"[0-9A-Za-z\-]{8,128}", session_id):
        return JSONResponse({"error": "invalid session_id"}, status_code=400)

    if not config.KF_ADVISOR_OPEN_KFID:
        return JSONResponse({"error": "KF_ADVISOR_OPEN_KFID not configured"}, status_code=501)

    try:
        base_url = _get_advisor_link(config.KF_ADVISOR_OPEN_KFID, config.KF_SCENE)
    except Exception as e:
        logger.error("生成客服链接失败: %s", e)
        return JSONResponse({"error": "link generation failed"}, status_code=502)

    sep = "&" if "?" in base_url else "?"
    url = f"{base_url}{sep}scene_param={quote(session_id, safe='')}"
    return {"url": url}


# ---- PII 导出/删除（个人信息保护法 查阅权/删除权，仅供服务端间调用） ----
# 与 /api/kf-link 相同的 x-internal-key 鉴权；出错返回真实状态码，不走全局 200 兜底
_PII_ID_RE = re.compile(r"[0-9A-Za-z_\-]{1,128}")


def _pii_check(open_kfid: str, external_userid: str, x_internal_key: str):
    """PII 管理端点公共校验：鉴权 + 参数白名单。通过返回 None，否则返回错误响应"""
    # 同 /api/kf-link：encode 防非 ASCII key 抛 TypeError
    if not _key_matches(x_internal_key, config.PII_INTERNAL_API_KEY):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if not _PII_ID_RE.fullmatch(open_kfid) or not _PII_ID_RE.fullmatch(external_userid):
        return JSONResponse({"error": "invalid open_kfid or external_userid"}, status_code=400)
    return None


def _purge_user_consent_outbox(open_kfid: str, external_userid: str, deleted: list[str]):
    """??????????? outbox????? 503?????? return?"""
    try:
        from .kf_consent import purge_outbox_for_user

        removed = purge_outbox_for_user(open_kfid, external_userid)
        if removed:
            deleted.append(f"consent-outbox:{removed}")
    except Exception as e:
        logger.error("PII consent outbox purge failed: open_kfid=%s err=%s", open_kfid, e)
        return JSONResponse({"error": "delete failed"}, status_code=503)
    return None


@app.get("/api/pii/export")
def pii_export(
    x_open_kfid: str = Header("", alias="x-open-kfid"),
    x_external_userid: str = Header("", alias="x-external-userid"),
    x_internal_key: str = Header("", alias="x-internal-key"),
):
    """导出用户全部数据（查阅权）；标识必须通过请求头传递。"""
    open_kfid = x_open_kfid.strip()
    external_userid = x_external_userid.strip()
    err = _pii_check(open_kfid, external_userid, x_internal_key)
    if err:
        return err
    try:
        data = store.export_user_data(open_kfid, external_userid)
    except RuntimeError as e:
        logger.error("PII 导出失败: open_kfid=%s err=%s", open_kfid, e)
        status = 503 if str(e) == "redis_unavailable" else 500
        return JSONResponse({"error": "export failed"}, status_code=status)
    except Exception as e:
        logger.error("PII 导出失败: open_kfid=%s err=%s", open_kfid, e)
        return JSONResponse({"error": "export failed"}, status_code=500)
    # 审计日志：只记标识与动作，不记数据内容；euid 只记前 8 位
    logger.info("PII 导出: open_kfid=%s euid=%s", open_kfid, mask_id(external_userid))
    try:
        from .kf_consent import export_outbox_for_user

        data["consent_outbox"] = export_outbox_for_user(open_kfid, external_userid)
    except Exception as e:
        logger.error("PII consent outbox export failed: open_kfid=%s err=%s", open_kfid, e)
        return JSONResponse({"error": "export failed"}, status_code=503)
    return data


@app.post("/api/pii/delete")
def pii_delete(
    x_open_kfid: str = Header("", alias="x-open-kfid"),
    x_external_userid: str = Header("", alias="x-external-userid"),
    x_internal_key: str = Header("", alias="x-internal-key"),
):
    """删除用户全部数据（删除权，破坏性操作仅 POST，不用 GET）"""
    open_kfid = x_open_kfid.strip()
    external_userid = x_external_userid.strip()
    err = _pii_check(open_kfid, external_userid, x_internal_key)
    if err:
        return err
    try:
        deleted = store.delete_user_data(open_kfid, external_userid)
    except RuntimeError as e:
        logger.error("PII 删除失败: open_kfid=%s err=%s", open_kfid, e)
        status = 503 if str(e) == "redis_unavailable" else 500
        return JSONResponse({"error": "delete failed"}, status_code=status)
    except Exception as e:
        logger.error("PII 删除失败: open_kfid=%s err=%s", open_kfid, e)
        return JSONResponse({"error": "delete failed"}, status_code=500)
    categories = [k.split(":")[0] for k in deleted]
    logger.info("PII 删除: open_kfid=%s euid=%s 删除类别=%s", open_kfid, mask_id(external_userid), categories)
    err = _purge_user_consent_outbox(open_kfid, external_userid, deleted)
    if err:
        return err
    return {"deleted": deleted}


@app.post("/api/internal/pii/delete")
async def internal_pii_delete(request: Request):
    """主站注销时调用：按 HMAC 签名删除 KF 外部用户数据。"""
    body = await request.body()
    from .kf_consent import verify_main_request

    if not verify_main_request(request.headers, "/api/internal/pii/delete", body):
        return JSONResponse({"error": "unauthorized"}, status_code=401)

    try:
        data = json.loads(body)
        open_kfid = str(data.get("openKfid") or data.get("open_kfid") or "").strip()
        external_userid = str(
            data.get("externalUserId") or data.get("external_userid") or ""
        ).strip()
    except Exception:
        return JSONResponse({"error": "invalid body"}, status_code=400)
    if not _PII_ID_RE.fullmatch(open_kfid) or not _PII_ID_RE.fullmatch(external_userid):
        return JSONResponse({"error": "invalid params"}, status_code=400)

    try:
        deleted = store.delete_user_data(open_kfid, external_userid)
    except RuntimeError as e:
        logger.error("KF internal PII delete failed: open_kfid=%s err=%s", open_kfid, e)
        status = 503 if str(e) == "redis_unavailable" else 500
        return JSONResponse({"error": "delete failed"}, status_code=status)
    except Exception as e:
        logger.error("KF internal PII delete failed: open_kfid=%s err=%s", open_kfid, e)
        return JSONResponse({"error": "delete failed"}, status_code=500)
    logger.info(
        "KF internal PII delete: open_kfid=%s euid=%s deleted=%s",
        open_kfid,
        mask_id(external_userid),
        len(deleted),
    )
    err = _purge_user_consent_outbox(open_kfid, external_userid, deleted)
    if err:
        return err
    return {"deleted": deleted}


@app.get("/callback")
async def verify_url(
    msg_signature: str = Query(..., alias="msg_signature"),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    echostr: str = Query(...),
):
    try:
        plain = crypto_wecom.verify_url(msg_signature, timestamp, nonce, echostr)
        return PlainTextResponse(content=plain.decode("utf-8"))
    except Exception as e:
        logger.error(f"URL验证失败: {e}")
        return Response(content="", status_code=200)


@app.post("/callback")
async def handle_callback_route(request: Request):
    body = await request.body()
    query = dict(request.query_params)
    # 与 /wx-callback 同理：企微应用普通消息（非 kf 事件）的被动回复会同步调 AI，移入线程池
    return await run_in_threadpool(_route, body.decode("utf-8"), query, crypto_wecom)


@app.get("/wx-callback")
async def wx_verify_url(
    msg_signature: str = Query(..., alias="msg_signature"),
    timestamp: str = Query(...),
    nonce: str = Query(...),
    echostr: str = Query(...),
):
    if not crypto_wx:
        return Response(content="", status_code=200)
    try:
        plain = crypto_wx.verify_url(msg_signature, timestamp, nonce, echostr)
        return PlainTextResponse(content=plain.decode("utf-8"))
    except Exception as e:
        logger.error(f"WX URL验证失败: {e}")
        return Response(content="", status_code=200)


@app.post("/wx-callback")
async def handle_wx_callback_route(request: Request):
    if not crypto_wx:
        return Response(content="", status_code=200)
    body = await request.body()
    query = dict(request.query_params)
    # 普通消息被动回复会同步调 AI（最长 28s+重试），移入线程池避免卡死事件循环
    return await run_in_threadpool(_route, body.decode("utf-8"), query, crypto_wx)


def _route(body: str, query: dict, crypto: WXBizMsgCrypt) -> Response:
    # 十亿 laughs 防护：正常回调无 DTD，且外层 XML 只含 base64 密文（不会出现 <!），
    # 解析前直接拒绝含 DOCTYPE 的 body；按验签失败同等方式处理（记 warning、返回 200 空）
    if "<!doctype" in body.lower():
        logger.warning("回调 XML 含 DOCTYPE 声明，疑似实体注入攻击，已拒绝")
        return Response(content="", status_code=200)

    result = handle_callback(body, query, crypto)

    # 微信客服消息 — 放入可靠队列，立即返回 200
    if result.get("kf_token"):
        kf_queue.enqueue({
            "token": result["kf_token"],
            "open_kfid": result["kf_open_kfid"],
        })
        return Response(content="", status_code=200)

    # 普通消息 — 同步返回加密 XML
    reply_xml = result.get("reply_xml")
    if reply_xml:
        return Response(content=reply_xml, media_type="application/xml")

    return Response(content="", status_code=200)
