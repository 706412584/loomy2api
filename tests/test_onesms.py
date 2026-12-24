"""1-sms（One SMS）通用短信接码 tests — local fake platform, no network, no money.

覆盖客户端（quote / 取号 / 查短信 / 释放 / PENDING 查单）与面板接口
（报价接口、channel=onesms 的接码注册、apiKey 不回显）。
"""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

from loomy2api.onesms import OneSmsClient, OneSmsError, normalize_phone
from loomy2api.smsreg import normalize_channel, register_batch
from tests.support import FakeAccountClient, FakeUpstream, make_config, write_accounts


class FakeOneSms:
    """Minimal stand-in for 1-sms.com 通用短信 endpoints (apiKey header auth)."""

    def __init__(self):
        self.api_key = "test-one-sms-key"
        self.available = True
        self.fee_cents = 8
        self.phones = ["+8613800000111", "13800000122"]
        self.msg = "【讯飞】验证码 654321，5 分钟内有效"
        self.cost = 0.05
        self.message_pending = 0     # number of 处理中 replies before success
        self.timeout = False
        self.extract_pending_polls = 0
        self.query_pending_polls = 0
        self.sms_id = 2000
        self.last_phone = ""
        self.quotes = 0
        self.extract_bodies = []
        self.message_calls = 0
        self.message_bodies = []
        self.query_bodies = []
        self.released = []
        self.server = None

    def _json(self, handler, obj, status=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("Content-Length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)

    def start(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _payload(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    return json.loads(raw.decode("utf-8"))
                except Exception:                        # noqa: BLE001
                    return {}

            def _auth(self):
                return (self.headers.get("apiKey") or "") == fake.api_key

            def _deny(self):
                fake._json(self, {"success": False, "code": "FAILURE_PARAM_ERROR",
                                  "message": "缺少 apiKey 请求头"}, 400)

            def do_GET(self):
                path = urlparse(self.path).path
                if path == "/api/sms/common/quote":
                    if not self._auth():
                        return self._deny()
                    fake.quotes += 1
                    fake._json(self, {"success": True, "data": {
                        "available": fake.available, "currency": "USD",
                        "fee": fake.fee_cents}})
                    return
                fake._json(self, {"success": False, "code": "NOT_FOUND",
                                  "message": "not found"}, 404)

            def do_POST(self):
                path = urlparse(self.path).path
                if not self._auth():
                    return self._deny()
                body = self._payload()
                if path == "/api/sms/common/number/extract":
                    fake.extract_bodies.append(body)
                    if fake.extract_pending_polls > 0:
                        fake.extract_pending_polls -= 1
                        fake._json(self, {
                            "success": False, "code": "FAILURE_SERVICE_ERROR",
                            "message": "订单处理中",
                            "data": {"requestNo": body.get("requestNo") or "sys-1",
                                     "state": "PENDING"}}, 400)
                        return
                    if not fake.phones:
                        fake._json(self, {"success": False,
                                          "code": "FAILURE_SERVICE_ERROR",
                                          "message": "暂无可用号码"}, 400)
                        return
                    phone = fake.phones.pop(0)
                    fake.last_phone = phone
                    fake.sms_id += 1
                    fake._json(self, {"success": True, "data": {
                        "smsId": fake.sms_id, "number": phone}})
                    return
                if path == "/api/sms/common/message":
                    fake.message_calls += 1
                    fake.message_bodies.append(body)
                    if fake.timeout:
                        data = {"smsId": body.get("smsId"),
                                "phone": fake.last_phone, "msg": "",
                                "status": 4, "cost": 0}
                    elif fake.message_pending > 0:
                        fake.message_pending -= 1
                        data = {"smsId": body.get("smsId"),
                                "phone": fake.last_phone, "msg": "",
                                "status": 3, "cost": 0}
                    else:
                        data = {"smsId": body.get("smsId"),
                                "phone": fake.last_phone, "msg": fake.msg,
                                "status": 1, "cost": fake.cost}
                    fake._json(self, {"success": True, "data": data})
                    return
                if path == "/api/sms/common/number/query":
                    fake.query_bodies.append(body)
                    if fake.query_pending_polls > 0:
                        fake.query_pending_polls -= 1
                        fake._json(self, {
                            "success": False, "code": "FAILURE_SERVICE_ERROR",
                            "message": "处理中",
                            "data": {"requestNo": body.get("requestNo"),
                                     "state": "PENDING"}}, 400)
                        return
                    phone = fake.phones.pop(0) if fake.phones else "13800000999"
                    fake.last_phone = phone
                    fake.sms_id += 1
                    fake._json(self, {"success": True, "data": {
                        "smsId": fake.sms_id, "number": phone}})
                    return
                if path == "/api/sms/common/number/release":
                    fake.released.append(body.get("smsId"))
                    fake._json(self, {"success": True, "data": {}})
                    return
                fake._json(self, {"success": False, "code": "NOT_FOUND",
                                  "message": "not found"}, 404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return "http://127.0.0.1:%d" % self.server.server_address[1]

    def stop(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()


class TestNormalizePhone(unittest.TestCase):
    def test_strips_country_code_and_separators(self):
        self.assertEqual(normalize_phone("+8613800000111"), "13800000111")
        self.assertEqual(normalize_phone("+86 138-0000-0111"), "13800000111")
        self.assertEqual(normalize_phone("13800000111"), "13800000111")

    def test_keeps_other_numbers(self):
        self.assertEqual(normalize_phone("+1234567890"), "1234567890")


class TestNormalizeChannel(unittest.TestCase):
    def test_aliases(self):
        self.assertEqual(normalize_channel(""), "fysms")
        self.assertEqual(normalize_channel("fysms"), "fysms")
        self.assertEqual(normalize_channel("onesms"), "onesms")
        self.assertEqual(normalize_channel("1-sms"), "onesms")
        self.assertEqual(normalize_channel("OneSMS"), "onesms")

    def test_unknown_rejected(self):
        with self.assertRaises(ValueError):
            normalize_channel("nope")


class TestOneSmsClient(unittest.TestCase):
    def setUp(self):
        self.fake = FakeOneSms()
        self.base = self.fake.start()

    def tearDown(self):
        self.fake.stop()

    def client(self, key=None):
        return OneSmsClient(key or self.fake.api_key, base=self.base)

    def test_quote(self):
        data = self.client().quote()
        self.assertTrue(data["available"])
        self.assertEqual(data["currency"], "USD")
        self.assertEqual(data["fee"], 8)
        self.assertEqual(self.fake.quotes, 1)
        self.assertEqual(self.fake.extract_bodies, [])

    def test_bad_api_key_surfaces_error(self):
        with self.assertRaises(OneSmsError) as ctx:
            self.client("wrong-key").quote()
        self.assertIn("FAILURE_PARAM_ERROR", str(ctx.exception))

    def test_get_phone_and_code(self):
        client = self.client()
        phone = client.get_phone("讯飞")
        self.assertEqual(phone, "13800000111")          # +86 stripped
        self.assertTrue(client.last_sms_id)
        body = self.fake.extract_bodies[-1]
        self.assertEqual(body["keyword"], "讯飞")
        self.assertTrue(body["requestNo"].startswith("loomy-"))
        self.assertEqual(client.last_request_no, body["requestNo"])

        sms = client.get_code(phone, "讯飞", max_wait=5, interval=0)
        self.assertEqual(sms, self.fake.msg)
        self.assertEqual(client.last_cost, 0.05)
        self.assertEqual(self.fake.message_bodies[-1]["smsId"], client.last_sms_id)

    def test_processing_then_success(self):
        self.fake.message_pending = 2
        client = self.client()
        client.get_phone()
        sms = client.get_code(max_wait=20, interval=0)
        self.assertEqual(sms, self.fake.msg)
        self.assertEqual(self.fake.message_calls, 3)

    def test_timeout_returns_none_and_releases(self):
        self.fake.timeout = True
        client = self.client()
        client.get_phone()
        self.assertIsNone(client.get_code(max_wait=5, interval=0))
        self.assertTrue(client.blacklist())
        self.assertEqual(self.fake.released, [client.last_sms_id])

    def test_pending_extract_is_resolved_by_query(self):
        from loomy2api import onesms

        self.fake.extract_pending_polls = 1
        self.fake.query_pending_polls = 1
        old = onesms._PENDING_QUERY_INTERVAL
        onesms._PENDING_QUERY_INTERVAL = 0.01
        try:
            client = self.client()
            phone = client.get_phone("讯飞")
        finally:
            onesms._PENDING_QUERY_INTERVAL = old
        self.assertEqual(phone, "13800000111")
        self.assertEqual(len(self.fake.query_bodies), 2)
        self.assertEqual(self.fake.query_bodies[0]["requestNo"],
                         self.fake.extract_bodies[-1]["requestNo"])

    def test_16_prefix_is_released_and_skipped(self):
        """默认排除 16 开头的号码：取到就释放，再取下一个。"""
        self.fake.phones = ["16593994601", "+8613800000111"]
        client = self.client()
        phone = client.get_phone("讯飞")
        self.assertEqual(phone, "13800000111")
        self.assertEqual(client.last_skipped, ["16593994601"])
        self.assertEqual(self.fake.released, [2001])       # 第一个号已释放
        self.assertEqual(client.last_sms_id, 2002)

    def test_all_16_prefix_stops_after_max_attempts(self):
        self.fake.phones = ["16500000001", "16500000002"]
        client = self.client()
        with self.assertRaises(OneSmsError) as ctx:
            client.get_phone("讯飞", max_attempts=2)
        self.assertIn("排除", str(ctx.exception))
        self.assertEqual(len(self.fake.released), 2)
        self.assertEqual(len(client.last_skipped), 2)

    def test_exclude_prefixes_can_be_disabled(self):
        self.fake.phones = ["16593994601"]
        client = OneSmsClient(self.fake.api_key, base=self.base,
                              exclude_prefixes=())
        self.assertEqual(client.get_phone("讯飞"), "16593994601")
        self.assertEqual(client.last_skipped, [])

    def test_include_prefixes_accept_only_selected(self):
        """指定开头（可多选）只接受命中的号码，其他释放重取。"""
        self.fake.phones = ["18500000001", "13800000002"]
        client = OneSmsClient(self.fake.api_key, base=self.base,
                              include_prefixes=("13", "15"))
        self.assertEqual(client.get_phone("讯飞"), "13800000002")
        self.assertEqual(client.last_skipped, ["18500000001"])
        self.assertEqual(self.fake.released, [2001])

    def test_include_prefixes_override_default_exclude(self):
        self.fake.phones = ["16500000001"]
        client = OneSmsClient(self.fake.api_key, base=self.base,
                              include_prefixes=("16",))
        self.assertEqual(client.get_phone("讯飞"), "16500000001")


class TestRegisterBatchOneSms(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.fake = FakeOneSms()
        self.base = self.fake.start()
        self.upstream = FakeUpstream()
        self.upstream_base = self.upstream.start()
        write_accounts(self.dir / "accounts.json", [])
        self.cfg = make_config(self.dir, self.upstream_base)
        self.cfg["onesms_base"] = self.base

    def tearDown(self):
        self.fake.stop()
        self.upstream.stop()
        self.tmp.cleanup()

    def _gateway(self):
        from loomy2api.server import Gateway
        gw = Gateway(self.cfg)
        gw.pool.client = FakeAccountClient()
        return gw

    def test_register_creates_permanent_account(self):
        gw = self._gateway()
        summary = register_batch(gw, 1, channel="onesms",
                                 api_key=self.fake.api_key, max_wait=5)
        self.assertEqual(summary["channel"], "onesms")
        self.assertEqual(summary["done"], 1)
        self.assertEqual(summary["failed"], 0)
        row = summary["results"][0]
        self.assertTrue(row["ok"])
        self.assertEqual(row["phone"], "13800000111")
        self.assertTrue(row["permanent"])
        self.assertEqual(row["cost"], 0.05)
        self.assertEqual(summary["charged"], 0.05)
        self.assertIsNone(summary["balance_before"])
        acc = gw.pool.get("13800000111")
        self.assertIsNotNone(acc)
        self.assertTrue(acc.permanent)

    def test_backend_error_does_not_create_account(self):
        self.fake.phones = []
        gw = self._gateway()
        summary = register_batch(gw, 1, channel="onesms",
                                 api_key=self.fake.api_key, max_wait=5)
        self.assertEqual(summary["done"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertIn("暂无可用号码", summary["results"][0]["error"])

    def test_register_skips_16_prefix_number(self):
        self.fake.phones = ["16593994601", "13800000111"]
        gw = self._gateway()
        summary = register_batch(gw, 1, channel="onesms",
                                 api_key=self.fake.api_key, max_wait=5)
        row = summary["results"][0]
        self.assertTrue(row["ok"])
        self.assertEqual(row["phone"], "13800000111")
        self.assertEqual(row["skipped"], ["16593994601"])
        self.assertEqual(self.fake.released, [2001])
        self.assertIsNone(gw.pool.get("16593994601"))

    def test_downgraded_account_is_not_stored(self):
        """1-sms 新号若只有免费模型，入库检测拦截、不写入号池。"""
        self.upstream.models_payload = {
            "object": "list",
            "data": [{"id": "spark-x2.6-low"}, {"id": "spark-x2.6-4b"}],
        }
        gw = self._gateway()
        summary = register_batch(gw, 1, channel="onesms",
                                 api_key=self.fake.api_key, max_wait=5)
        self.assertEqual(summary["done"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["downgraded"], 1)
        self.assertTrue(summary["results"][0]["downgraded"])
        self.assertIsNone(gw.pool.get("13800000111"))
        saved = json.loads((self.dir / "accounts.json").read_text(encoding="utf-8"))
        self.assertNotIn("13800000111",
                         [a.get("name") for a in saved.get("accounts", [])])

    def test_quote_unavailable_stops_before_extract(self):
        self.fake.available = False
        gw = self._gateway()
        with self.assertRaises(Exception):
            register_batch(gw, 1, channel="onesms",
                           api_key=self.fake.api_key, max_wait=5)
        self.assertEqual(self.fake.extract_bodies, [])

    def test_on_log_streams_detailed_steps(self):
        lines = []
        gw = self._gateway()
        register_batch(gw, 1, channel="onesms", api_key=self.fake.api_key,
                       max_wait=5, on_log=lines.append)
        text = "\n".join(lines)
        for needle in ("取号成功：13800000111", "讯飞已发送验证码", "等待短信",
                       "收到短信，验证码 654321", "短信登录成功",
                       "模型权限检测", "已写入号池", "登录密码已设置并验证",
                       "完成 ✓"):
            self.assertIn(needle, text)
        self.assertTrue(lines and all(x.startswith("[1/1] ") for x in lines))


class TestPanelRegisterOneSms(unittest.TestCase):
    """HTTP-level: quote endpoint, channel dispatch, apiKey never echoed."""

    def setUp(self):
        from loomy2api.server import Gateway, Handler, Server

        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.fake = FakeOneSms()
        self.base = self.fake.start()
        self.upstream = FakeUpstream()
        upstream_base = self.upstream.start()
        write_accounts(self.dir / "accounts.json", [])
        self.cfg = make_config(self.dir, upstream_base)
        self.cfg["onesms_base"] = self.base
        self.gateway = Gateway(self.cfg)
        self.gateway.pool.client = FakeAccountClient()
        handler = type("Bound", (Handler,), {"gateway": self.gateway})
        self.httpd = Server(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.fake.stop()
        self.upstream.stop()
        self.tmp.cleanup()

    def post(self, path, payload):
        request = urllib.request.Request(
            self.url + path, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        response = urllib.request.urlopen(request, timeout=60)
        return json.loads(response.read())

    def get(self, path):
        response = urllib.request.urlopen(self.url + path, timeout=30)
        return json.loads(response.read())

    def test_quote_endpoint_saves_key_and_never_echoes_it(self):
        payload = self.post("/api/panel/onesms/quote",
                            {"onesms_api_key": self.fake.api_key})
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["available"])
        self.assertEqual(payload["fee"], 8)
        self.assertEqual(payload["fee_usd"], 0.08)
        self.assertEqual(payload["currency"], "USD")
        self.assertEqual(self.fake.extract_bodies, [])      # nothing taken
        self.assertEqual(self.cfg.get("onesms_api_key"), self.fake.api_key)
        self.assertNotIn(self.fake.api_key, json.dumps(payload))
        state = self.gateway.panel.state()
        self.assertTrue(state["config"]["onesms_api_key_set"])
        self.assertNotIn(self.fake.api_key, json.dumps(state))

    def test_register_with_onesms_channel(self):
        payload = self.post("/api/panel/accounts/register-sms", {
            "channel": "onesms",
            "onesms_api_key": self.fake.api_key,
            "count": 1, "confirm": True,
        })
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["channel"], "onesms")
        self.assertEqual(payload["done"], 1)
        self.assertEqual(payload["charged"], 0.05)
        self.assertNotIn(self.fake.api_key, json.dumps(payload))
        self.assertTrue(any(a["name"] == "13800000111"
                            for a in payload["state"]["accounts"]))
        self.assertEqual(self.cfg.get("onesms_api_key"), self.fake.api_key)

    def test_saved_key_is_reused_when_field_is_blank(self):
        self.cfg["onesms_api_key"] = self.fake.api_key
        payload = self.post("/api/panel/accounts/register-sms", {
            "channel": "onesms", "count": 1, "confirm": True,
        })
        self.assertEqual(payload["done"], 1)

    def test_register_requires_confirm(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/panel/accounts/register-sms", {
                "channel": "onesms", "onesms_api_key": self.fake.api_key,
                "count": 1})
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(self.fake.extract_bodies, [])

    def test_unknown_channel_is_rejected_before_spending(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/panel/accounts/register-sms", {
                "channel": "bogus", "count": 1, "confirm": True})
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(self.fake.extract_bodies, [])

    def test_include_prefixes_are_enforced_and_saved(self):
        self.fake.phones = ["18500000001", "13800000002"]
        payload = self.post("/api/panel/accounts/register-sms", {
            "channel": "onesms", "onesms_api_key": self.fake.api_key,
            "count": 1, "confirm": True, "include_prefixes": ["13"]})
        self.assertEqual(payload["done"], 1)
        row = payload["results"][0]
        self.assertEqual(row["phone"], "13800000002")
        self.assertEqual(row["skipped"], ["18500000001"])
        self.assertEqual(self.cfg.get("onesms_include_prefixes"), ["13"])
        self.assertEqual(payload["state"]["config"]["onesms_include_prefixes"],
                         ["13"])

    def test_invalid_include_prefix_is_rejected_before_spending(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self.post("/api/panel/accounts/register-sms", {
                "channel": "onesms", "onesms_api_key": self.fake.api_key,
                "count": 1, "confirm": True, "include_prefixes": ["abc"]})
        self.assertEqual(ctx.exception.code, 400)
        self.assertEqual(self.fake.extract_bodies, [])

    def test_sms_progress_endpoint_returns_detailed_lines(self):
        self.post("/api/panel/accounts/register-sms", {
            "channel": "onesms", "onesms_api_key": self.fake.api_key,
            "count": 1, "confirm": True})
        prog = self.get("/api/panel/sms-progress")
        self.assertTrue(prog["ok"])
        self.assertFalse(prog["running"])
        text = "\n".join(prog["lines"])
        self.assertIn("开始注册 1 个", text)
        self.assertIn("取号成功：13800000111", text)
        self.assertIn("批次完成：成功 1/1", text)


if __name__ == "__main__":
    unittest.main()
