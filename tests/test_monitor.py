"""monitor 单元测试：全部 mock，不联网。"""
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from monitor.models import SourceError, Update
from monitor.storage import state as st
from monitor.sources import websites


def _u(ext: str) -> Update:
    return Update(source_key="t", platform="x", account_name="a",
                  content_type="tweet", external_id=ext, title=ext)


def _state(tmp_path):
    return st.load_state(tmp_path / "s.json")


def test_baseline_no_notify(tmp_path):
    state = _state(tmp_path)
    new, baseline = st.diff_new(state, "t", [_u("1"), _u("2")])
    assert baseline and new == []
    new, baseline = st.diff_new(state, "t", [_u("1"), _u("2")])
    assert not baseline and new == []


def test_new_then_duplicate(tmp_path):
    state = _state(tmp_path)
    st.diff_new(state, "t", [_u("1")])
    st.mark_notified(state, "t", [_u("1")])
    new, _ = st.diff_new(state, "t", [_u("1"), _u("9")])
    assert [u.external_id for u in new] == ["9"]


def test_seen_cap(tmp_path):
    state = _state(tmp_path)
    st.diff_new(state, "t", [_u(str(i)) for i in range(3000)])
    assert len(st._bucket(state, "t")["seen"]) == st.SEEN_CAP


def test_per_source_isolation(tmp_path):
    state = _state(tmp_path)
    st.diff_new(state, "a", [_u("x")])
    new, baseline = st.diff_new(state, "b", [_u("y")])
    assert baseline and new == []          # b 的基线独立于 a
    new, _ = st.diff_new(state, "a", [_u("z")])
    assert [u.external_id for u in new] == ["z"]


# ---------------- 官网解析器（按真实 HTML 结构的夹具） ----------------

MIYAMOTO_HTML = """
<div class="top-news-article">
 <div class="top-news-article-alpha">
  <p class="top-news-article-alpha__date">2026.09.12</p>
  <p class="top-news-article-category"><span>RELEASE</span></p>
 </div>
 <div class="top-news-article-beta">
  <p class="top-news-article-beta__txt">「零地点Bomb」のミュージックビデオ公開
   <br><a href="https://youtu.be/wYlTWePwgBU">こちら</a></p>
 </div>
</div>"""


def test_parse_miyamoto(tmp_path):
    from bs4 import BeautifulSoup
    src = type("S", (), {"key": "site_miyamoto", "label": "artist-site",
                         "url": "https://example.com/news/"})()
    ups = websites._parse_miyamoto(BeautifulSoup(MIYAMOTO_HTML, "html.parser"), src)
    assert len(ups) == 1
    u = ups[0]
    assert u.title == "「零地点Bomb」のミュージックビデオ公開"
    assert u.url == "https://youtu.be/wYlTWePwgBU"
    assert u.published_at.year == 2026 and u.published_at.month == 9
    ext1 = u.external_id
    ext2 = websites._parse_miyamoto(
        BeautifulSoup(MIYAMOTO_HTML, "html.parser"), src)[0].external_id
    assert ext1 == ext2  # 稳定 ID


EK_HTML = """
<li class="topics">
 <div class="topicDate"><span class="cat">NEWS</span><p>2025.12.21</p></div>
 <div class="newsBody">
  <p class="infoDetail">2026年カレンダー販売開始！</p>
  <div class="newsTxt">詳細はこちら</div>
 </div>
</li>"""


def test_parse_ek(tmp_path):
    from bs4 import BeautifulSoup
    src = type("S", (), {"key": "site_ek", "label": "ek",
                         "url": "https://www.elephantkashimashi.com/news/"})()
    ups = websites._parse_ek(BeautifulSoup(EK_HTML, "html.parser"), src)
    assert len(ups) == 1
    assert ups[0].title == "2026年カレンダー販売開始！"
    assert ups[0].published_at.month == 12


FC_HTML = """
<div class="news_index_box">
 <a name="newsID405"></a>
 <p class="news_day_s">2024.12.08</p>
 <p class="news_title_s">発送物のお知らせ</p>
</div>"""


def test_parse_fc(tmp_path):
    from bs4 import BeautifulSoup
    src = type("S", (), {"key": "site_ekfc", "label": "fc",
                         "url": "https://www.elephantkashimashi.com/fc/free/news/index.php?kd=NEWS"})()
    ups = websites._parse_fc(BeautifulSoup(FC_HTML, "html.parser"), src)
    assert len(ups) == 1
    assert ups[0].external_id == "405"
    assert ups[0].url.endswith("#newsID405")


def test_hashpage_changes_on_content():
    from bs4 import BeautifulSoup
    src = type("S", (), {"key": "site_elephantsinc", "label": "inc",
                         "url": "https://elephants-inc.com/news1007/"})()
    u1 = websites._parse_hashpage(BeautifulSoup("<html><body>お詫び A</body></html>", "html.parser"), src)
    u2 = websites._parse_hashpage(BeautifulSoup("<html><body>お詫び A</body></html>", "html.parser"), src)
    u3 = websites._parse_hashpage(BeautifulSoup("<html><body>お詫び B</body></html>", "html.parser"), src)
    assert u1[0].external_id == u2[0].external_id
    assert u1[0].external_id != u3[0].external_id  # 内容变化 → 新 ID → 通知


# ---------------- 频率门控（按轮次 tick，不受 Actions 调度延迟漂移影响） ----------------

def _fake_src(key, updates=None, fail=False, err="boom"):
    """fail=True 时抛 SourceError(err)；err 用于模拟限流文本（触发更长冷却）。"""
    from types import SimpleNamespace
    calls = {"n": 0}

    def check():
        calls["n"] += 1
        if fail:
            raise SourceError(err)
        return list(updates or [])

    return SimpleNamespace(key=key, check=check), calls


def _no_save(monkeypatch):
    from monitor.storage import state as st_mod
    monkeypatch.setattr(st_mod, "save_state", lambda path, state: None)


def _tick_state(last=None) -> dict:
    """构造 tick=100 的 state；last 为 {key: last_tick} 预置上次检查轮次。

    预设 last_sweep_hour = 真实当前小时：让不传 now 的旧测试处于
    "本小时 sweep 已发生"状态（hour_first=False），按原节奏断言。
    """
    state: dict = {"sources": {}, "tick": 100,
                   "last_sweep_hour": st.hour_key(time.time())}
    for k, t in (last or {}).items():
        st.set_last_checked_tick(state, k, t)
    return state


def test_first_run_always_checks(monkeypatch):
    from monitor import main as m
    _no_save(monkeypatch)
    state = {"sources": {}, "tick": 1}  # 从未检查过，无 last_checked_tick
    src, calls = _fake_src("site_miyamoto")
    summary, ok, fail = m.run_once([src], state, {}, set(), now=1_000_000.0, tick=1)
    assert calls["n"] == 1
    assert ok == 1 and fail == 0
    assert "在场" in summary[0][1]
    assert state["sources"]["site_miyamoto"]["last_checked_tick"] == 1


def test_every_round_source_checks_each_tick(monkeypatch):
    """5 分钟源（每轮查）：连续两轮都查。"""
    from monitor import main as m
    _no_save(monkeypatch)
    state = _tick_state({"x": 100})
    src, calls = _fake_src("x")
    m.run_once([src], state, {}, set(), tick=101)
    m.run_once([src], state, {}, set(), tick=102)
    assert calls["n"] == 2


def test_two_tick_source_skips_alternate_rounds(monkeypatch):
    """10 分钟源（隔 1 轮查一次）：跳过 → 查 → 跳过。"""
    from monitor import main as m
    _no_save(monkeypatch)
    state = _tick_state({"youtube_UCcUcK64JLSZAPUfG07s-Wew": 100})
    src, calls = _fake_src("youtube_UCcUcK64JLSZAPUfG07s-Wew")
    s1, ok1, _ = m.run_once([src], state, {}, set(), tick=101)  # 间隔 1 < 2 跳过
    assert calls["n"] == 0 and ok1 == 0 and "跳过" in s1[0][1]
    s2, ok2, _ = m.run_once([src], state, {}, set(), tick=102)  # 间隔 2 到期
    assert calls["n"] == 1 and ok2 == 1 and "跳过" not in s2[0][1]
    s3, ok3, _ = m.run_once([src], state, {}, set(), tick=103)  # 刚查过，跳过
    assert calls["n"] == 1 and ok3 == 0 and "跳过" in s3[0][1]


def test_three_tick_source_checks_every_3_rounds(monkeypatch):
    """15 分钟源（每 3 轮查一次）：2 轮跳过，第 3 轮查。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "HOUR_ALIGNED_SOURCES", set())  # 本测试验证 tick 路径（整点对齐另行覆盖）
    state = _tick_state({"site_miyamoto": 100})
    src, calls = _fake_src("site_miyamoto")
    for t in range(101, 103):
        summary, ok, fail = m.run_once([src], state, {}, set(), tick=t)
        assert calls["n"] == 0  # 未发 HTTP 请求
        assert ok == 0 and fail == 0  # 跳过不计入成功/失败
        assert "跳过" in summary[0][1]
    # 跳过轮中 last_checked_tick 保持不变
    assert state["sources"]["site_miyamoto"]["last_checked_tick"] == 100
    summary, ok, _ = m.run_once([src], state, {}, set(), tick=103)
    assert calls["n"] == 1 and ok == 1 and "跳过" not in summary[0][1]


def test_different_sources_have_different_intervals(monkeypatch):
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "HOUR_ALIGNED_SOURCES", set())  # 本测试验证 tick 路径（整点对齐另行覆盖）
    assert config.check_interval_ticks("ig_story") == 2
    assert config.check_interval_ticks("x") == 1
    assert config.check_interval_ticks("youtube_UCcUcK64JLSZAPUfG07s-Wew") == 2
    assert config.check_interval_ticks("tiktok_miyamoto_hiroji_") == 2
    assert config.check_interval_ticks("site_miyamoto") == 3
    assert config.check_interval_ticks("site_ek") == 3
    assert config.check_interval_ticks("site_ekfc") == 3
    assert config.check_interval_ticks("site_elephantsinc") == 3
    assert config.check_interval_minutes("site_miyamoto") == 15  # 分钟表保留展示用
    # 同一轮：1 轮源查、3 轮源跳过
    state = _tick_state({"x": 100, "site_miyamoto": 100})
    sx, cx = _fake_src("x")
    ss, cs = _fake_src("site_miyamoto")
    summary, ok, _ = m.run_once([sx, ss], state, {}, set(), tick=101)
    assert cx["n"] == 1 and cs["n"] == 0
    assert ok == 1
    assert "跳过" not in summary[0][1] and "跳过" in summary[1][1]


def test_failed_check_still_advances_tick_and_streak(monkeypatch):
    """失败也算发起过 HTTP：更新 last_checked_tick + fail_streak，避免每轮重试突破频率。"""
    from monitor import main as m
    _no_save(monkeypatch)
    state = {"sources": {}, "tick": 1}
    src, calls = _fake_src("x", fail=True)
    summary, ok, fail = m.run_once([src], state, {}, set(), now=1_000_000.0, tick=1)
    assert calls["n"] == 1 and ok == 0 and fail == 1
    assert "失败" in summary[0][1]
    assert state["sources"]["x"]["last_checked_tick"] == 1
    assert st.get_fail_streak(state, "x") == 1


def test_old_state_without_tick_fields_is_compatible_and_due():
    state = {"sources": {"x": {"seen": ["1"], "notified": [], "baselined": True}}}
    assert st.get_tick(state) == 0
    assert st.get_fail_streak(state, "x") == 0
    assert st.is_due_tick(state, "x", 1, 1) is True  # 每轮源直接查
    assert st.is_due_tick(state, "x", 12, 999) is True  # 缺 last_checked_tick 首次必须查
    assert st.get_last_checked_at(state, "x") is None  # 旧墙钟字段同样兼容


def test_fail_streak_accumulates_across_rounds_and_alerts_once(monkeypatch):
    """跨轮累计：持久化 fail_streak 逐轮 +1，第 6 次触发一次报警，成功清零。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    alerts: list = []
    monkeypatch.setattr(m.email, "send_alert",
                        lambda subject, body: alerts.append((subject, body)) or True)
    state: dict = {"sources": {}, "tick": 0}
    # 现行实现下 x 未启用冷却：每轮都实际发起检查 → 80 轮 = 80 次检查。
    # （“失败后跳过若干轮”的冷却语义只作用于 config.COOLDOWN_SOURCES，见
    #   ig_post 冷却专项测试。）
    checks = 0
    for tick in range(1, 81):
        src, calls = _fake_src("x", fail=True)
        m.run_once([src], state, {}, set(), tick=tick)
        if calls["n"]:
            checks += 1
            assert st.get_fail_streak(state, "x") == checks
        if checks == config.ALERT_THRESHOLD:
            pass
    assert checks == 80         # 无冷却的源不会被跳过：每轮都查
    assert len(alerts) == 1     # 全程只报一次
    assert f"连续 {config.ALERT_THRESHOLD} 次" in alerts[0][0]
    src_ok, _ = _fake_src("x")  # 恢复轮：成功清零
    for tick in range(81, 100):
        src_ok, c2 = _fake_src("x")
        m.run_once([src_ok], state, {}, set(), tick=tick)
        if c2["n"]:
            break
    assert st.get_fail_streak(state, "x") == 0
    src, _ = _fake_src("x", fail=True)
    summary, _, _ = m.run_once([src], state, {}, set(), tick=9)
    assert "失败 x1" in summary[0][1]


def test_skip_round_does_not_touch_fail_streak(monkeypatch):
    """跳过轮不计入连续失败：不发请求、不动 streak。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "HOUR_ALIGNED_SOURCES", set())  # 本测试验证 tick 路径（整点对齐另行覆盖）
    state = _tick_state({"site_miyamoto": 100})
    st.set_fail_streak(state, "site_miyamoto", 3)
    src, calls = _fake_src("site_miyamoto")
    m.run_once([src], state, {}, set(), tick=101)  # 未到轮次
    assert calls["n"] == 0
    assert st.get_fail_streak(state, "site_miyamoto") == 3


def test_x_accounts_poll_intervals():
    from monitor import config, main as m
    from monitor.sources import x_twitter
    assert config.X_USERS == ["miyamoto_hiroji", "paonews_info",
                              "hmnews_info", "elekashi_ofcl"]
    keys = [s.key for s in m.build_sources() if s.key == "x" or s.key.startswith("x_")]
    assert keys == ["x", "x_paonews_info", "x_hmnews_info", "x_elekashi_ofcl"]
    assert config.check_interval_ticks("x") == 1  # 主号每轮，不受影响
    for k in ("x_paonews_info", "x_hmnews_info"):
        assert config.check_interval_ticks(k) == 3
        assert config.check_interval_minutes(k) == 15
    # エレカシ官方号 2026-10 起提到每轮（5 分钟）
    assert config.check_interval_ticks("x_elekashi_ofcl") == 1
    assert config.check_interval_minutes("x_elekashi_ofcl") == 5
    # 次要号 source_key 独立（去重作用域隔离）；主号旧 key 不变
    assert x_twitter.source().key == "x"
    assert x_twitter.source("paonews_info").key == "x_paonews_info"
    # 次要号候选 URL 指向自己的 handle（镜像 /rss 与 FxEmbed /feed.xml 两种形态）
    urls = [u for u, _, _, _ in x_twitter._candidates("paonews_info")]
    assert urls and all("/paonews_info/" in u for u in urls)
    assert "miyamoto_hiroji" not in " ".join(urls)


# ---------------- X 源加固：当前时间线校验 + 时间预算（2026-12-12） ----------------
# 事故：镜像全灭后 goyimx.com 顶上来应答，返回 100 条 2019–2025 的历史推文。

def _sid(age_s: float) -> str:
    """age_s 秒之前对应的推文雪花 ID（与 x_twitter._tweet_ts 互逆）。"""
    ms = time.time() * 1000 - age_s * 1000 - 1288834974657
    return str(int(ms) << 22)


def _rss(*ids: str) -> str:
    items = "".join(f"<item><title>t {i}</title>"
                    f"<link>https://mirror.test/u/status/{i}</link>"
                    f"<pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>" for i in ids)
    return ('<?xml version="1.0"?><rss version="2.0"><channel><title>u / X</title>'
            + items + "</channel></rss>")


def _mock_x(monkeypatch, responses, clock=None):
    """按候选顺序回放 responses=[(status, text)]；返回被请求的候选序号列表。"""
    from monitor.sources import x_twitter
    hits: list[int] = []
    order = iter(range(len(responses)))

    def fake_get(url, timeout=None, headers=None):
        i = next(order)
        hits.append(i)
        if clock is not None:
            clock["t"] += clock["step"]
        status, text = responses[i]
        return SimpleNamespace(status_code=status, text=text)

    monkeypatch.setattr(x_twitter.requests, "get", fake_get)
    monkeypatch.setattr(x_twitter, "_candidates", lambda user=None: [
        (f"https://m{i}.test/{user}/rss", f"direct:m{i}", {}, 1) for i in range(len(responses))])
    return hits


def _x_seen(monkeypatch, ids):
    from monitor.sources import x_twitter
    monkeypatch.setattr(x_twitter, "_STATE",
                        {"sources": {"x": {"seen": list(ids), "notified": [], "baselined": True}}})


_DAY = 86400


def _known():
    """已见过的 5 条近期推文（3~20 天前，均超出 24h 宽限期）。"""
    return [_sid(d * _DAY) for d in (3, 5, 8, 12, 20)]


def test_x_rejects_history_dump_and_falls_through(monkeypatch):
    """镜像返回历史合集（不含已知近期推文）→ 判为非当前时间线，换下一个候选。"""
    from monitor.sources import x_twitter
    known = _known()
    _x_seen(monkeypatch, known)
    junk = _rss(*[_sid(d * _DAY) for d in (400, 500, 600)])  # 一年多以前的旧推文
    good = _rss(_sid(60), *known)                            # 当前时间线
    hits = _mock_x(monkeypatch, [(200, junk), (200, good)])
    entries, errors = x_twitter._fetch_entries("miyamoto_hiroji")
    assert [len(entries), hits] == [6, [0, 1]]
    assert "非当前时间线" in errors[0]


def test_x_all_candidates_stale_fails_loudly(monkeypatch):
    """全部候选都是历史合集 → SourceError：宁可报错报警，也不"假成功"。"""
    from monitor.sources import x_twitter
    _x_seen(monkeypatch, _known())
    junk = _rss(*[_sid(d * _DAY) for d in (400, 500, 600)])
    hits = _mock_x(monkeypatch, [(200, junk), (200, junk)])
    with pytest.raises(SourceError, match="非当前时间线"):
        x_twitter._fetch_entries("miyamoto_hiroji")
    assert hits == [0, 1]


def test_x_timeline_check_tolerates_missing_recent(monkeypatch):
    """最新一条被删 / 镜像少收录一两类推文：仍含已知近期 5 条中的 3 条就算当前时间线。"""
    from monitor.sources import x_twitter
    known = _known()
    _x_seen(monkeypatch, known)
    hits = _mock_x(monkeypatch, [(200, _rss(_sid(60), known[1], known[2], known[3]))])
    entries, errors = x_twitter._fetch_entries("miyamoto_hiroji")
    assert len(entries) == 4 and hits == [0] and errors == []


def test_x_recent_tweets_are_not_references(monkeypatch):
    """宽限期内的推文不作参照：刚发的新推文镜像缓存还没跟上，也不误判。"""
    from monitor.sources import x_twitter
    known = _known()
    _x_seen(monkeypatch, [_sid(600)] + known)     # 10 分钟前刚见过一条新推文
    hits = _mock_x(monkeypatch, [(200, _rss(*known))])   # feed 里还没有它
    entries, _ = x_twitter._fetch_entries("miyamoto_hiroji")
    assert len(entries) == 5 and hits == [0]


def test_x_few_known_requires_newest(monkeypatch):
    """已知不足 3 条时退化为"必须包含最新的那条"。"""
    from monitor.sources import x_twitter
    newest, older = _sid(3 * _DAY), _sid(5 * _DAY)     # ID 只算一次：seen 与 feed 必须逐位一致
    _x_seen(monkeypatch, [newest, older])
    _mock_x(monkeypatch, [(200, _rss(older, _sid(9 * _DAY)))])
    with pytest.raises(SourceError, match="非当前时间线"):
        x_twitter._fetch_entries("miyamoto_hiroji")
    _mock_x(monkeypatch, [(200, _rss(newest, older))])
    assert len(x_twitter._fetch_entries("miyamoto_hiroji")[0]) == 2


def test_x_no_seen_history_skips_timeline_check(monkeypatch):
    """无 seen 历史（本地调试 / 新账号首轮）：不校验。"""
    from monitor.sources import x_twitter
    monkeypatch.setattr(x_twitter, "_STATE", None)
    _mock_x(monkeypatch, [(200, _rss(*[_sid(d * _DAY) for d in (400, 500)]))])
    assert len(x_twitter._fetch_entries("miyamoto_hiroji")[0]) == 2
    _x_seen(monkeypatch, [])                      # 有 state 但该账号没见过任何推文
    _mock_x(monkeypatch, [(200, _rss(*[_sid(d * _DAY) for d in (400, 500)]))])
    assert len(x_twitter._fetch_entries("miyamoto_hiroji")[0]) == 2


def test_x_source_reads_seen_of_its_own_account(monkeypatch):
    """回归校验按各自的 source_key 读 seen：主号与次要号互不串用。"""
    from monitor.sources import x_twitter
    known = _known()
    monkeypatch.setattr(x_twitter, "_STATE", {"sources": {
        "x": {"seen": known, "notified": [], "baselined": True},
        "x_paonews_info": {"seen": [], "notified": [], "baselined": True}}})
    feed_ids = x_twitter._feed_ids([{"link": f"https://m/u/status/{i}"} for i in known])
    now = time.time()
    assert x_twitter._is_current_timeline(feed_ids, "miyamoto_hiroji", now)
    assert x_twitter._is_current_timeline(set(), "paonews_info", now)   # 无历史 → 不校验


def test_x_time_budget_bounds_full_outage(monkeypatch):
    """全灭时候选再多，也只尝试到时间预算为止（在途请求不中止）。"""
    from monitor import config
    from monitor.sources import x_twitter
    monkeypatch.setattr(config, "X_CHECK_BUDGET_S", 30)
    clock = {"t": 0.0, "step": 20.0}
    monkeypatch.setattr(x_twitter.time, "monotonic", lambda: clock["t"])
    hits = _mock_x(monkeypatch, [(503, "")] * 5, clock=clock)
    with pytest.raises(SourceError, match="时间预算"):
        x_twitter._fetch_entries()
    assert hits == [0, 1]


def _fx_rss(rows) -> str:
    """按 FxEmbed 真实输出的结构拼 feed：title=正文、link/guid=x.com 永久链接、
    pubDate=RFC 822（由推文 ID 反推）、带 CDATA description。rows=[(id, text)]。"""
    from datetime import datetime, timezone
    from email.utils import format_datetime
    items = ""
    for i, text in rows:
        ts = datetime.fromtimestamp(((int(i) >> 22) + 1288834974657) / 1000, tz=timezone.utc)
        items += (f"<item><title>{text}</title><link>https://x.com/u/status/{i}</link>"
                  f'<guid isPermaLink="true">https://x.com/u/status/{i}</guid>'
                  f"<pubDate>{format_datetime(ts, usegmt=True)}</pubDate>"
                  f"<description><![CDATA[<p>{text}<br />"
                  f'<a href="https://example.com/x">https://example.com/x</a></p>]]></description></item>')
    return ('<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
            "<title>u (@u)</title><link>https://fxtwitter.com/u?count=20</link>"
            "<description>Posts by @u</description>" + items + "</channel></rss>")


def test_x_candidates_interleave_independent_families():
    """镜像与独立来源按族交错：任何一家单独挂掉，都只浪费一个候选就轮到下一家。"""
    from monitor import config
    from monitor.sources import x_twitter
    cands = x_twitter._candidates("paonews_info")
    urls = [u for u, _, _, _ in cands]
    labels = [l for _, l, _, _ in cands]
    assert urls[0] == "https://teapaw.org/paonews_info/rss"
    assert urls[1] == "https://fxtwitter.com/paonews_info/feed.xml?count=20"
    assert urls[2] == "https://teapawt.net/paonews_info/rss"
    assert urls[3] == "https://fixupx.com/paonews_info/feed.xml?count=20"
    assert (labels[1], labels[3]) == ("feed:fxtwitter.com", "feed:fixupx.com")
    # jina 代抓全部排在最后，且只包镜像；模板里的 {handle} 全部已替换
    jina = [i for i, u in enumerate(urls) if u.startswith(config.X_PROXY)]
    assert jina == list(range(len(urls) - len(config.X_MIRRORS), len(urls)))
    assert not any("feed.xml" in urls[i] for i in jina)
    assert not any("{" in u for u in urls)
    assert len(urls) == len(set(urls))


def test_x_fxembed_feed_end_to_end(monkeypatch):
    """FxEmbed 形态的 feed：排在前面的镜像被拦（429）时轮到它，解析结果与镜像源一致。"""
    from monitor.sources import x_twitter
    known = _known()
    new_id = _sid(600)                      # 10 分钟前的新推文
    text = ("宮本浩次 「TOUR 2026〜2027 I AM HERO」、福岡公演チケットトレード受付をスタートしました。"
            " [対象公演] 12/25(金)・26(土) #宮本浩次 https://m…")
    feed = _fx_rss([(new_id, text)] + [(i, f"t {n}") for n, i in enumerate(known)])
    _x_seen(monkeypatch, known)
    hits = _mock_x(monkeypatch, [(429, ""), (200, feed)])
    updates = x_twitter.check("miyamoto_hiroji")
    assert hits == [0, 1]                                   # 第 2 个候选（FxEmbed）命中即停
    assert [u.external_id for u in updates] == [new_id, *known]
    first = updates[0]
    assert first.url == f"https://x.com/miyamoto_hiroji/status/{new_id}"
    assert first.title == text and first.account_name == "@miyamoto_hiroji"
    assert first.published_at is not None and first.published_at.utcoffset().total_seconds() == 0
    assert abs(first.published_at.timestamp() - (time.time() - 600)) < 5


def test_x_pool_excludes_history_dump_mirror():
    """产生过历史内容垃圾 feed / 对脚本长期拒绝服务的域名，不得回到候选池。"""
    from monitor import config
    pool = " ".join(config.X_MIRRORS)
    assert "goyimx.com" not in pool            # 100 条 2019–2025 历史推文（12-11 事故）
    assert "nitter.jaydenha.uk" not in pool    # 对脚本始终 403
    for m in ("nitter.netbub.com", "ruf.st", "nitter.private.coffee"):
        # ~123 条深历史 feed（12-26/29 半夜旧推文刷屏来源），从未贡献过正常通知
        assert m not in pool, f"{m} 是深历史镜像，回池会复发旧推文刷屏"
    assert len(config.X_MIRRORS) == len(set(config.X_MIRRORS))       # 无重复
    assert all(m.startswith("https://") and not m.endswith("/") for m in config.X_MIRRORS)


def test_x_pool_all_endorsed_by_teapawt_operator():
    """池内镜像全部来自 teapawt 运营方公开允许抓取的 7 域名名单（d420.net）。"""
    from monitor import config
    endorsed = {"teapaw.org", "teapawt.net", "teapawt.org", "nitter.gq",
                "xitter.cf", "xitter.gq", "nitter.cf"}
    for m in config.X_MIRRORS:
        assert m.removeprefix("https://") in endorsed, f"{m} 不在运营方允许名单内"


# ---------------- 批量过期内容拦截（2026-12-12） ----------------

def _bu(ext: str, age_h) -> Update:
    from datetime import datetime, timedelta, timezone
    pub = None if age_h is None else datetime.now(timezone.utc) - timedelta(hours=age_h)
    return Update(source_key="x", platform="x", account_name="@u", content_type="tweet",
                  external_id=ext, title=f"t{ext}", url=f"https://x.com/u/status/{ext}",
                  published_at=pub)


def _run_round(monkeypatch, key, updates, tick, state):
    """跑一轮：返回 (逐条发出的更新, 报警邮件[(主题, 正文)], 摘要)。"""
    from monitor import main as m
    _no_save(monkeypatch)
    sent, alerts = [], []
    monkeypatch.setattr(m.email, "send_update", lambda u: sent.append(u) or True)
    monkeypatch.setattr(m.email, "send_alert", lambda s, b: alerts.append((s, b)) or True)
    src, _ = _fake_src(key, updates)
    summary, ok, fail = m.run_once([src], state, {}, set(), tick=tick)
    assert ok == 1 and fail == 0
    return sent, alerts, summary


def _baselined(key, last_tick):
    state = _tick_state({key: last_tick})
    st.diff_new(state, key, [])          # 建立基线：之后的新内容才通知
    return state


def test_stale_burst_sends_one_alert_not_emails(monkeypatch):
    """单轮 6 条一年前的旧推文：不逐条发邮件，只发一封异常邮件并列出全部条目。"""
    stale = [_bu(str(i), 24 * 400) for i in range(6)]
    state = _baselined("x", 100)
    sent, alerts, summary = _run_round(monkeypatch, "x", stale, 101, state)
    assert sent == [] and len(alerts) == 1
    assert "6 条过期内容" in alerts[0][0] and "历史内容" in alerts[0][1]
    assert all(u.url in alerts[0][1] for u in stale)
    assert set(state["sources"]["x"]["seen"]) == {u.external_id for u in stale}   # 已登记
    assert state["sources"]["x"]["notified"] == []                                # 未当作已通知
    assert "拦截" in summary[0][1] and "新 6" in summary[0][1]
    sent, alerts, _ = _run_round(monkeypatch, "x", stale, 102, state)             # 下轮不再出现
    assert sent == [] and alerts == []


def test_recent_batch_notifies_normally(monkeypatch):
    """同一账号半小时内连发 6 条（真的批量新动态）：照常逐条通知，不拦截。"""
    fresh = [_bu(str(i), 0.5) for i in range(6)]
    sent, alerts, summary = _run_round(monkeypatch, "x", fresh, 101, _baselined("x", 100))
    assert sent == fresh and alerts == []
    assert "拦截" not in summary[0][1]


def test_small_stale_batch_also_guarded(monkeypatch):
    """过期拦截不分批量大小：3 条一批的旧推文（2026-12-29 事故形态）也只发一封
    异常邮件，不再逐条发（原 ≥5 条门槛钻空子的洞）。"""
    few = [_bu(str(i), 24 * 400) for i in range(3)]
    state = _baselined("x", 100)
    sent, alerts, summary = _run_round(monkeypatch, "x", few, 101, state)
    assert sent == [] and len(alerts) == 1 and "3 条过期内容" in alerts[0][0]
    assert all(u.url in alerts[0][1] for u in few)
    assert set(state["sources"]["x"]["seen"]) == {u.external_id for u in few}  # 已登记
    assert "拦截" in summary[0][1]


def test_single_stale_item_also_guarded(monkeypatch):
    """单条旧推文（2026-12-26 05:26 事故形态：1 条 2023 年的旧推文被逐条发了）：
    同样进异常邮件。正常时间线不会出现这种情况，只有镜像异常才会。"""
    one = _bu("1706957479643594806", 24 * 400)
    sent, alerts, _ = _run_round(monkeypatch, "x", [one], 101, _baselined("x", 100))
    assert sent == [] and len(alerts) == 1 and "1 条过期内容" in alerts[0][0]


def test_mixed_batch_keeps_fresh_items(monkeypatch):
    """旧内容混着真新动态：只拦旧的，新的一条照常通知。"""
    fresh = _bu("new", 0.2)
    batch = [_bu(str(i), 24 * 400) for i in range(6)] + [fresh]
    state = _baselined("x", 100)
    sent, alerts, _ = _run_round(monkeypatch, "x", batch, 101, state)
    assert sent == [fresh] and len(alerts) == 1 and "6 条过期内容" in alerts[0][0]
    assert state["sources"]["x"]["notified"] == ["new"]


def test_burst_guard_only_for_x_sources(monkeypatch):
    """拦截只对 X 源生效：官网等源的行为与改动前完全一致。"""
    old = [_bu(str(i), 24 * 400) for i in range(6)]
    sent, alerts, _ = _run_round(monkeypatch, "site_miyamoto", old, 101,
                                 _baselined("site_miyamoto", 98))
    assert sent == old and alerts == []


def test_burst_guard_ignores_items_without_publish_time(monkeypatch):
    """没有发布时间的条目年龄未知：不参与拦截，照常通知。"""
    unknown = [_bu(str(i), None) for i in range(6)]
    sent, alerts, _ = _run_round(monkeypatch, "x", unknown, 101, _baselined("x", 100))
    assert sent == unknown and alerts == []


def test_hour_sweep_forces_all_sources(monkeypatch):
    """自然小时第一次 tick：所有源（含 10 分钟源）强制访问一次；小时内按各自节奏。"""
    from monitor import main as m
    _no_save(monkeypatch)
    now = 1757802000.0
    state = _tick_state({})
    state["last_sweep_hour"] = st.hour_key(now - 3600)  # 置于上一小时 → 本 tick 触发 sweep
    s_align, c_align = _fake_src("site_miyamoto")
    s_10m, c_10m = _fake_src("youtube_x")
    s_1m, c_1m = _fake_src("x")
    m.run_once([s_align, s_10m, s_1m], state, {}, set(), tick=101, now=now)
    assert (c_align["n"], c_10m["n"], c_1m["n"]) == (1, 1, 1)      # sweep 全查
    m.run_once([s_align, s_10m, s_1m], state, {}, set(), tick=102, now=now + 300)
    assert (c_align["n"], c_10m["n"], c_1m["n"]) == (1, 1, 2)      # 小时内：15 分钟源未到期、10 分钟源隔轮、每轮源照跑
    m.run_once([s_align, s_10m, s_1m], state, {}, set(), tick=103, now=now + 3700)
    assert (c_align["n"], c_10m["n"], c_1m["n"]) == (2, 2, 3)      # 新小时 sweep：再次全查


def test_hour_aligned_source_runs_once_per_hour(monkeypatch):
    """整点对齐源：每自然小时第一次 tick 执行，小时内后续 tick 跳过。
    （2026-09 起 config 已无整点对齐源，这里显式注入以覆盖机制本身。）"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "HOUR_ALIGNED_SOURCES", {"site_miyamoto"})
    now = 1757802000.0
    state = _tick_state({})
    src, calls = _fake_src("site_miyamoto")
    m.run_once([src], state, {}, set(), tick=101, now=now)
    assert calls["n"] == 1
    m.run_once([src], state, {}, set(), tick=102, now=now + 300)   # 同一小时 → 跳过
    assert calls["n"] == 1
    m.run_once([src], state, {}, set(), tick=103, now=now + 3700)  # 下一自然小时 → 再查
    assert calls["n"] == 2


def test_checkpoint_alert_fires_once_per_incident(monkeypatch):
    """checkpoint 报警按事件去重：连续异常只发一次，恢复成功后重新武装。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "QUIET_HOURS_JST", {})  # ig_story 未配静默时段，避免墙钟干扰
    sent = []
    monkeypatch.setattr(m.email, "send_alert", lambda s, b: sent.append(s) or True)
    state = _tick_state({})

    class BadSrc:
        key = "ig_story"
        platform = "instagram"

        @staticmethod
        def check():
            raise m.CheckpointError("需要验证")

    m.run_once([BadSrc()], state, {}, set(), tick=1)
    m.run_once([BadSrc()], state, {}, set(), tick=3)  # ig_story 为 2 轮源：隔轮才检查
    assert len(sent) == 1  # 同一事件只报一次

    class GoodSrc:
        key = "ig_story"
        platform = "instagram"

        @staticmethod
        def check():
            return []

    m.run_once([GoodSrc()], state, {}, set(), tick=5)  # 恢复 → 解除武装
    state["sources"]["ig_story"]["alerts"]["checkpoint"] = False

    m.run_once([BadSrc()], state, {}, set(), tick=7)   # 再次故障 → 再报
    assert len(sent) == 2


# ---------------- ig_story 多账号轮换：错误带 cookie 标识，报警可定位账号 ----------------

def _cookie(uid: str) -> str:
    return f"ds_user_id={uid}; sessionid=abc{uid}; csrftoken=tok"


def _no_route(monkeypatch):
    """story 出口路由中立化：单测不联网（不进 ig_anon 猎代理），直连 mock 路径生效。"""
    from monitor.sources import ig_story
    monkeypatch.setattr(ig_story, "_route_for", lambda uid: (None, "直连"))
    monkeypatch.setattr(ig_story, "_STATE", None)
    monkeypatch.setattr(ig_story, "_ROUTES", {})


def test_ds_user_id_extracted_from_cookie():
    from monitor.sources import ig_story
    assert ig_story._ds_user_id(_cookie("111")) == "111"
    assert ig_story._ds_user_id("sessionid=x; csrftoken=t") == ""  # 无 uid 字段


def test_cookie_tag_prefers_label_falls_back_to_index(monkeypatch):
    from monitor import config
    from monitor.sources import ig_story
    cookies = [_cookie("111"), _cookie("222")]
    monkeypatch.setattr(config, "IG_COOKIE_LABELS", ["甲号", "乙号"])
    assert ig_story._cookie_tag(cookies, 0) == "甲号·uid111"
    monkeypatch.setattr(config, "IG_COOKIE_LABELS", [])  # 未命名：退回 序号/总数
    assert ig_story._cookie_tag(cookies, 1) == "2/2·uid222"


def test_session_failover_succeeds_and_records_serving_cookie(monkeypatch):
    """前两号会话失效换下一个，最后一个成功：不报错，状态里记录服务号与失效号。"""
    from monitor import config
    from monitor.sources import ig_story
    cookies = [_cookie("111"), _cookie("222"), _cookie("333")]
    monkeypatch.setattr(config, "IG_COOKIE_LABELS", ["甲号", "乙号", "丙号"])
    monkeypatch.setattr(config, "ig_cookies", lambda: cookies)
    monkeypatch.setattr(ig_story, "time",
                        SimpleNamespace(time=lambda: 1757800800.0))  # 钉住起点=甲号
    _no_route(monkeypatch)

    def fake_fetch(s):
        uid = s.cookies.get("ds_user_id")
        if uid in ("111", "222"):
            raise SourceError("会话失效：IG 返回未登录的匿名空响应")
        return {"data": {"reels_media": {}}}

    monkeypatch.setattr(ig_story, "_fetch", fake_fetch)
    assert ig_story.check() == []
    assert ig_story._LAST_COOKIE == "丙号·uid333"
    assert ig_story._LAST_AUTH is True
    serving, dead = ig_story.cookie_status()
    assert serving == "丙号·uid333"
    assert [(t, r) for t, r in dead] == [
        ("甲号·uid111", "会话失效：IG 返回未登录的匿名空响应"),
        ("乙号·uid222", "会话失效：IG 返回未登录的匿名空响应"),
    ]


def test_all_cookies_dead_error_lists_every_account(monkeypatch):
    """全部 cookie 失效：最终错误逐号给出标识与原因，报警邮件不用再排查是谁。"""
    from monitor import config
    from monitor.sources import ig_story
    cookies = [_cookie("111"), _cookie("222")]
    monkeypatch.setattr(config, "IG_COOKIE_LABELS", ["甲号", "乙号"])
    monkeypatch.setattr(config, "ig_cookies", lambda: cookies)
    monkeypatch.setattr(ig_story, "_fetch",
                        lambda s: (_ for _ in ()).throw(
                            SourceError("会话失效(401)，需重新导入 Cookie")))
    _no_route(monkeypatch)
    with pytest.raises(SourceError) as ei:
        ig_story.check()
    msg = str(ei.value)
    assert "全部 2 个" in msg
    assert "[甲号·uid111] 会话失效(401)" in msg
    assert "[乙号·uid222] 会话失效(401)" in msg
    assert ig_story._LAST_AUTH is False
    assert {t for t, _ in ig_story.cookie_status()[1]} == {"甲号·uid111", "乙号·uid222"}


def test_checkpoint_error_keeps_type_and_gains_tag(monkeypatch):
    """checkpoint 是账号级错误：类型必须保留（main 按类型停源），并带上是哪个号。"""
    from monitor.models import CheckpointError
    from monitor import config
    from monitor.sources import ig_story
    cookies = [_cookie("111"), _cookie("222")]
    monkeypatch.setattr(config, "IG_COOKIE_LABELS", ["甲号", "乙号"])
    monkeypatch.setattr(config, "ig_cookies", lambda: cookies)
    monkeypatch.setattr(ig_story, "time", SimpleNamespace(time=lambda: _CD_NOW))  # 钉住轮换起点
    _no_route(monkeypatch)
    calls = []

    def fake_fetch(s):
        calls.append(1)
        raise CheckpointError("IG 账号被要求 checkpoint 验证，已停止本源")

    monkeypatch.setattr(ig_story, "_fetch", fake_fetch)
    with pytest.raises(CheckpointError) as ei:
        ig_story.check()
    assert "[甲号·uid111]" in str(ei.value)
    assert len(calls) == 1  # 账号级错误：立即停，不烧剩余 cookie


def test_account_unrelated_errors_raise_with_tag_without_burning_rest(monkeypatch):
    """限流/HTTP 等与账号无关的错误：语义不变（立即上抛），但带上 cookie 标识。"""
    from monitor import config
    from monitor.sources import ig_story
    cookies = [_cookie("111"), _cookie("222")]
    monkeypatch.setattr(config, "IG_COOKIE_LABELS", ["甲号", "乙号"])
    monkeypatch.setattr(config, "ig_cookies", lambda: cookies)
    monkeypatch.setattr(ig_story, "time", SimpleNamespace(time=lambda: _CD_NOW))  # 钉住轮换起点
    _no_route(monkeypatch)
    calls = []

    def fake_fetch(s):
        calls.append(1)
        raise SourceError("账号行为标记仍在(feedback_required)")

    monkeypatch.setattr(ig_story, "_fetch", fake_fetch)
    with pytest.raises(SourceError) as ei:
        ig_story.check()
    assert "[甲号·uid111]" in str(ei.value) and "feedback_required" in str(ei.value)
    assert len(calls) == 1


def test_unexpected_error_wrapped_with_tag(monkeypatch):
    """网络/解析等意外异常：包成 SourceError 并保留原类型名 + cookie 标识。"""
    from monitor import config
    from monitor.sources import ig_story
    cookies = [_cookie("111")]
    monkeypatch.setattr(config, "IG_COOKIE_LABELS", [])
    monkeypatch.setattr(config, "ig_cookies", lambda: cookies)
    monkeypatch.setattr(ig_story, "_fetch",
                        lambda s: (_ for _ in ()).throw(ConnectionError("reset by peer")))
    _no_route(monkeypatch)
    with pytest.raises(SourceError) as ei:
        ig_story.check()
    msg = str(ei.value)
    assert "[1/1·uid111]" in msg and "ConnectionError" in msg


def test_dead_cookie_alert_fires_once_and_rearms_on_recovery(monkeypatch):
    """单号失效（轮换顶上、本轮仍成功）也立即报警：按事件去重一次，恢复后重新武装。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "QUIET_HOURS_JST", {})
    sent = []
    monkeypatch.setattr(m.email, "send_alert", lambda s, b: sent.append(s) or True)
    state = _tick_state({})

    serving = "viewer-a·uid111"
    dead = [("viewer-b·uid222", "会话失效(401)，需重新导入 Cookie")]

    class Src:
        key = "ig_story"
        platform = "instagram"

        @staticmethod
        def check():
            return []

        @staticmethod
        def cookie_status():
            return serving, list(dead)

    summary, _, _ = m.run_once([Src()], state, {}, set(), tick=1)
    assert len(sent) == 1 and "viewer-b·uid222" in sent[0]
    assert "失效已接管" in summary[0][1]  # 控制台/Actions 日志同样可见
    m.run_once([Src()], state, {}, set(), tick=3)  # 2 轮源：隔轮才检查；同一事件只报一次
    assert len(sent) == 1

    dead.clear()                  # 用户修复 cookie，该号恢复服务
    serving = "viewer-b·uid222"
    m.run_once([Src()], state, {}, set(), tick=5)  # 恢复 → 清 flag，不发邮件
    assert len(sent) == 1

    dead.append(("viewer-b·uid222", "再次会话失效"))
    m.run_once([Src()], state, {}, set(), tick=7)  # 重新武装后再次失效 → 再报
    assert len(sent) == 2 and "viewer-b·uid222" in sent[1]


ELEPHANTSINC_HOME_HTML = """
<html><body>
 <a href="./news202609/">最新公告</a>
 <a href="./news1007/">旧公告</a>
 <a href="https://google.com/">外部链接</a>
</body></html>"""


def test_parse_elephantsinc_home(tmp_path):
    from bs4 import BeautifulSoup
    src = type("S", (), {"key": "site_elephantsinc", "label": "mgmt",
                         "url": "https://elephants-inc.com/"})()
    ups = websites._parse_elephantsinc_home(
        BeautifulSoup(ELEPHANTSINC_HOME_HTML, "html.parser"), src)
    # 两个 news 链接都被提取（google 链接被过滤）
    slugs = {u.external_id for u in ups}
    assert slugs == {"news202609", "news1007"}
    assert all(u.url.startswith("https://elephants-inc.com/news") for u in ups)
    # 新 slug 出现 = 新 Update
    ups2 = websites._parse_elephantsinc_home(
        BeautifulSoup(ELEPHANTSINC_HOME_HTML.replace("news202609", "news202610"), "html.parser"), src)
    assert {u.external_id for u in ups2} == {"news202610", "news1007"}


# ---------------- 失败冷却：仅 ig_post（限流时跳过本源，其他源不受影响） ----------------

_RATE_LIMIT_ERR = "PleaseWaitFewMinutes: Please wait a few minutes before you try again."
_CD_NOW = 1757802000.0  # 固定墙钟：让 sweep/整点判定可复现（同一小时内）


def test_cooldown_config_covers_ig_sources():
    """冷却只对两个 IG 源生效：其他源 cooldown_ticks() 恒为 0（行为与改动前一致）。"""
    from monitor import config
    assert config.COOLDOWN_SOURCES == {"ig_post", "ig_story"}
    # 冷却机制与源自身频率相互独立（ig_post 60 分钟 / 每 12 轮）
    assert config.check_interval_ticks("ig_post") == 12
    assert config.check_interval_minutes("ig_post") == 60
    assert config.is_hour_aligned("ig_post") is False  # 与 youtube 一样不参与整点对齐
    assert config.cooldown_ticks("ig_post", "SourceError: boom") == config.COOLDOWN_TICKS
    assert config.cooldown_ticks("ig_post", _RATE_LIMIT_ERR) == config.RATE_LIMIT_COOLDOWN_TICKS
    assert config.cooldown_ticks("ig_story", "SourceError: 会话失效：……") == config.COOLDOWN_TICKS
    for key in ("x", "youtube_UCcUcK64JLSZAPUfG07s-Wew", "site_miyamoto"):
        assert config.cooldown_ticks(key, _RATE_LIMIT_ERR) == 0
    assert config.is_rate_limited("HTTP 429 too many requests")
    assert config.is_rate_limited("Feedback_Required: 账号行为标记")
    assert not config.is_rate_limited("SourceError: boom")


def test_cooldown_state_helpers_and_old_state_compat(tmp_path):
    state = _state(tmp_path)
    assert st.get_cooldown_until_tick(state, "ig_post") == 0       # 全新 state
    assert st.cooldown_remaining_ticks(state, "ig_post", 5) == 0   # 未冷却
    st.set_last_checked_tick(state, "ig_post", 1)                  # 旧 bucket（无冷却字段）
    assert st.get_cooldown_until_tick(state, "ig_post") == 0
    st.set_cooldown_until_tick(state, "ig_post", 20)               # 跳过至第 20 轮（含）
    assert st.cooldown_remaining_ticks(state, "ig_post", 15) == 6
    assert st.cooldown_remaining_ticks(state, "ig_post", 21) == 0  # 截止后恢复
    st.clear_cooldown(state, "ig_post")
    assert st.get_cooldown_until_tick(state, "ig_post") == 0


def test_success_writes_no_cooldown_field(monkeypatch):
    """成功的源不会被写入 cooldown 字段（对其他源零侵入）。"""
    from monitor import main as m
    _no_save(monkeypatch)
    state = _tick_state({})
    x, x_calls = _fake_src("x")
    ig, ig_calls = _fake_src("ig_post")
    m.run_once([x, ig], state, {}, set(), tick=101, now=_CD_NOW)
    assert x_calls["n"] == 1 and ig_calls["n"] == 1
    assert "cooldown_until_tick" not in state["sources"]["x"]
    assert "cooldown_until_tick" not in state["sources"]["ig_post"]


def test_rate_limited_ig_post_cools_down_while_others_keep_running(monkeypatch):
    """ig_post 触发 IG 限流 → 本源跳过 RATE_LIMIT_COOLDOWN_TICKS 轮；其他源每轮照查。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(m.email, "send_alert", lambda s, b: True)
    state = _tick_state({"x": 100})
    ig, ig_calls = _fake_src("ig_post", fail=True, err=_RATE_LIMIT_ERR)
    x, x_calls = _fake_src("x")
    n = config.RATE_LIMIT_COOLDOWN_TICKS

    summary, ok, fail = m.run_once([ig, x], state, {}, set(), tick=101, now=_CD_NOW)
    assert ig_calls["n"] == 1 and ok == 1 and fail == 1
    note = dict(summary)["ig_post"]
    assert "限流" in note and f"冷却 {n} 轮" in note

    for tick in range(102, 102 + n):  # 冷却期内：ig_post 零请求，且不计成功/失败
        summary, ok, fail = m.run_once([ig, x], state, {}, set(), tick=tick, now=_CD_NOW)
        assert dict(summary)["ig_post"].startswith("冷却中")
        assert ok == 1 and fail == 0
    assert ig_calls["n"] == 1
    assert x_calls["n"] == 1 + n  # 其他源完全不受影响：每轮照查

    m.run_once([ig, x], state, {}, set(), tick=102 + n, now=_CD_NOW)  # 冷却结束 → 恢复检查
    assert ig_calls["n"] == 2


def test_ordinary_ig_post_failure_uses_shorter_cooldown(monkeypatch):
    """非限流的普通失败：冷却更短，且不产生限流报警邮件。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    alerts: list = []
    monkeypatch.setattr(m.email, "send_alert", lambda s, b: alerts.append(s) or True)
    state = _tick_state({})
    ig, ig_calls = _fake_src("ig_post", fail=True, err="SessionExpired: login required")

    summary, _, _ = m.run_once([ig], state, {}, set(), tick=101, now=_CD_NOW)
    assert st.get_cooldown_until_tick(state, "ig_post") == 101 + config.COOLDOWN_TICKS
    note = dict(summary)["ig_post"]
    assert "冷却" in note and "限流" not in note
    assert alerts == []  # 未达 ALERT_THRESHOLD 且非限流事件 → 不报警

    # ig_post 为 12 轮源：冷却(3 轮)结束后还需等到轮次到期（tick ≥ 113）
    m.run_once([ig], state, {}, set(), tick=113, now=_CD_NOW)
    assert ig_calls["n"] == 2  # 冷却结束且轮次到期 → 恢复检查


def test_cooldown_cleared_on_success_and_rate_limit_alert_rearmed(monkeypatch):
    """恢复成功 → 解除冷却 + 重新武装限流报警（每个限流事件最多一封邮件）。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    alerts: list = []
    monkeypatch.setattr(m.email, "send_alert", lambda s, b: alerts.append(s) or True)
    state = _tick_state({})
    n = config.RATE_LIMIT_COOLDOWN_TICKS
    bad, _ = _fake_src("ig_post", fail=True, err=_RATE_LIMIT_ERR)
    good, good_calls = _fake_src("ig_post")

    m.run_once([bad], state, {}, set(), tick=101, now=_CD_NOW)   # 限流事件 1 → 报警
    assert len(alerts) == 1 and "限流" in alerts[0]
    m.run_once([bad], state, {}, set(), tick=102, now=_CD_NOW)   # 冷却期内：不再报警
    assert len(alerts) == 1
    assert st.cooldown_remaining_ticks(state, "ig_post", 102) == n

    m.run_once([good], state, {}, set(), tick=102 + n, now=_CD_NOW)  # 冷却结束 → 恢复成功
    assert good_calls["n"] == 1
    assert st.get_cooldown_until_tick(state, "ig_post") == 0
    assert st.get_fail_streak(state, "ig_post") == 0

    step = config.check_interval_ticks("ig_post")  # 恢复轮之后需再满一个间隔才到期
    m.run_once([bad], state, {}, set(), tick=102 + n + step, now=_CD_NOW)  # 限流事件 2 → 再报警
    assert len(alerts) == 2 and "限流" in alerts[1]


def test_hour_sweep_does_not_bypass_cooldown(monkeypatch):
    """整点 sweep 会强制所有源访问，但冷却中的源仍必须零请求（防封优先）。"""
    from monitor import main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(m.email, "send_alert", lambda s, b: True)
    state = _tick_state({})
    ig, ig_calls = _fake_src("ig_post", fail=True, err=_RATE_LIMIT_ERR)

    m.run_once([ig], state, {}, set(), tick=101, now=_CD_NOW)  # 进入冷却
    assert ig_calls["n"] == 1
    summary, ok, fail = m.run_once([ig], state, {}, set(), tick=102, now=_CD_NOW + 3600)
    assert ig_calls["n"] == 1                    # sweep 轮同样不发请求
    assert "冷却中" in dict(summary)["ig_post"]
    assert ok == 0 and fail == 0                 # 冷却跳过不计入成功/失败


def test_yt_rss_ok_does_not_call_api(monkeypatch):
    """RSS 正常 → 绝不调用 Data API（Key 配了也不打，只走 RSS 主通道）。"""
    import requests as req
    from monitor.sources import youtube
    from monitor.sources import youtube_api
    calls = {"api": 0}

    class Resp:
        status_code = 200
        content = b"<feed/>"

    monkeypatch.setattr(req, "get", lambda *a, **k: Resp())
    monkeypatch.setattr(
        youtube.feedparser, "parse",
        lambda content: SimpleNamespace(
            bozo=False, bozo_exception=None,
            entries=[{"yt_videoid": "vid1", "title": "t1",
                      "published": "Mon, 01 Sep 2026 00:00:00 +0000"}]))
    monkeypatch.setattr(
        youtube_api, "fetch_uploads",
        lambda cid: calls.__setitem__("api", calls["api"] + 1) or [])
    ups = youtube.check_channel("artist", "UCcUcK64JLSZAPUfG07s-Wew")
    assert calls["api"] == 0
    assert [u.external_id for u in ups] == ["vid1"]


def test_yt_rss_500_falls_back_to_api(monkeypatch):
    """RSS 500 → fallback 打一次 Data API；结果转 Update 走正常去重/通知。"""
    import requests as req
    from monitor import config
    from monitor.sources import youtube
    from monitor.sources import youtube_api
    calls = {"api": 0}

    class Resp:
        status_code = 500
        text = "boom"

    monkeypatch.setattr(config, "YOUTUBE_API_KEY", "test-key")
    monkeypatch.setattr(req, "get", lambda *a, **k: Resp())

    def fake_fetch(cid):
        calls["api"] += 1
        assert cid == "UCcUcK64JLSZAPUfG07s-Wew"
        return [{"videoId": "abc", "title": "  Hello  ",
                 "publishedAt": "2026-09-01T00:00:00Z",
                 "description": "d", "thumbnail": "http://t/abc.jpg"}]

    monkeypatch.setattr(youtube_api, "fetch_uploads", fake_fetch)
    ups = youtube.check_channel("artist", "UCcUcK64JLSZAPUfG07s-Wew")
    assert calls["api"] == 1
    assert len(ups) == 1
    u = ups[0]
    assert u.source_key == "youtube_UCcUcK64JLSZAPUfG07s-Wew"
    assert u.external_id == "abc" and u.title == "Hello"
    assert u.url == "https://www.youtube.com/watch?v=abc"
    assert u.published_at is not None and u.published_at.utcoffset() is not None
    assert u.media_urls == ["http://t/abc.jpg"]


def test_yt_rss_timeout_without_key_keeps_old_behavior(monkeypatch):
    """RSS 超时 + 未配 Key → 直接报 RSS 原始错误（与改动前一致，不碰 API）。"""
    import requests as req
    from monitor import config
    from monitor.models import SourceError
    from monitor.sources import youtube
    from monitor.sources import youtube_api
    calls = {"api": 0}
    monkeypatch.setattr(config, "YOUTUBE_API_KEY", "")
    monkeypatch.setattr(youtube_api, "fetch_uploads",
                        lambda cid: calls.__setitem__("api", 1) or [])

    def boom(*a, **k):
        raise req.Timeout("timed out")

    monkeypatch.setattr(req, "get", boom)
    with pytest.raises(SourceError, match="RSS 请求失败"):
        youtube.check_channel("artist", "UCcUcK64JLSZAPUfG07s-Wew")
    assert calls["api"] == 0


def test_yt_api_uses_uploads_playlist_not_search(monkeypatch):
    """Data API 走 uploads playlist 路线：channels.list → playlistItems.list（无 search）。"""
    import requests as req
    from monitor import config
    from monitor.sources import youtube_api
    seen_urls: list = []

    class Resp:
        def __init__(self, payload):
            self.status_code = 200
            self._p = payload

        def json(self):
            return self._p

    def fake_get(url, params=None, **k):
        seen_urls.append(url)
        if url.endswith("/channels"):
            assert params["id"] == "UCcUcK64JLSZAPUfG07s-Wew"
            assert params["part"] == "contentDetails"
            return Resp({"items": [{"contentDetails": {"relatedPlaylists":
                                                        {"uploads": "UUxxx"}}}]})
        assert url.endswith("/playlistItems")
        assert params["playlistId"] == "UUxxx"
        assert params["maxResults"] == 5
        return Resp({"items": [
            {"snippet": {"resourceId": {"videoId": "v1"}, "title": "Hello",
                         "publishedAt": "2026-09-10T01:02:03Z", "description": "d1",
                         "thumbnails": {"medium": {"url": "http://t/v1.jpg"}}}},
            {"snippet": {"resourceId": {"videoId": "v2"}, "title": "World",
                         "publishedAt": "2026-09-09T01:02:03Z"}}]})

    monkeypatch.setattr(config, "YOUTUBE_API_KEY", "test-key")
    monkeypatch.setattr(req, "get", fake_get)
    items = youtube_api.fetch_uploads("UCcUcK64JLSZAPUfG07s-Wew")
    assert [i["videoId"] for i in items] == ["v1", "v2"]
    assert items[0]["description"] == "d1" and items[0]["thumbnail"] == "http://t/v1.jpg"
    assert items[1]["description"] == "" and items[1]["thumbnail"] == ""
    assert all("search" not in u for u in seen_urls)


def test_yt_rss_403_does_not_fallback(monkeypatch):
    """RSS 403（非 fallback 条件）→ 直接报错，不打 API（避免把配额浪费在权限问题上）。"""
    import requests as req
    from monitor import config
    from monitor.models import SourceError
    from monitor.sources import youtube
    from monitor.sources import youtube_api
    calls = {"api": 0}
    monkeypatch.setattr(config, "YOUTUBE_API_KEY", "test-key")
    monkeypatch.setattr(youtube_api, "fetch_uploads",
                        lambda cid: calls.__setitem__("api", 1) or [])

    class Resp:
        status_code = 403
        text = "forbidden"

    monkeypatch.setattr(req, "get", lambda *a, **k: Resp())
    with pytest.raises(SourceError, match="HTTP 403"):
        youtube.check_channel("artist", "UCcUcK64JLSZAPUfG07s-Wew")
    assert calls["api"] == 0


def test_ig_graph_available_gate(monkeypatch):
    """Token 未配置 → available() False（调用方直接跳过）；配置后 True。"""
    from monitor import config
    from monitor.sources import ig_graph
    monkeypatch.setattr(config, "IG_GRAPH_TOKEN", "")
    assert ig_graph.available() is False
    monkeypatch.setattr(config, "IG_GRAPH_TOKEN", "tok")
    assert ig_graph.available() is True


def test_ig_graph_resolves_own_id_via_me_accounts(monkeypatch):
    """未显式配置 IG_GRAPH_USER_ID 时，经 /me/accounts 解析 token 宿主 IG 号。"""
    import requests as req
    from monitor import config
    from monitor.sources import ig_graph

    class Resp:
        status_code = 200

        def json(self):
            return {"data": [{"id": "page1",
                              "instagram_business_account": {"id": "17841"}}]}

    monkeypatch.setattr(config, "IG_GRAPH_TOKEN", "tok")
    monkeypatch.setattr(config, "IG_GRAPH_USER_ID", "")
    seen: dict = {}

    def fake_get(url, params=None, **k):
        seen["url"], seen["params"] = url, params
        return Resp()

    monkeypatch.setattr(req, "get", fake_get)
    assert ig_graph.resolve_own_ig_id() == "17841"
    assert seen["url"].endswith("/me/accounts")
    assert seen["params"]["access_token"] == "tok"


def test_ig_graph_business_discovery_shape(monkeypatch, capsys):
    """business_discovery 请求形状：media.limit(5)、token 鉴权、无任何登录态；打印要素。"""
    import requests as req
    from monitor import config
    from monitor.sources import ig_graph

    class Resp:
        status_code = 200

        def json(self):
            return {"business_discovery": {"id": "17841", "username": "miyamoto_doppo",
                    "media": {"data": [
                        {"id": "m1", "media_type": "VIDEO",
                         "media_product_type": "REELS",
                         "timestamp": "2026-09-20T10:00:00+0000",
                         "caption": "new reel", "permalink": "https://instagram.com/reel/x/",
                         "media_url": "http://v.mp4", "thumbnail_url": "http://t.jpg"},
                        {"id": "m2", "media_type": "CAROUSEL_ALBUM",
                         "timestamp": "2026-09-19T10:00:00+0000",
                         "permalink": "https://instagram.com/p/y/"}]}}}

    monkeypatch.setattr(config, "IG_GRAPH_TOKEN", "tok")
    monkeypatch.setattr(config, "IG_GRAPH_USER_ID", "17841")
    seen: dict = {}

    def fake_get(url, params=None, **k):
        seen["url"], seen["params"] = url, params
        return Resp()

    monkeypatch.setattr(req, "get", fake_get)
    items = ig_graph.fetch_user_media("miyamoto_doppo")
    assert seen["url"].endswith("/17841")
    f = seen["params"]["fields"]
    assert f.startswith("business_discovery.username(miyamoto_doppo)")
    assert "media.limit(5)" in f and "media_product_type" in f
    assert seen["params"]["access_token"] == "tok"
    assert "sessionid" not in str(seen) and "ds_user_id" not in str(seen)
    assert [i["id"] for i in items] == ["m1", "m2"]
    assert items[0]["productType"] == "REELS" and items[1]["productType"] == ""
    out = capsys.readouterr().out  # POC 打印 id/类型/时间/caption
    assert "m1" in out and "REELS" in out and "new reel" in out


def test_ig_graph_error_raises(monkeypatch):
    """Graph 非 200 → RuntimeError 带状态码（将来接线时转 SourceError 走报警）。"""
    import requests as req
    from monitor import config
    from monitor.sources import ig_graph

    class Resp:
        status_code = 400
        text = '{"error": {"message": "code 190", "type": "OAuthException"}}'

    monkeypatch.setattr(config, "IG_GRAPH_TOKEN", "tok")
    monkeypatch.setattr(config, "IG_GRAPH_USER_ID", "17841")
    monkeypatch.setattr(req, "get", lambda *a, **k: Resp())
    with pytest.raises(RuntimeError, match="HTTP 400"):
        ig_graph.fetch_user_media("miyamoto_doppo")


def test_ig_embed_parses_shortcodes(monkeypatch):
    """embed HTML 提取 /p/、/reel/、/tv/ 短码：去重、保序、kind 归一化。"""
    import requests as req
    from monitor.sources import ig_embed
    seen: dict = {}

    class Resp:
        status_code = 200
        url = "https://www.instagram.com/miyamoto_doppo/embed/"
        text = ('<html><a href="/p/ABCdef123/">a</a>'
                '<a href="/reel/ReEl456xyz/">r</a>'
                '<a href="/p/ABCdef123/">dup</a>'
                '<a href="/tv/OldTV789aa/">t</a></html>')

    def fake_get(url, **k):
        seen["url"], seen["headers"] = url, k.get("headers")
        return Resp()

    monkeypatch.setattr(req, "get", fake_get)
    items = ig_embed.fetch_profile_embed("miyamoto_doppo")
    assert seen["url"].endswith("/miyamoto_doppo/embed/")
    assert seen["headers"]["User-Agent"].startswith("Mozilla/5.0")
    assert [i["shortcode"] for i in items] == ["ABCdef123", "ReEl456xyz", "OldTV789aa"]
    assert [i["kind"] for i in items] == ["post", "reel", "tv"]


def test_ig_embed_login_redirect_raises(monkeypatch):
    """embed 被重定向到登录页 → RuntimeError（通道对当前出口不可用）。"""
    import requests as req
    from monitor.sources import ig_embed

    class Resp:
        status_code = 200
        url = "https://www.instagram.com/accounts/login/"
        text = "<html>Login • Instagram</html>"

    monkeypatch.setattr(req, "get", lambda *a, **k: Resp())
    with pytest.raises(RuntimeError, match="登录页"):
        ig_embed.fetch_profile_embed("miyamoto_doppo")


def test_ig_embed_http_error_raises(monkeypatch):
    """embed 非 200 → RuntimeError 带状态码（将来接线时转 SourceError）。"""
    import requests as req
    from monitor.sources import ig_embed

    class Resp:
        status_code = 404
        url = "https://www.instagram.com/nobody_here/embed/"
        text = "Not Found"

    monkeypatch.setattr(req, "get", lambda *a, **k: Resp())
    with pytest.raises(RuntimeError, match="HTTP 404"):
        ig_embed.fetch_profile_embed("nobody_here")


def test_ig_post_cadence_every_12_rounds(monkeypatch):
    """ig_post 为 60 分钟源：每 12 轮才查一次（sweep 仍会强制）。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "HOUR_ALIGNED_SOURCES", set())  # 只验证 tick 节奏
    state = _tick_state({})
    st.set_last_checked_tick(state, "ig_post", 100)
    ig, calls = _fake_src("ig_post")

    s1, ok1, _ = m.run_once([ig], state, {}, set(), tick=106)  # 间隔 6 < 12 → 跳过
    assert calls["n"] == 0 and ok1 == 0 and "跳过" in s1[0][1]
    s2, ok2, _ = m.run_once([ig], state, {}, set(), tick=112)  # 间隔 12 → 检查
    assert calls["n"] == 1 and ok2 == 1
    assert config.check_interval_ticks("ig_post") == 12


# ---------------- ig_anon 免账号通道（匿名主页解析 + 频率/前缀/代理缓存） ----------------

_IG_ANON_DATA = {
    "xig_user_by_username": {
        "pk": "10584438821", "username": "miyamoto_doppo",
        "polaris_ordered_timeline_connection": {
            "edges": [
                {"node": {"code": "CodeReel01", "product_type": "clips",
                          "caption": {"text": "リール正文"},
                          "display_uri": "http://cdn/r.jpg"}},
                {"node": {"code": "CodePost02", "product_type": "carousel_container",
                          "caption": "图集正文",
                          "display_uri": "http://cdn/p.jpg"}},
            ],
            "page_info": {"has_next_page": True}}}}
_IG_ANON_HTML = ('<html><script type="application/json" data-sjs>'
                 + json.dumps({"require": [
                     ["RelayPrefetchedStreamCache", None,
                      {"__bbox": {"result": {"data": _IG_ANON_DATA}}}]]})
                 + '</script></html>')


def test_ig_anon_parse_page_extracts_timeline():
    from monitor.sources import ig_anon
    user, edges = ig_anon._parse_page(_IG_ANON_HTML, 10584438821)
    assert str(user["pk"]) == "10584438821"
    assert [e["code"] for e in edges] == ["CodeReel01", "CodePost02"]


def test_ig_anon_parse_page_rejects_pk_mismatch():
    """pk 与目标不符 = 出口被污染/给错人 → 视为出口死亡，交由换手逻辑处理。"""
    from monitor.sources import ig_anon
    with pytest.raises(ig_anon._Dead):
        ig_anon._parse_page(_IG_ANON_HTML, 99999999)


def test_ig_anon_emit_builds_updates():
    from monitor.sources import ig_anon
    user, edges = ig_anon._parse_page(_IG_ANON_HTML, 10584438821)
    s = SimpleNamespace(cookies=SimpleNamespace(get=lambda *a, **k: None))  # 无 csrf → 跳过详情
    ups = ig_anon._emit("miyamoto_doppo", 10584438821, (user, edges), s)
    assert [u.external_id for u in ups] == ["CodeReel01", "CodePost02"]
    assert ups[0].content_type == "reel" and ups[1].content_type == "post"
    assert ups[0].url == "https://www.instagram.com/reel/CodeReel01/"
    assert ups[1].url == "https://www.instagram.com/p/CodePost02/"
    assert ups[0].title == "リール正文" and ups[1].title == "图集正文"
    assert ups[0].media_urls == ["http://cdn/r.jpg"]
    assert all(u.published_at is None for u in ups)  # 详情未取到时不造时间
    assert all(u.source_key == "ig_anon" and u.account_name == "@miyamoto_doppo"
               for u in ups)


def test_ig_anon_story_presence_detection():
    """latest_reel_media（@nba 实测）：非零 = story 在场 → 发 content_type=story 的
    Update（external_id=时间戳，同批次去重）；0 = 无 story → 不发。"""
    from monitor.sources import ig_anon
    user, edges = ig_anon._parse_page(_IG_ANON_HTML, 10584438821)
    user["latest_reel_media"] = "1792812141"
    s = SimpleNamespace(cookies=SimpleNamespace(get=lambda *a, **k: None))
    ups = ig_anon._emit("miyamoto_doppo", 10584438821, (user, edges), s)
    presence = [u for u in ups if u.content_type == "story"]
    assert len(presence) == 1
    p = presence[0]
    assert p.external_id == "story-1792812141"
    assert p.url == "https://www.instagram.com/stories/miyamoto_doppo/"
    assert p.published_at is not None and p.published_at.year == 2026
    assert "分钟前" in p.title  # 标题带"最新一条"年龄，追加条目 = 新时间戳 = 再提醒

    user["latest_reel_media"] = "0"
    ups0 = ig_anon._emit("miyamoto_doppo", 10584438821, (user, edges), s)
    assert all(u.content_type != "story" for u in ups0)


def test_ig_anon_cadence_quiet_and_prefix():
    from monitor import config
    assert config.check_interval_ticks("ig_anon") == 2   # ≈10 分钟
    assert config.check_interval_minutes("ig_anon") == 10
    assert config.quiet_hours_jst("ig_anon") == (3, 7)   # 夜间静默与 story 同款
    assert config.cooldown_ticks("ig_anon", "boom") == 0  # 匿名源无会话，不进冷却
    assert config.notify_prefix("ig_anon", "miyamoto_doppo") == "宮本浩次"
    assert config.notify_prefix("ig_anon", "@elephantsinc_official") == "elephants"
    assert config.notify_prefix("ig_anon", "h.m.staff") == "宮本浩次"


def test_ig_anon_proxy_cache_lifecycle(tmp_path):
    """已知好代理缓存：touch 记录、连续 3 次失败剔除、写入注入的 state（持久化）。"""
    from monitor.sources import ig_anon
    state: dict = {"sources": {}}
    ig_anon.set_state(state)
    ig_anon._cache_touch("1.2.3.4:80")
    assert ig_anon._cache_sorted() == ["1.2.3.4:80"]
    for _ in range(ig_anon._CACHE_FAIL_DROP):
        ig_anon._cache_fail("1.2.3.4:80")
    assert ig_anon._cache_sorted() == []
    assert state["ig_anon_proxies"] == []  # 直接写进注入的 state → 随 monitor_state.json 持久化
    ig_anon._STATE = None  # 清理：不影响其他测试
    ig_anon._MEM_CACHE.clear()


# ---------------- 邮件主题前缀（按来源区分 人物/团体） ----------------

def test_notify_prefix_by_source_key():
    """X/YouTube/TikTok/官网/IG Post：按 source_key 直接映射前缀。"""
    from monitor import config
    cases = {
        "x": "宮本浩次",                     # 主号
        "x_paonews_info": "エレカシ",         # pao 算エレカシ
        "x_hmnews_info": "宮本浩次",          # hm 算宮本浩次
        "x_elekashi_ofcl": "エレカシ",
        "youtube_UCcUcK64JLSZAPUfG07s-Wew": "宮本浩次",  # artist 频道
        "youtube_UCT9b7yx6qEl0q994k4s6IEw": "エレカシ",  # band 频道
        "tiktok_miyamoto_hiroji_": "宮本浩次",
        "site_miyamoto": "宮本浩次",
        "site_ek": "エレカシ",
        "site_ekfc": "エレカシ",
        "site_elephantsinc": "elephants",
        "ig_post_miyamoto_doppo": "宮本浩次",
        "ig_post_h.m.staff": "宮本浩次",
        "ig_post_elephantsinc_official": "elephants",
    }
    for key, want in cases.items():
        assert config.notify_prefix(key) == want, key


def test_notify_prefix_ig_story_by_account(monkeypatch):
    """ig_story 三账号共用 key：按 account_name 区分；未登记账号回退环境变量。"""
    from monitor import config
    monkeypatch.delenv("NOTIFY_TITLE_PREFIX", raising=False)
    assert config.notify_prefix("ig_story", "miyamoto_doppo") == "宮本浩次"
    assert config.notify_prefix("ig_story", "h.m.staff") == "宮本浩次"
    assert config.notify_prefix("ig_story", "elephantsinc_official") == "elephants"
    assert config.notify_prefix("ig_story", "@h.m.staff") == "宮本浩次"  # 容错带 @
    assert config.notify_prefix("ig_story", "new_account") == "更新通知"  # 未登记 → 回退


# ---------------- ig_story 会话有效性判据 + 多 cookie 轮换（防静默失明） ----------------

class _IgStoryResp:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload
        self.text = ""

    def json(self):
        return self._payload


_IG_LIVE_ITEM = {"pk": "123", "media_type": 1, "taken_at": 1759000000,
                 "image_versions2": {"candidates": [{"url": "http://img/1.jpg"}]}}


def _ig_payload(authed=True, items=True):
    """构造 reels_media 响应体。authed=False 即匿名空响应（事故形态）。"""
    d = {"reels": {}} if not (authed and items) else {
        "reels": {"71496324324": {"items": [dict(_IG_LIVE_ITEM)]}}}
    if authed:
        d["reels_media"] = []
    d["status"] = "ok"
    return d


def _ig_check_with(monkeypatch, cookies_payload):
    """cookies_payload: {cookie串: 响应体}。经真实 check() 轮换路径。"""
    from monitor import config
    from monitor.sources import ig_story
    _no_route(monkeypatch)
    monkeypatch.setattr(config, "IG_COOKIE", "|||".join(cookies_payload))
    monkeypatch.setattr(ig_story, "_session_cookie", lambda c: SimpleNamespace(
        get=lambda *a, **k: _IgStoryResp(cookies_payload[c])))
    return ig_story.check()


def test_ig_story_anonymous_empty_response_is_failure(monkeypatch):
    """匿名空响应（无 reels_media 键）= 会话已失效 → 必须报错，不得静默返回 0 条。"""
    with pytest.raises(SourceError, match="会话失效"):
        _ig_check_with(monkeypatch, {"ck1": _ig_payload(authed=False)})


def test_ig_story_authenticated_response_passes(monkeypatch):
    """登录响应（含 reels_media 键）正常解析：空 = 0 条，有 item = 转 Update。"""
    ups = _ig_check_with(monkeypatch, {"ck1": _ig_payload()})
    assert [u.external_id for u in ups] == ["123"]
    assert ups[0].account_name == "h.m.staff"
    assert ups[0].media_urls == ["http://img/1.jpg"]

    ups_empty = _ig_check_with(monkeypatch, {"ck1": _ig_payload(items=False)})
    assert ups_empty == []


def test_ig_story_legacy_nested_data_shape_passes(monkeypatch):
    """旧形态（reels 嵌套在 data 下、reels_media 也在 data 下）同样被认作已登录。"""
    ups = _ig_check_with(monkeypatch, {"ck1": {"data": {"reels": {}, "reels_media": []},
                                               "status": "ok"}})
    assert ups == []


def test_ig_story_multi_cookie_failover(monkeypatch):
    """第一个 cookie 被拒（匿名空响应）→ 本轮立即切换下一个，节奏不断。"""
    from monitor.sources import ig_story
    ups = _ig_check_with(monkeypatch, {"dead": _ig_payload(authed=False),
                                       "live": _ig_payload()})
    assert [u.external_id for u in ups] == ["123"]
    assert ig_story._LAST_AUTH is True
    assert ig_story._LAST_COOKIE.endswith("/2")


def test_ig_story_all_cookies_dead_raises(monkeypatch):
    """全部 cookie 失效 → 明确报错（触发报警），health 标注 0/N。"""
    from monitor.sources import ig_story
    with pytest.raises(SourceError, match="会话失效"):
        _ig_check_with(monkeypatch, {"d1": _ig_payload(authed=False),
                                     "d2": _ig_payload(authed=False)})
    assert ig_story._LAST_AUTH is False
    assert ig_story._LAST_COOKIE == "0/2"


def test_ig_story_non_session_error_does_not_failover(monkeypatch):
    """网络/HTTP 类错误与 cookie 无关 → 直接上抛，不切换下一个。"""
    class Resp500:
        status_code = 500
        text = "boom"

        def json(self):
            return {}

    from monitor import config
    from monitor.sources import ig_story
    _no_route(monkeypatch)
    monkeypatch.setattr(config, "IG_COOKIE", "a|||b")
    monkeypatch.setattr(ig_story, "_session_cookie",
                        lambda c: SimpleNamespace(get=lambda *a, **k: Resp500()))
    with pytest.raises(SourceError, match="HTTP 500"):
        ig_story.check()


def test_config_ig_cookies_parsing(monkeypatch):
    """多 cookie 解析：换行 / ||| / 单个 / 空。"""
    from monitor import config
    monkeypatch.setattr(config, "IG_COOKIE", "aaa=1\nbbb=2\n\nccc=3")
    assert config.ig_cookies() == ["aaa=1", "bbb=2", "ccc=3"]
    monkeypatch.setattr(config, "IG_COOKIE", "aaa=1|||bbb=2")
    assert config.ig_cookies() == ["aaa=1", "bbb=2"]
    monkeypatch.setattr(config, "IG_COOKIE", "  aaa=1  ")
    assert config.ig_cookies() == ["aaa=1"]
    monkeypatch.setattr(config, "IG_COOKIE", "")
    assert config.ig_cookies() == []


# ---------------- 静默时段（日本时间） ----------------

def test_quiet_hours_skips_ig_story_at_jst_night(monkeypatch):
    """JST 03:00–07:00：ig_story 跳过（零请求、不推进轮次、不计成败）。"""
    import datetime as dt
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "HOUR_ALIGNED_SOURCES", set())
    ts = dt.datetime(2026, 9, 27, 18, 30, tzinfo=dt.timezone.utc).timestamp()  # JST 03:30
    assert config.in_quiet_hours_jst("ig_story", ts)
    state = _tick_state({"ig_story": 100})
    src, calls = _fake_src("ig_story")
    summary, ok, fail = m.run_once([src], state, {}, set(), tick=101, now=ts)
    assert calls["n"] == 0 and ok == 0 and fail == 0
    assert "静默" in summary[0][1]
    assert state["sources"]["ig_story"]["last_checked_tick"] == 100  # 轮次未推进


def test_quiet_hours_outside_runs_normally(monkeypatch):
    """JST 白天：静默时段外照常按轮次节奏检查。"""
    import datetime as dt
    from monitor import main as m
    _no_save(monkeypatch)
    ts = dt.datetime(2026, 9, 27, 23, 30, tzinfo=dt.timezone.utc).timestamp()  # JST 08:30
    state = _tick_state({"ig_story": 99})
    src, calls = _fake_src("ig_story")
    summary, ok, _ = m.run_once([src], state, {}, set(), tick=101, now=ts)
    assert calls["n"] == 1 and ok == 1
    assert "静默" not in summary[0][1]


def test_quiet_hours_other_sources_unaffected(monkeypatch):
    """静默时段只影响配置了的源：x 等其他源在同一时刻照查。"""
    import datetime as dt
    from monitor import main as m
    _no_save(monkeypatch)
    ts = dt.datetime(2026, 9, 27, 18, 30, tzinfo=dt.timezone.utc).timestamp()  # JST 03:30
    state = _tick_state({"x": 100})
    sx, cx = _fake_src("x")
    m.run_once([sx], state, {}, set(), tick=101, now=ts)
    assert cx["n"] == 1


def test_ig_story_html_wall_counts_as_session_dead_and_rotates(monkeypatch):
    """2026-10 IG 形态：无效会话打 reels_media 返回 HTML（非 JSON）→ 判会话失效
    并立即换下一个 cookie（旧代码这里直接 JSONDecodeError 上抛、不换手）。"""
    _no_route(monkeypatch)
    from monitor import config
    from monitor.sources import ig_story

    class RespHTML:
        status_code = 200
        text = "<!DOCTYPE html><html>login wall</html>"

        def json(self):
            raise ValueError("Expecting value: line 1 column 1 (char 0)")

    class RespAuthed:
        status_code = 200
        text = ""

        def json(self):
            return _ig_payload()

    by_uid = {"111": RespHTML, "222": RespAuthed}

    def fake_session(cookie):
        uid = ig_story._ds_user_id(cookie)
        cls = by_uid[uid]
        return SimpleNamespace(get=lambda *a, **k: cls())

    monkeypatch.setattr(
        config, "IG_COOKIE", "ds_user_id=111; sessionid=a|||ds_user_id=222; sessionid=b")
    monkeypatch.setattr(ig_story, "_make_session", fake_session)
    monkeypatch.setattr(ig_story, "time",
                        SimpleNamespace(time=lambda: 1757800800.0))  # 钉住起点：111 先试
    ups = ig_story.check()
    assert [u.external_id for u in ups] == ["123"]
    serving, dead = ig_story.cookie_status()
    assert "uid222" in serving
    assert len(dead) == 1 and "HTML" in dead[0][1]


def test_ig_story_route_session_receives_cookie(monkeypatch):
    """住宅出口可用时：cookie 挂到出口 Session（复用连接），直连构建器不被调用。"""
    _no_route(monkeypatch)
    from monitor.sources import ig_story
    jar: dict = {}

    class FakeCookies:
        def set(self, k, v, domain=None):
            jar[k] = v

        def get(self, k):
            return jar.get(k)

    route = SimpleNamespace(cookies=FakeCookies(), headers={})
    monkeypatch.setattr(ig_story, "_route_for",
                        lambda uid: (route, "住宅出口 1.2.3.4:8080（粘滞）"))

    def boom(cookie):
        raise AssertionError("出口可用时不应走直连构建器")

    monkeypatch.setattr(ig_story, "_session_cookie", boom)
    s = ig_story._make_session("ds_user_id=111; sessionid=abc")
    assert s is route
    assert jar == {"ds_user_id": "111", "sessionid": "abc"}


def test_ig_story_route_sticky_binding(monkeypatch):
    """同一 cookie 跨轮粘住同一出口（绑定持久化到 state）；出口死亡才解绑换新。"""
    from monitor import config
    from monitor.sources import ig_anon, ig_story
    state: dict = {"sources": {}}
    ig_story.set_state(state)
    monkeypatch.setattr(ig_story, "_ROUTES", {})
    monkeypatch.setattr(config, "IG_ACCOUNTS", [("a", 10584438821)])

    def fake_validate(proxy, uid):
        assert uid == 10584438821
        return proxy, SimpleNamespace(name=f"s-{proxy}"), ("u", [])

    monkeypatch.setattr(ig_anon, "_validate_proxy", fake_validate)
    acquires = {"n": 0}

    def fake_acquire():
        acquires["n"] += 1
        return "9.9.9.9:80", SimpleNamespace(name="s-new"), ("u", [])

    monkeypatch.setattr(ig_anon, "_acquire", fake_acquire)

    s1, label1 = ig_story._route_for("111")
    assert s1.name == "s-new" and "9.9.9.9:80" in label1
    assert state["ig_story_routes"]["111"]["proxy"] == "9.9.9.9:80"

    ig_story._ROUTES.clear()
    s2, _ = ig_story._route_for("111")
    assert s2.name == "s-9.9.9.9:80" and acquires["n"] == 1  # 绑定验证走 fake_validate

    def dead_validate(proxy, uid):
        return proxy, None, None

    monkeypatch.setattr(ig_anon, "_validate_proxy", dead_validate)
    ig_story._ROUTES.clear()  # 模拟下一轮（新进程）
    s3, _ = ig_story._route_for("111")
    assert s3.name == "s-new" and acquires["n"] == 2  # 死亡解绑 → 再 acquire 一次
    ig_story._STATE = None  # 清理
    ig_story._MEM_BINDINGS.clear()
    ig_story._ROUTES.clear()


def test_ig_story_health_note_reflects_session(monkeypatch):
    """health_note 展示最近一次 check 的会话判定：已登录✓ / 未登录⚠。"""
    from monitor.sources import ig_story
    _ig_check_with(monkeypatch, {"ck1": _ig_payload(items=False)})
    assert "已登录✓" in ig_story.health_note()
    with pytest.raises(SourceError, match="会话失效"):
        _ig_check_with(monkeypatch, {"ck1": _ig_payload(authed=False)})
    assert "未登录" in ig_story.health_note()


def test_health_check_line_shows_session_status(monkeypatch):
    """test-email 健康检查：ig_story 正常行附会话状态，失效行直接可见。"""
    from monitor import main as m
    from monitor.sources import ig_story
    sent: dict = {}
    monkeypatch.setattr(m.email, "send_test", lambda lines: sent.update(lines=lines) or True)
    src = ig_story.source()

    _ig_check_with(monkeypatch, {"ck1": _ig_payload(items=False)})
    m.health_check([src])
    assert any("ig_story" in l and "会话有效" in l for l in sent["lines"])

    monkeypatch.setattr(ig_story, "_session_cookie", lambda c: SimpleNamespace(
        get=lambda *a, **k: _IgStoryResp(_ig_payload(authed=False))))
    m.health_check([src])
    assert any("ig_story" in l and "会话失效" in l for l in sent["lines"])


def test_notify_prefix_fallback_env(monkeypatch):
    """未登记的源：回退 NOTIFY_TITLE_PREFIX 环境变量；未设置时用默认值。"""
    from monitor import config
    monkeypatch.delenv("NOTIFY_TITLE_PREFIX", raising=False)
    assert config.notify_prefix("unknown_source") == "更新通知"
    monkeypatch.setenv("NOTIFY_TITLE_PREFIX", "宮本浩次")
    assert config.notify_prefix("unknown_source") == "宮本浩次"


def _mk_subject_update(key, name, title="新推文", ctype="tweet", platform="x"):
    from datetime import datetime, timezone
    return Update(source_key=key, platform=platform, account_name=name,
                  content_type=ctype, external_id="1", title=title,
                  detected_at=datetime(2026, 10, 24, 8, 5, tzinfo=timezone.utc))


def test_email_subject_uses_per_source_prefix():
    """主题统一格式：【人物前缀｜平台类型】账号：单行预览（MM-DD HH:MM UTC）。"""
    from monitor.notification import email
    assert email._render(_mk_subject_update("x", "@miyamoto_hiroji"))[0] ==         "【宮本浩次｜X】@miyamoto_hiroji：新推文（10-24 08:05 UTC）"
    assert email._render(_mk_subject_update("x_paonews_info", "@paonews_info"))[0] ==         "【エレカシ｜X】@paonews_info：新推文（10-24 08:05 UTC）"
    assert email._render(_mk_subject_update("x_elekashi_ofcl", "@elekashi_ofcl"))[0] ==         "【エレカシ｜X】@elekashi_ofcl：新推文（10-24 08:05 UTC）"
    assert email._render(_mk_subject_update("x_hmnews_info", "@hmnews_info"))[0] ==         "【宮本浩次｜X】@hmnews_info：新推文（10-24 08:05 UTC）"

    story = _mk_subject_update("ig_story", "elephantsinc_official",
                               title=None, ctype="story", platform="instagram")
    assert email._render(story)[0] ==         "【elephants｜Instagram Story】elephantsinc_official：发布了新 Story（10-24 08:05 UTC）"


def test_email_subject_single_line_ellipsis_and_no_title():
    """caption 换行压平成单行；超长截断加省略号；无 title 回退 text。"""
    from monitor.notification import email
    u = _mk_subject_update("ig_anon", "@miyamoto_doppo",
                           title="第一行" + chr(10) + "第二行" + chr(9) + "x" * 50,
                           ctype="post", platform="instagram")
    subj = email._render(u)[0]
    assert chr(10) not in subj and chr(9) not in subj
    assert "第一行 第二行" in subj and subj.endswith("…（10-24 08:05 UTC）")

    u2 = _mk_subject_update("ig_anon", "@miyamoto_doppo", title=None,
                            ctype="post", platform="instagram")
    u2.text = "正文预览"
    assert email._render(u2)[0].endswith("@miyamoto_doppo：正文预览（10-24 08:05 UTC）")


# ---------------- ekdb 分发推送（unpushed 队列 + 幂等重推 + 源目录同步） ----------------

def test_unpushed_queue_roundtrip(tmp_path):
    state = _state(tmp_path)
    assert st.get_unpushed(state, "t") == []
    st.set_unpushed(state, "t", [_u("1"), _u("2")])
    assert [u.external_id for u in st.get_unpushed(state, "t")] == ["1", "2"]
    st.clear_unpushed(state, "t")
    assert st.get_unpushed(state, "t") == []


def test_unpushed_preserves_datetime_fields(tmp_path):
    from datetime import datetime, timezone
    state = _state(tmp_path)
    u = _u("1")
    u.published_at = datetime(2026, 9, 28, 5, 0, tzinfo=timezone.utc)
    st.set_unpushed(state, "t", [u])
    got = st.get_unpushed(state, "t")[0]
    assert got.published_at == u.published_at


def test_unpushed_cap(tmp_path):
    state = _state(tmp_path)
    st.set_unpushed(state, "t", [_u(str(i)) for i in range(100)])
    assert len(st.get_unpushed(state, "t")) == st.UNPUSHED_CAP


def test_run_once_pushes_new_and_retries_on_failure(monkeypatch):
    """新动态即推；失败进 unpushed 队列，下轮连同新动态一起重推（至少一次）。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "EKDB_DISPATCH_URL", "https://ekdb.example")
    monkeypatch.setattr(config, "EKDB_MONITOR_TOKEN", "tok")
    pushes: list = []
    flag = {"ok": True}

    def fake_push(updates, catalog=None, sources_only=False):
        pushes.append([u.external_id for u in updates])
        return flag["ok"], "ok"

    monkeypatch.setattr(m.ekdb_push, "push", fake_push)
    state = _tick_state({"x": 100})
    state["sources"]["x"]["baselined"] = True  # 跳过 baseline 轮，直接进入通知

    src, _ = _fake_src("x", updates=[_u("a1")])
    m.run_once([src], state, {}, set(), tick=101)
    assert pushes == [["a1"]]
    assert st.get_unpushed(state, "x") == []

    flag["ok"] = False
    src, _ = _fake_src("x", updates=[_u("a2")])
    m.run_once([src], state, {}, set(), tick=102)
    assert pushes[-1] == ["a2"]
    assert [u.external_id for u in st.get_unpushed(state, "x")] == ["a2"]

    src, _ = _fake_src("x", updates=[_u("a3")])
    m.run_once([src], state, {}, set(), tick=103)
    assert pushes[-1] == ["a3", "a2"]  # 遗留 + 新动态一起重推


def test_run_once_skips_push_when_not_configured(monkeypatch):
    """未配置 EKDB_DISPATCH_URL：不产生任何推送请求（行为与改动前一致）。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "EKDB_DISPATCH_URL", "")
    monkeypatch.setattr(config, "EKDB_MONITOR_TOKEN", "")
    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        return True, ""

    monkeypatch.setattr(m.ekdb_push, "push", boom)
    state = _tick_state({"x": 100})
    state["sources"]["x"]["baselined"] = True
    src, _ = _fake_src("x", updates=[_u("a1")])
    m.run_once([src], state, {}, set(), tick=101)
    assert called["n"] == 0


def test_catalog_synced_only_on_hash_change(monkeypatch):
    """目录哈希未变 → 不单独推目录；变化后下一轮只推一次目录。"""
    from monitor import config, main as m
    _no_save(monkeypatch)
    monkeypatch.setattr(config, "EKDB_DISPATCH_URL", "https://ekdb.example")
    monkeypatch.setattr(config, "EKDB_MONITOR_TOKEN", "tok")
    calls: list = []

    def fake_push(updates, catalog=None, sources_only=False):
        calls.append(("sources_only" if sources_only else "updates",
                      [u.external_id for u in updates]))
        return True, "ok"

    monkeypatch.setattr(m.ekdb_push, "push", fake_push)
    state = _tick_state({"x": 100})
    state["sources"]["x"]["baselined"] = True

    src, _ = _fake_src("x", updates=[])  # 无新动态 → 只做目录比对，首次哈希为空 → 推一次
    m.run_once([src], state, {}, set(), tick=101)
    assert calls == [("sources_only", [])]
    m.run_once([src], state, {}, set(), tick=102)  # 哈希已记录 → 不再推
    assert calls == [("sources_only", [])]


def test_sources_catalog_covers_all_sources():
    """目录覆盖全部源：key 与 account_name 必须与各源 check() 产出的 Update 一致。"""
    from monitor import config
    from monitor.notification import ekdb_push
    cat = {c["source_key"] + "|" + c["account_name"]
           for c in ekdb_push.sources_catalog()}
    for name, _uid in config.IG_ACCOUNTS:
        assert f"ig_anon|{name}" in cat  # 免账号通道（2026-10 起，替代 ig_post/ig_story）
    assert "x|@miyamoto_hiroji" in cat
    assert "x_paonews_info|@paonews_info" in cat
    assert "x_elekashi_ofcl|@elekashi_ofcl" in cat
    assert "youtube_UCcUcK64JLSZAPUfG07s-Wew|artist" in cat
    assert "youtube_UCT9b7yx6qEl0q994k4s6IEw|band" in cat
    assert "tiktok_miyamoto_hiroji_|@miyamoto_hiroji_" in cat
    assert "site_miyamoto|artist site" in cat
    assert "site_ekfc|band fc" in cat
    assert "site_elephantsinc|mgmt site" in cat


def test_catalog_hash_is_stable_and_sensitive():
    from monitor.notification import ekdb_push
    cat = ekdb_push.sources_catalog()
    h = ekdb_push.catalog_hash(cat)
    assert h == ekdb_push.catalog_hash(cat)
    changed = [dict(cat[0], label="changed")] + cat[1:]
    assert ekdb_push.catalog_hash(changed) != h


def test_push_disabled_returns_ok_without_request(monkeypatch):
    """未配置时 push() 直接返回成功且不发请求（调用方可无条件调用）。"""
    from monitor import config
    from monitor.notification import ekdb_push
    monkeypatch.setattr(config, "EKDB_DISPATCH_URL", "")

    def boom(*a, **k):
        raise AssertionError("未配置时不应发请求")

    monkeypatch.setattr(ekdb_push.requests, "post", boom)
    ok, _ = ekdb_push.push([_u("1")], sources_only=True)
    assert ok is True
