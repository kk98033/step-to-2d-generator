"""Linux procfs counters and optional NVIDIA telemetry, without extra packages."""
from __future__ import annotations

import csv
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any


class LinuxResourceSampler:
    def __init__(self, proc_root: Path = Path('/proc')) -> None:
        self.proc_root = proc_root
        self.previous: tuple[int, int] | None = None

    def sample(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        try:
            # guest and guest_nice are already included in user/nice.
            ticks = [int(v) for v in (self.proc_root / 'stat').read_text().splitlines()[0].split()[1:9]]
            total, idle = sum(ticks), ticks[3] + ticks[4]
            if self.previous is not None:
                delta = total - self.previous[0]
                if delta > 0:
                    result['cpu_percent'] = round(max(0., min(100., 100. * (1 - (idle - self.previous[1]) / delta))), 3)
            self.previous = (total, idle)
        except (OSError, ValueError, IndexError):
            pass
        try:
            memory = self._memory(self.proc_root / 'meminfo')
            total = memory['MemTotal']
            available = memory.get('MemAvailable')
            if available is None:
                available = sum(memory.get(k, 0) for k in ('MemFree', 'Buffers', 'Cached', 'SReclaimable')) - memory.get('Shmem', 0)
            available = max(0, min(total, available))
            if total > 0:
                result.update(memory_total_bytes=total, memory_available_bytes=available,
                              memory_percent=round(100. * (total - available) / total, 3))
        except (OSError, ValueError, KeyError):
            pass
        try:
            status = self._memory(self.proc_root / 'self/status')
            result['process_working_set_bytes'] = status.get('VmRSS')
            # VmData is not a Windows Private Bytes equivalent.
        except (OSError, ValueError):
            pass
        return result

    @staticmethod
    def _memory(path: Path) -> dict[str, int]:
        values = {}
        for line in path.read_text().splitlines():
            key, _, raw = line.partition(':')
            parts = raw.split()
            if parts and parts[0].isdigit():
                values[key] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1] == 'kB' else 1)
        return values


class GpuSampler:
    def __init__(self) -> None:
        self._next_sample = 0.
        self._cached: dict[str, Any] = {'gpus': [], 'gpu_status': 'unavailable'}

    def sample(self) -> dict[str, Any]:
        now = time.monotonic()
        if now < self._next_sample:
            return self._cached
        self._next_sample = now + 5
        executable = shutil.which('nvidia-smi')
        self._cached = {'gpus': [], 'gpu_status': 'unavailable'}
        if not executable:
            return self._cached
        try:
            response = subprocess.run(
                [executable, '--query-gpu=name,utilization.gpu,memory.used,memory.total', '--format=csv,noheader,nounits'],
                capture_output=True, text=True, timeout=2, check=True,
            )
            devices = []
            for row in csv.reader(response.stdout.splitlines()):
                if len(row) != 4:
                    continue
                def number(value: str) -> float | None:
                    try:
                        return float(value.strip())
                    except ValueError:
                        return None
                used, total = number(row[2]), number(row[3])
                devices.append({'name': row[0].strip(), 'utilization_percent': number(row[1]),
                                'memory_used_bytes': int(used * 1024 ** 2) if used is not None else None,
                                'memory_total_bytes': int(total * 1024 ** 2) if total is not None else None})
            self._cached = {'gpus': devices, 'gpu_status': 'ok' if devices else 'unavailable'}
        except (OSError, subprocess.SubprocessError):
            pass
        return self._cached
