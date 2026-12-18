"""Linux procfs/cgroup counters and NVIDIA/DRM GPU telemetry, without extra packages."""
from __future__ import annotations

import csv
import os
import platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any


_PCI_VENDORS = {
    "0x10de": "NVIDIA",
    "0x1002": "AMD",
    "0x8086": "Intel",
}


class LinuxResourceSampler:
    """Cross-host & Docker-aware Linux resource sampler (procfs + cgroup v2/v1)."""

    def __init__(
        self,
        proc_root: Path = Path("/proc"),
        cgroup_root: Path = Path("/sys/fs/cgroup"),
    ) -> None:
        self.proc_root = proc_root
        self.cgroup_root = cgroup_root
        self.previous: tuple[int, int] | None = None
        self._prev_cgroup_cpu: tuple[float, int] | None = None

    def _is_containerized(self) -> bool:
        if Path("/.dockerenv").exists() or os.environ.get("CAD_RUNTIME_ENVIRONMENT") == "docker":
            return True
        try:
            cgroup_txt = (self.proc_root / "1" / "cgroup").read_text(encoding="utf-8", errors="ignore")
            return any(tok in cgroup_txt for tok in ("docker", "containerd", "kubepods", "podman"))
        except OSError:
            return False

    def _effective_cpu_count(self) -> float:
        host_cpus = float(os.cpu_count() or 1)
        # cgroup v2: cpu.max -> "<quota> <period>" or "max <period>"
        try:
            raw = (self.cgroup_root / "cpu.max").read_text(encoding="utf-8").strip().split()
            if len(raw) >= 2 and raw[0] != "max":
                quota, period = float(raw[0]), float(raw[1])
                if quota > 0 and period > 0:
                    return min(host_cpus, max(0.25, quota / period))
        except (OSError, ValueError):
            pass
        # cgroup v1: cpu/cpu.cfs_quota_us & cpu.cfs_period_us
        try:
            quota = float((self.cgroup_root / "cpu" / "cpu.cfs_quota_us").read_text(encoding="utf-8").strip())
            period = float((self.cgroup_root / "cpu" / "cpu.cfs_period_us").read_text(encoding="utf-8").strip())
            if quota > 0 and period > 0:
                return min(host_cpus, max(0.25, quota / period))
        except (OSError, ValueError):
            pass
        return host_cpus

    def _cgroup_memory_bounds(self, host_total: int) -> tuple[int, int] | None:
        """Return (limit_bytes, used_bytes) when running inside a memory-capped cgroup container."""
        # cgroup v2
        try:
            max_raw = (self.cgroup_root / "memory.max").read_text(encoding="utf-8").strip()
            if max_raw != "max" and max_raw.isdigit():
                limit = int(max_raw)
                if 0 < limit < host_total:
                    cur = int((self.cgroup_root / "memory.current").read_text(encoding="utf-8").strip())
                    # Subtract reclaimable inactive_file cache if present (matches Docker stats)
                    inactive_file = 0
                    stat_path = self.cgroup_root / "memory.stat"
                    if stat_path.is_file():
                        for line in stat_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                            k, _, v = line.partition(" ")
                            if k == "inactive_file" and v.strip().isdigit():
                                inactive_file = int(v.strip())
                                break
                    used = max(0, cur - inactive_file)
                    return limit, min(limit, used)
        except (OSError, ValueError):
            pass
        # cgroup v1
        try:
            lim_path = self.cgroup_root / "memory" / "memory.limit_in_bytes"
            use_path = self.cgroup_root / "memory" / "memory.usage_in_bytes"
            if lim_path.is_file() and use_path.is_file():
                limit = int(lim_path.read_text(encoding="utf-8").strip())
                if 0 < limit < host_total:
                    used = int(use_path.read_text(encoding="utf-8").strip())
                    return limit, min(limit, max(0, used))
        except (OSError, ValueError):
            pass
        return None

    def _cgroup_cpu_percent(self, effective_cpus: float) -> float | None:
        """Compute container CPU % from cgroup v2 cpu.stat when container has an explicit CPU cap."""
        try:
            stat_path = self.cgroup_root / "cpu.stat"
            if not stat_path.is_file():
                return None
            usage_usec: int | None = None
            for line in stat_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                k, _, v = line.partition(" ")
                if k == "usage_usec" and v.strip().isdigit():
                    usage_usec = int(v.strip())
                    break
            if usage_usec is None:
                return None
            now = time.monotonic()
            pct: float | None = None
            if self._prev_cgroup_cpu is not None:
                dt = now - self._prev_cgroup_cpu[0]
                du = usage_usec - self._prev_cgroup_cpu[1]
                if dt > 0.05 and du >= 0:
                    pct = round(max(0.0, min(100.0, 100.0 * (du / 1_000_000.0) / (dt * max(0.25, effective_cpus)))), 3)
            self._prev_cgroup_cpu = (now, usage_usec)
            return pct
        except (OSError, ValueError):
            return None

    def sample(self) -> dict[str, Any]:
        if not (self.proc_root / "stat").is_file() and not (self.proc_root / "meminfo").is_file():
            return {}
        containerized = self._is_containerized()
        eff_cpus = self._effective_cpu_count()
        host_cpus = float(os.cpu_count() or 1)
        result: dict[str, Any] = {
            "os_platform": "Linux (Docker)" if containerized else f"{platform.system()}",
            "containerized": containerized,
            "cpu_count": round(eff_cpus, 2) if eff_cpus != int(eff_cpus) else int(eff_cpus),
            "memory_scope": "host",
        }

        # 1. CPU percent: prefer cgroup CPU % when container has explicit CPU quota < host, else /proc/stat
        proc_cpu_pct: float | None = None
        try:
            ticks = [int(v) for v in (self.proc_root / "stat").read_text(encoding="utf-8").splitlines()[0].split()[1:9]]
            total, idle = sum(ticks), ticks[3] + ticks[4]
            if self.previous is not None:
                delta = total - self.previous[0]
                if delta > 0:
                    proc_cpu_pct = round(max(0.0, min(100.0, 100.0 * (1.0 - (idle - self.previous[1]) / delta))), 3)
            self.previous = (total, idle)
        except (OSError, ValueError, IndexError):
            pass

        cgroup_pct = self._cgroup_cpu_percent(eff_cpus) if eff_cpus < host_cpus - 0.01 else None
        if cgroup_pct is not None:
            result["cpu_percent"] = cgroup_pct
            result["cpu_scope"] = "cgroup"
        elif proc_cpu_pct is not None:
            result["cpu_percent"] = proc_cpu_pct
            result["cpu_scope"] = "host"

        # 2. Load average (Linux /proc/loadavg)
        try:
            parts = (self.proc_root / "loadavg").read_text(encoding="utf-8").split()
            if len(parts) >= 3:
                result["load_average"] = [round(float(parts[0]), 2), round(float(parts[1]), 2), round(float(parts[2]), 2)]
        except (OSError, ValueError):
            pass

        # 3. Memory (host /proc/meminfo, automatically tightened to cgroup limit if container is capped)
        try:
            memory = self._memory(self.proc_root / "meminfo")
            total = memory["MemTotal"]
            available = memory.get("MemAvailable")
            if available is None:
                available = sum(memory.get(k, 0) for k in ("MemFree", "Buffers", "Cached", "SReclaimable")) - memory.get("Shmem", 0)
            available = max(0, min(total, available))
            cg_mem = self._cgroup_memory_bounds(total)
            if cg_mem is not None:
                cg_limit, cg_used = cg_mem
                cg_avail = max(0, cg_limit - cg_used)
                result.update(
                    memory_total_bytes=cg_limit,
                    memory_available_bytes=min(cg_avail, available),
                    memory_percent=round(100.0 * cg_used / cg_limit, 3) if cg_limit > 0 else 0.0,
                    memory_scope="cgroup",
                )
            elif total > 0:
                result.update(
                    memory_total_bytes=total,
                    memory_available_bytes=available,
                    memory_percent=round(100.0 * (total - available) / total, 3),
                    memory_scope="host",
                )
        except (OSError, ValueError, KeyError):
            pass

        # 4. Backend process RSS
        try:
            status = self._memory(self.proc_root / "self/status")
            result["process_working_set_bytes"] = status.get("VmRSS")
        except (OSError, ValueError):
            pass
        return result

    @staticmethod
    def _memory(path: Path) -> dict[str, int]:
        values: dict[str, int] = {}
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            key, _, raw = line.partition(":")
            parts = raw.split()
            if parts and parts[0].isdigit():
                values[key] = int(parts[0]) * (1024 if len(parts) > 1 and parts[1] == "kB" else 1)
        return values


class GpuSampler:
    """Multi-vendor GPU telemetry: NVIDIA (`nvidia-smi`) with Linux DRM sysfs fallback (AMD/Intel)."""

    def __init__(self, drm_root: Path = Path("/sys/class/drm")) -> None:
        self.drm_root = drm_root
        self._next_sample = 0.0
        self._cached: dict[str, Any] = {"gpus": [], "gpu_status": "unavailable"}

    @staticmethod
    def _find_nvidia_smi() -> str | None:
        hit = shutil.which("nvidia-smi")
        if hit:
            return hit
        for candidate in ("/usr/bin/nvidia-smi", "/usr/local/nvidia/bin/nvidia-smi"):
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        return None

    def _sample_nvidia(self) -> list[dict[str, Any]]:
        executable = self._find_nvidia_smi()
        if not executable:
            return []
        try:
            response = subprocess.run(
                [
                    executable,
                    "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
                    "--format=csv,noheader,nounits",
                ],
                capture_output=True,
                text=True,
                timeout=2,
                check=True,
            )
        except (OSError, subprocess.SubprocessError):
            return []

        devices: list[dict[str, Any]] = []
        for row in csv.reader(response.stdout.splitlines()):
            if len(row) < 4:
                continue

            def _num(value: str) -> float | None:
                try:
                    return float(value.strip())
                except ValueError:
                    return None

            used, total = _num(row[2]), _num(row[3])
            temp = _num(row[4]) if len(row) >= 5 else None
            devices.append(
                {
                    "vendor": "NVIDIA",
                    "name": row[0].strip(),
                    "utilization_percent": _num(row[1]),
                    "memory_used_bytes": int(used * 1024 ** 2) if used is not None else None,
                    "memory_total_bytes": int(total * 1024 ** 2) if total is not None else None,
                    "temperature_c": temp,
                }
            )
        return devices

    def _sample_linux_drm(self) -> list[dict[str, Any]]:
        """Fallback telemetry for AMD/Intel GPUs exposed via Linux /sys/class/drm."""
        if not self.drm_root.is_dir():
            return []
        devices: list[dict[str, Any]] = []
        for card_dir in sorted(self.drm_root.glob("card[0-9]*")):
            if "-" in card_dir.name:
                continue
            dev_dir = card_dir / "device"
            if not dev_dir.is_dir():
                continue
            busy_path = dev_dir / "gpu_busy_percent"
            vram_used_path = dev_dir / "mem_info_vram_used"
            vram_total_path = dev_dir / "mem_info_vram_total"
            if not (busy_path.is_file() or vram_total_path.is_file()):
                continue
            vendor_hex = ""
            try:
                vendor_hex = (dev_dir / "vendor").read_text(encoding="utf-8").strip().lower()
            except OSError:
                pass
            vendor = _PCI_VENDORS.get(vendor_hex, "GPU")
            name = f"{vendor} {card_dir.name}"
            for name_file in ("product_name", "uevent"):
                nf = dev_dir / name_file
                if nf.is_file():
                    try:
                        txt = nf.read_text(encoding="utf-8", errors="ignore").strip()
                        if name_file == "product_name" and txt:
                            name = txt
                            break
                        if name_file == "uevent":
                            for ln in txt.splitlines():
                                if ln.startswith("DRIVER="):
                                    name = f"{vendor} ({ln.split('=', 1)[1]})"
                                    break
                    except OSError:
                        pass

            def _read_int(path: Path) -> int | None:
                try:
                    return int(path.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    return None

            util = _read_int(busy_path)
            vram_used = _read_int(vram_used_path)
            vram_total = _read_int(vram_total_path)
            temp_c: float | None = None
            for tf in sorted(dev_dir.glob("hwmon/hwmon*/temp1_input")):
                raw_t = _read_int(tf)
                if raw_t is not None and raw_t > 0:
                    temp_c = round(raw_t / 1000.0, 1)
                    break

            devices.append(
                {
                    "vendor": vendor,
                    "name": name,
                    "utilization_percent": float(util) if util is not None else None,
                    "memory_used_bytes": vram_used,
                    "memory_total_bytes": vram_total,
                    "temperature_c": temp_c,
                }
            )
        return devices

    def sample(self) -> dict[str, Any]:
        now = time.monotonic()
        if now < self._next_sample:
            return self._cached
        self._next_sample = now + 5.0
        devices = self._sample_nvidia()
        if not devices and os.name != "nt":
            devices = self._sample_linux_drm()
        if devices:
            self._cached = {"gpus": devices, "gpu_status": "ok"}
        else:
            self._cached = {
                "gpus": [],
                "gpu_status": "unavailable",
                "gpu_hint": (
                    "目前為純 CPU 環境或容器未掛載 GPU；CAD 2D/3D 運算不依賴 GPU。"
                    "若 Linux 主機配有 NVIDIA GPU，請改用 docker-compose.gpu.yml 啟用監測。"
                ),
            }
        return self._cached
