#!/usr/bin/env python3
"""当天已签到成功就跳过本次签到。

背景：签到接口是幂等的，重复签不会多领额度，但每次都会推一条「签到成功」，
多条触发线路（GitHub cron 排队延迟 + 外部定时任务 dispatch）叠在一起时容易刷屏。
因此在真正发签到请求前，先查一下今天（北京时间）是否已经有成功的签到运行，
有就直接跳过，把结果写成 `skip=true` 交给工作流判断。
"""

from __future__ import annotations

import datetime
import json
import os
import urllib.error
import urllib.request

TZ = datetime.timezone(datetime.timedelta(hours=8))
API = "https://api.github.com"
WORKFLOW_PATH = ".github/workflows/checkin.yml"


def _write_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(f"{name}={value}\n")


def _skip(reason: str) -> int:
    print(f"[INFO ] {reason}")
    _write_output("skip", "true")
    return 0


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    current_run = str(os.environ.get("GITHUB_RUN_ID") or "")

    if not token or not repo:
        print("[WARN ] 缺少 GH_TOKEN / GITHUB_REPOSITORY，不做去重检查，继续执行签到")
        _write_output("skip", "false")
        return 0

    today = datetime.datetime.now(TZ).date()
    url = f"{API}/repos/{repo}/actions/runs?per_page=30"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "doubao-checkin-guard",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            runs = json.load(resp).get("workflow_runs", [])
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError) as exc:
        print(f"[WARN ] 查询历史运行失败（{exc}），不做去重检查，继续执行签到")
        _write_output("skip", "false")
        return 0

    for run in runs:
        if str(run.get("id")) == current_run:
            continue
        if run.get("path") != WORKFLOW_PATH:
            continue
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            continue
        created = datetime.datetime.fromisoformat(
            str(run.get("created_at", "")).replace("Z", "+00:00")
        ).astimezone(TZ)
        if created.date() != today:
            continue
        return _skip(f"今天 {created:%H:%M} 已有一次成功签到（运行 {run.get('id')}），本次跳过")

    print("[INFO ] 今天还没有成功签到记录，继续执行")
    _write_output("skip", "false")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
