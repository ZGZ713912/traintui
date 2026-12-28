"""Opt-in device telemetry. Never initializes CUDA in the UI or the trainer."""

import subprocess
import threading


class Devices:
    def __init__(self):
        self.enabled = False
        self.rows = ()
        self.thread = None
        self.next_at = 0

    def tick(self, now):
        if self.enabled and now >= self.next_at and not (self.thread and self.thread.is_alive()):
            self.thread = threading.Thread(target=self._sample, daemon=True)
            self.thread.start()
            self.next_at = now + 15

    def _sample(self):
        try:
            result = subprocess.run(
                [
                    "nvidia-smi",
                    "--query-gpu=index,utilization.gpu,memory.used,memory.total,temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                timeout=3,
                text=True,
                check=True,
            )
            rows = []
            for line in result.stdout.splitlines():
                index, util, used, total, temp = map(str.strip, line.split(","))
                rows.append(f"GPU {index}  {util}%  ·  {used}/{total} MiB  ·  {temp}°C")
            self.rows = tuple(rows)
        except (OSError, ValueError, subprocess.SubprocessError):
            self.rows = ("未能读取 NVIDIA 设备",)

    @property
    def text(self):
        if not self.enabled:
            return "m 查看显存"
        return "   ".join(self.rows) or "读取 GPU 中…"
