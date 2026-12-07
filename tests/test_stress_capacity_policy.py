import copy
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

from fastapi import HTTPException
from web_app.backend.stress_capacity_policy import capacity_options, select_capacity
from web_app.backend.identity_store import IdentityStore
from web_app.backend import server


def round_result(analysis, annotation, number, workload='mixed'):
    return {'workload': workload, 'level': analysis + annotation,
            'analysis_workers': analysis, 'annotation_workers': annotation,
            'round': number, 'successes': analysis + annotation, 'failures': 0,
            'timed_out': False, 'stop_requested': False,
            'health': {'availability_percent': 100, 'latency_p95_seconds': .1},
            'resources': {'cpu_peak_percent': 60, 'memory_peak_percent': 30,
                          'minimum_memory_available_bytes': 10 * 1024 ** 3,
                          'minimum_disk_free_bytes': 10 * 1024 ** 3}}


def report():
    return {'status': 'completed', 'test_mode': 'auto_dual_capacity', 'rounds_per_level': 2,
            'recommendation': {'recommended_analysis_concurrency': 30, 'recommended_annotation_concurrency': 30},
            'results': [round_result(a, b, n) for a, b in ((30, 30), (31, 31)) for n in (1, 2)]}


class CapacityPolicyTests(unittest.TestCase):
    def test_highest_mixed_pair_does_not_combine_individual_ceilings(self):
        data = report()
        data['results'] += [round_result(32, 0, n, 'analysis') for n in (1, 2)]
        data['results'] += [round_result(0, 32, n, 'annotation') for n in (1, 2)]
        self.assertEqual(select_capacity(data, 'verified_peak')['analysis_max_concurrency'], 31)
        self.assertEqual(select_capacity(data)['analysis_max_concurrency'], 30)

    def test_rejects_missing_linux_monitoring_even_if_successful(self):
        for field, value in (('cpu_peak_percent', None), ('minimum_memory_available_bytes', 0), ('memory_peak_percent', float('nan'))):
            data = report()
            for result in data['results']:
                result['resources'][field] = value
            self.assertFalse(capacity_options(data)['verified_peak']['available'])

    def test_failed_or_missing_round_cannot_be_selected(self):
        data = report()
        data['results'][-1]['failures'] = 1
        self.assertEqual(select_capacity(data, 'verified_peak')['annotation_max_concurrency'], 30)
        data['results'].pop()
        self.assertEqual(select_capacity(data, 'verified_peak')['annotation_max_concurrency'], 30)
        data['results'][1]['round'] = 1
        with self.assertRaises(ValueError):
            select_capacity(data, 'verified_peak')

    def test_failed_health_and_resource_thresholds_are_excluded(self):
        for section, field, value in (('health', 'availability_percent', 90), ('health', 'latency_p95_seconds', 3), ('resources', 'memory_peak_percent', 90), ('resources', 'minimum_disk_free_bytes', 0)):
            data = report()
            data['results'][-1][section][field] = value
            self.assertEqual(select_capacity(data, 'verified_peak')['analysis_max_concurrency'], 30)

    def test_healthy_full_cpu_utilization_can_be_applied(self):
        data = report()
        for result in data['results']:
            result['resources']['cpu_peak_percent'] = 100
        self.assertEqual(select_capacity(data, 'verified_peak')['analysis_max_concurrency'], 31)

    def test_single_pool_peak_preserves_analysis_and_rejects_unverified_recommendation(self):
        data = {'status': 'completed', 'test_mode': 'annotation_capacity', 'rounds_per_level': 2,
                'results': [round_result(0, 32, n, 'annotation') for n in (1, 2)],
                'recommendation': {'recommended_annotation_concurrency': 31}}
        peak = select_capacity(data, 'verified_peak')
        self.assertIsNone(peak['analysis_max_concurrency'])
        self.assertEqual(peak['annotation_max_concurrency'], 32)
        self.assertFalse(capacity_options(data)['recommendation']['available'])

    def test_rejects_stopped_and_above_supported_ceiling(self):
        data = report()
        data['status'] = 'stopped'
        self.assertFalse(capacity_options(data)['verified_peak']['available'])
        data['status'] = 'completed'
        data['results'] = [round_result(33, 33, n) for n in (1, 2)]
        self.assertFalse(capacity_options(data)['verified_peak']['available'])


class ApplyCapacityTests(unittest.TestCase):
    def test_endpoint_expands_verified_limit_above_eight(self):
        selection = select_capacity(report(), 'verified_peak')
        with (patch.object(type(server.stress_test_service), 'active_run_id', new_callable=PropertyMock, return_value=None),
              patch.object(server.stress_test_service, 'capacity_selection', return_value=selection),
              patch.object(server.identity_store, 'cad_concurrency_limits', return_value={'hard_limit': 8, 'analysis_max_concurrency': 8, 'annotation_max_concurrency': 8}),
              patch.object(server.identity_store, 'set_cad_concurrency_limits', return_value={'hard_limit': 31}) as setter):
            response = server.admin_apply_stress_recommendation('stress-test', server.AdminApplyCapacityRequest(mode='verified_peak'), SimpleNamespace(id='admin'))
        setter.assert_called_once_with(31, 31, 'admin', verified_hard_limit=31)
        self.assertFalse(response['restart_required'])

    def test_rejected_report_does_not_write_settings(self):
        with (patch.object(type(server.stress_test_service), 'active_run_id', new_callable=PropertyMock, return_value=None),
              patch.object(server.stress_test_service, 'capacity_selection', side_effect=ValueError('invalid monitoring')),
              patch.object(server.identity_store, 'set_cad_concurrency_limits') as setter):
            with self.assertRaises(HTTPException) as error:
                server.admin_apply_stress_recommendation('stress-test', admin=SimpleNamespace(id='admin'))
            self.assertEqual(error.exception.status_code, 409)
        setter.assert_not_called()

    def test_verified_capacity_persists_after_reopen_and_manual_changes(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {'CAD_CONCURRENCY_HARD_LIMIT': '8'}):
            url = 'sqlite:///' + (Path(folder) / 'identity.db').as_posix()
            store = IdentityStore(url)
            try:
                admin = next(u['id'] for u in store.list_users() if u['role'] == 'ADMIN')
                with self.assertRaises(ValueError):
                    store.set_cad_concurrency_limits(31, 31, admin)
                result = store.set_cad_concurrency_limits(31, 31, admin, verified_hard_limit=31)
                self.assertEqual(result['hard_limit'], 31)
                with self.assertRaises(ValueError):
                    store.set_cad_concurrency_limits(33, 33, admin, verified_hard_limit=33)
                store.set_cad_concurrency_limits(8, 8, admin)
            finally:
                store.close()
            store = IdentityStore(url)
            try:
                self.assertEqual(store.cad_concurrency_limits()['hard_limit'], 31)
                self.assertEqual(store.cad_concurrency_limits()['analysis_max_concurrency'], 8)
            finally:
                store.close()
