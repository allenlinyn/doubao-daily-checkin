"""签到请求的核心实现。

设计原则：
1. 接口地址、请求体全部可配置 —— 官方随时会改，改配置比改代码快。
2. 幂等优先 —— 「已签到」视为成功，不会因为 Actions 触发了两次就报错。
3. 失败必留证 —— 打印响应片段（脱敏），方便回来改关键词。
"""

from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from . import http, logger
from .config import Config

# 业务状态
SUCCESS = "SUCCESS"
ALREADY = "ALREADY"
AUTH_FAILED = "AUTH_FAILED"
RISK = "RISK"
FAILED = "FAILED"

# 豆包活动接口的固定约定（对照线上前端与社区实测）
DEFAULT_CAMPAIGN_GROUP = "pc_incentive_task_mvp_v3"
SIGNIN_CLOSED = "710010702"  # 服务端临时拒绝签到（灰度/风控/时段），接口本身正常
AUTH_CODES = ("710012001",)  # 登录态失效
REPORT_PATH = "/alice/ug/campaign/landing/report"
DETAIL_PATH = "/alice/ug/campaign/v3/detail/"


@dataclass
class CheckinResult:
    status: str
    message: str
    http_status: int = 0
    amount: str = ""
    body_snippet: str = ""
    elapsed: float = 0.0
    attempts: int = 1
    raw: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        """SUCCESS 和 ALREADY 都算这一天过完了。"""
        return self.status in (SUCCESS, ALREADY)

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "ok": self.ok,
            "message": self.message,
            "http_status": self.http_status,
            "amount": self.amount,
            "elapsed": round(self.elapsed, 2),
            "attempts": self.attempts,
            "body_snippet": self.body_snippet,
        }


_UNICODE_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")


def _normalize(text: str) -> str:
    """把 JSON 里转义的中文还原成真字符。

    很多接口返回的是 "\\u7b7e\\u5230\\u6210\\u529f" 而不是「签到成功」，
    不还原的话关键词匹配、额度提取会全部失效。
    """
    if "\\u" not in text:
        return text
    return _UNICODE_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)


def _dig(data: Any, path: str) -> Any:
    """极简 JSON 取值：a.b.c / a.0.b"""
    current = data
    for part in path.split("."):
        if isinstance(current, dict):
            if part not in current:
                return None
            current = current[part]
        elif isinstance(current, list):
            try:
                current = current[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return current


def _check_json_path(body: Any, rules: list[str]) -> bool | None:
    """按 "path=value" 规则校验，返回 None 表示规则不适用/无法解析。"""
    if not rules:
        return None
    for rule in rules:
        if "=" not in rule:
            continue
        path, _, expected = rule.partition("=")
        actual = _dig(body, path.strip())
        if actual is None:
            continue
        if str(actual).strip().lower() == expected.strip().lower():
            return True
    return False


def _extract_amount(text: str) -> str:
    """从响应里尽量抠出「+200 额度」这类数字，纯锦上添花。"""
    patterns = [
        r"[+＋]\s*(\d+)\s*(?:活动)?额度",
        r"(?:获得|领取|赠送)[^\d]{0,6}(\d+)\s*(?:活动)?额度",
        r"\"(?:amount|credit|quota|reward)\"\s*:\s*(\d+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return ""


def _has_checked_in(node: Any, depth: int = 0) -> bool:
    """在活动详情响应里找 checked_in / checked_in_today 为真的字段。"""
    if depth > 8 or node is None:
        return False
    if isinstance(node, dict):
        for key in ("checked_in_today", "checked_in", "today_checked"):
            if node.get(key) is True:
                return True
        return any(_has_checked_in(value, depth + 1) for value in node.values())
    if isinstance(node, list):
        return any(_has_checked_in(value, depth + 1) for value in node)
    return False


class CheckinClient:
    def __init__(self, config: Config) -> None:
        self.config = config

    def _classify(self, http_status: int, text: str) -> tuple[str, str]:
        lowered = text.lower()

        # 先判「已签到」：响应里往往同时包含「签到」字样，顺序错了会误判成成功
        for keyword in self.config.already_keywords:
            if keyword.lower() in lowered:
                return ALREADY, f"今日已签到（命中关键词：{keyword}）"

        # 再用 JSON 规则判定（比关键词准，优先于成功关键词）
        verdict = None
        if self.config.success_json_path:
            try:
                verdict = _check_json_path(json.loads(text), self.config.success_json_path)
            except (json.JSONDecodeError, TypeError):
                verdict = None
        if verdict is True:
            return SUCCESS, "签到成功（JSON 规则命中）"

        for keyword in self.config.success_keywords:
            if keyword.lower() in lowered:
                return SUCCESS, f"签到成功（命中关键词：{keyword}）"

        for keyword in self.config.risk_keywords:
            if keyword.lower() in lowered:
                return RISK, f"疑似触发风控/人机验证（命中关键词：{keyword}）"

        for keyword in self.config.auth_keywords:
            if keyword.lower() in lowered:
                return AUTH_FAILED, f"Cookie 可能已失效（命中关键词：{keyword}）"

        # 业务码比关键词更可靠：710012001 登录态失效；710010702 服务端临时拒绝签到
        for code in AUTH_CODES:
            if code in text:
                return AUTH_FAILED, f"Cookie 可能已失效（接口返回 {code}）"
        if SIGNIN_CLOSED in text:
            return FAILED, f"接口返回 {SIGNIN_CLOSED}（服务端临时拒绝签到，稍后重试）"

        # 严格判定：HTTP 2xx 只说明请求被服务端接受了，业务层照样可能失败
        # （活动未开始、风控拒绝、会话失效但接口仍回 200）。必须命中上面任何一条
        # 成功规则才算过，否则一律判失败，让 Actions 飘红，杜绝"绿着但没签到"。
        if 200 <= http_status < 300:
            return FAILED, "签到返回 2xx 但未命中成功规则（未见 code=0 或成功关键词），按失败处理"

        return FAILED, f"签到失败，HTTP {http_status}"

    # ---- 活动接口的前置动作与复核 -------------------------------------

    def _group_code(self) -> str:
        """从签到请求体里取活动组代码（body 形如 {"scene": "..."}）。"""
        try:
            payload = json.loads(self.config.body or "{}")
        except json.JSONDecodeError:
            return DEFAULT_CAMPAIGN_GROUP
        if isinstance(payload, dict):
            for key in ("scene", "campaign_group_code"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return DEFAULT_CAMPAIGN_GROUP

    def _derive_url(self, path: str, override: str) -> str:
        """复用签到地址的域名与 query 信封参数，只换路径。"""
        if override:
            return override
        parts = urlsplit(self.config.url)
        return urlunsplit((parts.scheme, parts.netloc, path, parts.query, ""))

    @property
    def report_url(self) -> str:
        return self._derive_url(REPORT_PATH, self.config.report_url)

    @property
    def detail_url(self) -> str:
        return self._derive_url(DETAIL_PATH, self.config.detail_url)

    def _campaign_api(self) -> bool:
        """只有豆包活动接口才做点击上报/详情复核，换成别的地址一律跳过。"""
        if self.config.report_url or self.config.detail_url:
            return True
        return "/alice/ug/campaign/" in self.config.url

    def _report_click(self) -> None:
        """签到前置：上报一次卡片点击。缺了它签到会被服务端直接拒绝（710010702）。

        上报失败不阻断签到，服务端最多再拒一次。
        """
        body = self.config.report_body or json.dumps(
            {
                "event_type": "click",
                "biz_event_name": "daily_signin",
                "biz_params": {
                    "campaign_code": "daily_signin",
                    "campaign_group_code": self._group_code(),
                },
                "card_event": {"card_group_id": "", "campaign_code": "daily_signin"},
            },
            ensure_ascii=False,
        )
        try:
            response = http.request(
                method="POST",
                url=self.report_url,
                headers=self.config.headers,
                body=body,
                timeout=self.config.timeout,
            )
            logger.info(f"签到前上报点击完成（HTTP {response.status}）")
        except ConnectionError as exc:
            logger.warn(f"签到前上报点击失败（不阻断签到）：{exc}")

    def _alternate_body(self) -> str | None:
        """旧载荷：带上 biz_params，前端新载荷被拒时作兼容兜底。"""
        try:
            payload = json.loads(self.config.body or "{}")
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict) or "biz_params" in payload:
            return None
        alt = dict(payload)
        alt["biz_params"] = {
            "campaign_code": "daily_signin",
            "campaign_group_code": self._group_code(),
        }
        return json.dumps(alt, ensure_ascii=False)

    def _checked_in_today(self) -> bool:
        """查活动详情：详情说今天已签，就不能判失败。"""
        body = self.config.detail_body or json.dumps(
            {"campaign_group_code": self._group_code()}, ensure_ascii=False
        )
        try:
            response = http.request(
                method="POST",
                url=self.detail_url,
                headers=self.config.headers,
                body=body,
                timeout=self.config.timeout,
            )
        except ConnectionError as exc:
            logger.warn(f"复核活动详情失败：{exc}")
            return False
        text = _normalize(response.text or "")
        logger.debug(f"活动详情 HTTP {response.status}", body=text[:300].replace("\n", " "))
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            logger.warn(f"活动详情不是合法 JSON：{text[:160]}")
            return False
        checked = _has_checked_in(data)
        if not checked:
            logger.info(f"活动详情显示今天未签到（HTTP {response.status}，片段 {text[:160]}）")
        return checked

    def _should_retry(self, status: str, http_status: int) -> bool:
        if status in (SUCCESS, ALREADY, AUTH_FAILED):
            return False
        # 业务明确说不行的（4xx）别硬撞，其余重试
        return not (400 <= http_status < 500 and http_status not in (408, 429))

    def run(self) -> CheckinResult:
        last: CheckinResult | None = None
        started = time.time()

        if self._campaign_api():
            self._report_click()

        body = self.config.body or ""
        switched = False

        for attempt in range(1, self.config.retries + 1):
            logger.info(f"发起签到请求（第 {attempt}/{self.config.retries} 次）", url=self.config.url)

            try:
                response = http.request(
                    method=self.config.method,
                    url=self.config.url,
                    headers=self.config.headers,
                    body=body or None,
                    timeout=self.config.timeout,
                )
            except ConnectionError as exc:
                last = CheckinResult(
                    status=FAILED,
                    message=f"网络请求异常：{exc}",
                    attempts=attempt,
                )
                logger.warn(last.message)
                if attempt < self.config.retries:
                    self._sleep(attempt)
                continue

            text = _normalize(response.text or "")
            snippet = text[:800].replace("\n", " ")
            status, message = self._classify(response.status, text)
            last = CheckinResult(
                status=status,
                message=message,
                http_status=response.status,
                amount=_extract_amount(text),
                body_snippet=snippet,
                attempts=attempt,
            )

            logger.debug(f"HTTP {response.status} → {status}", body=snippet[:200])

            # 710010702 还有一次机会：换成带 biz_params 的旧载荷再撞一次
            if status == FAILED and SIGNIN_CLOSED in text:
                alt = self._alternate_body() if not switched else None
                if alt is not None:
                    switched = True
                    body = alt
                    logger.info("命中 710010702，改用带 biz_params 的旧载荷再试一次")
                    continue
                # 710010702 属于「活动页 SDK 签名缺失」，纯 HTTP 多撞只会叠加风控风险，不再重试
                logger.warn("710010702 需官方活动页 / 客户端 SDK 签名，本轮不再重试")
                break
            if not self._should_retry(status, response.status):
                break
            if attempt < self.config.retries:
                logger.warn(f"{message}，准备重试")
                self._sleep(attempt)

        assert last is not None
        last.elapsed = time.time() - started

        # 被服务端临时拒绝时复核活动详情：详情说今天已签，就不能判成失败（否则假红、重复告警）
        if (
            last.status in (FAILED, RISK)
            and self.config.verify_detail
            and self._campaign_api()
            and self._checked_in_today()
        ):
            logger.info("复核活动详情：今天已签到，按成功处理")
            last.status = ALREADY
            last.message = "今日已签到（签到接口被拒，但活动详情显示今天已签）"

        return last

    def _sleep(self, attempt: int) -> None:
        delay = self.config.retry_backoff * attempt + random.uniform(0, 1.5)
        logger.info(f"等待 {delay:.1f}s 后重试")
        time.sleep(delay)

    def close(self) -> None:  # 兼容旧调用
        return None
