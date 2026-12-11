"""统一监测编排：每个来源独立 try/except，一个来源失败不影响其他来源。

用法：
  python -m monitor.main            # 单轮检查（cron 每次调用一轮）
  python -m monitor.main --loop 5   # 本地连续模式：每 5 分钟一轮
"""
import sys
import time
from datetime import datetime, timezone

from monitor import config
from monitor.models import CheckpointError
from monitor.notification import ekdb_push, email
from monitor.storage import state as st


def _now_ts() -> float:
    return datetime.now(timezone.utc).timestamp()


def build_sources() -> list:
    from monitor.sources import ig_anon, tiktok, websites, x_twitter, youtube
    return [
        # ig_story（cookie 通道）2026-10-24 停用：story 在场检测由 ig_anon 的
        # latest_reel_media 零账号层覆盖（10 分钟），媒体内容用户手动查看。
        # 恢复 = 加回 ig_story.source() + 更新 IG_COOKIE secret。
        ig_anon.source(),  # 免账号 post/reel + story 在场检测（替代 ig_post/ig_story）
        *[x_twitter.source(user) for user in config.X_USERS],  # 主号在前，每轮查
        *[youtube.source(name, cid) for name, cid in config.YOUTUBE_CHANNELS],
        *[tiktok.source(handle, sec) for handle, sec in config.TIKTOK_ACCOUNTS],
        *[websites.source(*site) for site in websites.SITES],
    ]


def _stale_burst(key: str, updates: list, now_ts: float) -> list:
    """批量过期内容（拦截对象）：单轮新内容达到 config.BURST_MIN 条时，才把其中
    发布时间早于 BURST_STALE_HOURS 小时的挑出来。平时每轮 0–2 条 → 直接返回
    []，不做任何时间比较；只读内存里已有的发布时间，零网络请求。"""
    if len(updates) < config.BURST_MIN or not config.burst_guard_enabled(key):
        return []
    cutoff = now_ts - config.BURST_STALE_HOURS * 3600
    return [u for u in updates
            if u.published_at is not None and u.published_at.timestamp() < cutoff]


def _stale_burst_alert(key: str, stale: list) -> None:
    """一封异常邮件替代 N 封逐条通知：说明拦截原因，并列出全部条目供人工核对。"""
    ts = sorted(u.published_at for u in stale)
    account = stale[0].account_name
    lines = [f"- {u.published_at:%m-%d %H:%M} UTC  {(u.title or u.text or '')[:60]}  {u.url or ''}"
             for u in stale]
    body = (f"源 {key}（{account}）本轮一次性出现 {len(stale)} 条“新”内容，但它们的发布时间"
            f"都在 {ts[0]:%Y-%m-%d %H:%M} — {ts[-1]:%Y-%m-%d %H:%M} UTC，全部早于 "
            f"{config.BURST_STALE_HOURS} 小时前。\n"
            f"这更像是数据源/镜像站返回了历史内容，而不是真的新动态。\n\n"
            f"已拦截：这些条目只登记、不逐条通知，之后也不会再重复提醒。\n"
            f"如需核对，以下是全部条目：\n" + "\n".join(lines[:30])
            + (f"\n…另有 {len(lines) - 30} 条未列出" if len(lines) > 30 else ""))
    email.send_alert(f"【监测报警】{key} 单轮出现 {len(stale)} 条过期内容，已拦截", body)


def run_once(sources: list, state: dict, counters: dict, disabled: set,
             now: float | None = None, tick: int | None = None) -> tuple[list[tuple[str, str]], int, int]:
    """返回 (摘要, 成功源数, 失败源数)。全部失败时 main 以非零退出，让 CI 可见。

    频率控制（按轮次，不受 Actions 调度延迟漂移影响）：每轮 Action = 1 tick，
    5 分钟源每轮查，10 分钟源每 2 轮查，15 分钟源每 3 轮查，30 分钟源每 6 轮查。
    未到轮次直接跳过（不发 HTTP 请求、不更新 last_checked_tick、不计入成功/失败/连续失败）。
    连续失败计数持久化在 state[fail_streak]，跨进程累计，成功清零。
    失败冷却：仅 config.COOLDOWN_SOURCES 内的源（当前 = ig_post）失败后本源跳过
    N 轮（限流类失败更久），期间不发请求、不计成功/失败、其他源完全不受影响；
    检查恢复成功后自动解除冷却并重新武装报警（与 ig_story 的 checkpoint 同构）。
    批量过期内容拦截：X 源单轮新增 ≥ config.BURST_MIN 条且发布时间很旧 → 不逐条
    通知、不推 ekdb，只发一封异常邮件（_stale_burst；平时零触发、零请求）。
    counters 参数保留兼容（本地调试可读），实际以 state 为准。
    """
    summary: list[tuple[str, str]] = []
    ok = 0
    fail = 0
    now_ts = _now_ts() if now is None else now
    cur_tick = st.get_tick(state) if tick is None else tick
    hour_first = st.is_new_hour(state, now_ts)  # 自然小时第一次 tick → 全源 sweep
    if hour_first:
        st.set_sweep_hour(state, now_ts)  # 请求前记录（与 tick 门控同一取舍）
        st.save_state(config.STATE_FILE, state)
    for src in sources:
        if src.key in disabled:  # checkpoint 后本轮剩余时间不再请求
            summary.append((src.key, "已停用（等待 checkpoint 处理）"))
            fail += 1
            continue
        cd_left = st.cooldown_remaining_ticks(state, src.key, cur_tick)
        if cd_left:  # 失败冷却中：本源零请求（整点 sweep 也不破例），其他源照常
            summary.append((src.key, f"冷却中（跳过 {cd_left} 轮，避免限流封禁）"))
            continue
        if config.in_quiet_hours_jst(src.key, now_ts):
            # 静默时段（日本时间）：零请求、不推进轮次，时段结束自动恢复
            # （优先级高于整点 sweep：夜间 sweep 也不破例）
            q = config.quiet_hours_jst(src.key)
            summary.append((src.key, f"跳过（日本时间 {q[0]:02d}:00–{q[1]:02d}:00 静默时段）"))
            continue
        interval_ticks = config.check_interval_ticks(src.key)
        interval_min = config.check_interval_minutes(src.key)
        if config.is_hour_aligned(src.key):
            # 整点对齐源：只在每自然小时的 sweep tick 执行（≈HH:00，自然顺延不刻意延后）
            if not hour_first:
                summary.append((src.key, "跳过（等待下一个整点 sweep）"))
                continue
        elif not (hour_first or st.is_due_tick(state, src.key, interval_ticks, cur_tick)):
            # 非整点对齐源：正常按轮次节奏；但 sweep tick 强制全量访问一次
            summary.append((src.key, f"跳过（未到轮次，间隔 {interval_min} 分钟/每 {interval_ticks} 轮）"))
            continue
        # 只有实际发起 HTTP 请求后才更新门控标记（含失败轮次，
        # 否则失败源会每轮重试，突破频率限制）。
        st.set_last_checked_tick(state, src.key, cur_tick)
        st.set_last_checked_at(state, src.key, now_ts)
        st.save_state(config.STATE_FILE, state)
        set_state = getattr(src, "set_state", None)
        if callable(set_state):  # 源可持有 state 引用做自己的持久化（如 ig_anon 的代理缓存）
            set_state(state)
        try:
            updates = src.check()
        except CheckpointError as e:
            disabled.add(src.key)
            if not st.get_alert_flag(state, src.key, "checkpoint"):
                st.set_alert_flag(state, src.key, "checkpoint")
                st.save_state(config.STATE_FILE, state)
                email.send_alert(f"【监测报警】{src.key} 账号需 checkpoint 验证",
                                 f"{e}\n恢复方法见仓库 README；本事件只报一次，"
                                 f"源恢复成功后自动重新武装。")
            summary.append((src.key, f"⛔ {e}"))
            fail += 1
            continue
        except Exception as e:
            n = st.get_fail_streak(state, src.key) + 1  # 跨轮持久化累计
            st.set_fail_streak(state, src.key, n)
            err = f"{type(e).__name__}: {e}"
            cool = config.cooldown_ticks(src.key, err)  # 未启用冷却的源恒为 0
            limited = cool > 0 and config.is_rate_limited(err)
            tag = ""
            if cool:  # 冷却 = 本源后续 N 轮不发请求（仅本源，其他源不受影响）
                st.set_cooldown_until_tick(state, src.key, cur_tick + cool)
                tag = f"（{'限流' if limited else '失败'}，本源冷却 {cool} 轮）"
            st.save_state(config.STATE_FILE, state)
            counters[src.key] = n
            note = f"失败 x{n}{tag}: {err}"[:160]
            if n == config.ALERT_THRESHOLD:  # 恰好跨过阈值时报警一次
                email.send_alert(f"【监测报警】{src.key} 连续 {n} 次检查失败", err)
            if limited and not st.get_alert_flag(state, src.key, "ratelimit"):
                # 限流事件按事件去重报警（与 ig_story checkpoint 同构），恢复后重新武装
                st.set_alert_flag(state, src.key, "ratelimit")
                st.save_state(config.STATE_FILE, state)
                email.send_alert(
                    f"【监测报警】{src.key} 触发平台限流，已冷却 {cool} 轮",
                    f"{err}\n\n本源已自动跳过后续 {cool} 轮"
                    f"（≈{cool * config.check_interval_minutes(src.key)} 分钟）："
                    f"冷却期间不发任何请求，以免加重账号标记；"
                    f"检查恢复成功后自动解除冷却，其余数据源照常运行。")
            summary.append((src.key, note))
            fail += 1
            continue

        ok += 1
        st.set_fail_streak(state, src.key, 0)  # 成功清零
        st.clear_cooldown(state, src.key)  # 恢复成功 → 解除冷却
        st.clear_alert_flag(state, src.key, "checkpoint")  # 恢复后重新武装报警
        st.clear_alert_flag(state, src.key, "ratelimit")  # 限流报警同样重新武装
        counters[src.key] = 0
        # ---- ig_story 单号失效提醒：轮换顶上 ≠ 没事，挂了的号立刻报一次 ----
        # 全部失效走上面的失败路径（汇总错误已逐号列明），这里只兜"部分失效、
        # 轮换成功"的静默情况：按 (源, cookie 标识) 事件去重，只报一次；
        # 失效号恢复服务（清 flag）后再次失效可再报。
        dead_note = ""
        report = getattr(src, "cookie_status", None)
        if callable(report):
            serving, dead = report()
            st.clear_alert_flag(state, src.key, f"cookie:{serving}")  # 恢复 → 重新武装
            for ctag, reason in dead:
                if not st.get_alert_flag(state, src.key, f"cookie:{ctag}"):
                    st.set_alert_flag(state, src.key, f"cookie:{ctag}")
                    email.send_alert(
                        f"【监测报警】{src.key} 监控号 {ctag} 会话失效（其余号已接管）",
                        f"{reason}\n\n本轮已由其余 cookie 自动接管，监测未中断；"
                        f"请重新导出该号 Cookie 并更新 IG_COOKIE。"
                        f"本事件只报一次，该号恢复服务后自动重新武装。")
            if dead:
                dead_note = f" [⚠ 失效已接管: {'、'.join(t for t, _ in dead)}]"
        notify_list, baseline = st.diff_new(state, src.key, updates)
        st.save_state(config.STATE_FILE, state)
        # ---- 批量过期内容拦截：数据源一次吐出一批"没见过但很旧"的条目（镜像站
        # 返回历史内容的典型症状）→ 不逐条通知、不推 ekdb，只发一封异常邮件。
        # seen 已由 diff_new 登记，下轮不会再来；时间较新/未知的条目照常通知。
        stale = _stale_burst(src.key, notify_list, now_ts)
        n_new = len(notify_list)
        if stale:
            skip = {id(u) for u in stale}
            notify_list = [u for u in notify_list if id(u) not in skip]
            _stale_burst_alert(src.key, stale)
        delivered: list = []
        for u in notify_list:
            if email.send_update(u):
                delivered.append(u)
        if delivered:
            st.mark_notified(state, src.key, delivered)
            st.save_state(config.STATE_FILE, state)
        # ---- ekdb 分发（可选）：新动态 + 失败遗留一并重推，至少一次投递 ----
        # ekdb 端按 (source_key, external_id) 幂等去重，重推安全；推送失败把
        # 待推列表留在 state 的 unpushed 队列下轮重试。你的邮件路径不受影响。
        push_note = ""
        if ekdb_push.configured():
            catalog = ekdb_push.sources_catalog()
            cat_hash = ekdb_push.catalog_hash(catalog)
            pending_push = list(notify_list) + st.get_unpushed(state, src.key)
            if pending_push:
                ok_push, msg = ekdb_push.push(pending_push, catalog)
                if ok_push:
                    st.clear_unpushed(state, src.key)
                    st.set_catalog_hash(state, cat_hash)
                    push_note = f" [ekdb: {msg}]"
                else:
                    st.set_unpushed(state, src.key, pending_push)
                    push_note = f" [ekdb 推送失败，下轮重推: {msg}]"
            elif st.get_catalog_hash(state) != cat_hash:
                # 无新动态但源目录变了（加/减账号）：同步一次目录
                ok_cat, msg = ekdb_push.push([], catalog, sources_only=True)
                if ok_cat:
                    st.set_catalog_hash(state, cat_hash)
                    push_note = " [ekdb 源目录已同步]"
                else:
                    push_note = f" [ekdb 目录同步失败: {msg}]"
        tag = " [baseline 建立，历史不通知]" if baseline else ""
        guard_note = f"（其中 {len(stale)} 条过期内容已拦截，仅发一封异常邮件）" if stale else ""
        summary.append((src.key, f"在场 {len(updates)} / 新 {n_new}{guard_note}{tag}{push_note}{dead_note}"))
    return summary, ok, fail


def health_check(sources: list) -> int:
    """健康检查：逐源探测（不写状态、不发通知）+ 发送测试邮件验证通路。

    源若提供 health_note()（如 ig_story 的会话状态），追加在正常行后面，
    让"看起来正常"和"真的看得见"可区分（2026-09 静默失明事故的教训）。
    """
    lines: list[str] = []
    ok = 0
    state = st.load_state(config.STATE_FILE)  # 只读：让源能做"当前时间线"等自检，不保存
    for src in sources:
        set_state = getattr(src, "set_state", None)
        if callable(set_state):
            set_state(state)
        try:
            updates = src.check()
        except Exception as e:
            lines.append(f"{src.key:<22} 异常: {type(e).__name__}: {e}"[:600])
            continue
        note = getattr(src, "health_note", None)
        suffix = f" {note()}" if callable(note) else ""
        lines.append(f"{src.key:<22} 正常，在场 {len(updates)} 条{suffix}")
        ok += 1
    sent = email.send_test(lines)
    print(f"数据源健康: {ok}/{len(sources)} 正常")
    print("测试邮件:", "已发送（查收邮箱/微信）" if sent else "发送失败")
    return 0 if sent else 1


def main() -> None:
    if "--test-email" in sys.argv:
        sys.exit(health_check(build_sources()))

    loop_minutes = 0
    if "--loop" in sys.argv:
        i = sys.argv.index("--loop")
        loop_minutes = int(sys.argv[i + 1]) if len(sys.argv) > i + 1 else 5

    sources = build_sources()
    state = st.load_state(config.STATE_FILE)
    counters: dict = {k: st.get_fail_streak(state, k) for k in
                      [s.key for s in sources]}  # 从持久化恢复（跨轮累计）
    disabled: set = set()
    print(f"监测源: {[s.key for s in sources]}")
    while True:
        tick = st.advance_tick(state)  # 每轮 +1；CI 回写 state 后下一轮继续累加
        st.save_state(config.STATE_FILE, state)
        print(f"===== 检查 {datetime.now():%Y-%m-%d %H:%M:%S}（第 {tick} 轮） =====")
        summary, ok, fail = run_once(sources, state, counters, disabled, tick=tick)
        for key, msg in summary:
            print(f"  {key:<22} {msg}")
        print(f"  >> 成功 {ok} / 失败 {fail}")
        if ok == 0 and (fail or disabled):
            sys.exit(1)  # 全部来源失败：让 CI 标红可见
        if not loop_minutes:
            break
        time.sleep(loop_minutes * 60)


if __name__ == "__main__":
    main()
