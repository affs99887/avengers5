from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from src.config import TargetConfig, TimeSlot, load_config
from src.maoyan import MaoyanBlockedError, parse_cinema_detail
import main as cli_main
from src.monitor import (
    build_new_sessions_notification,
    build_test_notification,
    evaluate_target,
    load_state,
    record_seen_sessions,
    save_state,
)
from src.notifiers import (
    BarkNotifier,
    FeishuNotifier,
    NotificationPayload,
    ServerChanNotifier,
    build_notifiers_from_env,
    compute_dingtalk_sign,
    compute_feishu_sign,
    dispatch_notifications,
    normalize_bark_url,
)


SAMPLE_MAOYAN_PAYLOAD = {
    "cinemaId": "37534",
    "cinemaData": {
        "cinemaId": 37534,
        "nm": "MOViE MOViE 影城（前滩太古里店）",
        "addr": "浦东新区东育路500弄1-9号前滩太古里石区L3层S-L3-13",
    },
    "showData": {
        "cinemaId": 37534,
        "cinemaName": "MOViE MOViE 影城（前滩太古里店）",
        "movies": [
            {
                "id": 1545360,
                "nm": "奥德赛",
                "globalReleased": True,
                "showCount": 0,
                "shows": [{"showDate": "2026-12-06", "plist": []}],
            },
            {
                "id": 1474442,
                "nm": "复仇者联盟5",
                "globalReleased": False,
                "showCount": 2,
                "shows": [
                    {
                        "showDate": "2026-12-16",
                        "plist": [
                            {
                                "dt": "2026-12-16",
                                "tm": "09:15",
                                "th": "1号IMAX厅",
                                "lang": "英语",
                                "tp": "IMAX2D",
                                "seqNo": "202612160000001",
                                "ticketStatus": 0,
                                "vipPrice": "120",
                            },
                            {
                                "dt": "2026-12-16",
                                "tm": "13:30",
                                "th": "3号厅",
                                "lang": "英语",
                                "tp": "2D",
                                "seqNo": "202612160000002",
                                "ticketStatus": 0,
                                "vipPrice": "76",
                            },
                        ],
                    }
                ],
            },
        ],
    },
}


class MonitorTests(unittest.TestCase):
    def test_load_default_config(self) -> None:
        cfg_path = Path(__file__).resolve().parent.parent / "config.json"
        cfg = load_config(cfg_path)
        self.assertEqual(len(cfg.targets), 1)
        target = cfg.targets[0]
        self.assertEqual(target.cinema_id, 37534)
        self.assertEqual(target.movie_id, 1474442)
        self.assertEqual(target.hall_keywords, ["IMAX"])
        self.assertEqual(target.date_filter, [])
        self.assertFalse(target.only_notify_preferred)
        self.assertEqual(len(target.preferred_slots), 4)
        self.assertEqual(target.preferred_slots[0].date, "2026-12-16")
        self.assertEqual(target.preferred_slots[0].time_start, "19:00")
        self.assertEqual(target.preferred_slots[3].date, "2026-12-19")
        self.assertEqual(target.preferred_slots[3].time_start, "13:00")
        self.assertEqual(target.preferred_slots[3].time_end, "20:00")
        self.assertIn("复仇者联盟5", target.keywords)

    def test_parse_and_incremental_deduplication(self) -> None:
        target = TargetConfig(
            id="t1",
            cinema_id=37534,
            cinema_name="MOViE MOViE 影城（前滩太古里店）",
            movie_id=1474442,
            movie_name="复仇者联盟5",
            keywords=["复仇者联盟5", "Avengers: Doomsday"],
        )
        snapshot = parse_cinema_detail(SAMPLE_MAOYAN_PAYLOAD)
        self.assertEqual(len(snapshot.movies), 2)

        state: dict = {"targets": {}}
        first_res = evaluate_target(target, snapshot, state)
        self.assertTrue(first_res.is_first_release)
        self.assertEqual(len(first_res.new_sessions), 2)
        self.assertTrue(first_res.new_sessions[0].is_imax)

        changed = record_seen_sessions(state, first_res, "2026-12-06 18:00:00")
        self.assertTrue(changed)

        # Second check with identical data should find 0 new sessions
        second_res = evaluate_target(target, snapshot, state)
        self.assertFalse(second_res.is_first_release)
        self.assertEqual(len(second_res.new_sessions), 0)
        self.assertFalse(record_seen_sessions(state, second_res, "2026-12-06 18:05:00"))

        # Third check adds one more IMAX session on 2026-12-17
        updated_payload = json.loads(json.dumps(SAMPLE_MAOYAN_PAYLOAD))
        updated_payload["showData"]["movies"][1]["shows"].append(
            {
                "showDate": "2026-12-17",
                "plist": [
                    {
                        "dt": "2026-12-17",
                        "tm": "19:30",
                        "th": "1号IMAX厅",
                        "lang": "英语",
                        "tp": "IMAX2D",
                        "seqNo": "202612170000003",
                        "ticketStatus": 0,
                        "vipPrice": "125",
                    }
                ],
            }
        )
        third_res = evaluate_target(target, parse_cinema_detail(updated_payload), state)
        self.assertFalse(third_res.is_first_release)
        self.assertEqual(len(third_res.all_matching_sessions), 3)
        self.assertEqual([s.seq_no for s in third_res.new_sessions], ["202612170000003"])

        notif = build_new_sessions_notification(third_res, "2026-12-06 18:10:00")
        self.assertIn("加场", notif.title)
        self.assertIn("IMAX", notif.title)
        self.assertIn("12-17: 🔥19:30IMAX2D", notif.plain_text)

    def test_hall_and_date_filters(self) -> None:
        target = TargetConfig(
            id="t-imax",
            cinema_id=37534,
            cinema_name="MOViE MOViE 影城（前滩太古里店）",
            movie_id=None,
            movie_name="复仇者联盟5",
            keywords=["复仇者联盟"],
            hall_keywords=["IMAX"],
            date_filter=["2026-12-16"],
        )
        snapshot = parse_cinema_detail(SAMPLE_MAOYAN_PAYLOAD)
        res = evaluate_target(target, snapshot, {"targets": {}})
        self.assertEqual(res.total_unfiltered_sessions, 2)
        self.assertEqual(len(res.new_sessions), 1)
        self.assertEqual(res.new_sessions[0].hall, "1号IMAX厅")

    def test_dec19_time_window_filter(self) -> None:
        payload = json.loads(json.dumps(SAMPLE_MAOYAN_PAYLOAD))
        payload["showData"]["movies"][1]["shows"].append(
            {
                "showDate": "2026-12-19",
                "plist": [
                    {"dt": "2026-12-19", "tm": "12:59", "th": "1号IMAX厅", "lang": "英语", "tp": "IMAX2D", "seqNo": "s1"},
                    {"dt": "2026-12-19", "tm": "13:00", "th": "1号IMAX厅", "lang": "英语", "tp": "IMAX2D", "seqNo": "s2"},
                    {"dt": "2026-12-19", "tm": "16:30", "th": "3号厅", "lang": "英语", "tp": "2D", "seqNo": "s3"},
                    {"dt": "2026-12-19", "tm": "20:00", "th": "1号IMAX厅", "lang": "英语", "tp": "IMAX2D", "seqNo": "s4"},
                    {"dt": "2026-12-19", "tm": "20:01", "th": "1号IMAX厅", "lang": "英语", "tp": "IMAX2D", "seqNo": "s5"},
                ],
            }
        )
        target = TargetConfig(
            id="t-dec19",
            cinema_id=37534,
            cinema_name="MOViE MOViE 影城（前滩太古里店）",
            movie_id=1474442,
            movie_name="复仇者联盟5",
            date_filter=["2026-12-19"],
            time_start="13:00",
            time_end="20:00",
        )
        res = evaluate_target(target, parse_cinema_detail(payload), {"targets": {}})
        self.assertEqual(res.total_unfiltered_sessions, 7)
        self.assertEqual([s.seq_no for s in res.new_sessions], ["s2", "s3", "s4"])

    def test_preferred_slots_priority_and_full_monitoring(self) -> None:
        payload = {
            "cinemaId": "37534",
            "showData": {
                "cinemaId": 37534,
                "cinemaName": "MOViE MOViE 影城（前滩太古里店）",
                "movies": [
                    {
                        "id": 1474442,
                        "nm": "复仇者联盟5",
                        "globalReleased": False,
                        "showCount": 8,
                        "shows": [
                            {
                                "showDate": "2026-12-16",
                                "plist": [
                                    {"dt": "2026-12-16", "tm": "18:55", "th": "3号厅", "lang": "英语", "tp": "2D", "seqNo": "d16_early"},
                                    {"dt": "2026-12-16", "tm": "19:00", "th": "1号IMAX厅", "lang": "英语", "tp": "IMAX2D", "seqNo": "d16_p1"},
                                    {"dt": "2026-12-16", "tm": "22:15", "th": "1号IMAX厅", "lang": "英语", "tp": "IMAX2D", "seqNo": "d16_p2"},
                                ],
                            },
                            {
                                "showDate": "2026-12-17",
                                "plist": [
                                    {"dt": "2026-12-17", "tm": "19:30", "th": "1号IMAX厅", "lang": "英语", "tp": "IMAX2D", "seqNo": "d17_p1"},
                                ],
                            },
                            {
                                "showDate": "2026-12-18",
                                "plist": [
                                    {"dt": "2026-12-18", "tm": "20:10", "th": "2号厅", "lang": "英语", "tp": "2D", "seqNo": "d18_p1"},
                                ],
                            },
                            {
                                "showDate": "2026-12-19",
                                "plist": [
                                    {"dt": "2026-12-19", "tm": "11:00", "th": "3号厅", "lang": "英语", "tp": "2D", "seqNo": "d19_early"},
                                    {"dt": "2026-12-19", "tm": "14:30", "th": "1号IMAX厅", "lang": "英语", "tp": "IMAX2D", "seqNo": "d19_p1"},
                                    {"dt": "2026-12-19", "tm": "20:05", "th": "3号厅", "lang": "英语", "tp": "2D", "seqNo": "d19_late"},
                                ],
                            },
                        ],
                    }
                ],
            },
        }
        slots = [
            TimeSlot(date="2026-12-16", time_start="19:00", time_end="", label="12.16 晚19点后"),
            TimeSlot(date="2026-12-17", time_start="19:00", time_end="", label="12.17 晚19点后"),
            TimeSlot(date="2026-12-18", time_start="19:00", time_end="", label="12.18 晚19点后"),
            TimeSlot(date="2026-12-19", time_start="13:00", time_end="20:00", label="12.19 13:00~20:00"),
        ]
        target = TargetConfig(
            id="t-pref",
            cinema_id=37534,
            cinema_name="MOViE MOViE 影城（前滩太古里店）",
            movie_id=1474442,
            movie_name="复仇者联盟5",
            preferred_slots=slots,
            only_notify_preferred=False,
        )
        snap = parse_cinema_detail(payload)
        res = evaluate_target(target, snap, {"targets": {}})
        self.assertEqual(len(res.new_sessions), 8)
        self.assertEqual(
            [s.seq_no for s in res.new_preferred_sessions],
            ["d16_p1", "d16_p2", "d17_p1", "d18_p1", "d19_p1"],
        )
        self.assertEqual(
            [s.seq_no for s in res.new_other_sessions],
            ["d16_early", "d19_early", "d19_late"],
        )

        notif = build_new_sessions_notification(res, "2026-12-06 18:00:00")
        self.assertTrue(notif.is_high_priority)
        self.assertIn("🎯《复仇者联盟5》开票", notif.title)
        self.assertIn("重点5场", notif.title)
        self.assertIn("12-16: 🔥19:00IMAX2D 🔥22:15IMAX2D", notif.plain_text)
        self.assertIn("12-19: 🔥14:30IMAX2D", notif.plain_text)
        self.assertIn("另有其他时段3场", notif.plain_text)

        # Strict mode only keeps the 5 preferred sessions
        strict_target = TargetConfig(
            id="t-strict",
            cinema_id=37534,
            cinema_name="MOViE MOViE 影城（前滩太古里店）",
            movie_id=1474442,
            movie_name="复仇者联盟5",
            preferred_slots=slots,
            only_notify_preferred=True,
        )
        strict_res = evaluate_target(strict_target, snap, {"targets": {}})
        self.assertEqual(len(strict_res.new_sessions), 5)
        self.assertEqual(len(strict_res.new_other_sessions), 0)

    def test_state_persistence_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "nested" / "state.json"
            self.assertEqual(load_state(p), {"targets": {}})
            sample = {"targets": {"a": {"seen_sessions": {"1": {"date": "2026-12-16"}}}}}
            save_state(p, sample)
            self.assertEqual(load_state(p), sample)

    def test_test_notification_content(self) -> None:
        cfg_path = Path(__file__).resolve().parent.parent / "config.json"
        cfg = load_config(cfg_path)
        payload = build_test_notification(cfg, [(cfg.targets[0], "猫眼连通✅")])
        self.assertTrue(payload.is_test)
        self.assertIn("[测试]", payload.title)
        self.assertIn("IMAX监控正常", payload.title)
        self.assertIn("仅IMAX", payload.plain_text)
        self.assertIn("MOViE MOViE", payload.plain_text)
        self.assertIn("12.16 晚19点后", payload.plain_text)
        self.assertIn("https://m.maoyan.com/shows/37534?movieId=1474442", payload.url)

    def test_normalize_bark_url(self) -> None:
        self.assertEqual(
            normalize_bark_url("https://api.day.app/AbCdEf/title/body?group=example&ttl=600"),
            "https://api.day.app/AbCdEf",
        )
        self.assertEqual(
            normalize_bark_url("curl -X GET 'https://api.day.app/AbCdEf/title/body?group=example&ttl=600'"),
            "https://api.day.app/AbCdEf",
        )
        self.assertEqual(
            normalize_bark_url("https://bark.example.com/sub/AbCdEf/title/body?group=x"),
            "https://bark.example.com/sub/AbCdEf",
        )
        self.assertEqual(
            normalize_bark_url("https://api.day.app/AbCdEf/"),
            "https://api.day.app/AbCdEf",
        )

    def test_notifiers_factory_and_signatures(self) -> None:
        env = {
            "BARK_URL": "https://api.day.app/TestKey/",
            "FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/abc",
            "FEISHU_SECRET": "sec",
            "WECOM_WEBHOOK": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
            "DINGTALK_WEBHOOK": "https://oapi.dingtalk.com/robot/send?access_token=abc",
            "DINGTALK_SECRET": "SECabc",
            "SERVERCHAN_KEY": "sctp1234tXYZ",
            "PUSHPLUS_TOKEN": "tok",
            "NTFY_TOPIC_URL": "https://ntfy.sh/demo-topic",
            "SMTP_HOST": "smtp.qq.com",
            "SMTP_USER": "a@qq.com",
            "SMTP_PASS": "authcode",
            "EMAIL_TO": "b@qq.com",
        }
        notifiers = build_notifiers_from_env(env)
        self.assertEqual(len(notifiers), 8)
        self.assertTrue(len(compute_feishu_sign("sec", "1700000000")) > 10)
        self.assertTrue(len(compute_dingtalk_sign("SECabc", "1700000000000")) > 10)
        self.assertEqual(
            ServerChanNotifier("sctp1234tXYZ")._endpoint(),
            "https://1234.push.ft07.com/send/sctp1234tXYZ.send",
        )
        self.assertEqual(
            ServerChanNotifier("SCT99999")._endpoint(),
            "https://sctapi.ftqq.com/SCT99999.send",
        )

    def test_dispatch_mocked(self) -> None:
        payload = NotificationPayload(
            title="测试标题",
            plain_text="测试正文",
            markdown_text="**测试正文**",
            url="https://m.maoyan.com/shows/37534",
            is_test=True,
        )
        with mock.patch("src.notifiers._post_json", return_value={"code": 200}) as mocked:
            results = dispatch_notifications([BarkNotifier("https://api.day.app/key")], payload)
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0].success)
            sent_url, sent_body = mocked.call_args[0]
            self.assertEqual(sent_url, "https://api.day.app/key")
            self.assertEqual(sent_body["url"], "https://m.maoyan.com/shows/37534")

        with mock.patch("src.notifiers._post_json", return_value={"code": 0}) as mocked:
            results = dispatch_notifications([FeishuNotifier("https://open.feishu.cn/hook/1", "s")], payload)
            self.assertTrue(results[0].success)
            _, sent_body = mocked.call_args[0]
            self.assertIn("sign", sent_body)
            self.assertEqual(sent_body["msg_type"], "interactive")

    def test_loop_mode_stops_early_on_blocked_and_respects_duration(self) -> None:
        cfg_path = str(Path(__file__).resolve().parent.parent / "config.json")
        with tempfile.TemporaryDirectory() as tmp:
            state_path = str(Path(tmp) / "state.json")

            # 1) Stops immediately on MaoyanBlockedError instead of hammering
            with (
                mock.patch("main.MaoyanClient.fetch_cinema_snapshot", side_effect=MaoyanBlockedError("blocked")) as fetch_mock,
                mock.patch("main.time.sleep") as sleep_mock,
            ):
                rc = cli_main.main(
                    ["--config", cfg_path, "--state", state_path, "run", "--interval", "60", "--duration", "270"]
                )
                self.assertEqual(rc, 1)
                self.assertEqual(fetch_mock.call_count, 1)
                sleep_mock.assert_not_called()

            # 2) Runs multiple rounds up to duration and sleeps between them
            empty_snap = parse_cinema_detail(
                {"cinemaId": "37534", "showData": {"cinemaId": 37534, "cinemaName": "MOViE MOViE", "movies": []}}
            )
            clock = {"t": 0.0}

            def fake_monotonic() -> float:
                return clock["t"]

            def fake_sleep(sec: float) -> None:
                clock["t"] += sec

            with (
                mock.patch("main.MaoyanClient.fetch_cinema_snapshot", return_value=empty_snap) as fetch_mock,
                mock.patch("main.time.monotonic", side_effect=fake_monotonic),
                mock.patch("main.time.sleep", side_effect=fake_sleep),
                mock.patch("main.random.uniform", return_value=0.0),
            ):
                rc = cli_main.main(
                    ["--config", cfg_path, "--state", state_path, "run", "--dry-run", "--interval", "60", "--duration", "270"]
                )
                self.assertEqual(rc, 0)
                self.assertEqual(fetch_mock.call_count, 5)


if __name__ == "__main__":
    unittest.main()
