"""端到端校验：2026-12-02 北区新版排序当班放行场景。

用 ops/shift-20261202 的同一批档案/工单包，经发布入口同款
``LiftDesk.publish`` 写入临时库，再跑 ``liftshare.shift_release`` 全流程，
锁定任务中的四条硬约束：

1. 晚到补录（预约时间更早、到达更晚）不计入历史试算，重跑结果一致；
2. 裸新版在南北混跑趟车上会漏掉南区约定点，保护档保证约定点不减少；
3. 北区单跑趟车新版装车件数严格多于旧版；
4. 试算不落账，正式装车单幂等，重跑与同批回读不新增 receipts 行。
"""
import json
from pathlib import Path

import pytest

from liftshare.domain import InputError, RouteCoordinator
from liftshare.engine import LiftDesk
from liftshare.shift_release import load_package, run_release, receipt_rows
from liftshare.route_diversity.service import resolve_policy

ROOT = Path(__file__).resolve().parents[1]
PKG_DIR = ROOT / 'ops' / 'shift-20261202'


def _publish_packet(desk, filename, sample_shape=False):
    body = json.loads((PKG_DIR / filename).read_text(encoding='utf-8'))
    if sample_shape:
        desk.publish({'expected_cursor': 0, 'effective': body['effective'], 'patch': body['initial']})
    else:
        desk.publish(body)


class TestShiftRelease:
    @classmethod
    def setup_class(cls):
        cls.pkg = load_package(PKG_DIR)

    def test_package_files_are_coherent(self):
        assert self.pkg['expected_cursors'] == {'seed': 1, 'backfill': 2, 'release': 3}
        assert len(self.pkg['trips']) == 3
        mix = next(t for t in self.pkg['trips'] if t['trip_id'] == 'trip-mix-07')
        assert mix['biz_zones'] == ['north', 'south']
        assert set(mix['south_agreed_stops']) == {'S-AGREE-01', 'S-AGREE-02'}
        batch = json.loads((PKG_DIR / self.pkg['historical_trial_batch']).read_text(encoding='utf-8'))
        assert all('at' in ticket for ticket in batch)

    def test_full_shift_release_matrix(self, tmp_path):
        db_path = tmp_path / 'shift.sqlite'
        desk = LiftDesk(db_path, lambda: self.pkg['timeline']['shift_decision_at'])
        actor = RouteCoordinator(self.pkg['actor']['key'],
                                  frozenset(self.pkg['actor']['roles']), True)

        _publish_packet(desk, 'seed_shift.json', sample_shape=True)
        _publish_packet(desk, 'publish_backfill.json')
        _publish_packet(desk, 'publish_v2.json')
        assert desk.store.status()['cursor'] == 3

        out_dir = tmp_path / 'out'
        receipt, _ = run_release(desk, self.pkg, actor, out_dir)

        # 放行结论：带护栏放行，混跑趟车不拖住北区上线
        assert receipt['verdict'] == 'RELEASE_NORTH_WITH_GUARD'
        readback = receipt['trip_readback']
        assert readback['new_sorting_trips'] == ['trip-north-01', 'trip-north-02']
        assert readback['guard_trips'] == ['trip-mix-07']
        assert all(row['agreed_coverage']['all_covered'] for row in readback['rows'])

        # 北区单跑：新版比旧版多搬，且约定点不缺
        gains = {item['trip_id']: item for item in receipt['north_launch']['gain_evidence']}
        assert gains['trip-north-01'] == {'trip_id': 'trip-north-01', 'legacy_items': 5,
                                         'new_items': 7, 'gain_items': 2}
        assert gains['trip-north-02'] == {'trip_id': 'trip-north-02', 'legacy_items': 3,
                                         'new_items': 4, 'gain_items': 1}
        for row in readback['rows']:
            if row['trip_id'].startswith('trip-north'):
                assert row['used_new_sorting'] is True
                assert row['profile_actually_used'] == 'v2-density'

        # 混跑趟车：裸新版漏掉南区点；保护档与正式工单保留全部约定点
        mix = receipt['mixed_trip_decision']
        assert mix['blocks_north_launch'] is False
        assert mix['disposition'] == 'pin-guard-profile'
        assert mix['profile'] == 'v1-agreed'
        assert 'S-AGREE-02' in mix['new_version_would_miss_south_stops']
        assert set(mix['guard_signed_stops']) >= {'N-MIX-1', 'S-AGREE-01', 'S-AGREE-02'}
        mix_row = next(r for r in readback['rows'] if r['trip_id'] == 'trip-mix-07')
        assert mix_row['used_new_sorting'] is False
        assert mix_row['used_legacy_guard'] is True
        assert mix_row['agreed_coverage']['missing'] == []

        # 晚到补录：早预约时间不影响到达时间裁剪；试算重跑一致
        bf = receipt['invariants']['late_backfill']
        assert bf['excluded'] is True
        assert bf['rerun_identical'] is True
        assert bf['arrival_updated'] == 13500
        assert bf['appointment_slot'] == [8800, 10300]
        trial = receipt['trial_rerun']
        assert trial['backfill_excluded_from_trials'] is True
        assert trial['arrival_crop_audit']['backfill_excluded_by_updated_crop'] is True
        for run in trial['tickets']:
            assert run['rerun_identical'] is True
            assert run['backfill_present'] is False

        # 台账：试算零写入；3 张正式装车单；重跑与同批回读不新增行
        ledger = receipt['invariants']['trial_ledger']
        assert ledger['trial_row_delta'] == 0
        assert ledger['receipt_rows_after_trials'] == ledger['receipt_rows_before_trials']
        assert ledger['official_sheets_issued'] == 3
        assert ledger['official_rerun_identical'] is True
        assert ledger['readback_batch_matches_official'] is True
        assert ledger['no_new_rows_on_rerun'] is True
        assert ledger['no_new_rows_on_readback'] is True
        assert receipt_rows(desk.store) == 3

        # 产物齐全且回执自洽
        for name in ('shift_release_receipt.json', 'shift_release_receipt.md',
                     'gate_evidence.json', 'trial_rerun.json', 'ledger_counts.json',
                     'readback_report.json', 'versions.json',
                     'sheets/trip-north-01.json', 'sheets/trip-north-02.json',
                     'sheets/trip-mix-07.json'):
            assert (out_dir / name).is_file(), name
        on_disk = json.loads((out_dir / 'shift_release_receipt.json').read_text(encoding='utf-8'))
        assert on_disk['receipt_fingerprint'] == receipt['receipt_fingerprint']
        assert all(check['passed'] for check in receipt['checks'])

    def test_unknown_profile_is_rejected(self):
        class _Query:
            loading_requirements = {'sort_profile': 'does-not-exist'}
        section = {'version': 'v', 'profiles': {'a': {'group_cap': 2}}}
        with pytest.raises(InputError, match='unknown ranking profile'):
            resolve_policy(_Query(), section)

    def test_flat_policy_remains_default(self):
        class _Query:
            loading_requirements = {}
        tune, section, provenance = resolve_policy(_Query(), {'group_cap': 3})
        assert tune.diversity == 3
        assert provenance == {'profile': 'flat', 'ranking_version': None}
