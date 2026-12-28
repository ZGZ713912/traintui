"""Read-only projection of managed Wheelbipe sessions on local Linux filesystems."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import time
from dataclasses import dataclass, replace
from pathlib import Path

LIMIT = 256 * 1024
PROTOCOL = "transformer_rl.training_control.v1"
KIND = "wheelbipe-rsl-managed-v1"
RUNNING = {"collecting", "optimizing", "running", "training"}
ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError)
LABEL = {
    "ready": "待启动",
    "starting": "启动中",
    "initializing": "初始化",
    "running": "训练中",
    "collecting": "采样中",
    "training": "训练中",
    "optimizing": "优化中",
    "checkpointing": "保存中",
    "paused": "已暂停",
    "stopping": "保存退出中",
    "closing": "等待退出回执",
    "stopped": "已保存退出",
    "completed": "已完成",
    "failed": "失败",
    "interrupted": "已中断",
    "unknown": "读取异常",
}


def regular(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise ValueError(f"非常规文件 {path.name}")
    return os.fdopen(fd, "rb")


def read(path, *, optional=False, pin=None):
    try:
        with regular(path) as f:
            data = f.read(LIMIT + 1)
    except FileNotFoundError:
        if optional:
            return {}
        raise
    if len(data) > LIMIT:
        raise ValueError(f"{path.name} 超过大小限制")
    if pin is not None and (
        pin["path"] != str(path)
        or pin["bytes"] != len(data)
        or pin["sha256"] != hashlib.sha256(data).hexdigest()
    ):
        raise ValueError("会话元数据校验失败")
    value = json.loads(data)
    if not isinstance(value, dict):
        raise TypeError(f"{path.name} 格式错误")
    return value


def discover(roots):
    found = set()
    for directory in roots:
        root = Path(directory).expanduser().resolve()
        if not root.is_dir():
            continue
        candidates = [root, root / "session"]
        if not (root / "session.json").exists():
            for path in root.iterdir():
                if path.is_dir() and not path.is_symlink():
                    candidates.extend((path, path / "session"))
        for path in candidates:
            if not path.is_symlink() and (path / "session.pin.json").is_file():
                found.add(path)
    return sorted(found, reverse=True)


def live(identity):
    if not identity:
        return False
    proc = Path("/proc") / str(int(identity["pid"]))
    try:
        info = (proc / "stat").read_text().rsplit(")", 1)[1].split()
        return (
            info[0] not in ("Z", "X")
            and int(info[19]) == identity["start_ticks"]
            and identity["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        )
    except (OSError, IndexError):
        return False


def seconds(value):
    value = float(value)
    if not math.isfinite(value) or not 0 <= value < 1e12:
        raise ValueError("时间值无效")
    return value


@dataclass(frozen=True)
class State:
    root: Path
    name: str
    phase: str = "unknown"
    attempt: str = ""
    update: int = 0
    target: int = 0
    envs: int = 0
    device: str = ""
    seed: int = 0
    architecture: str = ""
    pid: int = 0
    transitions: int = 0
    active_s: float = 0
    paused_s: float = 0
    age: float = 0
    checkpoint: str = ""
    requested: str = ""
    sequence: int = -1
    error: str = ""

    @property
    def path(self):
        if self.attempt:
            return self.root / "attempts" / self.attempt

    @property
    def fraction(self):
        return self.update / self.target if self.target else 0

    @property
    def stale(self):
        return (
            self.phase
            in RUNNING
            | {"paused", "initializing", "checkpointing", "stopping", "closing", "starting"}
            and self.age > 120
        )

    @property
    def actions(self):
        if self.error or self.requested or self.stale:
            return ()
        if self.phase in RUNNING:
            return ("pause", "release")
        if self.phase == "paused":
            return ("resume", "release")
        if self.phase == "stopped":
            return ("resume",)
        if self.phase == "ready":
            return ("start",)
        return ()


def snapshot(root):
    try:
        return _snapshot(root)
    except ERRORS as exc:
        return State(
            root, root.parent.name if root.name == "session" else root.name, error=str(exc)
        )


def _snapshot(root):
    meta = read(root / "session.json", pin=read(root / "session.pin.json"))
    if meta["kind"] != KIND or meta["protocol"] != PROTOCOL:
        raise ValueError("不支持的会话协议")
    base = State(
        root,
        str(meta["name"]),
        "ready",
        target=int(meta["updates"]),
        envs=int(meta["num_envs"]),
        device=str(meta["device"]),
        seed=int(meta["seed"]),
        architecture=str(meta["architecture"]),
    )
    if base.target <= 0:
        raise ValueError("更新预算无效")
    try:
        pointer = read(root / "current.json")
    except FileNotFoundError:
        return base
    attempt = pointer["attempt"]
    if not re.fullmatch(r"[0-9]{4}-[0-9a-f]{12}", attempt):
        raise ValueError("无效的运行编号")
    path = root / "attempts" / attempt
    control = path / "control"
    if control.resolve(strict=True) != control:
        raise ValueError("控制目录路径异常")
    binding = read(path / "request.json")
    if (
        binding["root"] != str(root)
        or binding["attempt"] != str(path)
        or binding["target_update"] != base.target
    ):
        raise ValueError("运行绑定不一致")
    request = read(control / "request.json")
    status = read(control / "status.json", optional=True)
    final = read(control / "result.json", optional=True)
    receipt = read(path / "exit.json", optional=True)
    if (
        not request
        or not binding["token"]
        or any(
            doc and doc.get("token") != binding["token"]
            for doc in (request, status, final, receipt)
        )
    ):
        raise ValueError("回执与当前运行不匹配")
    data = final["summary"] if final else status
    phase = str(data.get("phase", "starting"))
    identity = data.get("identity") or read(path / "launch.json", optional=True)
    error = str(data.get("error") or "")
    if receipt:
        if (
            not final
            or not identity
            or receipt.get("identity") != identity
            or receipt.get("returncode") != 0
            or phase not in ("stopped", "completed")
        ):
            phase, error = "failed", error or "进程异常退出或缺少有效的保存回执，请检查日志"
    elif final:
        phase = "closing"
    elif not live(identity) and (identity or time.time() - binding["submitted_epoch"] > 30):
        phase, error = "interrupted", error or "未找到匹配的进程，请检查日志"
    elif phase in ("stopped", "completed"):
        phase = "closing"
    update = int(data.get("update", binding["start_update"]))
    if not 0 <= update <= base.target:
        raise ValueError("更新计数无效")
    stamp = (control / "status.json").stat().st_mtime if status else binding["submitted_epoch"]
    age = max(0.0, time.time() - stamp)
    active = seconds(data.get("session_active_elapsed_s", binding["prior_active_elapsed_s"]))
    paused = seconds(data.get("paused_elapsed_s", 0))
    if age <= 120:
        if phase in RUNNING:
            active += age
        elif phase == "paused":
            paused += age
    sequence = int(request["sequence"])
    if request["operation"] not in ("pause", "resume", "stop") or sequence < int(
        data.get("ack_sequence", -1)
    ):
        raise ValueError("控制序号或操作无效")
    pending = sequence > int(data.get("ack_sequence", -1)) and not (final or receipt)
    if read(root / "current.json") != pointer:
        raise ValueError("运行切换中")
    return replace(
        base,
        phase=phase,
        attempt=attempt,
        update=update,
        age=age,
        transitions=int(data.get("cumulative_transitions", binding["prior_transitions"])),
        pid=int(identity.get("pid", 0)) if not receipt else 0,
        error=error,
        active_s=active,
        paused_s=paused,
        checkpoint=str(data.get("checkpoint") or ""),
        requested=str(request["operation"]) if pending else "",
        sequence=sequence,
    )
