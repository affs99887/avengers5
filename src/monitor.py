from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AppConfig, TargetConfig
from .maoyan import CinemaSnapshot, MovieSchedule, ShowSession
from .notifiers import NotificationPayload


MAX_PREFERRED_IN_MESSAGE = 16
MAX_OTHER_IN_MESSAGE = 8


@dataclass
class TargetCheckResult:
    target: TargetConfig
    cinema_name: str
    total_movies_in_cinema: int
    matched_movies: list[MovieSchedule]
    total_unfiltered_sessions: int
    all_matching_sessions: list[ShowSession]
    new_sessions: list[ShowSession]
    new_preferred_sessions: list[ShowSession]
    new_other_sessions: list[ShowSession]
    is_first_release: bool


def load_state(path: str | Path) -> dict[str, Any]:
    state_path = Path(path)
    if not state_path.exists():
        return {"targets": {}}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("targets"), dict):
            return raw
    except json.JSONDecodeError:
        pass
    return {"targets": {}}


def save_state(path: str | Path, state: dict[str, Any]) -> None:
    state_path = Path(path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def movie_matches_target(movie: MovieSchedule, target: TargetConfig) -> bool:
    if target.movie_id and movie.movie_id == target.movie_id:
        return True
    name_lower = movie.movie_name.lower()
    for kw in target.keywords:
        if kw.lower() in name_lower:
            return True
    return False


def session_passes_filters(session: ShowSession, target: TargetConfig) -> bool:
    if target.date_filter and session.date not in target.date_filter:
        return False
    if target.time_start or target.time_end:
        session_time = session.time.strip()
        if len(session_time) == 4 and session_time[1] == ":":
            session_time = "0" + session_time
        if target.time_start and session_time < target.time_start:
            return False
        if target.time_end and session_time > target.time_end:
            return False
    if target.hall_keywords:
        haystack = f"{session.hall} {session.version} {session.language}".lower()
        if not any(kw.lower() in haystack for kw in target.hall_keywords):
            return False
    return True


def session_matches_preferred(session: ShowSession, target: TargetConfig) -> bool:
    if not target.preferred_slots:
        return False
    return any(slot.matches(session.date, session.time) for slot in target.preferred_slots)


def evaluate_target(
    target: TargetConfig,
    snapshot: CinemaSnapshot,
    state: dict[str, Any],
) -> TargetCheckResult:
    matched_movies = [m for m in snapshot.movies if movie_matches_target(m, target)]
    total_unfiltered = 0
    all_sessions: list[ShowSession] = []
    for movie in matched_movies:
        for session in movie.sessions:
            total_unfiltered += 1
            if not session_passes_filters(session, target):
                continue
            if target.only_notify_preferred and target.preferred_slots and not session_matches_preferred(session, target):
                continue
            all_sessions.append(session)

    # Sort deterministically by date, time, hall, seq_no
    all_sessions.sort(key=lambda s: (s.date, s.time, s.hall, s.seq_no))

    target_state = state.setdefault("targets", {}).get(target.id, {})
    seen_sessions: dict[str, Any] = target_state.get("seen_sessions", {})

    new_sessions = [s for s in all_sessions if s.seq_no not in seen_sessions]
    new_preferred = [s for s in new_sessions if session_matches_preferred(s, target)]
    new_other = [s for s in new_sessions if not session_matches_preferred(s, target)]
    is_first_release = len(seen_sessions) == 0 and len(new_sessions) > 0

    return TargetCheckResult(
        target=target,
        cinema_name=snapshot.cinema_name or target.cinema_name,
        total_movies_in_cinema=len(snapshot.movies),
        matched_movies=matched_movies,
        total_unfiltered_sessions=total_unfiltered,
        all_matching_sessions=all_sessions,
        new_sessions=new_sessions,
        new_preferred_sessions=new_preferred,
        new_other_sessions=new_other,
        is_first_release=is_first_release,
    )


def record_seen_sessions(
    state: dict[str, Any],
    result: TargetCheckResult,
    seen_at: str,
) -> bool:
    """Update state with newly discovered sessions. Returns True if state changed."""
    if not result.new_sessions:
        return False

    targets_map = state.setdefault("targets", {})
    entry = targets_map.setdefault(
        result.target.id,
        {
            "cinema_id": result.target.cinema_id,
            "cinema_name": result.cinema_name,
            "movie_id": result.target.movie_id,
            "movie_name": result.target.movie_name,
            "seen_sessions": {},
        },
    )
    entry["cinema_name"] = result.cinema_name
    seen_map: dict[str, Any] = entry.setdefault("seen_sessions", {})
    changed = False
    for session in result.new_sessions:
        if session.seq_no not in seen_map:
            seen_map[session.seq_no] = session.to_state_dict(seen_at)
            changed = True
    return changed


def build_new_sessions_notification(
    result: TargetCheckResult,
    now_str: str,
) -> NotificationPayload:
    target = result.target
    new_count = len(result.new_sessions)
    pref_count = len(result.new_preferred_sessions)
    other_count = len(result.new_other_sessions)
    total_count = len(result.all_matching_sessions)
    pref_imax = sum(1 for s in result.new_preferred_sessions if s.is_imax)
    total_imax = sum(1 for s in result.new_sessions if s.is_imax)
    dates = sorted({s.date for s in result.new_sessions})
    purchase_url = target.resolved_purchase_url()
    has_preferred_config = bool(target.preferred_slots)

    if pref_count > 0:
        tag = "【🎯命中重点时段！】"
        imax_note = f"（重点 {pref_count} 场" + (f"含 {pref_imax} 场 IMAX 🔥" if pref_imax else "") + "）"
        title = f"🎬{tag}{target.resolved_title_prefix()}{imax_note}"
    elif result.is_first_release:
        tag = "【开票/预售上线】"
        imax_note = f"（含 {total_imax} 场 IMAX 🔥）" if total_imax else ""
        title = f"🎬{tag}{target.resolved_title_prefix()}{imax_note}"
    else:
        tag = "【新增场次】"
        imax_note = f"（含 {total_imax} 场 IMAX 🔥）" if total_imax else ""
        title = f"🎬{tag}{target.resolved_title_prefix()}{imax_note}"

    if result.is_first_release:
        lead = f"检测到《{target.movie_name}》在 {result.cinema_name} 首次放出排片，共 {new_count} 场！"
    else:
        lead = f"检测到《{target.movie_name}》在 {result.cinema_name} 新增 {new_count} 场（当前累计 {total_count} 场）！"

    if has_preferred_config:
        if pref_count > 0:
            lead += f" 其中命中你重点关注的时段 {pref_count} 场！"
        else:
            slots_brief = "、".join(s.describe() for s in target.preferred_slots)
            lead += f"（暂未包含重点关注时段：{slots_brief}）"

    dates_str = "、".join(dates)
    plain_lines = [
        lead,
        f"检测时间：{now_str}",
        f"涉及日期：{dates_str}",
    ]
    md_lines = [
        f"**{lead}**",
        "",
        f"- **目标影院**：{result.cinema_name}（`cinemaId={target.cinema_id}`）",
        f"- **目标影片**：{target.movie_name}（`movieId={target.movie_id or '关键词匹配'}`）",
        f"- **涉及日期**：{dates_str}",
        f"- **检测时间**：{now_str}",
    ]

    if has_preferred_config:
        if pref_count > 0:
            shown_pref = result.new_preferred_sessions[:MAX_PREFERRED_IN_MESSAGE]
            pref_lines = [s.format_line() for s in shown_pref]
            if pref_count > MAX_PREFERRED_IN_MESSAGE:
                pref_lines.append(f"... 其余 {pref_count - MAX_PREFERRED_IN_MESSAGE} 场重点场次请点链接查看")
            plain_lines.extend(["", f"⭐ 重点关注场次（共 {pref_count} 场）：", *pref_lines])
            md_lines.extend(["", f"**⭐ 重点关注场次（共 {pref_count} 场）：**", *[f"- {line}" for line in pref_lines]])

        if other_count > 0:
            other_dates = sorted({s.date for s in result.new_other_sessions})
            shown_other = result.new_other_sessions[:MAX_OTHER_IN_MESSAGE]
            other_lines = [s.format_line() for s in shown_other]
            if other_count > MAX_OTHER_IN_MESSAGE:
                other_lines.append(
                    f"... 其余 {other_count - MAX_OTHER_IN_MESSAGE} 场其他时段（覆盖 {'、'.join(other_dates)}）请点链接查看"
                )
            plain_lines.extend(["", f"📋 其他新增场次（共 {other_count} 场）：", *other_lines])
            md_lines.extend(["", f"**📋 其他新增场次（共 {other_count} 场）：**", *[f"- {line}" for line in other_lines]])
    else:
        shown = result.new_sessions[:MAX_PREFERRED_IN_MESSAGE]
        session_lines = [s.format_line() for s in shown]
        if new_count > MAX_PREFERRED_IN_MESSAGE:
            session_lines.append(f"... 其余 {new_count - MAX_PREFERRED_IN_MESSAGE} 场请点击购票链接查看")
        plain_lines.extend(["", "新增场次明细：", *session_lines])
        md_lines.extend(["", "**新增场次明细：**", *[f"- {line}" for line in session_lines]])

    plain_lines.extend(["", f"购票链接：{purchase_url}"])
    md_lines.extend(["", f"🎟️ 购票链接：[点击直达猫眼选座]({purchase_url})"])

    return NotificationPayload(
        title=title,
        plain_text="\n".join(plain_lines),
        markdown_text="\n".join(md_lines),
        url=purchase_url,
        is_test=False,
        is_alert=False,
        is_high_priority=pref_count > 0,
    )


def build_test_notification(
    config: AppConfig,
    live_statuses: list[tuple[TargetConfig, str]],
) -> NotificationPayload:
    now_str = config.now_str()
    first = config.targets[0]
    title = f"🎬【测试】{first.resolved_title_prefix()}"
    purchase_url = first.resolved_purchase_url()

    plain_blocks = [f"这是一条测试提醒通知（发送时间：{now_str}）。", "", "当前监控配置："]
    md_blocks = [f"这是一条测试提醒通知（发送时间：`{now_str}`）。", "", "**当前监控配置：**"]

    for target, status_text in live_statuses:
        kw_str = ", ".join(target.keywords) if target.keywords else "无"
        filter_notes: list[str] = []
        if target.date_filter:
            filter_notes.append(f"日期={','.join(target.date_filter)}")
        if target.time_start or target.time_end:
            filter_notes.append(f"开场时段={target.time_start or '00:00'}~{target.time_end or '23:59'}")
        if target.hall_keywords:
            filter_notes.append(f"影厅={','.join(target.hall_keywords)}")
        filter_suffix = f"；硬性筛选：{'，'.join(filter_notes)}" if filter_notes else ""

        pref_line_plain: list[str] = []
        pref_line_md: list[str] = []
        if target.preferred_slots:
            slots_str = "、".join(s.describe() for s in target.preferred_slots)
            mode_str = "仅推送重点时段" if target.only_notify_preferred else "全量有票即推，重点时段置顶标亮"
            pref_line_plain = [f"· 重点关注：{slots_str}（{mode_str}）"]
            pref_line_md = [f"- **重点关注**：{slots_str}（{mode_str}）"]

        url = target.resolved_purchase_url()
        plain_blocks.extend(
            [
                f"· 目标影院：{target.cinema_name}（cinemaId={target.cinema_id}）",
                f"· 目标影片：{target.movie_name}（movieId={target.movie_id or '未指定'}，关键词：{kw_str}{filter_suffix}）",
                *pref_line_plain,
                f"· 实时连通状态：{status_text}",
                f"· 购票链接：{url}",
                "",
            ]
        )
        md_blocks.extend(
            [
                f"- **目标影院**：{target.cinema_name}（`cinemaId={target.cinema_id}`）",
                f"- **目标影片**：{target.movie_name}（`movieId={target.movie_id or '未指定'}`，关键词：{kw_str}{filter_suffix}）",
                *pref_line_md,
                f"- **实时连通状态**：{status_text}",
                f"- **购票链接**：[点击直达猫眼影院页]({url})",
                "",
            ]
        )

    footer = "当你看到这条消息时，说明推送提醒通道已经打通，后续一旦放出预售或新增场次会自动通知你。"
    plain_blocks.append(footer)
    md_blocks.append(footer)

    return NotificationPayload(
        title=title,
        plain_text="\n".join(plain_blocks).strip(),
        markdown_text="\n".join(md_blocks).strip(),
        url=purchase_url,
        is_test=True,
        is_alert=False,
    )


def build_error_alert_notification(
    config: AppConfig,
    target: TargetConfig,
    error_message: str,
    consecutive_errors: int,
) -> NotificationPayload:
    now_str = config.now_str()
    title = f"⚠️【异常告警】{target.resolved_title_prefix()}"
    url = target.resolved_purchase_url()
    plain = "\n".join(
        [
            f"监控接口已连续失败 {consecutive_errors} 次（检测时间：{now_str}）。",
            f"目标影院：{target.cinema_name}（cinemaId={target.cinema_id}）",
            f"异常原因：{error_message}",
            "",
            "建议排查：如果是云端 IP 触发猫眼风控，可暂时调大轮询间隔或改用本机定时运行。",
            f"手动查看链接：{url}",
        ]
    )
    md = "\n".join(
        [
            f"监控接口已连续失败 **{consecutive_errors} 次**（检测时间：`{now_str}`）。",
            "",
            f"- **目标影院**：{target.cinema_name}（`cinemaId={target.cinema_id}`）",
            f"- **异常原因**：`{error_message}`",
            "",
            "> 如果是云端 IP 触发猫眼风控，建议降低轮询频率或切换本机定时运行。",
        ]
    )
    return NotificationPayload(
        title=title,
        plain_text=plain,
        markdown_text=md,
        url=url,
        is_test=False,
        is_alert=True,
    )
