"""核心逻辑单元测试：python -m unittest discover -s tests -v"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.client import (  # noqa: E402
    ALREADY,
    AUTH_FAILED,
    FAILED,
    RISK,
    SUCCESS,
    CheckinClient,
    CheckinResult,
    _check_json_path,
    _dig,
    _extract_amount,
    _has_checked_in,
)
from src.config import Config  # noqa: E402
from src.http import Response  # noqa: E402
from src.logger import mask  # noqa: E402
from src.notifier import build_message  # noqa: E402


def make_client(**overrides) -> CheckinClient:
    config = Config(cookie="sessionid=abc; sid=def", url="https://example.com/checkin")
    for key, value in overrides.items():
        setattr(config, key, value)
    return CheckinClient(config)


class TestClassify(unittest.TestCase):
    def test_success_keyword(self):
        status, _ = make_client()._classify(200, '{"message":"签到成功，获得200额度"}')
        self.assertEqual(status, SUCCESS)

    def test_already_wins_over_success(self):
        # 响应里同时出现「签到」和「已签到」，必须判成 ALREADY
        status, _ = make_client()._classify(200, '{"message":"今日已签到，明天再来"}')
        self.assertEqual(status, ALREADY)

    def test_auth_failed(self):
        status, _ = make_client()._classify(200, '{"message":"未登录"}')
        self.assertEqual(status, AUTH_FAILED)

    def test_http_401(self):
        status, _ = make_client()._classify(401, "unauthorized")
        self.assertEqual(status, AUTH_FAILED)

    def test_risk(self):
        status, _ = make_client()._classify(200, '{"message":"请完成验证"}')
        self.assertEqual(status, RISK)

    def test_plain_2xx_without_rules_is_failed(self):
        # 2xx 不等于签到成功：没配任何成功规则时必须判失败，不能假绿
        status, _ = make_client()._classify(204, "")
        self.assertEqual(status, FAILED)

    def test_500_is_failed(self):
        status, _ = make_client()._classify(500, "internal error")
        self.assertEqual(status, FAILED)

    def test_custom_json_path(self):
        client = make_client(success_json_path=["data.checkin_status=1"])
        status, _ = client._classify(200, '{"data":{"checkin_status":1}}')
        self.assertEqual(status, SUCCESS)

    def test_json_path_not_match(self):
        client = make_client(success_json_path=["data.checkin_status=1"])
        status, _ = client._classify(200, '{"data":{"checkin_status":0},"msg":"ok"}')
        self.assertEqual(status, FAILED)  # 2xx 但未命中规则 → 判失败
        self.assertEqual(client._classify(400, '{"data":{"checkin_status":0}}')[0], FAILED)


class TestRetryPolicy(unittest.TestCase):
    def test_no_retry_on_success_or_already(self):
        client = make_client()
        self.assertFalse(client._should_retry(SUCCESS, 200))
        self.assertFalse(client._should_retry(ALREADY, 200))

    def test_retry_on_5xx_and_network(self):
        client = make_client()
        self.assertTrue(client._should_retry(FAILED, 500))
        self.assertTrue(client._should_retry(FAILED, 0))

    def test_no_retry_on_business_4xx(self):
        client = make_client()
        self.assertFalse(client._should_retry(FAILED, 400))
        self.assertFalse(client._should_retry(FAILED, 404))

    def test_retry_on_429(self):
        client = make_client()
        self.assertTrue(client._should_retry(RISK, 429))


class TestHelpers(unittest.TestCase):
    def test_dig(self):
        data = {"a": {"b": [{"c": 7}]}}
        self.assertEqual(_dig(data, "a.b.0.c"), 7)
        self.assertIsNone(_dig(data, "a.x.y"))

    def test_json_path_rules(self):
        self.assertTrue(_check_json_path({"code": 0}, ["code=0"]))
        self.assertFalse(_check_json_path({"code": 1}, ["code=0"]))
        self.assertIsNone(_check_json_path({"code": 1}, []))

    def test_extract_amount(self):
        self.assertEqual(_extract_amount("签到成功，+200 活动额度"), "200")
        self.assertEqual(_extract_amount('{"amount": 300}'), "300")
        self.assertEqual(_extract_amount("no number"), "")

    def test_mask(self):
        masked = mask("sessionid=abcdefghijklmn")
        self.assertNotIn("abcdefghij", masked)
        self.assertIn("len=", masked)


class TestNotifyMessage(unittest.TestCase):
    def test_success_title_contains_amount(self):
        result = CheckinResult(status=SUCCESS, message="签到成功", amount="200")
        title, body = build_message(result)
        self.assertIn("成功", title)
        self.assertIn("200", title)
        self.assertIn("SUCCESS", body)

    def test_failure_title(self):
        result = CheckinResult(status=FAILED, message="boom", http_status=500)
        title, _ = build_message(result)
        self.assertIn("失败", title)

    def test_ok_property(self):
        self.assertTrue(CheckinResult(status=ALREADY, message="").ok)
        self.assertFalse(CheckinResult(status=FAILED, message="").ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestNotifyChannels(unittest.TestCase):
    def test_wxpusher_channel_registered(self):
        from src.notifier import CHANNELS

        self.assertIn("wxpusher", CHANNELS)


class TestCampaignFlow(unittest.TestCase):
    """豆包活动接口：点击上报、旧载荷兜底、失败后按详情复核。"""

    URL = "https://www.doubao.com/alice/ug/campaign/landing/checkin?version_code=20800&aid=497858"

    def make(self, **overrides) -> CheckinClient:
        config = Config(cookie="sessionid=abc", url=self.URL, body='{"scene":"pc_incentive_task_mvp_v3"}')
        config.retries = 2
        config.retry_backoff = 0
        config.success_json_path = ["code=0"]
        for key, value in overrides.items():
            setattr(config, key, value)
        return CheckinClient(config)

    def test_derive_url_keeps_host_and_query(self):
        client = self.make()
        self.assertEqual(
            client.report_url,
            "https://www.doubao.com/alice/ug/campaign/landing/report?version_code=20800&aid=497858",
        )
        self.assertEqual(
            client.detail_url,
            "https://www.doubao.com/alice/ug/campaign/v3/detail/?version_code=20800&aid=497858",
        )

    def test_has_checked_in_deep_search(self):
        payload = {"data": {"tasks": [{"campaign_code": "daily_signin", "daily_checkin": {"checked_in_today": True}}]}}
        self.assertTrue(_has_checked_in(payload))
        self.assertFalse(_has_checked_in({"data": {"daily_checkin": {"checked_in_today": False}}}))

    def test_report_then_checkin_success(self):
        calls = []

        def fake_request(method, url, headers=None, body=None, timeout=20.0):
            calls.append((url, body))
            if "/campaign/landing/report" in url:
                return Response(200, '{"code":0}')
            if "/campaign/v3/detail/" in url:
                return Response(200, '{"code":0,"data":{}}')
            return Response(200, '{"code":0,"data":{"checked_in":true,"reward_amount":200}}')

        with patch("src.client.http.request", side_effect=fake_request):
            result = self.make().run()

        self.assertEqual(result.status, SUCCESS)
        self.assertTrue("/campaign/landing/report" in calls[0][0])  # 先报点击
        self.assertIn("daily_signin", calls[0][1])

    def test_signin_closed_then_detail_confirms_already(self):
        bodies = []

        def fake_request(method, url, headers=None, body=None, timeout=20.0):
            if "/campaign/landing/report" in url:
                return Response(200, '{"code":0}')
            if "/campaign/v3/detail/" in url:
                return Response(200, '{"code":0,"data":{"daily_checkin":{"checked_in_today":true,"continuous_days":5}}}')
            bodies.append(body)
            return Response(200, '{"data":null,"code":710010702,"msg":"系统错误"}')

        with patch("src.client.http.request", side_effect=fake_request):
            result = self.make().run()

        self.assertEqual(result.status, ALREADY)
        self.assertIn("biz_params", bodies[1])  # 第二次换成带 biz_params 的旧载荷

    def test_signin_closed_without_confirmation_stays_failed(self):
        def fake_request(method, url, headers=None, body=None, timeout=20.0):
            if "/campaign/landing/report" in url:
                return Response(200, '{"code":0}')
            if "/campaign/v3/detail/" in url:
                return Response(200, '{"code":0,"data":{"daily_checkin":{"checked_in_today":false}}}')
            return Response(200, '{"data":null,"code":710010702,"msg":"系统错误"}')

        with patch("src.client.http.request", side_effect=fake_request):
            result = self.make().run()

        self.assertEqual(result.status, FAILED)
