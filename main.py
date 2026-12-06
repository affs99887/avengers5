#!/usr/bin/env python3
from __future__ import annotations

import argparse
import random
import sys
import time
from pathlib import Path
from typing import Any

from src.config import AppConfig, TargetConfig, load_config
from src.maoyan import MaoyanBlockedError, MaoyanClient, MaoyanFetchError
from src.monitor import (
    build_error_alert_notification,
    build_new_sessions_notification,
    build_test_notification,
    evaluate_target,
    load_state,
    record_seen_sessions,
    save_state,
)
from src.notifiers import BaseNotifier, build_notifiers_from_env, dispatch_notifications


def _apply_overrides(
    targets: list[TargetConfig],
    cinema_id: int | None,
    movie_id: int | None,
) -> list[TargetConfig]:
    if cinema_id is None and movie_id is None:
        return targets
    updated: list[TargetConfig] = []
    for idx, t in enumerate(targets):
        if idx == 0:
            new_cid = cinema_id if cinema_id is not None else t.cinema_id
            new_mid = movie_id if movie_id is not None else t.movie_id
            updated.append(
                TargetConfig(
                    id=t.id,
                    enabled=True,
                    title_prefix=t.title_prefix if cinema_id is None else f"影院#{new_cid}《{t.movie_name}》排片监控",
                    city_id=t.city_id,
                    cinema_id=new_cid,
                    cinema_name=t.cinema_name if cinema_id is None else f"影院#{new_cid}",
                    movie_id=new_mid,
                    movie_name=t.movie_name,
                    keywords=t.keywords,
                    hall_keywords=t.hall_keywords,
                    date_filter=t.date_filter,
                    time_start=t.time_start,
                    time_end=t.time_end,
                    preferred_slots=t.preferred_slots,
                    only_notify_preferred=t.only_notify_preferred,
                    purchase_url=(
                        f"https://m.maoyan.com/shows/{new_cid}?movieId={new_mid}"
                        if (cinema_id is not None or movie_id is not None) and new_mid
                        else (f"https://m.maoyan.com/shows/{new_cid}" if cinema_id is not None else t.purchase_url)
                    ),
                )
            )
        else:
            updated.append(t)
    return updated


def _print_delivery_results(results: list[Any]) -> bool:
    all_ok = True
    for r in results:
        icon = "✅" if r.success else "❌"
        print(f"  {icon} [{r.channel}] {r.detail}")
        if not r.success:
            all_ok = False
    return all_ok


def _run_once(
    config: AppConfig,
    targets: list[TargetConfig],
    state: dict[str, Any],
    state_path: Path,
    notifiers: list[BaseNotifier],
    client: MaoyanClient,
    dry_run: bool,
    alert_threshold: int,
) -> tuple[bool, bool, bool]:
    """Run one polling pass across all enabled targets.

    Returns (had_fatal_error, notified_new_sessions, hit_blocked_error).
    """
    now_str = config.now_str()
    state_changed = False
    had_fatal_error = False
    notified_new_sessions = False
    hit_blocked_error = False

    for target in targets:
        print(
            f"[{now_str}] 检查目标: {target.id} | cinemaId={target.cinema_id} | "
            f"movie={target.movie_name} (movieId={target.movie_id})",
            flush=True,
        )
        try:
            snapshot = client.fetch_cinema_snapshot(target.cinema_id, target.movie_id)
        except (MaoyanBlockedError, MaoyanFetchError) as exc:
            print(f"  ❌ 获取排片失败: {exc}", flush=True)
            had_fatal_error = True
            if isinstance(exc, MaoyanBlockedError):
                hit_blocked_error = True
            err_entry = state.setdefault("errors", {}).setdefault(target.id, {"count": 0, "alerted": False})
            err_entry["count"] = int(err_entry.get("count", 0)) + 1
            if not dry_run:
                state_changed = True
                if err_entry["count"] >= alert_threshold and not err_entry.get("alerted", False) and notifiers:
                    payload = build_error_alert_notification(config, target, str(exc), err_entry["count"])
                    print(f"  📣 连续失败达到 {err_entry['count']} 次，发送异常告警...", flush=True)
                    results = dispatch_notifications(notifiers, payload)
                    if any(r.success for r in results):
                        err_entry["alerted"] = True
                    _print_delivery_results(results)
            continue

        # Clear consecutive error counter if it had previous errors
        if target.id in state.get("errors", {}):
            state["errors"].pop(target.id, None)
            if not dry_run:
                state_changed = True

        result = evaluate_target(target, snapshot, state)
        print(
            f"  影院: {result.cinema_name} | 线上总影片数: {result.total_movies_in_cinema} | "
            f"目标影片总场次: {result.total_unfiltered_sessions} | "
            f"新增场次: {len(result.new_sessions)}（其中重点时段: {len(result.new_preferred_sessions)}）",
            flush=True,
        )

        if not result.new_sessions:
            if result.total_unfiltered_sessions == 0:
                print(f"  ⏳ 暂未检测到《{target.movie_name}》预售/排片。", flush=True)
            elif not result.all_matching_sessions:
                print(
                    f"  ⏳ 影院已有 {result.total_unfiltered_sessions} 场《{target.movie_name}》，"
                    f"但暂未包含符合筛选条件的场次。",
                    flush=True,
                )
            else:
                print("  ✅ 符合条件的场次均已通知过，本次无新增场次。", flush=True)
            continue

        payload = build_new_sessions_notification(result, now_str)
        print("\n--- 待发送通知预览 ---")
        print(payload.title)
        print(payload.plain_text)
        print("----------------------\n", flush=True)

        if dry_run:
            print("  🧪 Dry-run 模式：跳过推送与状态写入。", flush=True)
            continue

        if not notifiers:
            print("  ⚠️ 未配置任何推送渠道，不写入已通知状态（配好推送后下次仍会触发通知）。", flush=True)
            continue

        results = dispatch_notifications(notifiers, payload)
        _print_delivery_results(results)
        if any(r.success for r in results):
            if record_seen_sessions(state, result, now_str):
                state_changed = True
                notified_new_sessions = True
                print(f"  💾 已记录 {len(result.new_sessions)} 条新场次，避免重复推送。", flush=True)
        else:
            had_fatal_error = True
            print("  ❌ 所有推送渠道均发送失败，保留未通知状态以便下次重试。", flush=True)

    if state_changed and not dry_run:
        save_state(state_path, state)
        print(f"已更新状态文件: {state_path}", flush=True)

    return had_fatal_error, notified_new_sessions, hit_blocked_error


def cmd_run(args: argparse.Namespace) -> int:
    config: AppConfig = load_config(args.config)
    targets = [t for t in _apply_overrides(config.targets, args.cinema_id, args.movie_id) if t.enabled]
    if not targets:
        print("没有启用的监控目标，退出。")
        return 0

    config_dir = Path(args.config).resolve().parent
    raw_state = Path(args.state or config.state_file)
    state_path = raw_state if raw_state.is_absolute() else (config_dir / raw_state)
    state = load_state(state_path)
    notifiers = build_notifiers_from_env()
    client = MaoyanClient(
        timeout=config.request_timeout_seconds,
        max_retries=config.max_retries,
    )

    if not args.dry_run and not notifiers:
        print("⚠️ 未检测到任何推送渠道环境变量（如 BARK_URL / FEISHU_WEBHOOK / WECOM_WEBHOOK 等）。")
        print("   本次将继续查询排片并在日志中输出，请配置 Secrets 后即可收到手机推送。")

    alert_threshold = max(1, args.error_alert_threshold)
    interval = max(0, int(args.interval))
    duration = max(0, int(args.duration))

    if interval == 0:
        had_error, _, _ = _run_once(
            config, targets, state, state_path, notifiers, client, args.dry_run, alert_threshold
        )
        return 1 if had_error else 0

    started_at = time.monotonic()
    round_num = 0
    had_any_error = False

    print(
        f"🔁 启动循环监听：间隔约 {interval}s"
        + (f"，单轮最长持续 {duration}s" if duration > 0 else "（持续运行，按 Ctrl+C 停止）"),
        flush=True,
    )
    try:
        while True:
            round_num += 1
            print(f"\n=== 第 {round_num} 次巡检 ===", flush=True)
            had_error, notified_new, hit_blocked = _run_once(
                config, targets, state, state_path, notifiers, client, args.dry_run, alert_threshold
            )
            if had_error:
                had_any_error = True

            if hit_blocked:
                print("⚠️ 检测到猫眼风控/拦截，提前结束本轮循环以自动退避。", flush=True)
                break

            if notified_new and duration > 0:
                print("✅ 已推送新场次并写入状态文件，提前结束本轮以便立即持久化去重记录。", flush=True)
                break

            jitter = random.uniform(-3.0, 3.0) if interval >= 15 else 0.0
            sleep_sec = max(1.0, interval + jitter)

            if duration > 0:
                elapsed = time.monotonic() - started_at
                if elapsed + sleep_sec > duration:
                    print(
                        f"⏱️ 本轮持续时间已达上限（已运行 {elapsed:.1f}s / 上限 {duration}s），平滑退出等待下次调度。",
                        flush=True,
                    )
                    break

            print(f"💤 等待 {sleep_sec:.1f}s 后进行下一次巡检...", flush=True)
            time.sleep(sleep_sec)
    except KeyboardInterrupt:
        print("\n收到中断信号，已停止监听。")

    return 1 if (had_any_error and round_num == 1) else 0


def cmd_test(args: argparse.Namespace) -> int:
    config: AppConfig = load_config(args.config)
    targets = [t for t in _apply_overrides(config.targets, args.cinema_id, args.movie_id) if t.enabled]
    notifiers: list[BaseNotifier] = build_notifiers_from_env()
    client = MaoyanClient(
        timeout=config.request_timeout_seconds,
        max_retries=config.max_retries,
    )

    live_statuses: list[tuple[TargetConfig, str]] = []
    for target in targets:
        if args.skip_fetch:
            live_statuses.append((target, "已跳过联网检测（仅测试推送通道）"))
            continue
        try:
            snap = client.fetch_cinema_snapshot(target.cinema_id, target.movie_id)
            eval_res = evaluate_target(target, snap, {"targets": {}})
            if eval_res.all_matching_sessions:
                status = (
                    f"猫眼接口连通 ✅｜影院当前共 {eval_res.total_movies_in_cinema} 部排片影片，"
                    f"已检测到 {len(eval_res.all_matching_sessions)} 场目标场次！"
                )
            else:
                status = (
                    f"猫眼接口连通 ✅｜影院当前共 {eval_res.total_movies_in_cinema} 部排片影片，"
                    f"暂未放出目标影片预售"
                )
        except Exception as exc:
            status = f"猫眼接口检测异常 ⚠️（{exc}）"
        live_statuses.append((target, status))

    payload = build_test_notification(config, live_statuses)
    print("--- 测试通知内容 ---")
    print(payload.title)
    print(payload.plain_text)
    print("--------------------")

    if not notifiers:
        if args.dry_run:
            print("🧪 Dry-run 模式（未配置推送环境变量），预览完成。")
            return 0
        print("❌ 未配置任何推送渠道！请在环境变量或 GitHub Secrets 中至少配置一个推送渠道（如 BARK_URL / FEISHU_WEBHOOK / WECOM_WEBHOOK）。")
        return 1

    if args.dry_run:
        print(f"🧪 Dry-run 模式：已检测到 {len(notifiers)} 个推送渠道（{', '.join(n.name for n in notifiers)}），跳过实际发送。")
        return 0

    results = dispatch_notifications(notifiers, payload)
    ok = _print_delivery_results(results)
    return 0 if ok else 1


def cmd_search(args: argparse.Namespace) -> int:
    client = MaoyanClient()
    if args.cinema:
        data = client.search(args.cinema, city_id=args.city, stype=2)
        cinemas = (data.get("cinemas") or {}).get("list") or []
        print(f"影院搜索结果（cityId={args.city}, kw={args.cinema}）:")
        if not cinemas:
            print("  未找到匹配影院。")
        for c in cinemas[:10]:
            print(f"  - cinemaId={c.get('id')} | {c.get('nm')} | 地址: {c.get('addr', '')}")

    if args.movie:
        data = client.search(args.movie, city_id=args.city, stype=1)
        movies = (data.get("movies") or {}).get("list") or []
        print(f"影片搜索结果（kw={args.movie}）:")
        if not movies:
            print("  未找到匹配影片。")
        for m in movies[:10]:
            print(
                f"  - movieId={m.get('id')} | {m.get('nm')} ({m.get('enm', '')}) | "
                f"上映: {m.get('rt', m.get('frt', ''))}"
            )
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    config_dir = Path(args.config).resolve().parent
    raw_state = Path(args.state or config.state_file)
    state_path = raw_state if raw_state.is_absolute() else (config_dir / raw_state)
    save_state(state_path, {"targets": {}})
    print(f"✅ 已清空状态文件: {state_path}，下次运行将重新推送所有当前场次。")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="猫眼电影排片/预售自动监控与手机推送工具")
    parser.add_argument("--config", default="config.json", help="配置文件路径（默认: config.json）")
    parser.add_argument("--state", default="", help="状态文件路径（默认读取 config.json 的 state_file）")

    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="执行排片检查并推送新增场次（支持循环监听）")
    p_run.add_argument("--dry-run", action="store_true", help="仅抓取并预览通知，不实际推送、不修改 state.json")
    p_run.add_argument("--cinema-id", type=int, default=None, help="临时覆盖第一个目标的 cinemaId（用于测试）")
    p_run.add_argument("--movie-id", type=int, default=None, help="临时覆盖第一个目标的 movieId（用于测试）")
    p_run.add_argument(
        "--interval",
        type=int,
        default=0,
        help="循环监听间隔秒数（0 表示单次运行；设为 60 表示每分钟巡检一次）",
    )
    p_run.add_argument(
        "--duration",
        type=int,
        default=0,
        help="循环监听最长持续秒数（0 表示持续运行；GitHub Actions 中可设为 270 配合 5 分钟 cron 实现每分钟一次）",
    )
    p_run.add_argument(
        "--error-alert-threshold",
        type=int,
        default=6,
        help="接口连续失败达到多少次后发送异常告警（默认 6 次）",
    )
    p_run.set_defaults(func=cmd_run)

    p_test = sub.add_parser("test", help="发送一条测试推送通知（验证推送渠道与猫眼接口连通性）")
    p_test.add_argument("--dry-run", action="store_true", help="仅打印预览，不实际发送")
    p_test.add_argument("--skip-fetch", action="store_true", help="跳过联网查询猫眼，仅发推送测试")
    p_test.add_argument("--cinema-id", type=int, default=None, help="临时覆盖 cinemaId")
    p_test.add_argument("--movie-id", type=int, default=None, help="临时覆盖 movieId")
    p_test.set_defaults(func=cmd_test)

    p_search = sub.add_parser("search", help="查询任意影院的 cinemaId 或任意影片的 movieId")
    p_search.add_argument("--city", type=int, default=10, help="城市 ID（上海=10, 北京=1, 广州=20, 深圳=30）")
    p_search.add_argument("--cinema", default="", help="要搜索的影院名称关键词")
    p_search.add_argument("--movie", default="", help="要搜索的影片名称关键词")
    p_search.set_defaults(func=cmd_search)

    p_reset = sub.add_parser("reset", help="清空已通知场次记录")
    p_reset.set_defaults(func=cmd_reset)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "search" and not args.cinema and not args.movie:
        parser.error("search 命令需要至少提供 --cinema 或 --movie")
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
