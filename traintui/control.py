"""Explicit user actions only. The installed controller owns all training writes."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from .logs import clean
from .session import ERRORS, State, snapshot

ACTIONS = {
    "pause": ("暂停", "下一更新边界保存并暂停，保留进程和显存"),
    "release": ("释放显存", "暂停并校验保存点，随后保存退出。冷恢复会重置物理回合"),
    "resume": ("继续", "在原进程继续运行"),
    "start": ("启动", "启动新进程，开始使用训练资源"),
}


@dataclass(frozen=True)
class Confirmation:
    state: State
    action: str
    deadline: float

    @property
    def hint(self):
        if self.action == "resume" and self.state.phase == "stopped":
            return "冷恢复学习状态，将占用训练资源并重置物理回合和观测历史"
        return ACTIONS[self.action][1]


class Controller:
    def __init__(self, command, readonly):
        self.command = command
        self.readonly = readonly
        self.pending = None
        self.job = None
        self.task = None
        self.cold = None
        self.output = None

    def ask(self, state, action):
        if self.readonly:
            raise ValueError("只读模式，控制已禁用")
        if self.job:
            raise ValueError("请等待上一个控制请求返回")
        if action not in state.actions:
            raise ValueError("当前状态不可执行此操作，请等待状态更新")
        self.pending = Confirmation(state, action, time.monotonic() + 10)

    def confirm(self, selected):
        task, self.pending = self.pending, None
        if self.readonly or self.job or not task or time.monotonic() > task.deadline:
            raise ValueError("确认无效或已过期")
        old = task.state
        current = snapshot(selected)
        if (
            selected != old.root
            or old.attempt != current.attempt
            or old.sequence != current.sequence
            or old.phase != current.phase
            or current.name != old.name
            or task.action not in current.actions
        ):
            raise ValueError("会话或状态已变更，操作取消")
        args = [*self.command, task.action, str(selected), "--json"]
        if task.action != "start":
            args += ["--wait", "600" if task.action == "release" else "120"]
        # A detached helper can finish an approved release even if SSH disconnects.
        # No shell, no commands derived from the session, no signal to the trainer.
        with_output = tempfile.TemporaryFile()  # noqa: SIM115 - closed by poll after the child exits
        try:
            self.job = subprocess.Popen(
                args,
                stdin=subprocess.DEVNULL,
                stdout=with_output,
                stderr=subprocess.STDOUT,
                cwd=Path.home(),
                start_new_session=True,
            )
        except OSError:
            with_output.close()
            raise
        self.task, self.output = task, with_output

    def observe(self, states):
        if self.cold:
            root, attempt = self.cold
            current = next((s for s in states if s.root == root), None)
            if not current or current.error or current.attempt != attempt:
                self.cold = None
                return False, "冷恢复状态变更，请检查会话"
            if current.phase not in ("starting", "initializing") and not current.requested:
                self.cold = None
                return True, f"{current.name} · 新进程已确认，当前更新 {current.update}"
        return None

    def poll(self):
        if not self.job or self.job.poll() is None:
            return None
        code, task = self.job.returncode, self.task
        self.job = None
        with self.output as f:
            f.seek(0)
            text = f.read(512 * 1024).decode(errors="replace")
        caption = f"{task.state.name} · {ACTIONS[task.action][0]}"
        try:
            result = json.loads(text)
            release = result.get("release", {})
            if task.action == "release":
                if (
                    code
                    or release.get("level") != "ok"
                    or result.get("active")
                    or result.get("phase") not in ("stopped", "completed")
                ):
                    return False, caption + " 未确认 · " + clean(
                        release.get("message", "请检查实际状态")
                    )
                return True, caption + " · 已确认进程退出，更新 " + str(result["update"])
            if (
                code == 2
                and task.action == "resume"
                and result.get("active")
                and task.state.phase == "stopped"
                and result.get("attempt") != task.state.attempt
            ):
                self.cold = task.state.root, result["attempt"]
                return True, caption + " · 已提交冷恢复，等待新进程确认"
            if code == 0 and result.get("active"):
                if task.action == "pause" and result["phase"] == "paused":
                    return True, caption + " · 已暂停，显存仍保留"
                if task.action in ("resume", "start"):
                    return True, caption + " · 控制器已接受，请查看运行状态"
            return False, caption + " 未确认，请检查实际状态和日志"
        except ERRORS:
            return False, caption + " · " + (
                clean(text.strip().split("\n")[-1])[:300] or f"退出码 {code}"
            )
