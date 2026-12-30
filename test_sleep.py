import unittest
from datetime import datetime, timedelta
from unittest.mock import patch, Mock

import app
import wake
import locked_chat as lc


class SleepTests(unittest.TestCase):
    def setUp(self):
        self.settings = dict(app.DEFAULT_SETTINGS, notify=False, idle_wait=0)
        self.task = app.Task.parse(dict(name="test", targets=["test"], messages=["hello"],
                                        schedule=dict(type="daily", time="09:00")), 0)

    @patch("wake.wechat.keep_awake")
    def test_timer_and_warmup(self, keep):
        plan = wake.WakePlan()
        plan.enable = Mock()
        plan.arm = Mock()
        due = datetime.now() + timedelta(minutes=10)
        plan.sync(due, self.settings)
        plan.arm.assert_called_with(due - timedelta(seconds=120))
        keep.assert_called_with(False, False)
        due = datetime.now() + timedelta(seconds=45)
        plan.sync(due, self.settings)
        plan.arm.assert_called_with(due - timedelta(seconds=12))
        keep.assert_called_with(True, False)
        plan.sync(None, self.settings)
        keep.assert_called_with(False)

    @patch("wake.wechat.keep_awake")
    def test_fallback(self, keep):
        plan = wake.WakePlan()
        plan.enable = Mock(side_effect=OSError("test"))
        plan.sync(datetime.now() + timedelta(hours=1), self.settings)
        keep.assert_called_with(True, False)

    @patch("locked_chat.locked", return_value=True)
    @patch("locked_chat.LockedChat")
    def test_uncertain(self, chat, locked):
        client = Mock()
        chat.return_value.send.side_effect = lc.w.WeChatError(lc.UNCERTAIN)
        failures = []
        self.assertFalse(app.run_task(self.task, self.settings, client, failures=failures))
        client.send.assert_not_called()
        chat.return_value.send.assert_called_once()
        service = app.SchedulerService()
        service.settings = self.settings
        service._on_failures(self.task, datetime.now(), failures)
        self.assertFalse(service.retry_queue)

    def test_mixed_retry(self):
        service = app.SchedulerService()
        service.settings = self.settings
        service._on_failures(self.task, datetime.now(), [("a","offline"),("b","offline")])
        item = service.retry_queue[0]
        item.next_at = datetime.now()
        def fail(*args, failures, **kwargs):
            failures.extend([("a",lc.UNCERTAIN),("b","offline")])
        with patch("app.run_task", side_effect=fail):
            service._tick_retries()
        self.assertEqual(item.task.targets, ["b"])

    @patch("locked_chat.locked", return_value=True)
    def test_guard_draft_and_target(self, locked):
        client = Mock(send_key="enter")
        main = Mock()
        with patch("wechat.find_main_window", return_value=main):
            chat = lc.LockedChat(client, "test")
            chat.open = Mock()
            client.current_chat.return_value = "test"
            field = client._input_field.return_value
            for name in ("other", "test"):
                field.Name = name
                field.GetValuePattern.return_value.Value = "draft"
                with self.assertRaises(lc.w.WeChatError):
                    chat.send(["hello"], [])
            field.GetValuePattern.return_value.SetValue.assert_not_called()

    @patch("locked_chat.locked", return_value=False)
    @patch("wechat.ClipboardKeeper")
    @patch("wechat.ForegroundKeeper")
    def test_unlocked(self, *_):
        client = Mock()
        self.assertTrue(app.run_task(self.task, self.settings, client))
        client.send.assert_called_once_with("test", ["hello"], [])

    @patch("locked_chat.locked", return_value=True)
    @patch("locked_chat.time.sleep", return_value=None)
    def test_locked_search_recovers_focus_and_clicks_popover(self, *_):
        main = Mock(hwnd=100, pid=200, iconic=True)
        client = Mock(send_key="enter", search_timeout=2.0)
        sessions = Mock()
        sessions.Exists.return_value = False
        client._root.return_value.ListControl.return_value = sessions
        box = Mock()
        focus_state = {"focused": False}
        type(box).HasKeyboardFocus = property(lambda self: focus_state["focused"])
        vp = Mock(Value="")
        def set_val(v):
            vp.Value = v
            return True
        vp.SetValue.side_effect = set_val
        box.GetValuePattern.return_value = vp
        client._search_box.return_value = box

        matched = {"ok": False}
        item = Mock(AutomationId="search_item_朝曦", ClassName="mmui::SearchContentCellView", Name="朝曦")

        with patch("wechat.find_main_window", return_value=main), \
             patch("locked_chat.w.user32.PostMessageW", return_value=1) as post_msg:
            def activate_focus(*args):
                if args[1] == lc.WM_SETFOCUS:
                    focus_state["focused"] = True
                return 1
            post_msg.side_effect = activate_focus

            chat = lc.LockedChat(client, "朝曦")
            chat.matches = Mock(side_effect=lambda: matched["ok"])
            chat._search_result = Mock(return_value=(item, 999))
            def fake_click(hwnd, it):
                self.assertEqual(hwnd, 999)
                self.assertIs(it, item)
                matched["ok"] = True
                vp.Value = ""
                return True
            chat._post_click = Mock(side_effect=fake_click)

            chat.open()

        chat._post_click.assert_called_once_with(999, item)
        self.assertTrue(any(c.args[1] == lc.WM_ACTIVATE for c in post_msg.call_args_list))
        self.assertTrue(any(c.args[1] == lc.WM_SETFOCUS for c in post_msg.call_args_list))


import return_sleep as rs


class ReturnTests(unittest.TestCase):
    def setUp(self):
        self.plan = rs.ReturnSleep()
        self.alarm = Mock()
        self.now = datetime.now()
        self.alarm.when = self.now
        self.alarm.armed_at = self.now - timedelta(minutes=2)
        self.plan.woke = self.now - timedelta(seconds=10)
        self.plan.clock = 5
        def fake(name, value):
            obj = patch(name, return_value=value)
            self.addCleanup(obj.stop)
            return obj.start()
        self.suspend = fake("return_sleep.suspend", None)
        self.idle = fake("wechat.user_idle_seconds", 100)
        self.locked = fake("locked_chat.locked", True)
        self.keep = fake("wechat.keep_awake", None)
        self.clock = fake("return_sleep.sleep_clock", 5)

    def run_step(self, result=None, due=None):
        return self.plan.after_tasks(result, due, self.alarm, lambda: True)

    def test_countdown(self):
        with patch("return_sleep.time.monotonic", side_effect=[100,100,129,130]):
            self.assertTrue(self.run_step(True))
            self.assertTrue(self.run_step())
            self.suspend.assert_not_called()
            self.assertFalse(self.run_step())
        self.suspend.assert_called_once()
        self.assertTrue(self.suspend.call_args.args[0]())
        self.alarm.close.assert_called_once()

    def test_locked_input_does_not_cancel(self):
        self.plan.woke = self.now - timedelta(seconds=124.431)
        self.idle.return_value = 2.719
        self.assertTrue(self.run_step(True))
        self.idle.return_value = 0
        self.plan.observe(self.alarm)
        self.assertTrue(self.run_step())
        self.plan.deadline = 0
        self.run_step()
        self.suspend.assert_called_once()
        self.assertTrue(self.suspend.call_args.args[0]())
        self.idle.assert_not_called()

    def test_unlock_at_final_check(self):
        self.plan.deadline = 0
        self.run_step()
        self.locked.return_value = False
        self.assertFalse(self.suspend.call_args.args[0]())

    def test_relock_does_not_restart_countdown(self):
        self.plan.woke = self.now - timedelta(seconds=1)
        self.assertTrue(self.run_step(True))
        self.locked.return_value = False
        self.plan.observe(self.alarm)
        self.locked.return_value = True
        self.assertFalse(self.run_step(True))
        self.suspend.assert_not_called()

    def test_unlock_before_event_arrives(self):
        self.plan.woke = None
        self.plan.candidate = (self.now, self.alarm.armed_at, float("inf"))
        self.locked.return_value = False
        self.plan.observe(self.alarm)
        self.assertIsNone(self.plan.candidate)

    def test_clock_rollback(self):
        self.plan.woke = self.now + timedelta(minutes=1)
        self.assertFalse(self.run_step(True))
        self.suspend.assert_not_called()

    def test_unlock_cancels(self):
        self.locked.return_value = False
        self.assertFalse(self.run_step(True))
        self.assertIsNone(self.plan.woke)

    def test_next_and_retry(self):
        self.assertFalse(self.run_step(True, self.now + timedelta(minutes=4)))
        self.assertFalse(self.run_step(False, self.now + timedelta(minutes=3)))
        self.keep.assert_called_with(True, False)
        self.assertTrue(self.run_step(True))
        self.suspend.assert_not_called()

    def test_awake(self):
        self.plan.woke = None
        self.plan.observe(self.alarm)
        self.assertFalse(self.run_step(True))
        self.suspend.assert_not_called()

    @patch("return_sleep.kernel.WaitForSingleObject",return_value=0)
    @patch("return_sleep.last_wake")
    def test_wake_source(self, last, wait):
        for i, owner in enumerate(["", "other.exe", rs.owner_path()]):
            self.clock.return_value += 30
            last.return_value = self.now - timedelta(seconds=20), self.now, owner
            self.plan.observe(self.alarm)
            self.assertEqual(bool(self.plan.woke), i == 2)

    def test_no_future_alarm(self):
        self.plan.deadline = 0
        self.assertFalse(self.run_step(None, self.now + timedelta(hours=1)))
        self.suspend.assert_not_called()

    @patch("return_sleep.subprocess.check_output")
    def test_unicode_device_event(self, query):
        query.return_value = (
            "<Event><EventData><Data Name='SleepTime'>2026-12-20T07:10:35.9444970Z</Data>"
            "<Data Name='WakeTime'>2026-12-20T07:12:12.3619905Z</Data>"
            "<Data Name='WakeSourceText'>Intel USB 可扩展主机控制器</Data>"
            "<Data Name='WakeTimerOwner'/></EventData></Event>"
        ).encode("utf-16")
        slept, woke, owner = rs.last_wake()
        self.assertIn("/uni:true", query.call_args.args[0])
        self.assertLess(slept, woke)
        self.assertEqual(owner, "")

    @patch("return_sleep.kernel.WaitForSingleObject", return_value=0)
    @patch("return_sleep.last_wake")
    def test_delayed_wake_record(self, last, wait):
        self.plan.woke = None
        self.clock.return_value += 60
        last.side_effect = [
            rs.ET.ParseError("invalid token"),
            (self.now - timedelta(hours=1), self.now - timedelta(minutes=30), ""),
            (self.now - timedelta(seconds=80), self.now, rs.owner_path()),
        ]
        for _ in range(2):
            self.plan.observe(self.alarm)
            self.assertIsNone(self.plan.woke)
            self.assertIsNotNone(self.plan.candidate)
        self.plan.observe(self.alarm)
        self.assertTrue(self.run_step(True))
        self.suspend.assert_not_called()

    def test_expired_wake_check_does_not_suspend(self):
        self.plan.woke = None
        self.plan.candidate = (self.now, self.alarm.armed_at, 0)
        self.plan.observe(self.alarm)
        self.assertIsNone(self.plan.candidate)
        self.assertFalse(self.run_step(True))
        self.suspend.assert_not_called()

    @patch("return_sleep.kernel.WaitForSingleObject", return_value=0)
    @patch("return_sleep.last_wake")
    def test_intermediate_sleep_stale_event_waits_for_current_wake(self, last, wait):
        self.plan.woke = None
        armed_at = self.now - timedelta(hours=1, minutes=27)
        self.alarm.armed_at = armed_at
        self.alarm.when = self.now - timedelta(seconds=3)
        # Simulate an earlier manual wake after armed_at, followed by another sleep before this wake.
        self.plan.seen_at = self.now - timedelta(hours=1, minutes=10)
        self.clock.return_value += 4200
        last.side_effect = [
            (armed_at + timedelta(minutes=10), armed_at + timedelta(minutes=15), ""),
            (self.now - timedelta(hours=1, minutes=10), self.now - timedelta(seconds=1), rs.owner_path()),
        ]
        self.plan.observe(self.alarm)
        self.assertIsNone(self.plan.woke)
        self.assertIsNotNone(self.plan.candidate)
        self.plan.observe(self.alarm)
        self.assertEqual(self.plan.woke, self.now - timedelta(seconds=1))
        self.assertIsNone(self.plan.candidate)
        self.assertTrue(self.run_step(True))
        self.suspend.assert_not_called()

    @patch("return_sleep.kernel.WaitForSingleObject", return_value=0)
    @patch("return_sleep.last_wake")
    def test_late_real_wake_still_cancels_immediately(self, last, wait):
        self.plan.woke = None
        self.alarm.armed_at = self.now - timedelta(hours=1)
        self.alarm.when = self.now - timedelta(seconds=120)
        self.plan.seen_at = self.now - timedelta(minutes=30)
        self.clock.return_value += 1800
        last.return_value = (self.now - timedelta(minutes=30), self.now - timedelta(seconds=1), rs.owner_path())
        self.plan.observe(self.alarm)
        self.assertIsNone(self.plan.woke)
        self.assertIsNone(self.plan.candidate)


class PrecisionSendTests(unittest.TestCase):
    def _make_locked_chat(self, text="hello"):
        client = Mock(send_key="enter")
        main = Mock(hwnd=100, pid=200, iconic=False)
        client.current_chat.return_value = "朝曦"
        field = client._input_field.return_value
        field.Name = "朝曦"
        field.HasKeyboardFocus = True
        state = {"val": "", "sent": False}
        vp = Mock()
        type(vp).Value = property(lambda s: state["val"])
        def set_val(v):
            state["val"] = v
            return True
        vp.SetValue.side_effect = set_val
        field.GetValuePattern.return_value = vp
        doc = field.GetTextPattern.return_value.DocumentRange
        doc.GetText.side_effect = lambda n: state["val"]
        btn = client._root.return_value.ButtonControl.return_value
        btn.IsEnabled = True
        return client, main, vp, state

    @patch("locked_chat.locked", return_value=True)
    def test_locked_prestage_waits_for_send_at_and_logs_ms(self, _):
        client, main, vp, state = self._make_locked_chat("预约场地")
        send_at = datetime.now() + timedelta(milliseconds=120)
        enter_times = []

        with patch("wechat.find_main_window", return_value=main), \
             patch("locked_chat.w.user32.PostMessageW", return_value=1) as post_msg:
            def on_post(hwnd, msg, wparam, lparam):
                if msg == lc.WM_KEYDOWN:
                    enter_times.append(datetime.now())
                    state["val"] = ""
                    state["sent"] = True
                return 1
            post_msg.side_effect = on_post

            chat = lc.LockedChat(client, "朝曦")
            chat.open = Mock()
            chat._focus = Mock(return_value=True)
            chat.history = Mock(side_effect=lambda: {(1,): "预约场地"} if state["sent"] else {})

            with self.assertLogs("app", level="INFO") as cm:
                self.assertTrue(chat.send(["预约场地"], [], send_at=send_at))

        self.assertEqual(len(enter_times), 1)
        self.assertGreaterEqual(enter_times[0], send_at)
        self.assertIsNotNone(chat.last_sent_at)
        ts = lc.w.fmt_ms(chat.last_sent_at)
        self.assertTrue(any("锁屏已投递发送键" in line and ts in line for line in cm.output))
        self.assertTrue(any("锁屏发送已核对新增记录" in line and ts in line for line in cm.output))

    @patch("locked_chat.locked", return_value=True)
    def test_locked_prestage_cancel_clears_input_and_skips_enter(self, _):
        client, main, vp, state = self._make_locked_chat("预约场地")
        send_at = datetime.now() + timedelta(seconds=5)
        checks = {"n": 0}
        def cancel():
            checks["n"] += 1
            return checks["n"] >= 3

        with patch("wechat.find_main_window", return_value=main), \
             patch("locked_chat.w.user32.PostMessageW", return_value=1) as post_msg:
            chat = lc.LockedChat(client, "朝曦")
            chat.open = Mock()
            chat._focus = Mock(return_value=True)
            chat.history = Mock(return_value={})
            with self.assertRaises(lc.w.PreSendCancelled):
                chat.send(["预约场地"], [], send_at=send_at, cancel=cancel)

        post_msg.assert_not_called()
        self.assertEqual(state["val"], "")

    @patch("wechat.foreground_is_wechat", return_value=True)
    @patch("wechat.is_screen_locked", return_value=False)
    @patch("wechat.Clipboard.set_text")
    @patch("wechat.press")
    @patch("wechat.auto.GetFocusedControl")
    def test_unlocked_prestage_waits_for_send_at_and_logs_ms(self, focused, press, *_):
        focused.return_value.AutomationId = "chat_input_field"
        client = lc.w.WeChat(action_wait=0)
        client.activate = Mock()
        client.open_chat = Mock()
        client._prepare_input = Mock()
        client.last_message = Mock(return_value="预约场地")
        client.screenshot = Mock(return_value=None)
        label = Mock(Name="朝曦")
        client._chat_label = Mock(return_value=label)

        send_at = datetime.now() + timedelta(milliseconds=120)
        press_times = []
        with patch("wechat.press_combo", side_effect=lambda k: press_times.append(datetime.now())):
            with self.assertLogs("wechat", level="INFO") as cm:
                self.assertTrue(client.send("朝曦", ["预约场地"], send_at=send_at))

        self.assertEqual(len(press_times), 1)
        self.assertGreaterEqual(press_times[0], send_at)
        self.assertIsNotNone(client.last_sent_at)
        ts = lc.w.fmt_ms(client.last_sent_at)
        self.assertTrue(any("已按下发送键" in line and ts in line for line in cm.output))

    @patch("locked_chat.locked", return_value=False)
    @patch("wechat.ClipboardKeeper")
    @patch("wechat.ForegroundKeeper")
    def test_run_task_renders_placeholders_at_send_at(self, *_):
        settings = dict(app.DEFAULT_SETTINGS, notify=False, idle_wait=0)
        task = app.Task.parse(
            dict(name="midnight", targets=["朝曦"], messages=["预约 {date} {time}"],
                 schedule=dict(type="daily", time="00:00")),
            0,
        )
        target_time = datetime.now() + timedelta(hours=1)
        target_time = target_time.replace(microsecond=0)
        client = Mock()
        client.last_sent_at = target_time
        self.assertTrue(app.run_task(task, settings, client, send_at=target_time))
        expected_msg = f"预约 {target_time:%Y-%m-%d} {target_time:%H:%M}"
        called_args, called_kwargs = client.send.call_args
        self.assertEqual(called_args, ("朝曦", [expected_msg], []))
        self.assertEqual(called_kwargs["send_at"], target_time)

    def test_tick_starts_early_and_preserves_slot_on_presend_cancel(self):
        service = app.SchedulerService()
        service.settings = dict(app.DEFAULT_SETTINGS, prepare_seconds=20, notify=False)
        service._mtime = service.config_path.stat().st_mtime if service.config_path.exists() else 0.0
        service._config_changed = Mock(return_value=False)
        service._mark_done = Mock()
        service._on_failures = Mock()
        task = app.Task.parse(
            dict(name="booking", targets=["朝曦"], messages=["hello"],
                 schedule=dict(type="daily", time="00:00")),
            0,
        )
        fire_at = datetime.now() + timedelta(seconds=10)
        task.slot = task.fire = fire_at
        service.tasks = [task]

        with patch("app.run_task", side_effect=lc.w.PreSendCancelled("cancelled")) as run_mock:
            service._tick()

        run_mock.assert_called_once()
        self.assertEqual(run_mock.call_args.kwargs["send_at"], fire_at)
        service._mark_done.assert_not_called()
        service._on_failures.assert_not_called()

        # Dry run should not start early.
        service.dry_run = True
        with patch("app.run_task") as dry_mock:
            service._tick()
        dry_mock.assert_not_called()
