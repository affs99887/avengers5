from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import AppConfig, TargetConfig
from .maoyan import CinemaSnapshot, MovieSchedule, ShowSession
from .notifiers import NotificationPayload


MAX_OTHER_DATES_IN_PLAIN = 3
MAX_OTHER_TIMES_PER_DATE = 4
MAX_OTHER_IN_MD = 8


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


def _short_cinema_name(name: str) -> str:
    short = name.replace(" 影城（", "(").replace("影城（", "(").replace("（", "(").replace("）", ")").replace("店)", ")")
    return short.strip()


def _compact_time_token(session: ShowSession) -> str:
    combined = f"{session.hall} {session.version}".upper()
    if session.is_imax:
        ver = session.version.upper()
        if "3D" in ver:
            return f"🔥{session.time}IMAX3D"
        if "2D" in ver:
            return f"🔥{session.time}IMAX2D"
        return f"🔥{session.time}IMAX"
    if "杜比" in combined or "DOLBY" in combined:
        return f"🔥{session.time}杜比"
    if "CINITY" in combined:
        return f"🔥{session.time}CINITY"
    if "4DX" in combined:
        return f"{session.time}(4DX)"
    return session.time


def _is_imax_only_target(target: TargetConfig) -> bool:
    return bool(target.hall_keywords) and all(k.upper() == "IMAX" for k in target.hall_keywords)


def format_compact_schedule_lines(
    sessions: list[ShowSession],
    max_dates: int | None = None,
    max_per_date: int | None = None,
) -> list[str]:
    by_date: dict[str, list[ShowSession]] = {}
    for s in sessions:
        by_date.setdefault(s.date, []).append(s)

    sorted_dates = sorted(by_date.keys())
    display_dates = sorted_dates if max_dates is None else sorted_dates[:max_dates]
    lines: list[str] = []
    for dt in display_dates:
        day_sessions = sorted(by_date[dt], key=lambda s: (s.time, s.seq_no))
        if max_per_date is None or len(day_sessions) <= max_per_date:
            chosen = day_sessions
        else:
            # Always keep IMAX/special format sessions visible first, then fill earliest remaining
            imax_first = [s for s in day_sessions if s.is_imax]
            others = [s for s in day_sessions if not s.is_imax]
            picked = imax_first[:max_per_date]
            if len(picked) < max_per_date:
                picked.extend(others[: max_per_date - len(picked)])
            chosen = sorted(picked, key=lambda s: (s.time, s.seq_no))

        omitted = len(day_sessions) - len(chosen)
        mm_dd = dt[5:] if len(dt) == 10 and dt[4] == "-" else dt
        tokens = [_compact_time_token(s) for s in chosen]
        line = f"{mm_dd}: {' '.join(tokens)}"
        if omitted > 0:
            line += f" (+{omitted})"
        lines.append(line)

    if max_dates is not None and len(sorted_dates) > max_dates:
        extra_dates = len(sorted_dates) - max_dates
        extra_sessions = sum(len(by_date[d]) for d in sorted_dates[max_dates:])
        lines.append(f"另有后{extra_dates}天共{extra_sessions}场")
    return lines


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
    short_cinema = _short_cinema_name(result.cinema_name)
    action_word = "开票" if result.is_first_release else "加场"
    imax_only = _is_imax_only_target(target)
    hall_label = "IMAX" if imax_only else ""

    if pref_count > 0:
        if imax_only:
            title = f"🎯《{target.movie_name}》IMAX{action_word}！重点{pref_count}场🔥"
        else:
            imax_tag = f"含{pref_imax}IMAX🔥" if pref_imax else ""
            detail_tag = f"重点{pref_count}场" + (f"/{imax_tag}" if imax_tag else "")
            title = f"🎯《{target.movie_name}》{action_word}！{detail_tag}"
    else:
        if imax_only:
            title = f"🎬《{target.movie_name}》IMAX{action_word}！{new_count}场🔥"
        else:
            imax_tag = f"(含{total_imax}IMAX🔥)" if total_imax else ""
            title = f"🎬《{target.movie_name}》{action_word}！{new_count}场{imax_tag}"

    # Compact plain text optimized for iPhone Bark / mobile lock-screen notifications
    plain_lines: list[str] = []
    if has_preferred_config and pref_count > 0:
        plain_lines.append(f"{short_cinema} 共{new_count}场{hall_label}｜重点{pref_count}场：")
        plain_lines.extend(
            format_compact_schedule_lines(
                result.new_preferred_sessions,
                max_dates=None,
                max_per_date=None,
            )
        )
        if other_count > 0:
            plain_lines.append(f"另有其他时段{other_count}场{hall_label}｜点通知直达选座")
        else:
            plain_lines.append("点通知直达猫眼选座")
    elif has_preferred_config:
        plain_lines.append(f"{short_cinema} {hall_label}{action_word}{new_count}场(暂不含重点时段)：")
        plain_lines.extend(
            format_compact_schedule_lines(
                result.new_sessions,
                max_dates=MAX_OTHER_DATES_IN_PLAIN,
                max_per_date=MAX_OTHER_TIMES_PER_DATE,
            )
        )
        plain_lines.append("点通知直达猫眼选座")
    else:
        plain_lines.append(f"{short_cinema} {hall_label}{action_word}{new_count}场：")
        plain_lines.extend(
            format_compact_schedule_lines(
                result.new_sessions,
                max_dates=MAX_OTHER_DATES_IN_PLAIN,
                max_per_date=MAX_OTHER_TIMES_PER_DATE,
            )
        )
        plain_lines.append("点通知直达猫眼选座")

    # Structured markdown for Feishu / WeCom / DingTalk / ServerChan
    dates_str = "、".join(d[5:] if len(d) == 10 else d for d in dates)
    md_lines = [
        f"**{short_cinema}** 新增 **{new_count}** 场（累计 {total_count} 场｜日期：{dates_str}）",
    ]
    if has_preferred_config:
        if pref_count > 0:
            pref_lines = [s.format_line() for s in result.new_preferred_sessions]
            md_lines.extend(["", f"**⭐ 重点时段（{pref_count} 场）：**", *[f"- {line}" for line in pref_lines]])
        else:
            md_lines.append("（暂未命中重点关注时段）")
        if other_count > 0:
            shown_other = result.new_other_sessions[:MAX_OTHER_IN_MD]
            other_lines = [s.format_line() for s in shown_other]
            if other_count > MAX_OTHER_IN_MD:
                other_lines.append(f"... 其余 {other_count - MAX_OTHER_IN_MD} 场其他时段请点链接查看")
            md_lines.extend(["", f"**📋 其他场次（{other_count} 场）：**", *[f"- {line}" for line in other_lines]])
    else:
        shown = result.new_sessions[:MAX_OTHER_IN_MD]
        session_lines = [s.format_line() for s in shown]
        if new_count > MAX_OTHER_IN_MD:
            session_lines.append(f"... 其余 {new_count - MAX_OTHER_IN_MD} 场请点链接查看")
        md_lines.extend(["", *[f"- {line}" for line in session_lines]])

    md_lines.extend(["", f"检测时间：{now_str}｜[🎟️ 直达猫眼选座]({purchase_url})"])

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
    now_str = config.now().strftime("%m-%d %H:%M")
    first = config.targets[0]
    hall_tag = "IMAX" if _is_imax_only_target(first) else ""
    title = f"🎬[测试]《{first.movie_name}》{hall_tag}监控正常"
    purchase_url = first.resolved_purchase_url()

    plain_lines: list[str] = []
    md_lines: list[str] = [f"测试时间：`{config.now_str()}`"]

    for target, status_text in live_statuses:
        short_cinema = _short_cinema_name(target.cinema_name)
        plain_lines.append(f"{short_cinema}｜{status_text}")
        hall_prefix = f"仅{'/'.join(target.hall_keywords)}｜" if target.hall_keywords else ""
        if target.preferred_slots:
            slots_str = " / ".join(s.describe() for s in target.preferred_slots)
            plain_lines.append(f"{hall_prefix}重点：{slots_str}")
        elif hall_prefix:
            plain_lines.append(hall_prefix.rstrip("｜"))
        md_lines.extend(
            [
                f"- **影院**：{target.cinema_name}（`{target.cinema_id}`）",
                f"- **状态**：{status_text}",
            ]
        )
        if target.hall_keywords:
            md_lines.append(f"- **影厅筛选**：仅 {', '.join(target.hall_keywords)}")
        if target.preferred_slots:
            slots_str = "、".join(s.describe() for s in target.preferred_slots)
            md_lines.append(f"- **重点时段**：{slots_str}")

    plain_lines.append(f"有票即推，点此直达选座（{now_str}）")
    md_lines.append(f"- **购票**：[点击直达猫眼影院页]({purchase_url})")

    return NotificationPayload(
        title=title,
        plain_text="\n".join(plain_lines).strip(),
        markdown_text="\n".join(md_lines).strip(),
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
    now_str = config.now().strftime("%m-%d %H:%M")
    short_cinema = _short_cinema_name(target.cinema_name)
    title = f"⚠️《{target.movie_name}》监控异常(连败{consecutive_errors}次)"
    url = target.resolved_purchase_url()
    short_err = error_message[:80]
    plain = f"{short_cinema} 拉取失败（{now_str}）\n原因：{short_err}\n请检查 Actions 日志或改本机运行"
    md = (
        f"**{short_cinema}** 连续失败 **{consecutive_errors} 次**（`{config.now_str()}`）\n\n"
        f"- 原因：`{error_message}`\n"
        f"- [手动查看猫眼]({url})"
    )
    return NotificationPayload(
        title=title,
        plain_text=plain,
        markdown_text=md,
        url=url,
        is_test=False,
        is_alert=True,
    )
