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


if __name__ == '__main__':
    unittest.main()
