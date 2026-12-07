"""Select deployable capacities from completed, resource-monitored CAD tests."""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any

CAD_CONCURRENCY_CEILING = 32


def _number(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError('壓測缺少有效的資源採樣，請使用修正後的監測重新測試。')
    return float(value)


def select_capacity(report: dict[str, Any], mode: str = 'recommendation') -> dict[str, Any]:
    if report.get('status') != 'completed':
        raise ValueError('只能套用已完成的壓力測試。')
    if mode not in ('recommendation', 'verified_peak'):
        raise ValueError('不支援的容量套用模式。')
    results = report.get('results') or []
    rounds = int(report.get('rounds_per_level') or 0)
    if not results or not 1 <= rounds <= 5:
        raise ValueError('報告缺少完整測試輪次，請重新測試。')
    groups: dict[tuple[str, int, int], list[dict[str, Any]]] = defaultdict(list)
    for result in results:
        resources = result.get('resources') or {}
        cpu = _number(resources.get('cpu_peak_percent'))
        memory = _number(resources.get('memory_peak_percent'))
        available = _number(resources.get('minimum_memory_available_bytes'))
        if not (0 <= cpu <= 100 and 0 <= memory <= 100 and available > 0):
            raise ValueError('壓測的 CPU／記憶體採樣無效，請使用修正後的監測重新測試。')
        workload = result.get('workload', 'annotation')
        analysis = int(result.get('analysis_workers') or 0)
        annotation = int(result.get('annotation_workers') or (result.get('level', 0) if workload == 'annotation' else 0))
        groups[(workload, analysis, annotation)].append(result)

    def passed(items: list[dict[str, Any]], total: int) -> bool:
        if len(items) != rounds or {item.get('round') for item in items} != set(range(1, rounds + 1)):
            return False
        for item in items:
            health = item.get('health') or {}
            resources = item['resources']
            if (item.get('failures', 1) != 0 or item.get('successes') != total
                or item.get('timed_out') or item.get('stop_requested') or item.get('safety_abort_reason')
                or _number(health.get('availability_percent')) < 99.5
                or not 0 <= _number(health.get('latency_p95_seconds')) <= 2
                or resources['cpu_peak_percent'] >= 85 or resources['memory_peak_percent'] >= 90
                or _number(resources.get('minimum_disk_free_bytes')) < 1024 ** 3):
                return False
        return True

    dual = report.get('test_mode') == 'auto_dual_capacity'
    candidates = []
    for (workload, analysis, annotation), items in groups.items():
        if workload != ('mixed' if dual else 'annotation'):
            continue
        if not (1 <= annotation <= CAD_CONCURRENCY_CEILING):
            continue
        if (dual and not 1 <= analysis <= CAD_CONCURRENCY_CEILING) or (not dual and analysis != 0):
            continue
        if passed(items, analysis + annotation):
            candidates.append((analysis, annotation))
    if not candidates:
        raise ValueError('找不到資源監測正常且所有輪次通過的容量組合；雙工作池必須通過混合負載測試。')
    if mode == 'verified_peak':
        analysis, annotation = max(candidates, key=lambda pair: (sum(pair), min(pair), pair))
    else:
        recommendation = report.get('recommendation') or {}
        analysis = int(recommendation.get('recommended_analysis_concurrency') or 0) if dual else 0
        annotation = int(recommendation.get('recommended_annotation_concurrency') or recommendation.get('recommended_active_heavy_users') or 0)
        if (analysis, annotation) not in candidates:
            raise ValueError('建議容量沒有對應的完整通過紀錄；請改用已驗證最高容量或重新測試。')
    return {'analysis_max_concurrency': analysis if dual else None,
            'annotation_max_concurrency': annotation, 'mode': mode,
            'scope': 'analysis_and_annotation' if dual else 'annotation_max_concurrency'}


def capacity_options(report: dict[str, Any] | None) -> dict[str, Any]:
    options = {}
    for mode in ('recommendation', 'verified_peak'):
        try:
            options[mode] = {'available': True, **select_capacity(report or {}, mode)}
        except (ValueError, TypeError, KeyError, OverflowError) as exc:
            options[mode] = {'available': False, 'reason': str(exc)}
    return options
