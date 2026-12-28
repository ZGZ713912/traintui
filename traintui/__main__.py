from __future__ import annotations

import argparse
import curses
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from .control import Controller
from .logs import Tail, clean
from .session import ERRORS, LABEL, RUNNING, discover, read, snapshot
from .ui import App, duration


def main(argv=None):
    parser = argparse.ArgumentParser(prog="traintui", description="Wheelbipe 托管训练监控和控制台")
    parser.add_argument(
        "paths", nargs="*", type=Path, help="会话、包含 session 的目录或 runs 根目录"
    )
    parser.add_argument("--read-only", action="store_true", help="完全禁用训练控制")
    parser.add_argument("--interval", type=float, default=2, help="刷新间隔 0.5–60 秒，默认 2")
    parser.add_argument("--logs", action="store_true", help="直接进入所选会话的日志")
    parser.add_argument("--once", action="store_true", help="打印一次只读快照")
    parser.add_argument("--json", action="store_true", help="打印只读 JSON 快照")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        / "traintui/config.json",
    )
    args = parser.parse_args(argv)
    if not 0.5 <= args.interval <= 60:
        parser.error("--interval 需要在 0.5–60 之间")
    try:
        config = read(args.config, optional=args.config == parser.get_default("config"))
        roots = args.paths or config.get("roots", ["runs"])
        command = config.get("controller", ["trainctl", "wheelbipe"])
        if not (
            isinstance(roots, list)
            and isinstance(command, list)
            and command
            and all(isinstance(item, str) and item for item in command)
        ):
            raise ValueError("请检查配置中的 roots 与 controller 数组")
        states = [snapshot(root) for root in discover(roots)]
        states.sort(key=lambda s: (s.phase not in RUNNING, not s.pid))
        once = (
            args.json
            or args.once
            or not (sys.stdin.isatty() and sys.stdout.isatty())
            or os.environ.get("TERM") == "dumb"
        )
        if once:
            reports = []
            for state in states:
                tail = Tail()
                tail.poll(state.path / "worker.log" if state.path else None)
                rate, eta, samples = tail.estimate(state)
                reports.append(
                    dict(
                        asdict(state),
                        root=str(state.root),
                        eta_s=eta,
                        seconds_per_update=rate,
                        samples=samples,
                        metrics={k: v[-1] for k, v in tail.series.items()},
                        log_error=tail.error,
                    )
                )
                if not args.json:
                    print(
                        clean(
                            f"{state.name}  {LABEL.get(state.phase, state.phase)}  {state.update:,}/{state.target:,}  {state.fraction:.2%}  活动 {duration(state.active_s)}  剩余 {duration(eta)}  {state.error}"
                        )
                    )
            if args.json:
                print(json.dumps(reports, ensure_ascii=False, indent=2))
            if not reports:
                print("未发现托管会话，请指定 runs 或 session 目录", file=sys.stderr)
            return 0 if reports and not any(s.error for s in states) else 1
        controller = Controller(command, args.read_only or config.get("read_only", False))
        curses.wrapper(App(roots, states, args.interval, controller, args.logs).run)
        return 0
    except KeyboardInterrupt:
        return 130
    except ERRORS + (curses.error,) as exc:
        print("traintui · " + clean(str(exc)), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
