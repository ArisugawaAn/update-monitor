"""集中配置：账号注册表、镜像列表、阈值。密钥全部来自环境变量。"""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STATE_FILE = BASE_DIR / "monitor_state.json"

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36")

# ---- Instagram Story（已 POC 验证） --------------------------------------
IG_SESSION_USER = os.environ.get("IG_MONITOR_USER", "")  # 本地会话文件名后缀；生产用 IG_COOKIE
IG_COOKIE = os.environ.get("IG_COOKIE", "")  # 生产：整串 Cookie 头；本地留空走 session 文件


def ig_cookies() -> list[str]:
    """多账号轮换支持：IG_COOKIE 可含多个 cookie，用换行或 "|||" 分隔。

    Actions secret 支持多行文本；每 10 分钟窗口轮换起始号，单账号被轮询
    频率降为 1/N（会话是消耗品，轮换 = 延长整体寿命）。返回顺序即优先级。
    """
    raw = (IG_COOKIE or "").replace("|||", "\n")
    return [line.strip() for line in raw.splitlines() if line.strip()]


# 报警邮件定位账号用：按顺序给 IG_COOKIE 的每个 cookie 命名（逗号分隔，与
# IG_COOKIE 各行一一对应，如 "viewer-a,viewer-b,viewer-c"）。未配置时报警里
# 退回 "序号/总数·uid<ds_user_id>"（uid 从 cookie 自动提取），同样能对到账号。
IG_COOKIE_LABELS = [s.strip() for s in
                    os.environ.get("IG_COOKIE_LABELS", "").replace("，", ",").split(",")
                    if s.strip()]


IG_ACCOUNTS = [  # (用户名, 用户ID) —— ID 永久不变，POC 已实测
    ("miyamoto_doppo", 10584438821),
    ("elephantsinc_official", 66821998949),
    ("h.m.staff", 71496324324),
]
IG_WEB_APP_ID = "936619743392459"

# ---- Instagram Post/Reel 免账号通道（ig_anon，2026-10 实测接线） -----------
# 原理与实测数据见 sources/ig_anon.py 与 poc/ig_anonymous_probe.py：
# 匿名主页 HTML（instaloader PR #2782 路线）+ 免费代理猎取，零账号零 cookie。
# 账号复用 IG_ACCOUNTS；频率与静默见下方 CHECK_INTERVAL_* / QUIET_HOURS_JST。

# ---- Instagram Post/Reel（instagrapi 私有 API，已退役为兜底） ----------------
# 2026-10 起由 ig_anon 免账号通道替代（main.build_sources 已换）；本段保留，
# 重新启用 = build_sources 换回 ig_post.source() 并恢复 COOLDOWN/CHECK 配置。
IG_POST_ACCOUNTS = [  # (用户名, 用户ID)
    ("miyamoto_doppo", 10584438821),
    ("elephantsinc_official", 66821998949),
    ("h.m.staff", 71496324324),
]
IG_POST_SESSION_JSON = os.environ.get("IG_POST_SESSION_JSON", "")  # Actions: session.json 完整内容

# ---- Instagram Post/Reel 官方通道（POC，Graph API business_discovery） -------
# 动机：instagrapi 私有 API 易封号；官方通道 token 宿主号零风险。见 sources/ig_graph.py。
IG_GRAPH_TOKEN = os.environ.get("IG_GRAPH_TOKEN", "")  # 长效 access token；空 = 未启用
IG_GRAPH_USER_ID = os.environ.get("IG_GRAPH_USER_ID", "")  # 可选：token 宿主 IG 号 ID；留空自动解析

# ---- X（已 POC 验证，完全无账号） ----------------------------------------
X_USERS = [  # 按优先级排列：主号在前；每个账号 = 独立 source（独立去重/频率/报警）
    "miyamoto_hiroji",  # 最重要：每轮查
    "paonews_info",     # 次要：每 12 轮（≈60 分钟）查
    "hmnews_info",
    "elekashi_ofcl",
]
X_USER = X_USERS[0]  # 兼容保留：旧单账号入口默认主号
X_UA = "Feedfetcher-Google; (+http://www.google.com/feedfetcher.html)"
X_MIRRORS = [  # 镜像池；与 X_FEEDS 按族交错尝试，遇到第一个通过校验的就停止
    # 2026-08 X Corp 对 Nitter 项目发 C&D → 公共 nitter 实例大面积死亡。现役池 =
    # Teapawt（nitter 兼容替代项目）全部 7 个域名，均在运营方公开允许抓取的名单
    # 内（d420.net："Scraping is allowed on nitter.cf, nitter.gq, xitter.cf,
    # xitter.gq, teapaw.org, teapawt.net, teapawt.org"）；实测返回 ~20-23 条的
    # 正常时间线。Teapawt 偶发限流/人工校验时本源如实失败并报警，恢复后自动回来。
    # 已剔除（均为产生过历史内容垃圾 feed 或对脚本长期拒绝服务的域名）：
    #   goyimx.com — RSS 是 100 条 2019–2025 的历史推文（2026-12-11 假成功事故）
    #   nitter.jaydenha.uk — 2026-11-30 起对脚本始终 403
    #   nitter.netbub.com / ruf.st / nitter.private.coffee — 2026-12-26、12-29
    #     半夜旧推文刷屏的来源：能应答时返回 ~123 条的"深历史"feed（账号数年前
    #     的旧推文 + 最新推文混在一起，恰好也含近期推文所以过了时间线校验）。
    #     从未贡献过任何一条正常通知。运营方非 teapawt 族且要求先征得同意。
    # 需定期复核此表。
    "https://teapaw.org",
    "https://teapawt.net",
    "https://teapawt.org",
    "https://nitter.gq",
    "https://xitter.cf",
    "https://xitter.gq",
    "https://nitter.cf",
]
# 与镜像池不同族的独立来源（整条 URL 模板，{handle} 占位）。各家出故障的原因和
# 恢复的时间都不同，所以交错重试。FxEmbed：开源 Cloudflare Worker，官方支持的
# RSS 输出（2 分钟公共缓存）；2026-12-12 实测其 20 条与 Teapawt 时间线逐条一致，
# 格式兼容现有解析。背景：2026-12-10 21:52 UTC 起 X 的 UserTweets 接口间歇性 500
# （FxEmbed/FxEmbed#2850），所有第三方同时受害——单次请求成功率随时段在 0~60%
# 之间波动、与请求方 IP 无关，所以放两个独立部署，靠多候选、多轮次自然重试。
X_FEEDS = [
    "https://fxtwitter.com/{handle}/feed.xml?count=20",
    "https://fixupx.com/{handle}/feed.xml?count=20",
]
# 最后兜底：公开代抓服务（它的服务器出口，绕开对数据中心 IP 的封锁；免费 20 次/分钟）
X_PROXY = "https://r.jina.ai"
# 单次检查的墙钟预算：全灭时候选再多，也只尝试到预算用完为止（不中止在途请求），
# 避免把一轮 Action 拖到超时。健康时第一个候选就返回，预算用不上。
X_CHECK_BUDGET_S = 30
X_DIRECT_TIMEOUT = (5, 15)   # 直接镜像 (连接, 读) 秒；读超时与旧版单值 15 等价
X_JINA_TIMEOUT = (10, 30)    # 经 jina 代抓（实测 1.5-7s 返回）
# "当前时间线"校验：feed 必须包含我们已见过的近期推文（按 ID 最新 X_KNOWN_RECENT
# 条、且发布超过 X_REGRESSION_GRACE_S）中的至少 X_MIN_OVERLAP 条，否则判为
# 历史合集/别人的时间线/过期缓存，换下一个候选（见 x_twitter._is_current_timeline）。
X_KNOWN_RECENT = 5
X_MIN_OVERLAP = 3
X_REGRESSION_GRACE_S = 24 * 3600

# ---- YouTube（官方频道 RSS，无账号） --------------------------------------
YOUTUBE_CHANNELS = [
    ("artist", "UCcUcK64JLSZAPUfG07s-Wew"),
    ("band", "UCT9b7yx6qEl0q994k4s6IEw"),
]
# Data API v3 备用通道：仅 RSS 失败时 fallback 用；Key 只从环境变量读
YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "")

# ---- TikTok（公开主页解析，无账号） ----------------------------------------
# 官方 = @miyamoto_hiroji_（带下划线；无下划线的是占位号）。secUid 稳定，供日后升级用。
TIKTOK_ACCOUNTS = [
    ("miyamoto_hiroji_", "MS4wLjABAAAAI_uFHmmcaJqxDN6W2Ve-FWRXWI3Lovy8-0xEksEXiqG3_htnn6Lnd0zSB7IhQQpN"),
]

# ---- 邮件主题前缀（按来源区分人物/团体） -----------------------------------
# 主题形如【{前缀}｜{平台}】预览。归属：宮本浩次个人相关 → 宮本浩次；
# エレカシ（乐队官网/FC/官方号/pao 新闻号）→ エレカシ；
# 经纪公司 elephants-inc 相关 → elephants。未登记的源回退 NOTIFY_TITLE_PREFIX。
NOTIFY_PREFIX_MIYAMOTO = "宮本浩次"
NOTIFY_PREFIX_EK = "エレカシ"
NOTIFY_PREFIX_ELEPHANTS = "elephants"
NOTIFY_PREFIX = {  # source_key → 前缀
    # X（主号 key 固定为 "x"，见 x_twitter.py）
    "x": NOTIFY_PREFIX_MIYAMOTO,
    "x_paonews_info": NOTIFY_PREFIX_EK,
    "x_hmnews_info": NOTIFY_PREFIX_MIYAMOTO,
    "x_elekashi_ofcl": NOTIFY_PREFIX_EK,
    # YouTube（key = youtube_<channel_id>；config.YOUTUBE_CHANNELS 顺序 artist/band）
    f"youtube_{YOUTUBE_CHANNELS[0][1]}": NOTIFY_PREFIX_MIYAMOTO,
    f"youtube_{YOUTUBE_CHANNELS[1][1]}": NOTIFY_PREFIX_EK,
    # TikTok
    f"tiktok_{TIKTOK_ACCOUNTS[0][0]}": NOTIFY_PREFIX_MIYAMOTO,
    # 官网
    "site_miyamoto": NOTIFY_PREFIX_MIYAMOTO,
    "site_ek": NOTIFY_PREFIX_EK,
    "site_ekfc": NOTIFY_PREFIX_EK,
    "site_elephantsinc": NOTIFY_PREFIX_ELEPHANTS,
    # IG Post/Reel（每账号独立 key，见 ig_post.py）
    f"ig_post_{IG_ACCOUNTS[0][0]}": NOTIFY_PREFIX_MIYAMOTO,
    f"ig_post_{IG_ACCOUNTS[2][0]}": NOTIFY_PREFIX_MIYAMOTO,
    f"ig_post_{IG_ACCOUNTS[1][0]}": NOTIFY_PREFIX_ELEPHANTS,
}
# ig_story / ig_anon 三账号共用一个 key，按 account_name 区分（handle 不带 @）
NOTIFY_PREFIX_BY_ACCOUNT = {
    IG_ACCOUNTS[0][0]: NOTIFY_PREFIX_MIYAMOTO,
    IG_ACCOUNTS[2][0]: NOTIFY_PREFIX_MIYAMOTO,
    IG_ACCOUNTS[1][0]: NOTIFY_PREFIX_ELEPHANTS,
}


def notify_prefix(source_key: str, account_name: str = "") -> str:
    """某条 Update 的邮件主题前缀。未登记的源回退 NOTIFY_TITLE_PREFIX 环境变量。"""
    if source_key in ("ig_story", "ig_anon"):
        name = (account_name or "").lstrip("@")
        if name in NOTIFY_PREFIX_BY_ACCOUNT:
            return NOTIFY_PREFIX_BY_ACCOUNT[name]
    if source_key in NOTIFY_PREFIX:
        return NOTIFY_PREFIX[source_key]
    return os.environ.get("NOTIFY_TITLE_PREFIX", "更新通知")


# ---- 检查频率：Cloudflare 每 ~5 分钟触发一轮 Action（延迟不可避免）。
#   为避免墙钟漂移漏查，改为按轮次计数（每轮 Action = 1 tick）：
#   5 分钟源每轮查，10 分钟源每 2 轮查，15 分钟源每 3 轮查，30 分钟源每 6 轮查。
CHECK_INTERVAL_MINUTES = {  # 保留：人类可读的期望 cadence（实际门控用下面的轮次）
    "ig_story": 10,
    "ig_anon": 10,  # 免账号通道：20→10 分钟（2026-10-24：兼作 story 在场检测，零边际成本）
    "ig_post": 60,  # [兜底] 私有 API：60 分钟一查，降低被 IG 限流/封禁的风险
    "x": 5,
    "x_paonews_info": 15,
    "x_hmnews_info": 15,
    "x_elekashi_ofcl": 5,  # エレカシ官方号：2026-10 起提到 5 分钟一次
    "site_miyamoto": 15,
    "site_ek": 15,
    "site_ekfc": 15,
    "site_elephantsinc": 15,
}
YOUTUBE_CHECK_INTERVAL_MINUTES = 10  # youtube_<channel_id> 前缀匹配
TIKTOK_CHECK_INTERVAL_MINUTES = 10  # tiktok_<handle> 前缀匹配
DEFAULT_CHECK_INTERVAL_MINUTES = 5  # 未知新源的兜底：保持最高频率

CHECK_INTERVAL_TICKS = {  # 实际门控：每 N 轮查一次
    "ig_story": 2,  # ≈10 分钟（私有 API 会话：降频降低风控压力）
    "ig_anon": 2,   # ≈10 分钟（免账号通道；单轮空手=池子无可用出口，由连续失败报警兜底）
    "ig_post": 12,  # [兜底] ≈60 分钟；失败后由下面的 COOLDOWN_* 进一步降频
    "x": 1,  # 主号 @miyamoto_hiroji：每轮查，不受次要号影响
    "x_paonews_info": 3,  # 次要 X 号：每 3 轮（≈15 分钟）查
    "x_hmnews_info": 3,
    "x_elekashi_ofcl": 1,  # エレカシ官方号：每轮查（2026-10 起 5 分钟一次）
    "site_miyamoto": 3,
    "site_ek": 3,
    "site_ekfc": 3,
    "site_elephantsinc": 3,
}
YOUTUBE_CHECK_INTERVAL_TICKS = 2  # youtube_<channel_id> 前缀匹配
TIKTOK_CHECK_INTERVAL_TICKS = 2  # tiktok_<handle> 前缀匹配
DEFAULT_CHECK_INTERVAL_TICKS = 1  # 未知新源的兜底：每轮都查

# ---- 整点对齐 --------------------------------------------------------------
# 命中的源不再按"距上次检查满 N 轮"触发，而是**每个自然小时的第一次 tick** 检查
# （例如 19:00 起的第一个 tick，受 Actions 调度影响可能自然顺延到 19:01~19:05）。
# 2026-09 起次要 X 号与网站源改为 15 分钟轮询，已全部移出该表；机制保留备用。
HOUR_ALIGNED_SOURCES: set[str] = set()


def is_hour_aligned(key: str) -> bool:
    return key in HOUR_ALIGNED_SOURCES


def check_interval_minutes(key: str) -> int:
    """返回某 source 的期望检查间隔（分钟，仅展示/兼容用）。精确匹配优先，其次前缀匹配。"""
    if key in CHECK_INTERVAL_MINUTES:
        return CHECK_INTERVAL_MINUTES[key]
    if key.startswith("youtube_"):
        return YOUTUBE_CHECK_INTERVAL_MINUTES
    if key.startswith("tiktok_"):
        return TIKTOK_CHECK_INTERVAL_MINUTES
    return DEFAULT_CHECK_INTERVAL_MINUTES


def check_interval_ticks(key: str) -> int:
    """返回某 source 每 N 轮查一次。精确匹配优先，其次前缀匹配。"""
    if key in CHECK_INTERVAL_TICKS:
        return CHECK_INTERVAL_TICKS[key]
    if key.startswith("youtube_"):
        return YOUTUBE_CHECK_INTERVAL_TICKS
    if key.startswith("tiktok_"):
        return TIKTOK_CHECK_INTERVAL_TICKS
    return DEFAULT_CHECK_INTERVAL_TICKS


# ---- 静默时段（日本时间） --------------------------------------------------
# 命中的源在 JST start:00–end:00 不发任何请求（跳过不计数、不推进轮次，
# 时段结束后第一个 tick 自动恢复）。夜间停查以降低会话的风控压力。
# 只支持 start < end 的当天内时段（跨夜时段需自行拆成两段）。
JST = timezone(timedelta(hours=9))  # 监测对象主要在日本活动

QUIET_HOURS_JST = {
    "ig_story": (3, 7),  # 日本时间凌晨 3:00–7:00 休息不查询
    "ig_anon": (3, 7),   # 与 story 同款静默：posts 不是 24 小时消失的内容，夜间停查省 ~17% 周期
}


def quiet_hours_jst(key: str) -> tuple[int, int] | None:
    """返回某源的静默时段 (start, end)，未配置返回 None。"""
    return QUIET_HOURS_JST.get(key)


def in_quiet_hours_jst(key: str, now_ts: float) -> bool:
    """source 当前（按 now_ts 换算日本时间）是否处于其静默时段。"""
    q = QUIET_HOURS_JST.get(key)
    if not q:
        return False
    return q[0] <= datetime.fromtimestamp(now_ts, JST).hour < q[1]


# ---- 故障报警 --------------------------------------------------------------
# 连续“检查轮次”失败 N 次发一封（只在检查轮计数，跳过轮不计数）。
# 时间含义：5 分钟源 6 轮 ≈ 30 分钟；10 分钟源 ≈ 60 分钟；15 分钟源 ≈ 90 分钟。
ALERT_THRESHOLD = 6

# ---- 过期内容拦截（2026-12-12 加，12-29 去掉条数门槛） ----------------------
# 数据源吐出"没见过但发布时间很旧"的条目（镜像站返回历史内容的典型症状）→
# 不逐条发邮件，只发一封异常邮件（列出全部条目供核对）。不分批量大小：
# 2026-12-26/29 半夜事故里 3 条一批的旧推文钻过原 ≥5 条的门槛被逐条发出。
# 正常时间线的新推文只会是几分钟前的，不会触发；X 源停摆恢复后补上的
# 真漏推文也走这封异常邮件（内容含链接，仍能收到，只是换了形态）。
# 发布时间早于 BURST_STALE_HOURS 小时的拦下；时间较新/无发布时间的照常通知。
# 只读内存里已有的发布时间，平时零触发、零请求。
BURST_STALE_HOURS = 24


def burst_guard_enabled(key: str) -> bool:
    """拦截只对 X 源启用（风险面在镜像站）；其他源行为与改动前完全一致。"""
    return key == "x" or key.startswith("x_")

# ---- 失败冷却（只对列出的源生效；其他源行为与改动前完全一致） ------------------
# 两个 IG 源都走私有 API。触发 IG “Please wait a few minutes before you try
# again”限流后，若继续高频重试会加重账号标记甚至封禁；因此对**本源**采用与
# checkpoint 同构的处理：
#   失败 → 本源冷却 N 轮（零请求、不计入成功/失败）+ 限流类事件报警一次（去重）
#   恢复成功 → 解除冷却并重新武装报警
# ig_story 加入理由（2026-09）：会话失效时每 10 分钟死锤被拒的 cookie，只会
# 加速账号被标记；全部 cookie 失效后自动降温，换号恢复后立即回到正常节奏。
# 未列入 COOLDOWN_SOURCES 的源，cooldown_ticks() 恒返回 0 → 门控逻辑完全跳过。
COOLDOWN_SOURCES = {"ig_post", "ig_story"}  # 仅这些源失败后冷却（置空 set() 即全关）
# 冷却按“调度轮次”计数：每轮 Action ≈5 分钟，与源自身的检查间隔无关
# （即 10 分钟源冷却 12 轮同样是 ≈60 分钟，因为冷却期内每个 tick 都跳过）。
COOLDOWN_TICKS = 3                  # 普通失败：跳过 3 轮 ≈ 15 分钟
RATE_LIMIT_COOLDOWN_TICKS = 12      # 限流类失败：跳过 12 轮 ≈ 60 分钟
RATE_LIMIT_MARKERS = (              # 命中任一（小写子串）即视为平台限流/行为标记
    "pleasewait",                   # instagrapi 异常类名 PleaseWaitFewMinutes
    "please wait",
    "few minutes",
    "feedback_required",
    "rate limit",
    "ratelimit",
    "too many requests",
    "429 too many",
)


def is_rate_limited(err_text: str) -> bool:
    """错误文本是否属于平台限流/行为标记（用于选择更长的冷却）。"""
    low = (err_text or "").lower()
    return any(marker in low for marker in RATE_LIMIT_MARKERS)


def cooldown_ticks(key: str, err_text: str = "") -> int:
    """失败后本源应跳过的轮数；未启用冷却的源返回 0（行为不变）。"""
    if key not in COOLDOWN_SOURCES:
        return 0
    return RATE_LIMIT_COOLDOWN_TICKS if is_rate_limited(err_text) else COOLDOWN_TICKS


# ---- ekdb 分发（可选）：新动态同步推送到 ekdb 通知订阅平台 -------------------
# 配置后，每条新动态除发你自己的邮件（NOTIFY_TO，行为不变）外，还会批量 POST 给
# ekdb 内部接口，由 ekdb 按用户订阅关系分发邮件（ekdb 端按 source_key+external_id
# 唯一约束幂等去重，重推安全）。两个 Secrets / 环境变量：
#   EKDB_DISPATCH_URL  — ekdb 站点根地址（如 https://ekdb.onrender.com）
#   EKDB_MONITOR_TOKEN — 与 ekdb 端 EKDB_MONITOR_TOKEN 一致的 Bearer token
# 未配置 = 功能关闭，监测与邮件行为与改动前完全一致。
EKDB_DISPATCH_URL = os.environ.get("EKDB_DISPATCH_URL", "").rstrip("/")
EKDB_MONITOR_TOKEN = os.environ.get("EKDB_MONITOR_TOKEN", "")
