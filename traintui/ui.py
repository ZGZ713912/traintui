"""Keyboard driven curses UI. Drawing never writes to a session."""

from __future__ import annotations

import curses as c
import os
import time
import unicodedata
from datetime import datetime
from pathlib import Path

from .control import ACTIONS
from .gpu import Devices
from .logs import Tail, clean
from .session import ERRORS, LABEL, RUNNING, discover, snapshot

TEXT, MUTED, CYAN, GREEN, GOLD, RED, SELECT, TOP, BLUE = range(1, 10)
PALETTE = [
    (253, 234),
    (246, 234),
    (80, 234),
    (114, 234),
    (222, 234),
    (210, 234),
    (234, 80),
    (253, 237),
    (111, 234),
]
PAGES = ("概览", "日志", "详情", "帮助")
ACTION_KEYS = {"p": "pause", "r": "resume", "f": "release", "s": "start"}


def duration(seconds):
    if seconds is None:
        return "—"
    h, rem = divmod(int(seconds), 3600)
    return f"{h:02}:{rem // 60:02}:{rem % 60:02}"


def finish(eta):
    if eta is None:
        return "—"
    try:
        return datetime.fromtimestamp(time.time() + eta).strftime("%m-%d %H:%M")
    except (OverflowError, ValueError, OSError):
        return "—"


def width(ch):
    return (
        0 if unicodedata.combining(ch) else (2 if unicodedata.east_asian_width(ch) in "WF" else 1)
    )


def fit(text, space, offset=0):
    out = []
    for ch in text:
        w = width(ch)
        if offset > 0:
            offset -= w
            continue
        if space < w:
            break
        if w or out:
            out.append(ch)
            space -= w
    return "".join(out)


def trend(values, size):
    if not values or size <= 0:
        return ""
    values = list(values)[-size:]
    lo, hi = min(values), max(values)
    if lo == hi:
        return "▄" * len(values)
    return "".join("▁▂▃▄▅▆▇█"[round((v - lo) / (hi - lo) * 7)] for v in values)


def phase_color(s):
    if s.error:
        return RED
    if s.stale or s.requested or s.phase == "paused":
        return GOLD
    if s.phase in RUNNING | {"completed"}:
        return GREEN
    return BLUE


def label(s):
    return LABEL.get(s.phase, s.phase) + (" · 延迟" if s.stale else "")


class Screen:
    def __init__(self, window):
        self.win = window
        self.colors = (
            c.has_colors()
            and c.COLORS >= 8
            and c.COLOR_PAIRS > BLUE
            and "NO_COLOR" not in os.environ
        )
        if self.colors:
            for i, (fg, bg) in enumerate(PALETTE, 1):
                if c.COLORS < 256:
                    fg = [7, 7, 6, 2, 3, 1, 0, 7, 4][i - 1]
                    bg = 6 if i == SELECT else 0
                c.init_pair(i, fg, bg)
            window.bkgd(" ", c.color_pair(TEXT))

    def draw(self, y, x, text, style=TEXT, size=None, bold=False):
        if x < 0 or y < 0 or y >= self.h or x >= self.w:
            return
        space = min(self.w - x, size if size is not None else self.w)
        attr = c.color_pair(style) if self.colors else (c.A_REVERSE if style == SELECT else 0)
        try:
            self.win.addstr(y, x, fit(clean(str(text)), space), attr | (c.A_BOLD if bold else 0))
        except c.error:
            pass

    def clear(self):
        self.h, self.w = self.win.getmaxyx()
        self.win.erase()


class App:
    def __init__(self, roots, states, interval, control, logs=False):
        self.roots, self.states, self.interval, self.control = roots, states, interval, control
        self.devices = Devices()
        self.index = 0
        self.page = int(logs)
        self.worker, self.parent = Tail(), Tail()
        self.notice = ""
        self.scan_at = self.next_poll = 0.0
        self.reset_log()

    def reset_log(self):
        self.source = self.scroll = self.left = 0
        self.query, self.edit, self.frozen = "", None, None

    @property
    def state(self):
        return self.states[self.index] if self.states else None

    @property
    def log(self):
        return self.parent if self.source else self.worker

    def say(self, text, color=GOLD):
        self.notice, self.color, self.until = text, color, time.monotonic() + 10

    def refresh(self, now):
        old = self.state
        roots = [s.root for s in self.states]
        if now >= self.scan_at:
            self.scan_at = now + 30
            try:
                found = discover(self.roots)
                roots = [x for x in roots if x in found] + [x for x in found if x not in roots]
            except ERRORS as exc:
                self.say(str(exc), RED)
        self.states = [snapshot(x) for x in roots]
        self.index = roots.index(old.root) if old and old.root in roots else 0
        s = self.state
        path = s.path if s else None
        if self.worker.path != (path / "worker.log" if path else None):
            if self.edit is not None:
                self.say("运行已切换，筛选已重置")
            self.reset_log()
        self.worker.poll(path / "worker.log" if path else None)
        if self.page == 1 and self.source:
            self.parent.poll(path / "parent.log" if path else None)
        self.next_poll = now + self.interval

    def run(self, win):
        try:
            c.curs_set(0)
        except c.error:
            pass
        c.set_escdelay(40)
        win.keypad(True)
        self.screen = Screen(win)
        while True:
            now = time.monotonic()
            if self.control.pending and now >= self.control.pending.deadline:
                self.control.pending = None
                self.say("确认超时，操作取消")
            result = self.control.poll()
            if result:
                self.say(result[1], GREEN if result[0] else RED)
                self.next_poll = 0
            if now >= self.next_poll:
                self.refresh(now)
                change = self.control.observe(self.states)
                if change:
                    self.say(change[1], GREEN if change[0] else RED)
            self.devices.tick(now)
            self.render()
            timeout = min(
                1 if self.control.job or self.control.pending else 10,
                self.next_poll - time.monotonic(),
            )
            win.timeout(max(20, int(timeout * 1000)))
            try:
                key = win.get_wch()
            except c.error:
                continue
            try:
                if self.key(key):
                    return
            except ERRORS as exc:
                self.say(str(exc), RED)

    def key(self, key):
        s = self.state
        if self.screen.w < 54 or self.screen.h < 15:
            self.control.pending = None
            return key == "q"
        if self.control.pending:
            if key == "y" and s:
                self.control.confirm(s.root)
                self.notice = ""
                self.next_poll = 0
            else:
                self.control.pending = None
                self.say("操作已取消")
            return
        if self.edit is not None:
            if key in ("\n", "\r", c.KEY_ENTER):
                self.query, self.edit, self.scroll, self.frozen = self.edit, None, 0, None
            elif key == "\x1b":
                self.edit = None
            elif key in (c.KEY_BACKSPACE, "\x7f", "\b"):
                self.edit = self.edit[:-1]
            elif isinstance(key, str) and key.isprintable() and len(self.edit) < 120:
                self.edit += key
            return
        if key == "q":
            return True
        if key in ("1", "2", "3", "?", "l", "\x1b"):
            self.page = {"1": 0, "2": 1, "3": 2, "?": 3, "l": 1, "\x1b": 0}[key]
            self.next_poll = 0
        elif key == "m":
            self.devices.enabled = not self.devices.enabled
            self.next_poll = 0
        elif key == "R":
            self.scan_at = self.next_poll = 0
        elif not s:
            return
        elif self.page == 1 and key != "\t":
            self.log_key(key)
        elif key in ("j", c.KEY_DOWN, "\t", "k", c.KEY_UP, c.KEY_BTAB):
            delta = -1 if key in ("k", c.KEY_UP, c.KEY_BTAB) else 1
            self.index = (self.index + delta) % len(self.states)
            self.reset_log()
            self.next_poll = 0
            self.notice = ""
        elif self.page == 0 and key in ("\n", "\r", c.KEY_ENTER):
            self.page = 1
        elif self.page == 0 and key in ACTION_KEYS:
            self.control.ask(s, ACTION_KEYS[key])

    def log_key(self, key):
        if key == "/":
            self.edit = ""
        elif key == "w":
            self.source ^= 1
            self.frozen, self.scroll, self.left = None, 0, 0
            self.next_poll = 0
        elif key in ("G", c.KEY_END) or (key == " " and self.frozen is not None):
            self.frozen, self.scroll = None, 0
        elif key in (c.KEY_LEFT, c.KEY_RIGHT):
            self.left = max(0, min(4096, self.left + (-12 if key == c.KEY_LEFT else 12)))
        elif key in (
            " ",
            "j",
            "k",
            c.KEY_UP,
            c.KEY_DOWN,
            c.KEY_PPAGE,
            c.KEY_NPAGE,
            c.KEY_HOME,
            "g",
        ):
            if self.frozen is None:
                self.frozen = self.log.view(self.query)
            page = max(1, self.screen.h - 7)
            move = {
                c.KEY_UP: 1,
                "k": 1,
                c.KEY_DOWN: -1,
                "j": -1,
                c.KEY_PPAGE: page,
                c.KEY_NPAGE: -page,
                "g": len(self.frozen),
                c.KEY_HOME: len(self.frozen),
            }
            self.scroll = max(
                0, min(self.scroll + move.get(key, 0), max(0, len(self.frozen) - page))
            )

    def render(self):
        screen = self.screen
        screen.clear()
        h, w, d = screen.h, screen.w, screen.draw
        if w < 54 or h < 15:
            self.control.pending = None
            d(0, 0, "请放大终端至 54 × 15 以上 · q 退出", GOLD)
            screen.win.refresh()
            return
        d(0, 0, " " * w, TOP)
        d(0, 0, " ◩ TRAINTUI ", SELECT, bold=True)
        for i, name in enumerate(PAGES):
            d(
                0,
                14 + i * 9,
                f" {'123?'[i]} {name} ",
                CYAN if self.page == i else TOP,
                bold=i == self.page,
            )
        if w >= 74:
            d(
                0,
                w - 22,
                ("只读" if self.control.readonly else "可控") + "  ·  " + time.strftime("%H:%M:%S"),
                TOP,
            )
        s = self.state
        if not s:
            d(3, 2, "未发现会话 · 每 30 秒自动扫描 · R 刷新", GOLD)
            d(5, 2, str(self.roots), MUTED)
        elif self.page == 0:
            self.overview(s)
        elif self.page == 1:
            self.logs(s)
        else:
            self.info(s)
        hints = [
            "↑↓ 切换  ↵ 日志  ? 帮助  q 离开",
            "↑↓ 翻阅  / 筛选  空格 定格  G 跟随  w 切源  Esc 返回",
            "↑↓ 切换  l 日志  Esc 返回  q 离开",
            "Esc 返回  q 离开",
        ][self.page]
        if s and self.page == 0 and not self.control.readonly:
            actions = "  ".join(
                f"{key} {ACTIONS[action][0]}"
                for key, action in ACTION_KEYS.items()
                if action in s.actions
            )
            hints = f"↑↓ 切换  ↵ 日志  {actions}  ? 帮助  q 离开"
        d(h - 1, 0, " " * w, TOP)
        d(h - 1, 1, hints, TOP)
        pending, task = self.control.pending, self.control.task
        if pending:
            for row in range(h - 5, h):
                d(row, 0, " " * w, TOP)
            d(
                h - 5,
                1,
                f"确认{ACTIONS[pending.action][0]}  ·  {pending.state.name}",
                GOLD,
                bold=True,
            )
            d(h - 4, 1, str(pending.state.root)[-(w - 3) :], TOP)
            d(h - 3, 1, pending.hint, TOP)
            d(
                h - 2,
                1,
                f" y 确认  ·  其他键取消  ·  {max(0, int(pending.deadline - time.monotonic() + 1))}s ",
                SELECT,
            )
        elif self.edit is not None:
            d(h - 2, 1, f"/ {self.edit}▏  Enter 应用 · 空串清除", CYAN)
        elif self.control.job:
            d(
                h - 2,
                1,
                f"{task.state.name} · 等待{ACTIONS[task.action][0]}回执 · 退出面板后仍会执行",
                GOLD,
            )
        elif self.notice and time.monotonic() < self.until:
            d(h - 2, 1, self.notice, self.color)
        elif s and (s.error or s.stale or s.requested):
            d(
                h - 2,
                1,
                s.error
                or (
                    "状态超过 120 秒未更新，控制已锁定" if s.stale else f"等待确认 · {s.requested}"
                ),
                GOLD,
            )
        elif self.page == 0 and s:
            d(
                h - 2,
                1,
                self.worker.error
                or f"控制状态 {duration(s.age)} 前  ·  每 {self.interval:g}s 刷新  ·  离开面板不影响训练",
                MUTED,
            )
        screen.win.refresh()

    def overview(self, s):
        h, w, d = self.screen.h, self.screen.w, self.screen.draw
        x = 2
        if w >= 99:
            x = 30
            d(2, 2, f"训练会话  {len(self.states):02}", MUTED, bold=True)
            count = max(1, (h - 6) // 3)
            start = max(0, self.index - count + 1)
            for i, item in enumerate(self.states[start : start + count], start):
                y = 4 + 3 * (i - start)
                active = self.index == i
                d(
                    y,
                    1,
                    (" › " if active else "   ") + item.name,
                    SELECT if active else TEXT,
                    25,
                    active,
                )
                d(y + 1, 4, f"{label(item)}  {item.fraction:.1%}", phase_color(item), 22)
            for y in range(1, h - 2):
                d(y, 27, "│", TOP)
        n = w - x - 2

        def put(y, col, text, style=TEXT, size=None, bold=False):
            if y < h - 2:
                d(y, x + col, text, style, min(n - col, n if size is None else size), bold)

        put(2, 0, f"{self.index + 1}/{len(self.states)}  {s.name}", TEXT, n - 16, True)
        put(2, n - 15, f"● {label(s)}", phase_color(s), bold=True)
        put(
            3,
            0,
            f"{s.device}   ·   {s.envs:,} 环境   ·   seed {s.seed}   ·   PID {s.pid or '—'}",
            MUTED,
        )
        put(5, 0, f"更新   {s.update:,}  /  {s.target:,}", CYAN, bold=True)
        put(5, n - 10, f"{s.fraction:9.2%}", CYAN, bold=True)
        filled = int(n * s.fraction)
        put(6, 0, "─" * n, MUTED)
        put(6, 0, "━" * filled + "╸", CYAN)
        rate, eta, count = self.worker.estimate(s)
        for i, (title, value, color) in enumerate(
            [
                ("累计活动", duration(s.active_s), TEXT),
                ("预计剩余", duration(eta), GOLD),
                ("预计完成", finish(eta), GREEN),
            ]
        ):
            put(8, i * n // 3, title, MUTED)
            put(9, i * n // 3, value, color, bold=True)
        estimate = f"近 {count} 轮中位数" if count else "累计均值"
        put(
            11,
            0,
            (f"{rate:.2f} s/轮 · {estimate}" if rate else "等待更新")
            + "   ·   本次暂停 "
            + duration(s.paused_s),
            MUTED,
        )
        if self.devices.enabled:
            put(12, 0, self.devices.text, BLUE)
        put(13, 0, "训练指标", TEXT, bold=True)
        put(13, 14, f"累计采样  {s.transitions:,}", MUTED)
        if not self.devices.enabled:
            put(13, n - 10, self.devices.text, BLUE)
        metrics = [
            ("Mean reward", "平均奖励"),
            ("Mean episode length", "回合长度"),
            ("Computation", "步数 / 秒"),
            ("Iteration time", "秒 / 轮"),
            ("Mean value_function loss", "价值损失"),
            ("Mean surrogate loss", "策略损失"),
            ("Mean action noise std", "动作噪声"),
        ]
        for i, (key, title) in enumerate(metrics):
            series = self.worker.series.get(key)
            color = (CYAN, GREEN, BLUE, GOLD)[i % 4]
            y = 15 + i
            put(y, 0, title, MUTED)
            put(y, 12, f"{series[-1]:>11.5g}" if series else "          —", TEXT)
            put(y, 27, trend(series, n - 27), color)
        put(
            23,
            0,
            "保存点  " + (Path(s.checkpoint).name if s.checkpoint else "尚无暂停或退出保存点"),
            MUTED,
        )
        if h >= 30:
            put(25, 0, "输出尾部    ↵ 展开", CYAN)
            preview = []
            for line in reversed(self.worker.lines):
                line = line.strip()
                if line and not line.startswith(("Time elapsed:", "ETA:", "---", "###")):
                    preview.append(line)
                    if len(preview) == h - 28:
                        break
            for i, line in enumerate(reversed(preview)):
                put(26 + i, 0, line, MUTED)

    def logs(self, s):
        h, w, d = self.screen.h, self.screen.w, self.screen.draw
        rows = self.frozen if self.frozen is not None else self.log.view(self.query)
        mode = "跟随" if self.frozen is None else f"定格 ↑{self.scroll}"
        d(
            2,
            1,
            f"{'parent' if self.source else 'worker'}.log  ·  {mode}  ·  {s.name}",
            CYAN,
            bold=True,
        )
        d(
            3,
            1,
            f"{len(rows):,} 行  ·  {'最近窗口' if self.log.skipped else '全部'}  ·  筛选 {self.query or '无'}  ·  横移 {self.left}",
            MUTED,
        )
        end = max(0, len(rows) - self.scroll)
        if self.log.error or not rows:
            d(5, 1, self.log.error or ("没有匹配行" if self.query else "暂无输出"), GOLD)
        for i, line in enumerate(rows[max(0, end - (h - 7)) : end]):
            text = line.lower()
            style = (
                RED
                if "error" in text or "traceback" in text
                else GOLD
                if "warn" in text
                else CYAN
                if "learning iteration" in text or "mean reward:" in text
                else TEXT
            )
            d(5 + i, 1, fit(line, w - 2, self.left), style)

    def info(self, s):
        h, w, d = self.screen.h, self.screen.w, self.screen.draw
        if self.page == 2:
            rows = [
                s.name,
                f"{s.architecture} · {s.device} · seed {s.seed}",
                f"运行编号   {s.attempt or '—'}",
                f"状态       {label(s)}  ·  控制序号 {s.sequence}",
                f"本次暂停   {duration(s.paused_s)}",
                f"最近请求   {s.requested or '无待确认操作'}",
                self.devices.text,
                "会话目录",
                str(s.root),
                "最近的暂停或退出保存点",
                s.checkpoint or "—",
                s.error,
            ]
        else:
            rows = [
                "快捷键  /  退出不会暂停训练",
                "Tab 或 ↑↓ 切换会话    R 重新扫描    1 概览    2 日志    3 详情",
                "m 切换全机 GPU 监测，每 15 秒采样一次",
                "概览页操作均需在 10 秒内按 y 确认，其余键取消",
                "p  更新边界暂停，保留显存    r  继续或冷恢复",
                "f  校验保存点后保存退出，释放显存    s  首次启动",
                "冷恢复保留学习状态，重新建立物理回合和观测历史",
                "日志  /  输入关键词后回车筛选，空串清除",
                "空格 定格或跟随    ↑↓ 逐行    PgUp / PgDn 翻页    ←→ 横移",
                "g 窗口首行    G 跟随    w 切换 worker / parent",
                "剩余时间按近 20 轮耗时中位数估算，暂停及状态过期时隐藏",
                "退出后已确认的操作仍由控制器执行。超时请先核实当前状态。",
            ]
        y = 2
        for i, row in enumerate(rows):
            while row and y < h - 2:
                line = fit(clean(row), w - 4)
                d(y, 2, line, CYAN if i == 0 else TEXT)
                row = row[len(line) :] if line else ""
                y += 1
            if h >= 26:
                y += 1
