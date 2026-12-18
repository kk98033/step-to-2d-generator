import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from web_app.backend.linux_resource_sampler import GpuSampler, LinuxResourceSampler


class LinuxSamplerTests(unittest.TestCase):
    def test_cpu_delta_excludes_guest_and_memory_uses_available(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'self').mkdir()
            (root / 'self/status').write_text('VmRSS: 100 kB\n')
            (root / 'meminfo').write_text('MemTotal: 1000 kB\nMemAvailable: 400 kB\n')
            (root / 'stat').write_text('cpu 100 0 100 800 0 0 0 0 100 0\n')
            sampler = LinuxResourceSampler(root)
            first = sampler.sample()
            self.assertNotIn('cpu_percent', first)
            self.assertEqual(first['memory_percent'], 60)
            self.assertEqual(first['memory_available_bytes'], 400 * 1024)
            self.assertEqual(first['process_working_set_bytes'], 100 * 1024)
            (root / 'stat').write_text('cpu 120 0 110 870 0 0 0 0 120 0\n')
            self.assertEqual(sampler.sample()['cpu_percent'], 30)

    def test_missing_proc_does_not_report_fake_zero(self):
        with tempfile.TemporaryDirectory() as folder:
            self.assertEqual(LinuxResourceSampler(Path(folder)).sample(), {})

    @patch('web_app.backend.linux_resource_sampler.shutil.which', return_value='/usr/bin/nvidia-smi')
    @patch('web_app.backend.linux_resource_sampler.subprocess.run')
    def test_gpu_multiple_devices_and_cache(self, run, which):
        run.return_value = SimpleNamespace(stdout='RTX, 25, 100, 1000\nOther, [N/A], [N/A], 2000\n')
        sampler = GpuSampler()
        result = sampler.sample()
        self.assertEqual(result['gpus'][0]['utilization_percent'], 25)
        self.assertEqual(result['gpus'][0]['memory_used_bytes'], 100 * 1024 ** 2)
        self.assertIsNone(result['gpus'][1]['utilization_percent'])
        self.assertEqual(sampler.sample(), result)
        self.assertEqual(run.call_count, 1)

    @patch('web_app.backend.linux_resource_sampler.shutil.which', return_value='/usr/bin/nvidia-smi')
    @patch('web_app.backend.linux_resource_sampler.subprocess.run', side_effect=subprocess.TimeoutExpired('nvidia-smi', 2))
    def test_gpu_timeout_is_unavailable(self, run, which):
        self.assertEqual(GpuSampler().sample()['gpu_status'], 'unavailable')

    def test_docker_cgroup_v2_memory_cap_and_loadavg(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            proc = root / 'proc'
            cg = root / 'cgroup'
            (proc / 'self').mkdir(parents=True)
            cg.mkdir(parents=True)
            # Host has 64 GB, but Docker cgroup v2 caps container to 8 GB with 2 GB active + 512 MB inactive_file
            (proc / 'meminfo').write_text('MemTotal: 67108864 kB\nMemAvailable: 50000000 kB\n')
            (proc / 'stat').write_text('cpu 100 0 100 800 0 0 0 0 0 0\n')
            (proc / 'loadavg').write_text('1.25 0.90 0.75 2/412 991\n')
            (cg / 'memory.max').write_text(str(8 * 1024 ** 3))
            (cg / 'memory.current').write_text(str(2560 * 1024 ** 2))
            (cg / 'memory.stat').write_text(f'inactive_file {512 * 1024 ** 2}\n')
            (cg / 'cpu.max').write_text('400000 100000\n')
            sampler = LinuxResourceSampler(proc_root=proc, cgroup_root=cg)
            sample = sampler.sample()
            self.assertEqual(sample['memory_scope'], 'cgroup')
            self.assertEqual(sample['memory_total_bytes'], 8 * 1024 ** 3)
            self.assertEqual(sample['memory_percent'], 25.0)
            self.assertEqual(sample['load_average'], [1.25, 0.9, 0.75])
            self.assertLessEqual(sample['cpu_count'], 4)

    def test_linux_drm_amd_gpu_fallback(self):
        with tempfile.TemporaryDirectory() as folder:
            drm = Path(folder)
            dev = drm / 'card0' / 'device'
            hw = dev / 'hwmon' / 'hwmon0'
            hw.mkdir(parents=True)
            (dev / 'vendor').write_text('0x1002\n')
            (dev / 'product_name').write_text('AMD Radeon Pro W7600\n')
            (dev / 'gpu_busy_percent').write_text('42\n')
            (dev / 'mem_info_vram_used').write_text(str(2 * 1024 ** 3))
            (dev / 'mem_info_vram_total').write_text(str(8 * 1024 ** 3))
            (hw / 'temp1_input').write_text('63500\n')
            sampler = GpuSampler(drm_root=drm)
            with patch('web_app.backend.linux_resource_sampler.shutil.which', return_value=None), \
                 patch('web_app.backend.linux_resource_sampler.os.path.isfile', return_value=False), \
                 patch('web_app.backend.linux_resource_sampler.os.name', 'posix'):
                res = sampler.sample()
            self.assertEqual(res['gpu_status'], 'ok')
            self.assertEqual(len(res['gpus']), 1)
            self.assertEqual(res['gpus'][0]['vendor'], 'AMD')
            self.assertEqual(res['gpus'][0]['utilization_percent'], 42.0)
            self.assertEqual(res['gpus'][0]['temperature_c'], 63.5)

    def test_windows_dxf_path_resolves_in_linux_mount(self):
        from web_app.backend import v3_aag_api
        with tempfile.TemporaryDirectory() as folder:
            ref_dir = Path(folder) / 'temp_dxf_cache_ref'
            ref_dir.mkdir(parents=True)
            target = ref_dir / '2AC085010H-R00.dxf'
            target.write_text('0\nEOF\n', encoding='utf-8')
            v3_aag_api._ref_dxf_index = None
            with patch.dict('os.environ', {'CAD_NEW_EXAMPLE_DIR': str(folder)}, clear=False):
                resolved = v3_aag_api._resolve_reference_dxf_path(
                    r'Z:\NonExistentWindowsHost\ref\temp_dxf_cache_ref\2AC085010H-R00.dxf',
                    '2AC085010H-R00',
                )
            self.assertIsNotNone(resolved)
            self.assertEqual(resolved.resolve(), target.resolve())
            v3_aag_api._ref_dxf_index = None


if __name__ == '__main__':
    unittest.main()
