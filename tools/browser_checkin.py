#!/usr/bin/env python3
"""在 GitHub Actions 里用真实 Chromium 打开豆包活动页点「立即签到」。

目的：landing/checkin 需要活动页 JS 现场生成的签名，纯 HTTP 复现不了；
这里让页面自己的 JS 去签，我们只负责注入登录态并点按钮。
"""
from __future__ import annotations

import json
import os
import re
import sys
import time

from playwright.sync_api import sync_playwright

LANDING = "https://www.doubao.com/pc/agent-explore"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Doubao/2.33.5 SamanthaDoubao/2.33.5 Chrome/131.0.0.0 Safari/537.36"
)
CLICK_TEXTS = ("立即签到", "立即领取", "签到领额度", "今日签到")
SHOTS = "screenshots"


def parse_cookie(raw: str) -> dict[str, str]:
    pairs = {}
    for chunk in raw.split(";"):
        if "=" in chunk:
            k, v = chunk.split("=", 1)
            pairs[k.strip()] = v.strip()
    return pairs


def log(msg: str) -> None:
    print(msg, flush=True)


def wait_for_text(page, words, timeout_s=120) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            body = page.inner_text("body")
        except Exception:
            body = ""
        if any(w in body for w in words):
            return True
        page.wait_for_timeout(1500)
    return False


def main() -> int:
    cookie_raw = os.environ.get("DOUBAO_COOKIE", "").strip()
    if not cookie_raw:
        log("缺少 DOUBAO_COOKIE")
        return 2
    os.makedirs(SHOTS, exist_ok=True)
    stamp = int(time.time())
    result = {"status": "unknown", "detail": "", "screenshot": ""}

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
        ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 960}, locale="zh-CN")
        for k, v in parse_cookie(cookie_raw).items():
            try:
                ctx.add_cookies([{"name": k, "value": v, "domain": ".doubao.com", "path": "/"}])
            except Exception:
                pass
        page = ctx.new_page()
        page.goto(LANDING, wait_until="domcontentloaded", timeout=60000)
        # SPA 需要时间拉活动数据；轮询到出现任务卡片为止
        seen = wait_for_text(page, ("每日签到", "签到", "活动"), 150)
        shot1 = f"{SHOTS}/01-{stamp}.png"
        page.screenshot(path=shot1, full_page=True)
        body = page.inner_text("body")
        log("页面首屏文本片段：" + re.sub(r"\s+", " ", body)[:400])

        if not seen:
            result.update(status="page_not_ready", detail="150s 内没加载出活动内容", screenshot=shot1)
            browser.close()
            return emit(result)

        for marker in ("仅支持在豆包电脑版", "仅支持豆包电脑版", "下载电脑版"):
            if marker in body:
                result.update(status="client_only", detail=f"页面提示「{marker}」", screenshot=shot1)
                browser.close()
                return emit(result)

        if "每日签到" in body and "立即签到" not in body:
            result.update(status="already", detail="「每日签到」在、「立即签到」不在", screenshot=shot1)
            browser.close()
            return emit(result)

        clicked = None
        for text in CLICK_TEXTS:
            try:
                loc = page.get_by_role("button", name=text, exact=False)
                if loc.count() == 0:
                    loc = page.get_by_text(text, exact=False)
                if loc.count() == 0:
                    continue
                target = loc.first
                if target.is_visible():
                    target.click(timeout=8000)
                    clicked = text
                    break
            except Exception as exc:
                log(f"点击「{text}」失败：{str(exc)[:80]}")
                continue

        if not clicked:
            result.update(status="no_button", detail="页面上没找到签到按钮", screenshot=shot1)
            browser.close()
            return emit(result)

        page.wait_for_timeout(2000)
        ok = wait_for_text(page, ("签到成功", "已签到", "明日再来", "领取成功"), 60)
        shot2 = f"{SHOTS}/02-{stamp}.png"
        page.screenshot(path=shot2, full_page=True)
        after = page.inner_text("body")
        log("点击后文本片段：" + re.sub(r"\s+", " ", after)[:400])
        if ok or ("每日签到" in after and "立即签到" not in after):
            result.update(status="claimed", detail=f"点击「{clicked}」后页面显示已签", screenshot=shot2)
        else:
            result.update(status="clicked", detail=f"点击「{clicked}」但未见成功标志", screenshot=shot2)
        browser.close()
    return emit(result)


def emit(result: dict) -> int:
    log("RESULT " + json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in ("claimed", "already") else 1


if __name__ == "__main__":
    sys.exit(main())
