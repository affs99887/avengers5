from __future__ import annotations

import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any


DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 "
        "Mobile/15E148 Safari/604.1"
    ),
    "Referer": "https://m.maoyan.com/",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


class MaoyanFetchError(RuntimeError):
    """Raised when fetching Maoyan data fails due to network or unexpected payload."""


class MaoyanBlockedError(MaoyanFetchError):
    """Raised when Maoyan returns an anti-bot/verification or access-denied response."""


@dataclass(frozen=True)
class ShowSession:
    seq_no: str
    movie_id: int
    movie_name: str
    date: str
    time: str
    hall: str
    language: str
    version: str
    ticket_status: int = 0
    vip_price: str = ""
    extra_tags: tuple[str, ...] = ()

    @property
    def is_imax(self) -> bool:
        combined = f"{self.hall} {self.version}".upper()
        return "IMAX" in combined

    @property
    def is_special_format(self) -> bool:
        combined = f"{self.hall} {self.version}".upper()
        return any(tag in combined for tag in ("IMAX", "DOLBY", "杜比", "CINITY", "4DX", "SCREENX", "巨幕"))

    def format_line(self) -> str:
        parts = [f"{self.date} {self.time}"]
        format_desc = " ".join(x for x in (self.language, self.version) if x).strip()
        if format_desc:
            parts.append(format_desc)
        if self.hall:
            parts.append(self.hall)
        if self.vip_price:
            parts.append(f"影城卡参考¥{self.vip_price}")
        if self.extra_tags:
            parts.append("/".join(self.extra_tags))
        prefix = "🔥 " if self.is_imax else "• "
        return prefix + " | ".join(parts)

    def to_state_dict(self, first_seen_at: str) -> dict[str, Any]:
        return {
            "movie_id": self.movie_id,
            "movie_name": self.movie_name,
            "date": self.date,
            "time": self.time,
            "hall": self.hall,
            "language": self.language,
            "version": self.version,
            "first_seen_at": first_seen_at,
        }


@dataclass
class MovieSchedule:
    movie_id: int
    movie_name: str
    global_released: bool
    show_count: int
    dates: list[str] = field(default_factory=list)
    sessions: list[ShowSession] = field(default_factory=list)


@dataclass
class CinemaSnapshot:
    cinema_id: int
    cinema_name: str
    cinema_addr: str
    movies: list[MovieSchedule] = field(default_factory=list)


class MaoyanClient:
    BASE_URL = "https://m.maoyan.com"

    def __init__(self, timeout: int = 15, max_retries: int = 2) -> None:
        self.timeout = timeout
        self.max_retries = max_retries

    def _get_json(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        query = urllib.parse.urlencode(params)
        url = f"{self.BASE_URL}{path}?{query}"

        last_err: Exception | None = None
        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(url, headers=DEFAULT_HEADERS, method="GET")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    final_url = resp.geturl()
                    body = resp.read().decode("utf-8", errors="replace")
                    if "verify.meituan.com" in final_url or "verify.meituan.com" in body[:500]:
                        raise MaoyanBlockedError(
                            "猫眼接口触发了人机验证/风控拦截（verify.meituan.com），请降低频率或更换运行环境。"
                        )
                    stripped = body.lstrip()
                    if not stripped.startswith("{"):
                        raise MaoyanBlockedError(
                            f"猫眼返回了非 JSON 响应（可能是风控页面，HTTP {resp.status}，前 120 字符: {stripped[:120]!r}）"
                        )
                    data = json.loads(body)
                    if not isinstance(data, dict):
                        raise MaoyanFetchError("猫眼返回了非对象 JSON")
                    return data
            except MaoyanBlockedError:
                raise
            except urllib.error.HTTPError as exc:
                if exc.code in (403, 429):
                    raise MaoyanBlockedError(f"猫眼接口拒绝访问或限流（HTTP {exc.code}）") from exc
                last_err = MaoyanFetchError(f"猫眼接口 HTTP 异常: {exc.code} {exc.reason}")
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_err = MaoyanFetchError(f"请求猫眼接口失败: {exc}")

            if attempt < self.max_retries:
                time.sleep(1.5 + random.uniform(0.5, 2.0) * (attempt + 1))

        assert last_err is not None
        raise last_err

    def fetch_cinema_snapshot(self, cinema_id: int, movie_id: int | None = None) -> CinemaSnapshot:
        params: dict[str, Any] = {"cinemaId": cinema_id}
        if movie_id:
            params["movieId"] = movie_id
        payload = self._get_json("/ajax/cinemaDetail", params)
        return parse_cinema_detail(payload, fallback_cinema_id=cinema_id)

    def search(self, keyword: str, city_id: int = 10, stype: int = -1) -> dict[str, Any]:
        """Search movies (stype=1), cinemas (stype=2), or both (stype=-1)."""
        return self._get_json(
            "/ajax/search",
            {"kw": keyword, "cityId": city_id, "stype": stype},
        )


def parse_cinema_detail(payload: dict[str, Any], fallback_cinema_id: int = 0) -> CinemaSnapshot:
    show_data = payload.get("showData") or {}
    cinema_data = payload.get("cinemaData") or {}

    cinema_id = int(
        show_data.get("cinemaId")
        or cinema_data.get("cinemaId")
        or payload.get("cinemaId")
        or fallback_cinema_id
    )
    cinema_name = str(
        show_data.get("cinemaName") or cinema_data.get("nm") or f"影院#{cinema_id}"
    ).strip()
    cinema_addr = str(cinema_data.get("addr") or "").strip()

    movies: list[MovieSchedule] = []
    for raw_movie in show_data.get("movies") or []:
        movie_id = int(raw_movie.get("id") or 0)
        movie_name = str(raw_movie.get("nm") or "").strip()
        global_released = bool(raw_movie.get("globalReleased", False))
        show_count = int(raw_movie.get("showCount") or 0)

        dates: list[str] = []
        sessions: list[ShowSession] = []
        for raw_show in raw_movie.get("shows") or []:
            show_date = str(raw_show.get("showDate") or "").strip()
            if show_date:
                dates.append(show_date)
            for item in raw_show.get("plist") or []:
                dt = str(item.get("dt") or show_date).strip()
                tm = str(item.get("tm") or "").strip()
                hall = str(item.get("th") or "").strip()
                lang = str(item.get("lang") or "").strip()
                version = str(item.get("tp") or "").strip()
                seq_no = str(item.get("seqNo") or "").strip()
                if not seq_no:
                    seq_no = f"{movie_id}_{dt}_{tm}_{hall}_{version}"

                tags: list[str] = []
                for tag_field in ("preShowTag", "showTag", "saleTimeText", "forbiddenTip", "ticketStatusContent"):
                    val = str(item.get(tag_field) or "").strip()
                    if val and val not in tags:
                        tags.append(val)

                sessions.append(
                    ShowSession(
                        seq_no=seq_no,
                        movie_id=movie_id,
                        movie_name=movie_name,
                        date=dt,
                        time=tm,
                        hall=hall,
                        language=lang,
                        version=version,
                        ticket_status=int(item.get("ticketStatus") or 0),
                        vip_price=str(item.get("vipPrice") or "").strip(),
                        extra_tags=tuple(tags),
                    )
                )

        movies.append(
            MovieSchedule(
                movie_id=movie_id,
                movie_name=movie_name,
                global_released=global_released,
                show_count=show_count,
                dates=dates,
                sessions=sessions,
            )
        )

    return CinemaSnapshot(
        cinema_id=cinema_id,
        cinema_name=cinema_name,
        cinema_addr=cinema_addr,
        movies=movies,
    )
