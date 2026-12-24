"""1-sms.com（One SMS）接码平台「通用短信」客户端（纯标准库）。

接口文档：https://1-sms.com/api-docs.html（OpenAPI: https://1-sms.com/v3/api-docs）
鉴权用请求头 ``apiKey``；响应统一是
``{success, code, message, data, timestamp}``，失败时 HTTP 状态码非 200。

:mod:`loomy2api.smsreg` 只依赖和 :class:`~loomy2api.fysms.FysmsClient` 相同的
三个方法：``get_phone`` / ``get_code`` / ``blacklist``。通用短信按关键词
（默认「讯飞」）取中国大陆号码；和 fysms 不同，**取号时按实时售价扣费**，
也没有余额查询接口（只有 :meth:`OneSmsClient.quote` 的公开报价）。
"""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import Any, Dict, Optional
from urllib.parse import urlencode

from .httpc import request as _http

__all__ = ["OneSmsClient", "OneSmsError", "ONESMS_API", "DEFAULT_KEYWORD",
           "DEFAULT_MAX_POLLS", "DEFAULT_EXCLUDE_PREFIXES", "normalize_phone"]

ONESMS_API = "https://1-sms.com"
DEFAULT_KEYWORD = "讯飞"
#: 120 秒 / 5 秒一次，与 fysms 的轮询预算一致。
DEFAULT_MAX_POLLS = 24
#: 默认排除的号段：16 开头（虚拟运营商号，经常是被回收的旧号，收不到新手奖励）。
DEFAULT_EXCLUDE_PREFIXES = ("16",)
#: 取到被排除号段时，释放后最多再取几次。
DEFAULT_TAKE_ATTEMPTS = 8

_UA = "Mozilla/5.0 (Linux; Android 10)"
#: 取号返回 PENDING（未结算）时的查单间隔与总预算（秒）。
_PENDING_QUERY_INTERVAL = 2.0
_PENDING_QUERY_WAIT = 20.0

#: ``POST /api/sms/common/message`` 的 data.status（文档定义）。
MSG_DATA_ERROR = 0
MSG_OK = 1
MSG_FAILED = 2
MSG_PROCESSING = 3
MSG_TIMEOUT = 4
MSG_RELEASED = 5


class OneSmsError(RuntimeError):
    """One SMS 返回的业务错误 / 网络错误。"""

    def __init__(self, message: str, *, code: str = "", status: int = 0,
                 data: Optional[Dict[str, Any]] = None,
                 retry_after: float = 0.0):
        super().__init__(message)
        self.code = code
        self.status = status
        self.data = data if isinstance(data, dict) else {}
        self.retry_after = float(retry_after or 0)


def normalize_phone(value: str) -> str:
    """把平台返回的号码归一成讯飞短信登录用的 11 位大陆手机号。"""
    s = re.sub(r"[\s\-()]", "", str(value or ""))
    if s.startswith("+"):
        s = s[1:]
    if s.startswith("86") and len(s) == 13:
        s = s[2:]
    return s


class OneSmsClient:
    """一个 1-sms 通用短信会话。线程不安全，按需创建、用完即弃。"""

    #: 1-sms 通用短信在取号时就扣费（fysms 是收到验证码才扣）。
    FEE_ON_CODE = False
    MAX_POLLS = DEFAULT_MAX_POLLS

    def __init__(self, api_key: str, *, timeout: float = 30,
                 base: str = ONESMS_API, keyword: str = DEFAULT_KEYWORD,
                 exclude_prefixes: Optional[tuple] = None,
                 include_prefixes: Optional[tuple] = None):
        self.api_key = str(api_key or "").strip()
        self.timeout = timeout
        #: Only overridden by tests (a local fake platform).
        self.base = str(base or ONESMS_API).rstrip("/")
        self.keyword = str(keyword or DEFAULT_KEYWORD).strip() or DEFAULT_KEYWORD
        #: 取到这些前缀的号码会立即释放并重取（``()`` 关闭该过滤）。
        prefixes = DEFAULT_EXCLUDE_PREFIXES if exclude_prefixes is None else exclude_prefixes
        self.exclude_prefixes = tuple(
            str(p).strip() for p in prefixes if str(p).strip())
        #: 只接受这些前缀的号码（空 = 不限）；不匹配的同样释放并重取。
        self.include_prefixes = tuple(
            str(p).strip() for p in (include_prefixes or ()) if str(p).strip())
        #: 最近一次取号的 smsId / 请求号（smsId 用于查短信和释放）。
        self.last_sms_id = 0
        self.last_phone = ""
        self.last_request_no = ""
        #: 本次 get_phone 里因命中排除号段/不符合指定开头而释放掉的号码。
        self.last_skipped: list = []
        #: 最近一次 message 查询返回的费用（接口原值）。
        self.last_cost: Optional[float] = None

    # -- plumbing -------------------------------------------------------

    def _request(self, path: str, *, method: str = "GET",
                 payload: Optional[Dict[str, Any]] = None,
                 query: Optional[Dict[str, Any]] = None) -> tuple:
        url = self.base + path
        if query:
            url += ("&" if "?" in url else "?") + urlencode(query)
        headers = {"User-Agent": _UA, "Accept": "application/json"}
        if self.api_key:
            headers["apiKey"] = self.api_key
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            status, _hdrs, data = _http(url, method=method, headers=headers,
                                        body=body, timeout=self.timeout)
        except OSError as exc:
            raise OneSmsError(
                f"One SMS 连接失败（需直连，不能走代理/VPN）：{exc}") from exc
        text = data.decode("utf-8", "replace")
        try:
            obj = json.loads(text)
        except Exception as exc:                        # noqa: BLE001
            snippet = text.strip()[:160] or "(空响应)"
            raise OneSmsError(
                f"One SMS 响应无法解析（HTTP {status}，{path}）：{snippet}") from exc
        if not isinstance(obj, dict):
            raise OneSmsError(f"One SMS 响应格式异常（{path}）：{text[:160]}")
        return status, obj

    def _api(self, path: str, *, method: str = "GET",
             payload: Optional[Dict[str, Any]] = None,
             query: Optional[Dict[str, Any]] = None) -> Any:
        """Call an endpoint and return ``data``; raise unless ``success`` is true."""
        status, obj = self._request(path, method=method, payload=payload,
                                    query=query)
        if obj.get("success") is True:
            data = obj.get("data")
            return data if data is not None else {}
        code = str(obj.get("code") or f"HTTP {status}")
        message = str(obj.get("message") or "").strip() or f"HTTP {status}"
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        retry_after = 0.0
        raw_retry = data.get("retryAfterSeconds")
        if raw_retry is not None:
            try:
                retry_after = float(raw_retry)
            except (TypeError, ValueError):
                retry_after = 0.0
        raise OneSmsError(
            f"One SMS 错误 {code}（{path}）：{message}",
            code=code, status=status, data=data, retry_after=retry_after)

    # -- read-only ------------------------------------------------------

    def quote(self) -> Dict[str, Any]:
        """通用短信公开报价：``{available, currency, fee}``（fee 为美分）。

        只读、不扣费；余额没有公开接口，控制台才能看到。
        """
        return self._api("/api/sms/common/quote") or {}

    # -- numbers / SMS --------------------------------------------------

    def _prefix_blocked(self, phone: str) -> bool:
        """True when ``phone`` cannot be used under the prefix rules.

        指定了 ``include_prefixes`` 时它是严格白名单（默认的排除号段不再
        生效，否则勾选 16 会永远取不到号）；未指定时只看 ``exclude_prefixes``。
        """
        if self.include_prefixes:
            return not phone.startswith(self.include_prefixes)
        if self.exclude_prefixes and phone.startswith(self.exclude_prefixes):
            return True
        return False

    def get_phone(self, keyword: str = "", *,
                  max_attempts: int = DEFAULT_TAKE_ATTEMPTS) -> str:
        """按关键词取一个中国大陆通用号码。**取号时即按实时售价扣费。**

        1-sms 不提供号段筛选参数：命中 ``exclude_prefixes``（默认 16 开头）
        或不在 ``include_prefixes``（指定开头，可多个）里的号码会立即释放再
        取下一个，最多尝试 ``max_attempts`` 次。
        """
        if not self.api_key:
            raise OneSmsError("未配置 One SMS API Key")
        self.keyword = str(keyword or self.keyword or DEFAULT_KEYWORD).strip() \
            or DEFAULT_KEYWORD
        self.last_skipped = []
        attempts = max(1, int(max_attempts or 1))
        for _attempt in range(attempts):
            request_no = "loomy-" + uuid.uuid4().hex
            payload = {"keyword": self.keyword, "requestNo": request_no}
            try:
                data = self._api("/api/sms/common/number/extract", method="POST",
                                 payload=payload) or {}
            except OneSmsError as exc:
                # 文档约定：待处理（PENDING）时返回 400 FAILURE_SERVICE_ERROR +
                # data.requestNo，要求凭原请求号查单，不能重复取号。
                if str(exc.data.get("state") or "") != "PENDING":
                    raise
                request_no = str(exc.data.get("requestNo") or request_no)
                data = self._settle_pending(request_no)
            if not isinstance(data, dict):
                raise OneSmsError(f"One SMS 取号响应异常：{str(data)[:160]}")
            sms_id = data.get("smsId")
            phone = normalize_phone(data.get("number") or "")
            if sms_id in (None, "") or not phone:
                raise OneSmsError(f"One SMS 取号失败：{str(data)[:160]}")
            try:
                sid = int(sms_id)
            except (TypeError, ValueError):
                raise OneSmsError(f"One SMS 返回的 smsId 无效：{sms_id!r}") from None
            if self._prefix_blocked(phone):
                # 命中排除号段 / 不符合指定开头：不用于注册，立即释放换下一个。
                self.last_skipped.append(phone)
                self._release_id(sid)
                continue
            self.last_sms_id = sid
            self.last_phone = phone
            self.last_request_no = request_no
            self.last_cost = None
            return phone
        sample = "、".join(self.last_skipped[-3:]) or "—"
        raise OneSmsError(
            f"One SMS 连续 {attempts} 次取到的号码都不符合号段要求"
            f"（排除/未命中指定开头，最后：{sample}），已停止重试")

    def _release_id(self, sms_id: int) -> bool:
        try:
            self._api("/api/sms/common/number/release", method="POST",
                      payload={"smsId": int(sms_id)})
            return True
        except Exception:                                # noqa: BLE001
            return False

    def _settle_pending(self, request_no: str) -> Dict[str, Any]:
        """取号返回 PENDING 后，用原 requestNo 查单直到结算或超时。"""
        deadline = time.time() + _PENDING_QUERY_WAIT
        while time.time() < deadline:
            time.sleep(_PENDING_QUERY_INTERVAL)
            try:
                return self._api("/api/sms/common/number/query", method="POST",
                                 payload={"requestNo": request_no}) or {}
            except OneSmsError as exc:
                state = str(exc.data.get("state") or "")
                if state == "PENDING":
                    continue
                if state == "REVIEW":
                    raise OneSmsError(
                        f"One SMS 取号进入人工核对（REVIEW，requestNo={request_no}）："
                        f"{exc}", code=exc.code, status=exc.status,
                        data=exc.data) from exc
                raise
        raise OneSmsError(
            f"One SMS 取号仍在处理中（PENDING，requestNo={request_no}），"
            f"请稍后凭该请求号查单，勿重复取号")

    def get_code(self, phone: str = "", keyword: str = "",
                 *, max_wait: int = 150, interval: int = 5,
                 max_polls: int = DEFAULT_MAX_POLLS) -> Optional[str]:
        """轮询通用短信内容：收到返回原文；已超时返回 ``None``。"""
        if not self.last_sms_id:
            raise OneSmsError("尚未取号（缺少 smsId），无法查询验证码")
        polls = 0
        waited = 0
        while waited < max_wait and polls < max_polls:
            polls += 1
            data = self._api("/api/sms/common/message", method="POST",
                             payload={"smsId": self.last_sms_id}) or {}
            try:
                status = int(data.get("status"))
            except (TypeError, ValueError):
                status = -1
            msg = str(data.get("msg") or "")
            if data.get("cost") is not None:
                try:
                    self.last_cost = float(data.get("cost"))
                except (TypeError, ValueError):
                    pass
            if status == MSG_OK:
                if msg:
                    return msg
            elif status == MSG_TIMEOUT:
                return None
            elif status == MSG_RELEASED:
                raise OneSmsError(f"One SMS 号码已释放（smsId={self.last_sms_id}）")
            elif status == MSG_FAILED:
                raise OneSmsError(
                    f"One SMS 短信接收失败（smsId={self.last_sms_id}）")
            elif status == MSG_DATA_ERROR:
                raise OneSmsError(
                    f"One SMS 短信查询数据错误（smsId={self.last_sms_id}）")
            # MSG_PROCESSING / 未知状态：继续轮询
            time.sleep(interval)
            waited += interval
        return None

    def blacklist(self, phone: str = "") -> bool:
        """释放号码（对应 fysms 的 ``blacklist``）：成功返回 ``True``，失败不抛异常。"""
        if not self.last_sms_id:
            return False
        return self._release_id(self.last_sms_id)
