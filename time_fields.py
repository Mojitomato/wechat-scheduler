"""任务表单中的分段日期和时间控件。"""
import calendar
from datetime import datetime, timedelta
from tkinter import messagebox, ttk

from scheduler import ConfigError, parse_datetime, parse_time


class TimeFields(ttk.Frame):
    def __init__(self, master, value, dated=False):
        super().__init__(master)
        self.dated = dated
        self.fields = {}
        value = parse_datetime(value) if dated else parse_time(value)
        parts = [("时", 0, 23), ("分", 0, 59), ("秒", 0, 59)]
        numbers = [value.hour, value.minute, value.second]
        if dated:
            parts = [("年", 1, 9999), ("月", 1, 12), ("日", 1, 31)] + parts
            numbers = [value.year, value.month, value.day] + numbers
        for (label, low, high), number in zip(parts, numbers):
            size = 4 if label == "年" else 2
            first, last = low, high
            if label == "年":
                first, last = max(1, number - 10), min(9999, number + 30)
            choices = [f"{n:0{size}d}" for n in range(first, last + 1)]
            box = ttk.Combobox(self, values=choices, width=size + 1, height=10,
                               justify="center", exportselection=False)
            box.set(f"{number:0{size}d}")
            box.pack(side="left")
            ttk.Label(self, text=label).pack(side="left", padx=(2, 10 if label == "日" else 4))
            self.fields[label] = box
            check = self.register(lambda text, key=label, a=low, b=high, width=size:
                                  self._valid(text, key, a, b, width))
            box.configure(validate="key", validatecommand=(check, "%P"))
            box.bind("<FocusIn>", lambda e: e.widget.selection_range(0, "end"))
            box.bind("<ButtonRelease-1>", self._select, add="+")
            box.bind("<FocusOut>", lambda e, key=label: self._pad(key))
            box.bind("<<ComboboxSelected>>", lambda e: self._refresh_days())
            box.bind("<KeyRelease>", self._advance)
        self._refresh_days()

    def _days(self):
        year, month = (self.fields[key].get() for key in ("年", "月"))
        if year.isdigit() and month.isdigit() and 1 <= int(month) <= 12:
            return calendar.monthrange(int(year), int(month))[1]
        return 31

    def _refresh_days(self):
        if self.dated:
            self.fields["日"].configure(values=[f"{i:02d}" for i in range(1, self._days() + 1)])

    def _valid(self, text, key, low, high, width):
        if not text:
            return True
        if not text.isascii() or not text.isdigit() or len(text) > width:
            return False
        if key == "日":
            high = self._days()
        return int(text) <= high and (len(text) < width or int(text) >= low)

    def _pad(self, key):
        box = self.fields[key]
        text = box.get()
        if key != "年" and len(text) == 1 and (text != "0" or key in "时分秒"):
            box.set(text.zfill(2))
        if key in ("年", "月"):
            self._refresh_days()

    def _select(self, event):
        if "arrow" not in event.widget.identify(event.x, event.y):
            event.widget.selection_range(0, "end")

    def _advance(self, event):
        boxes = list(self.fields.values())
        i = boxes.index(event.widget)
        digit = event.keysym.removeprefix("KP_")
        if len(digit) == 1 and digit in "0123456789" and i + 1 < len(boxes):
            if len(event.widget.get()) == (4 if self.dated and i == 0 else 2):
                boxes[i + 1].focus_set()
                boxes[i + 1].selection_range(0, "end")

    def get(self):
        numbers = []
        for key, box in self.fields.items():
            self._pad(key)
            text = box.get()
            if not text.isascii() or not text.isdigit() or len(text) != (4 if key == "年" else 2):
                box.focus_set()
                raise ConfigError(f"请完整填写「{key}」")
            numbers.append(int(text))
        try:
            value = datetime(*numbers) if self.dated else datetime(2000, 1, 1, *numbers)
        except ValueError:
            raise ConfigError("日期或时间无效，请检查年月日和时分秒") from None
        return value.isoformat(sep=" ") if self.dated else value.time().isoformat()

    def enable(self, enabled):
        for box in self.fields.values():
            box.configure(state="normal" if enabled else "disabled")


class TimeList(ttk.Frame):
    """多组时间共用一行编辑区域，切换时保留每一组的输入。"""
    def __init__(self, master, values, dated=False):
        super().__init__(master)
        self.dated = dated
        self.rows = []
        self.index = 0
        self.selector = ttk.Combobox(self, state="readonly", width=23, postcommand=self._labels)
        self.selector.bind("<<ComboboxSelected>>", lambda e: self.show(self.selector.current()))
        self.remove = ttk.Button(self, text="移除", width=5, command=self.delete)
        ttk.Button(self, text="添加时间", width=9, command=self.add).grid(row=0, column=1, padx=(10, 4))
        for value in values:
            self._append(value)
        self.show(0)

    def _append(self, value):
        row = TimeFields(self, value, self.dated)
        self.rows.append(row)
        for box in row.fields.values():
            for event in ("<FocusOut>", "<<ComboboxSelected>>", "<KeyRelease>", "<<Paste>>"):
                box.bind(event, self._edited, add="+")

    def _edited(self, event):
        if len(self.rows) > 1:
            self.after_idle(self._labels)

    def _labels(self):
        labels = []
        for i, row in enumerate(self.rows):
            pieces = [box.get() for box in row.fields.values()]
            prefix = "-".join(pieces[:3]) + " " if self.dated else ""
            labels.append(f"{i+1}. {prefix}{':'.join(pieces[-3:])}")
        self.selector.configure(values=labels)
        self.selector.current(self.index)

    def show(self, index):
        for row in self.rows:
            row.grid_remove()
        self.index = index
        self.rows[index].grid(row=0, column=0, sticky="w")
        if len(self.rows) > 1:
            self.selector.grid(row=1, column=0, sticky="w", pady=(4, 0))
            self.remove.grid(row=0, column=2)
            self._labels()
        else:
            self.selector.grid_remove()
            self.remove.grid_remove()

    def add(self):
        try:
            current = self.rows[self.index].get()
            dt = parse_datetime(current) if self.dated else datetime.combine(datetime.today(), parse_time(current))
            dt += timedelta(hours=1)
        except ConfigError as exc:
            messagebox.showerror("无法添加时间", str(exc), parent=self.winfo_toplevel())
            return
        except OverflowError:
            dt = current
        self._append(dt if self.dated else dt.time())
        self.show(len(self.rows) - 1)

    def delete(self):
        if len(self.rows) > 1:
            self.rows.pop(self.index).destroy()
            self.show(min(self.index, len(self.rows) - 1))

    def get(self):
        result = []
        for i, row in enumerate(self.rows):
            try:
                result.append(row.get())
            except ConfigError:
                self.show(i)
                raise
        return result
