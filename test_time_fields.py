import tkinter as tk
import unittest
from unittest.mock import patch
from datetime import datetime
import gui
from scheduler import ConfigError, Schedule
from time_fields import TimeFields, TimeList


class TimeFormTests(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.root.destroy)

    def test_numeric_limits(self):
        row = TimeFields(self.root, "08:01")
        for key, invalid in zip("时分秒", ("24", "60", "99")):
            box = row.fields[key]
            box.delete(0, "end")
            for text in (invalid, "-1", "a", "123", "1:2", " "):
                box.insert(0, text)
                self.assertEqual(box.get(), "")
            box.insert(0, "4")
        self.assertEqual(row.get(), "04:04:04")

    def test_dates(self):
        row = TimeFields(self.root, datetime(2028, 2, 29, 23, 59, 58), True)
        self.assertEqual(row.get(), "2028-02-29 23:59:58")
        row.fields["年"].set("2027")
        row._refresh_days()
        self.assertEqual(len(row.fields["日"]["values"]), 28)
        with self.assertRaises(ConfigError):
            row.get()
        row.fields["日"].current(27)
        self.assertEqual(row.get(), "2027-02-28 23:59:58")

    def test_multiple(self):
        group = TimeList(self.root, [1290, "23:45:12"])
        group.show(1)
        group.add()
        self.assertEqual(group.get(), ["21:30:00", "23:45:12", "00:45:12"])
        group.delete()
        group.show(0)
        group.delete()
        self.assertEqual(group.get(), ["23:45:12"])

    def test_dialog(self):
        schedules = [
            dict(type="once", at=["2028-02-29 01:02", "2029-01-01 00:00:59"]),
            dict(type="daily", time=["00:01", "12:13:14"]),
            dict(type="weekly", days=[2, 5], time=["08:00"]),
            dict(type="monthly", days=[1, 31], time=["07:23"]),
            dict(type="interval", minutes=10, between=["22:04:33", "06:00"]),
            dict(type="interval", minutes=15),
        ]
        with patch.object(gui.TaskDialog, "wait_visibility"), patch.object(gui.TaskDialog, "grab_set"):
            for schedule in schedules:
                dialog = gui.TaskDialog(self.root, {"schedule": schedule}, [])
                for kind in list(gui.TYPE_LABELS) + [schedule["type"]]:
                    dialog.v_type.set(gui.TYPE_LABELS[kind])
                    dialog._show_type()
                self.assertEqual(Schedule.parse(dialog._collect()["schedule"]), Schedule.parse(schedule))
                dialog.destroy()
