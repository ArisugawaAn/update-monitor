"""X 源（已 POC 验证）：nitter 公共镜像 RSS，完全无账号。

候选链（按序轮试，第一个通过"当前时间线"校验的 feed 即返回；全部失败才报错）：
  1. 直接镜像（RSS 阅读器 UA）
  2. 经 r.jina.ai 免费代抓同一批镜像 —— Actions 的数据中心 IP 被镜像
     Cloudflare 拦截时的兜底（jina 从自己的服务器出口访问）

镜像与独立来源（config.X_FEEDS，如 FxEmbed 的 /feed.xml）按"族"交错：teapaw.org
→ FxEmbed → teapawt.net → FxEmbed 另一部署 → 其余镜像 → jina。各家出故障的
原因和恢复时间都不同，任何一家单独挂掉都只浪费几秒就轮到下一家。背景：
2026-12-10 21:52 UTC 起 X 的 UserTweets 接口间歇性 500，所有第三方（Nitter /
Teapawt / FxEmbed）同时受害——这是上游问题，换请求方出口（代理）无济于事，
只能靠多候选、多轮次自然重试。

能解析 ≠ 能用（2026-12-12 事故）：镜像全灭后 goyimx.com 顶上来应答，返回的却
是 100 条 2019–2025 的历史推文——监控连续几小时"成功"却看不到任何新推文，
还把这批旧推文当新动态推了出去。所以 feed 还要通过"当前时间线"校验
（_is_current_timeline），不通过就换下一个候选。

时间预算：全灭时候选再多，一次检查也只尝试到 X_CHECK_BUDGET_S 为止（不中止
在途请求），避免把整轮 Action 拖到超时。
"""
import re
import time
from email.utils import parsedate_to_datetime

import feedparser
import requests

from monitor import config
from monitor.models import SourceError, Update

_SNOWFLAKE_EPOCH_MS = 1288834974657  # 推文雪花 ID 的纪元；ID >> 22 = 毫秒时间戳

_STATE: dict | None = None  # main 经 set_state 注入（只读）：本源的 seen 历史


def set_state(state: dict) -> None:
    """main.run_once 在 check 前注入 state 引用；这里只读 seen，不做任何持久化。"""
    global _STATE
    _STATE = state


def _key(handle: str) -> str:
    return "x" if handle == config.X_USERS[0] else f"x_{handle}"


def _candidates(user: str | None = None):
    handle = user or config.X_USER
    feeds = [t.format(handle=handle) for t in config.X_FEEDS]
    out = []
    for i in range(max(len(config.X_MIRRORS), len(feeds))):
        if i < len(config.X_MIRRORS):
            mirror = config.X_MIRRORS[i]
            out.append((f"{mirror}/{handle}/rss", f"direct:{mirror}",
                        {"User-Agent": config.X_UA}, config.X_DIRECT_TIMEOUT))
        if i < len(feeds):
            out.append((feeds[i], f"feed:{feeds[i].split('/')[2]}",
                        {"User-Agent": config.X_UA}, config.X_DIRECT_TIMEOUT))
    for mirror in config.X_MIRRORS:
        out.append((f"{config.X_PROXY}/{mirror}/{handle}/rss", f"jina:{mirror}",
                    {"User-Agent": config.BROWSER_UA}, config.X_JINA_TIMEOUT))
    return out


def _tweet_ts(tweet_id: int) -> float:
    """推文雪花 ID → 发布时间戳（秒）。推文 ID 随时间单调递增。"""
    return ((tweet_id >> 22) + _SNOWFLAKE_EPOCH_MS) / 1000


def _feed_ids(entries: list) -> set[int]:
    ids: set[int] = set()
    for e in entries:
        m = re.search(r"/status/(\d+)", e.get("link") or "")
        if m:
            ids.add(int(m.group(1)))
    return ids


def _is_current_timeline(feed_ids: set[int], handle: str, now_ts: float) -> bool:
    """feed 是否为该账号的"当前时间线"（而非历史合集/别人的时间线/过期缓存）。

    判据：把已见过的、发布超过 X_REGRESSION_GRACE_S 的推文按 ID 从新到旧取前
    X_KNOWN_RECENT 条作为"近期已知"，当前时间线必须包含其中至少 X_MIN_OVERLAP
    条；已知不足 X_MIN_OVERLAP 条时，要求包含最新的那一条。重叠不足 → 判为
    不可信，换下一个候选。宽限期内的推文不作参照（镜像缓存可能还没跟上）。
    已知盲区：账号短期内删掉近期多条推文会被误判为失败，发新推文后自愈。
    无 seen 历史（本地调试/新账号首轮）不校验。
    """
    if not feed_ids or _STATE is None:
        return True
    seen = [int(s) for s in
            _STATE.get("sources", {}).get(_key(handle), {}).get("seen", [])
            if isinstance(s, str) and s.isdigit()]
    if not seen:
        return True
    limit_ms = (now_ts - config.X_REGRESSION_GRACE_S) * 1000 - _SNOWFLAKE_EPOCH_MS
    recent = sorted((i for i in seen if (i >> 22) <= limit_ms), reverse=True)
    if not recent:
        return True
    if len(recent) < config.X_MIN_OVERLAP:
        return recent[0] in feed_ids
    known = set(recent[:config.X_KNOWN_RECENT])
    return len(known & feed_ids) >= config.X_MIN_OVERLAP


def _fetch_entries(user: str | None = None) -> tuple[list, list[str]]:
    handle = user or config.X_USER
    errors: list[str] = []
    deadline = time.monotonic() + config.X_CHECK_BUDGET_S
    for url, label, headers, timeout in _candidates(user):
        if time.monotonic() > deadline:
            errors.append(f"超出 {config.X_CHECK_BUDGET_S}s 时间预算，后续候选未尝试")
            break
        try:
            r = requests.get(url, timeout=timeout, headers=headers)
        except Exception as e:
            errors.append(f"{label}: {type(e).__name__}")
            continue
        if r.status_code != 200:
            errors.append(f"{label}: HTTP {r.status_code}")
            continue
        text = r.text
        idx = text.find("<?xml")  # jina 返回值可能带前导说明，截取 XML 本体
        if idx > 0:
            text = text[idx:]
        feed = feedparser.parse(text)
        if feed.bozo and not feed.entries:
            errors.append(f"{label}: 解析失败")
            continue
        if "not yet whitelisted" in (feed.feed.get("title") or ""):
            errors.append(f"{label}: RSS 白名单未批")
            continue
        if not feed.entries:
            errors.append(f"{label}: 空 feed")
            continue
        if not _is_current_timeline(_feed_ids(feed.entries), handle, time.time()):
            errors.append(f"{label}: 非当前时间线（与已知近期推文重叠不足）")
            continue
        return list(feed.entries), errors
    raise SourceError("全部候选失败: " + "; ".join(errors))


def check(user: str | None = None) -> list[Update]:
    handle = user or config.X_USER
    key = _key(handle)
    entries, _ = _fetch_entries(handle)
    out: list[Update] = []
    for e in entries:
        link = e.get("link") or ""
        m = re.search(r"/status/(\d+)", link)
        if not m:
            continue
        ext = m.group(1)
        title = (e.get("title") or "").strip()
        pub = None
        if e.get("published"):
            try:
                pub = parsedate_to_datetime(e.published)
            except Exception:
                pub = None
        out.append(Update(
            source_key=key, platform="x", account_name=f"@{handle}",
            content_type="tweet", external_id=ext, title=title, text=title,
            url=f"https://x.com/{handle}/status/{ext}", published_at=pub))
    return out


def source(user: str | None = None):
    from types import SimpleNamespace
    handle = user or config.X_USER
    return SimpleNamespace(key=_key(handle), platform="x",
                           check=lambda: check(handle), set_state=set_state)
