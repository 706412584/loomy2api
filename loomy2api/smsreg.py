"""接码注册：fysms 取号 → 讯飞短信登录 → 自动设密码。

一次注册 = 一次取号（收费）+ 一条短信。所有入口都必须显式 ``confirm``，
避免误点直接扣费。单号失败只记录，不中断整批。
"""

from __future__ import annotations

import random
import time
from typing import Any, Callable, Dict, List, Optional

from .account import Account, AccountError
from .fysms import DEFAULT_KEYWORD, FYSMS_API, FysmsClient, extract_code
from .onesms import ONESMS_API, OneSmsClient
from .pool import PoolError

__all__ = ["register_one", "register_batch", "fysms_status",
           "normalize_channel", "usable_invite_codes", "collect_invite_codes"]

_CHANNEL_ALIASES = {
    "": "fysms",
    "fysms": "fysms",
    "fysms.cc": "fysms",
    "onesms": "onesms",
    "one-sms": "onesms",
    "one_sms": "onesms",
    "1-sms": "onesms",
    "1sms": "onesms",
}
CHANNELS = ("fysms", "onesms")


def normalize_channel(value: str) -> str:
    """「接码渠道」名称归一：fysms / onesms；未知渠道抛 ``ValueError``。"""
    channel = _CHANNEL_ALIASES.get(str(value or "").strip().lower())
    if channel is None:
        raise ValueError(f"未知接码渠道 / unknown SMS channel: {value}")
    return channel


def _log(gw, message: str) -> None:
    try:
        gw.log(f"[sms-register] {message}")
    except Exception:                                # noqa: BLE001
        pass


def usable_invite_codes(gw, donor: Account) -> List[Dict[str, Any]]:
    """The invitation codes ``donor`` can still hand out.

    A code is usable while it is ``active`` and has uses left.  The pool is
    self-sufficient: every account owns one long-term code (``maxUses=1000``)
    plus an assortment of one-shot spares, so a freshly registered number can
    always be bound to *some* existing account's code.
    """
    overview = gw.models_client.points_overview(donor.session)
    out: List[Dict[str, Any]] = []
    for c in overview.get("invitation_codes") or []:
        code = str(c.get("inviteCode") or "")
        if not code or str(c.get("status") or "") != "active":
            continue
        max_uses = int(c.get("maxUses") or 0)
        used = int(c.get("usedCount") or 0)
        if max_uses > used:
            out.append({"code": code, "max_uses": max_uses, "used": used,
                        "remaining": max_uses - used,
                        "long_term": max_uses >= 1000})
    return out


def collect_invite_codes(gw, targets: List[str]) -> List[tuple]:
    """(code, owner) pairs the given pool accounts can still hand out.

    Called *before* any number is bought: a selection whose donors have no
    usable code should be visible up front, not discovered after ``count``
    numbers have already been paid for.
    """
    out: List[tuple] = []
    for name in targets or []:
        donor = gw.pool.get(str(name))
        if donor is None or not donor.session:
            continue
        try:
            for c in usable_invite_codes(gw, donor):
                out.append((c["code"], donor.name))
        except Exception:                            # noqa: BLE001
            continue
    return out


def _apply_code(gw, acc: Account, code: str, owner: str) -> Dict[str, Any]:
    """Submit ``code`` for ``acc`` and record the outcome on the account."""
    dev = (acc.identity or {}).get("campus_device_id") or ""
    try:
        data = gw.models_client.points_activate(acc.session, dev, code)
    except Exception as exc:                         # noqa: BLE001
        return {"ok": False, "code": code, "from": owner, "error": str(exc)[:160]}
    acc.activated = bool(data.get("activated", True))
    acc.applied_invitation_code = str(data.get("appliedInvitationCode") or code)
    return {"ok": True, "code": code, "from": owner,
            "already": bool(data.get("alreadyActivated")),
            "invitee_reward": data.get("inviteeReward"),
            "inviter_reward": data.get("inviterReward"),
            "permanent_balance": data.get("permanentBalance")}


def fysms_status(username: str, password: str, base: str = "") -> Dict[str, Any]:
    """Login + balance only (no number taken, no money spent)."""
    client = FysmsClient(username, password, base=base or FYSMS_API)
    uid = client.login()
    balance = client.balance()
    return {"ok": True, "userid": uid, "balance": balance}


def register_one(gw, client, *,
                 keyword: str = DEFAULT_KEYWORD,
                 max_wait: int = 150,
                 password: str = "",
                 checkin: bool = False,
                 onboarding: bool = False,
                 log: Optional[Callable[[str], None]] = None) -> Dict[str, Any]:
    """Register a single account. Never raises; returns a result row.

    ``client`` 可以是 :class:`FysmsClient` 或 :class:`OneSmsClient`（同一组
    ``get_phone`` / ``get_code`` / ``blacklist`` 方法）。``password`` empty
    means "generate one and prove it with a real login".  ``log`` receives
    human-readable step lines for the panel's live registration log.
    """
    row: Dict[str, Any] = {"ok": False, "phone": "", "stage": "take_number"}
    pool = gw.pool

    def emit(text: str) -> None:
        if log is None:
            return
        try:
            log(str(text))
        except Exception:                                # noqa: BLE001
            pass

    # 1. number (the platform freezes one code's fee until a code arrives)
    emit(f"取号中（关键词 {keyword or DEFAULT_KEYWORD}）…")
    try:
        phone = client.get_phone(keyword)
    except Exception as exc:                         # noqa: BLE001
        row.update(error=f"取号失败：{exc}")
        emit(f"取号失败：{exc}")
        return row
    row["phone"] = phone
    skipped = getattr(client, "last_skipped", None)
    if skipped:
        row["skipped"] = list(skipped)
        _log(gw, f"取号跳过被排除号段 {len(skipped)} 个并已释放："
                 f"{', '.join(skipped)}")
        emit(f"跳过不符合号段要求的号码 {len(skipped)} 个（已释放）："
             f"{', '.join(skipped)}")
    emit(f"取号成功：{phone}")
    row["stage"] = "send_code"

    # 2. iFlytek SMS code
    emit("向讯飞发送验证码…")
    try:
        payload = pool.client.send_sms_code(phone)
        node = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        msgid = str((node or {}).get("msgid") or "")
        if not msgid:
            raise RuntimeError(f"上游未返回 msgid：{payload}")
    except Exception as exc:                         # noqa: BLE001
        row.update(error=f"发码失败：{exc}")
        _log(gw, f"{phone} 发码失败，号码已取但未使用：{exc}")
        emit(f"发码失败：{exc}")
        return row
    emit("讯飞已发送验证码")

    # 3. wait for the SMS and extract the code
    row["stage"] = "wait_sms"
    emit(f"等待短信（最长 {max_wait} 秒）…")
    try:
        sms = client.get_code(phone, keyword, max_wait=max_wait)
    except Exception as exc:                         # noqa: BLE001
        sms = None
        row["sms_error"] = str(exc)[:200]
        emit(f"查短信异常：{str(exc)[:120]}")
    if not sms:
        row["stage"] = "timeout"
        # fysms only charges when a code is actually returned; 1-sms charges at
        # extract time.  ``blacklist`` is the release call on both platforms.
        emit("超时未收到短信，提交释放…")
        row["blacklisted"] = client.blacklist(phone)
        note = ("超时未收到短信（未扣码费）"
                if getattr(client, "FEE_ON_CODE", True)
                else "超时未收到短信（取号已按实时价扣费）")
        row.update(error=note +
                         ("，订单已提交释放" if row["blacklisted"] else "，释放未成功"))
        emit(("已提交释放" if row["blacklisted"] else "释放未成功") + "：" + note)
        return row
    row["sms"] = sms[:120]
    cost = getattr(client, "last_cost", None)
    if cost is not None:
        row["cost"] = cost
    code = extract_code(sms)
    if not code:
        row.update(stage="parse_code", error=f"未解析出验证码：{sms[:80]}")
        emit(f"收到短信但未解析出验证码：{sms[:80]}")
        return row
    row["code"] = code
    emit(f"收到短信，验证码 {code}")

    # 4. exchange the code for a Loomy session
    row["stage"] = "login"
    emit("短信登录中…")
    try:
        got = pool.client.login_by_sms(phone, code, msgid)
    except Exception as exc:                         # noqa: BLE001
        row.update(error=f"讯飞登录失败：{exc}")
        emit(f"讯飞登录失败：{exc}")
        return row
    emit(f"短信登录成功（userid {got.get('userid') or '—'}）")

    # 4½ 入库前检测：先查这个新号的模型权限，降级号（只剩免费模型 /
    # 缺少池内已有的付费模型）直接不入库，避免污染号池。
    row["stage"] = "model_check"
    emit("入库前模型权限检测…")
    model_ids: Optional[List[str]] = None
    try:
        from .model_events import is_free
        payload = gw.models_client.models(got["session"])
        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, list):
            model_ids = [str(m.get("id")) for m in data
                         if isinstance(m, dict) and m.get("id")]
        paid = pool._paid_union()
        downgraded = (
            model_ids is not None and (
                not model_ids
                or not any(not is_free(m) for m in model_ids)
                or (bool(paid) and any(m not in set(model_ids) for m in paid))
            )
        )
        if model_ids is not None:
            row["models"] = model_ids
        if downgraded:
            listing = ", ".join(model_ids) if model_ids else "无"
            row.update(stage="downgraded", downgraded=True,
                       error=f"降级号（仅 {len(model_ids)} 个模型：{listing}），不入库")
            _log(gw, f"{phone} 入库检测：降级号（{listing}），未入库")
            emit(f"模型权限检测：降级号（{listing}），不入库")
            return row
        if model_ids is None:
            emit("模型权限检测：响应缺少模型列表，继续入库")
        else:
            emit(f"模型权限检测：{len(model_ids)} 个模型")
    except Exception as exc:                         # noqa: BLE001
        # 模型权限探测失败不是「降级」的证据：照常入库，后续 keeper 会再探。
        row["models_error"] = str(exc)[:160]
        _log(gw, f"{phone} 入库前模型检测失败（继续入库）：{exc}")
        emit(f"模型权限检测失败（继续入库）：{str(exc)[:120]}")

    # 5. persist the account
    row["stage"] = "save"
    try:
        acc = pool.get(phone)
        if acc is None:
            acc = pool.add_account(phone, loginid=phone,
                                   session=got["session"],
                                   userid=got.get("userid", ""))
        else:
            acc.session = got["session"]
            acc.userid = got.get("userid") or acc.userid
            acc.obtained_at = int(time.time())
            from . import constants as C
            acc.expire_at = acc.obtained_at + C.SESSION_EXPIRE_SECONDS
            acc.enabled = True
        if model_ids is not None:
            acc.models = tuple(model_ids)
            acc.models_updated_at = int(time.time())
        pool.save(force=True)
    except Exception as exc:                         # noqa: BLE001
        row.update(error=f"保存账号失败：{exc}")
        emit(f"保存账号失败：{exc}")
        return row
    emit("已写入号池")

    row.update(ok=True, name=acc.name, userid=acc.userid, stage="done")

    # the upstream sometimes rejects the first request right after login
    time.sleep(0.6)

    # 6. tell a fresh number from a recycled one.  ``points/first-login`` is
    # the one-time reward call: a fresh account answers with the 15000 signup
    # bonus, while a number that was already a Loomy account before we bought
    # it answers ``alreadyProcessed`` (someone else claimed it) and yields
    # nothing.  Run it here so the batch result marks the dud numbers instead
    # of the user discovering the zero balance hours later.  It also claims
    # the bonus for genuinely fresh numbers, so a later ``checkin`` is just a
    # re-read.
    row["stage"] = "first_login"
    first_login_data: Optional[Dict[str, Any]] = None
    try:
        dev = (acc.identity or {}).get("campus_device_id") or ""
        first_login_data = gw.models_client.points_first_login(acc.session, dev)
        recycled = bool(first_login_data.get("alreadyProcessed"))
        acc.recycled = recycled
        row["recycled"] = recycled
        if recycled:
            row["recycled_note"] = "回收号：新手奖励已被领取（无 15000 永久）"
            _log(gw, f"{phone} 判定为回收号（alreadyProcessed），无注册奖励")
            emit("新人奖励：回收号（已被领取，无 15000 永久奖励）")
        else:
            emit("新人奖励：新号奖励已领取")
    except Exception as exc:                         # noqa: BLE001
        row["first_login_error"] = str(exc)[:160]
        emit(f"新人奖励查询失败：{str(exc)[:120]}")

    # 7. upgrade to a permanent account (set + prove the password)
    row["stage"] = "set_password"
    try:
        row["password"] = pool.set_account_password(acc, password)
        row["permanent"] = True
        emit("登录密码已设置并验证（永久账号）")
    except (PoolError, AccountError) as exc:
        row["password_error"] = str(exc)[:200]
        _log(gw, f"{phone} 自动设置密码失败：{exc}")
        emit(f"设置登录密码失败：{str(exc)[:120]}")

    # 8. quota / daily check-in / onboarding
    try:
        pool.refresh_quota(acc)
        if acc.available is not None:
            emit(f"额度：可用 {acc.available}（余额 {acc.balance} + 每日 {acc.daily_balance}）")
    except Exception:                                # noqa: BLE001
        pass
    if checkin:
        if first_login_data is not None:
            row["checkin"] = not bool(first_login_data.get("alreadyProcessed"))
        else:
            try:
                dev = (acc.identity or {}).get("campus_device_id") or ""
                data = gw.models_client.points_first_login(acc.session, dev)
                row["checkin"] = not bool(data.get("alreadyProcessed"))
            except Exception as exc:                 # noqa: BLE001
                row["checkin_error"] = str(exc)[:160]
        emit("签到：" + ("成功" if row.get("checkin") else "失败/跳过"))
    if onboarding:
        done = 0
        for key in ("first_message", "pick_skill", "generate_ppt", "set_schedule",
                    "install_skill", "configure_remote", "create_soul", "share_soul"):
            try:
                data = gw.models_client.onboarding_complete(acc.session, key)
                if not data.get("alreadyCompleted"):
                    done += 1
            except Exception:                        # noqa: BLE001
                pass
        row["onboarding_done"] = done
        emit(f"新手任务：完成 {done}/8")

    row["stage"] = "done"
    pool.save(force=True)
    summary = (f"注册成功"
               f"{'（永久账号）' if row.get('permanent') else '（未设密码）'}"
               f"{'（回收号，无注册奖励）' if row.get('recycled') else ''}")
    _log(gw, f"{phone} {summary}")
    emit(f"完成 ✓ {summary}")
    return row


def _channel_client(gw, channel: str, *, username: str, password: str,
                    api_key: str, keyword: str):
    """构造渠道客户端并登录（只有 fysms 需要图形验证码登录）。"""
    if channel == "onesms":
        # None = 用客户端默认排除号段（16 开头）；配置为 [] 可关闭过滤。
        prefixes = gw.cfg.get("onesms_exclude_prefixes")
        include = tuple(str(p).strip() for p in
                        (gw.cfg.get("onesms_include_prefixes") or [])
                        if str(p).strip())
        return OneSmsClient(api_key,
                            base=str(gw.cfg.get("onesms_base") or ONESMS_API),
                            keyword=keyword,
                            exclude_prefixes=(None if prefixes is None
                                              else tuple(prefixes)),
                            include_prefixes=include)
    client = FysmsClient(username, password,
                         base=str(gw.cfg.get("fysms_base") or FYSMS_API))
    client.login()
    return client


def register_batch(gw, count: int, *, channel: str = "fysms",
                   username: str = "", password: str = "",
                   api_key: str = "",
                   keyword: str = DEFAULT_KEYWORD, max_wait: int = 150,
                   account_password: str = "",
                   checkin: bool = False, onboarding: bool = False,
                   invite_targets: Optional[List[str]] = None,
                   on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
                   on_log: Optional[Callable[[str], None]] = None
                   ) -> Dict[str, Any]:
    """Register ``count`` accounts sequentially. Stops early when money runs out.

    ``channel`` 是 ``fysms``（账号 + 密码登录）或 ``onesms``（1-sms 通用短信，
    只需要 API Key）。``invite_targets`` names existing pool accounts whose spare
    invitation codes the freshly registered numbers are bound to (one chosen at
    random per new account, ~5000 permanent points for each side).
    """
    channel = normalize_channel(channel)
    client = _channel_client(gw, channel, username=username, password=password,
                             api_key=api_key, keyword=keyword)
    quote: Optional[Dict[str, Any]] = None
    if channel == "onesms":
        # 通用短信号码取号即扣费：先看报价，没号就别取。
        quote = client.quote() or {}
        if quote.get("available") is False:
            raise PoolError("1-sms 当前没有可用的通用短信号码 / no common SMS "
                            "number available")
        balance = None
    else:
        balance = client.balance()

    # Resolve the deliverable codes once, before spending anything: a bad
    # selection (donor with no spare code) should be reported up front rather
    # than after ``count`` numbers have been bought.
    targets = [str(t) for t in (invite_targets or []) if str(t or "").strip()][:5]
    executed = collect_invite_codes(gw, targets)

    results: List[Dict[str, Any]] = []
    for index in range(max(1, int(count))):
        def emit(message: str, _prefix=f"[{index + 1}/{count}] ") -> None:
            if on_log is None:
                return
            try:
                on_log(_prefix + message)
            except Exception:                        # noqa: BLE001
                pass

        row = register_one(gw, client, keyword=keyword, max_wait=max_wait,
                           password=account_password,
                           checkin=checkin, onboarding=onboarding,
                           log=emit)
        if row.get("ok") and executed:
            acc = gw.pool.get(row.get("phone") or "")
            if acc is not None:
                code, owner = random.choice(executed)
                row["invite"] = _apply_code(gw, acc, code, owner)
                gw.pool.save(force=True)
                if row["invite"].get("ok"):
                    emit(f"邀请码绑定成功：{row['invite'].get('code')}"
                         f"（来自 {row['invite'].get('from')}）")
                else:
                    emit(f"邀请码绑定失败：{row['invite'].get('error')}")
        row["index"] = index + 1
        row["total"] = count
        results.append(row)
        if on_progress is not None:
            try:
                on_progress(row)
            except Exception:                        # noqa: BLE001
                pass
        # a missing number means the account balance is gone / the platform
        # is throttling — stop spending rather than hammering it
        err = str(row.get("error") or "")
        if not row.get("phone") and any(
                k in err for k in ("余额不足", "欠费", "RATE_LIMITED")):
            break
        # a code that never arrived means the order was released; keep going
        # on the next number rather than aborting the batch

    ok = [r for r in results if r.get("ok")]
    downgraded = [r for r in results if r.get("downgraded")]
    if channel == "onesms":
        balance_after = None
        costs = [float(r["cost"]) for r in results
                 if isinstance(r.get("cost"), (int, float))]
        charged = round(sum(costs), 4) if costs else None
    else:
        try:
            balance_after = client.balance()
        except Exception:                                # noqa: BLE001
            balance_after = None
        charged = (round(balance - balance_after, 2)
                   if isinstance(balance, (int, float))
                   and isinstance(balance_after, (int, float)) else None)
    return {
        "ok": True,
        "channel": channel,
        "currency": "USD" if channel == "onesms" else "CNY",
        "requested": count,
        "done": len(ok),
        "failed": len(results) - len(ok),
        "downgraded": len(downgraded),
        "balance_before": balance,
        "balance_after": balance_after,
        # fysms: charged only when a code is returned (balance diff).
        # onesms: charged at extract; sum of the ``cost`` in message replies.
        "charged": charged,
        "quote": quote,
        "invite_targets": targets,
        "invite_codes": len(executed),
        "results": results,
    }
