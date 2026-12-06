from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


@dataclass(frozen=True)
class TimeSlot:
    date: str = ""
    time_start: str = ""
    time_end: str = ""
    label: str = ""

    def matches(self, session_date: str, session_time: str) -> bool:
        if self.date and session_date.strip() != self.date:
            return False
        t = session_time.strip()
        if len(t) == 4 and t[1] == ":":
            t = "0" + t
        if self.time_start and t < self.time_start:
            return False
        if self.time_end and t > self.time_end:
            return False
        return True

    def describe(self) -> str:
        if self.label:
            return self.label
        date_part = self.date or "任意日期"
        if self.time_start and self.time_end:
            time_part = f"{self.time_start}~{self.time_end}"
        elif self.time_start:
            time_part = f"{self.time_start}之后"
        elif self.time_end:
            time_part = f"{self.time_end}之前"
        else:
            time_part = "全天"
        return f"{date_part} {time_part}"


@dataclass
class TargetConfig:
    id: str
    cinema_id: int
    cinema_name: str
    movie_name: str
    movie_id: int | None = None
    city_id: int = 10
    enabled: bool = True
    title_prefix: str = ""
    keywords: list[str] = field(default_factory=list)
    hall_keywords: list[str] = field(default_factory=list)
    date_filter: list[str] = field(default_factory=list)
    time_start: str = ""
    time_end: str = ""
    preferred_slots: list[TimeSlot] = field(default_factory=list)
    only_notify_preferred: bool = False
    purchase_url: str = ""

    def resolved_purchase_url(self) -> str:
        if self.purchase_url:
            return self.purchase_url
        base = f"https://m.maoyan.com/shows/{self.cinema_id}"
        if self.movie_id:
            return f"{base}?movieId={self.movie_id}"
        return base

    def resolved_title_prefix(self) -> str:
        if self.title_prefix:
            return self.title_prefix
        return f"{self.cinema_name}《{self.movie_name}》排片监控"


@dataclass
class AppConfig:
    timezone: str = "Asia/Shanghai"
    state_file: str = "data/state.json"
    request_timeout_seconds: int = 15
    max_retries: int = 2
    targets: list[TargetConfig] = field(default_factory=list)

    def get_tz(self) -> timezone | ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError:
            return timezone(timedelta(hours=8))

    def now(self) -> datetime:
        return datetime.now(self.get_tz())

    def now_str(self) -> str:
        return self.now().strftime("%Y-%m-%d %H:%M:%S")


_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _validate_hhmm(value: str, field_name: str, target_id: str) -> str:
    if not value:
        return ""
    # Normalize single-digit hour like "9:00" -> "09:00"
    if re.match(r"^\d:[0-5]\d$", value):
        value = "0" + value
    if not _HHMM_RE.match(value):
        raise ValueError(f"target '{target_id}' 的 {field_name} 格式无效（需 HH:MM）: {value!r}")
    return value


def load_config(path: str | Path) -> AppConfig:
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"配置文件不存在: {config_path}")

    raw: dict[str, Any] = json.loads(config_path.read_text(encoding="utf-8"))
    raw_targets = raw.get("targets", [])
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ValueError("config.json 中必须至少配置一个 target")

    targets: list[TargetConfig] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_targets):
        target_id = str(item.get("id") or f"target-{idx + 1}").strip()
        if target_id in seen_ids:
            raise ValueError(f"存在重复的 target id: {target_id}")
        seen_ids.add(target_id)

        cinema_id = int(item["cinema_id"])
        movie_id_raw = item.get("movie_id")
        movie_id = int(movie_id_raw) if movie_id_raw not in (None, "", 0) else None
        keywords = [str(k).strip() for k in item.get("keywords", []) if str(k).strip()]
        movie_name = str(item.get("movie_name") or (keywords[0] if keywords else f"movieId={movie_id}")).strip()
        if not movie_id and not keywords:
            raise ValueError(f"target '{target_id}' 必须至少设置 movie_id 或 keywords")

        time_start = _validate_hhmm(str(item.get("time_start", "")).strip(), "time_start", target_id)
        time_end = _validate_hhmm(str(item.get("time_end", "")).strip(), "time_end", target_id)
        if time_start and time_end and time_start > time_end:
            raise ValueError(f"target '{target_id}' 的 time_start ({time_start}) 不能晚于 time_end ({time_end})")

        preferred_slots: list[TimeSlot] = []
        for s_idx, raw_slot in enumerate(item.get("preferred_slots") or []):
            s_start = _validate_hhmm(
                str(raw_slot.get("time_start", "")).strip(),
                f"preferred_slots[{s_idx}].time_start",
                target_id,
            )
            s_end = _validate_hhmm(
                str(raw_slot.get("time_end", "")).strip(),
                f"preferred_slots[{s_idx}].time_end",
                target_id,
            )
            if s_start and s_end and s_start > s_end:
                raise ValueError(
                    f"target '{target_id}' 的 preferred_slots[{s_idx}] time_start ({s_start}) 不能晚于 time_end ({s_end})"
                )
            preferred_slots.append(
                TimeSlot(
                    date=str(raw_slot.get("date", "")).strip(),
                    time_start=s_start,
                    time_end=s_end,
                    label=str(raw_slot.get("label", "")).strip(),
                )
            )

        targets.append(
            TargetConfig(
                id=target_id,
                enabled=bool(item.get("enabled", True)),
                title_prefix=str(item.get("title_prefix", "")).strip(),
                city_id=int(item.get("city_id", 10)),
                cinema_id=cinema_id,
                cinema_name=str(item.get("cinema_name") or f"影院#{cinema_id}").strip(),
                movie_id=movie_id,
                movie_name=movie_name,
                keywords=keywords,
                hall_keywords=[str(k).strip() for k in item.get("hall_keywords", []) if str(k).strip()],
                date_filter=[str(d).strip() for d in item.get("date_filter", []) if str(d).strip()],
                time_start=time_start,
                time_end=time_end,
                preferred_slots=preferred_slots,
                only_notify_preferred=bool(item.get("only_notify_preferred", False)),
                purchase_url=str(item.get("purchase_url", "")).strip(),
            )
        )

    return AppConfig(
        timezone=str(raw.get("timezone", "Asia/Shanghai")),
        state_file=str(raw.get("state_file", "data/state.json")),
        request_timeout_seconds=int(raw.get("request_timeout_seconds", 15)),
        max_retries=int(raw.get("max_retries", 2)),
        targets=targets,
    )
