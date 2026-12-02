"""当班放行编排：从回收规则发布入口之后，产出新版排序的当班放行回执。

本模块只复用既有链路（intake -> source -> gate -> recall -> rank -> loading
sheet），不另建排序逻辑：

* 历史试算与 A/B 对比通过 :class:`SearchSession` 在内存中封口，不写 receipts；
* 正式装车单走 :meth:`LiftDesk.decide` 落账，重跑与同批回读由
  ``(actor, request, cursor)`` 主键幂等保证不新增；
* 放行结论由同一批预约在 ``v1-diversity`` / ``v2-density`` / ``v1-agreed``
  三个已发布 profile 下的真实回执对比得出。

用法::

    PYTHONPATH=src python -m liftshare.shift_release --db state/decisions.sqlite \
        --dir ops/shift-20261202
"""
from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path

from .domain import InputError, RouteCoordinator, canonical, fingerprint
from .engine import LiftDesk, SearchSession
from .loading_sheet import service as dispatch
from .vehicle_windows import service as recall


def load_json(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def load_package(pkg_dir):
    pkg_dir = Path(pkg_dir)
    package = load_json(pkg_dir / 'shift_package.json')
    package['_dir'] = pkg_dir
    return package


def _resolve(pkg, relative):
    return Path(pkg['_dir']) / relative


def receipt_stop_codes(receipt):
    return sorted({item['collect'] for item in receipt.get('items', ())})


def receipt_item_ids(receipt):
    return [item['id'] for item in receipt.get('items', ())]


def compact_receipt(receipt):
    policy = (receipt.get('ordering') or {}).get('ranking_policy') or {}
    return {
        'status': receipt.get('status'),
        'receipt_id': receipt.get('receipt'),
        'cursor': receipt.get('cursor'),
        'generation': receipt.get('generation'),
        'edition_digest': receipt.get('edition_digest'),
        'ranking_version': policy.get('ranking_version'),
        'profile': policy.get('profile'),
        'policy_parameters': policy.get('parameters'),
        'item_ids': receipt_item_ids(receipt),
        'stop_codes': receipt_stop_codes(receipt),
        'item_count': len(receipt.get('items', ())),
        'stops': (receipt.get('operational_checks') or {}).get('stops'),
        'exclusions': receipt.get('exclusions'),
    }


def compute_receipt(desk, ticket, actor, frame=None, now=None):
    """Run the full decision chain and seal a receipt WITHOUT persisting it."""
    point = ticket.get('at', desk.clock())
    if now is None:
        now = desk.clock()
    frame_pair = None
    if frame is not None:
        head = desk.store.status()['cursor']
        frame_pair = (frame, head)
    session = SearchSession.begin(desk.store, ticket, actor, now, frame_pair=frame_pair)
    traced = recall.compare_recall(session.normalized, session.shortlist)
    traced.update(index_digest=recall.index_identity(session.collection, session.eligible))
    output, _anchor = dispatch.finalize(session.normalized, session.results(),
                                        session.collection, session.snapshot, traced,
                                        session.exclusions)
    ticket_id = dispatch.receipt_identity(ticket, session.normalized,
                                          session.snapshot.pickup_revision)
    return dispatch.seal_receipt(output, ticket_id)


def receipt_rows(store):
    with store.connect() as db:
        return db.execute('SELECT COUNT(*) FROM receipts').fetchone()[0]


def _coverage(stop_codes, agreed):
    agreed = list(agreed)
    present = [code for code in agreed if code in stop_codes]
    missing = [code for code in agreed if code not in stop_codes]
    return {'agreed_stops': agreed, 'signed_stops': stop_codes,
            'covered': present, 'missing': missing, 'all_covered': not missing}


def _profile_variant(ticket, profile):
    variant = copy.deepcopy(ticket)
    variant.setdefault('context', {})['sort_profile'] = profile
    return variant


def run_trial_phase(desk, pkg, actor):
    batch = load_json(_resolve(pkg, pkg['historical_trial_batch']))
    if not isinstance(batch, list) or not batch:
        raise InputError('historical trial batch must be a non-empty list')
    backfill_id = pkg['late_backfill']['record_id']
    trial_at = pkg['timeline']['historical_trial_at']
    runs = []
    identical = True
    backfill_leaked = False
    for ticket in batch:
        first = compute_receipt(desk, ticket, actor)
        second = compute_receipt(desk, ticket, actor)
        same = canonical(first) == canonical(second)
        identical = identical and same
        ids = receipt_item_ids(first)
        if backfill_id in ids:
            backfill_leaked = True
        runs.append({
            'trip_id': ticket.get('trip_id'),
            'at': ticket.get('at'),
            'rerun_identical': same,
            'first': compact_receipt(first),
            'second_receipt_fingerprint': fingerprint(second),
            'backfill_present': backfill_id in ids,
        })
    # 到达时间裁剪的第二层证据：用当前（含补录）发布帧按历史试算时刻重放，
    # live() 仍必须按 updated<=at 裁掉晚到补录。
    shift_frame, _ = desk.store.frame(pkg['timeline']['shift_decision_at'])
    early_ticket = copy.deepcopy(batch[0])
    crop_audit = compute_receipt(desk, early_ticket, actor, frame=shift_frame, now=trial_at)
    crop_excludes = backfill_id not in receipt_item_ids(crop_audit)
    return {
        'trial_clock_at': trial_at,
        'tickets': runs,
        'rerun_identical': identical,
        'backfill_record_id': backfill_id,
        'backfill_excluded_from_trials': not backfill_leaked,
        'arrival_crop_audit': {
            'frame_cursor': shift_frame.pickup_revision.cursor,
            'replay_at': trial_at,
            'receipt_item_ids': receipt_item_ids(crop_audit),
            'backfill_excluded_by_updated_crop': crop_excludes,
        },
    }


def run_gate_phase(desk, pkg, actor, shift_frame):
    evidence = {'profiles': {}, 'trips': []}
    decisions = []
    checks = []
    for spec in pkg['trips']:
        ticket = load_json(_resolve(pkg, spec['ticket']))
        profile_rows = {}
        for profile in spec['ab_profiles']:
            receipt = compute_receipt(desk, _profile_variant(ticket, profile), actor,
                                      frame=shift_frame, now=pkg['timeline']['shift_decision_at'])
            profile_rows[profile] = compact_receipt(receipt)
        official_receipt = compute_receipt(desk, ticket, actor, frame=shift_frame,
                                          now=pkg['timeline']['shift_decision_at'])
        official = compact_receipt(official_receipt)
        evidence['profiles'][spec['trip_id']] = profile_rows
        coverage = _coverage(official['stop_codes'], spec['agreed_stops'])
        trip_checks = []
        if spec['release_expectation'] == 'new_gain':
            legacy = profile_rows[pkg['sorting_versions']['legacy_ab_profile']]
            new = profile_rows[spec['official_profile']]
            gain = new['item_count'] - legacy['item_count']
            trip_checks.append({
                'id': f"{spec['trip_id']}-new-gain",
                'description': '北区单跑启用新版后装车件数多于旧版试算',
                'passed': gain > 0,
                'detail': {'legacy_items': legacy['item_count'], 'new_items': new['item_count'],
                           'gain_items': gain,
                           'legacy_profile': legacy['profile'], 'new_profile': new['profile']},
            })
            trip_checks.append({
                'id': f"{spec['trip_id']}-agreed-coverage",
                'description': '新版下该趟车原本约定的取件点全部保留',
                'passed': coverage['all_covered'],
                'detail': coverage,
            })
            decision = {
                'trip_id': spec['trip_id'], 'title': spec['title'], 'biz_zones': spec['biz_zones'],
                'disposition': 'release-new-profile', 'profile': spec['official_profile'],
                'ranking_version': official['ranking_version'],
                'blocks_north_launch': False,
                'official': official, 'agreed_coverage': coverage,
                'legacy_counterfactual': legacy, 'new_counterfactual': new,
            }
        elif spec['release_expectation'] == 'guard_mixed_trip':
            new = profile_rows[pkg['sorting_versions']['new_profile']]
            guard = profile_rows[spec['official_profile']]
            south = spec['south_agreed_stops']
            new_south_coverage = _coverage(new['stop_codes'], south)
            guard_coverage = _coverage(guard['stop_codes'], spec['agreed_stops'])
            trip_checks.append({
                'id': f"{spec['trip_id']}-new-drops-south",
                'description': '裸新版排序在混跑趟车上会漏掉南区原约定取件点',
                'passed': bool(new_south_coverage['missing']),
                'detail': {'new_profile': new['profile'], 'new_stop_codes': new['stop_codes'],
                           'south_coverage_under_new': new_south_coverage},
            })
            trip_checks.append({
                'id': f"{spec['trip_id']}-guard-keeps-all-agreed",
                'description': '约约保护档下混跑趟车全部约定取件点可按约签单',
                'passed': guard_coverage['all_covered'],
                'detail': guard_coverage,
            })
            trip_checks.append({
                'id': f"{spec['trip_id']}-official-pinned-guard",
                'description': '正式工单固定使用保护档而非裸新版',
                'passed': official['profile'] == spec['official_profile']
                          and guard['profile'] == spec['official_profile'],
                'detail': {'official_profile': official['profile']},
            })
            decision = {
                'trip_id': spec['trip_id'], 'title': spec['title'], 'biz_zones': spec['biz_zones'],
                'disposition': 'pin-guard-profile', 'profile': spec['official_profile'],
                'ranking_version': official['ranking_version'],
                'blocks_north_launch': False,
                'rationale': '混跑趟车的南区约定点在裸新版下被密度簇挤出；'
                              '趟车级 profile 护栏已兜底，无需推迟北区上线。',
                'official': official, 'agreed_coverage': coverage,
                'new_version_counterfactual': new, 'guard_counterfactual': guard,
                'south_loss_under_new': new_south_coverage['missing'],
            }
        else:
            raise InputError(f"unknown release expectation: {spec['release_expectation']}")
        checks.extend(trip_checks)
        decisions.append(decision)
    evidence['decisions'] = decisions
    evidence['checks'] = checks
    evidence['all_checks_passed'] = all(check['passed'] for check in checks)
    return evidence


def run_official_and_readback(desk, pkg, actor, out_dir):
    trip_specs = pkg['trips']
    tickets = [load_json(_resolve(pkg, spec['ticket'])) for spec in trip_specs]
    sheets_dir = out_dir / 'sheets'
    sheets_dir.mkdir(parents=True, exist_ok=True)

    before_official = receipt_rows(desk.store)
    official_receipts = []
    for spec, ticket in zip(trip_specs, tickets):
        receipt = desk.decide(ticket, actor)
        (sheets_dir / f"{spec['trip_id']}.json").write_text(
            json.dumps(receipt, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
        official_receipts.append(receipt)
    after_official = receipt_rows(desk.store)

    rerun_receipts = [desk.decide(ticket, actor) for ticket in tickets]
    rerun_identical = all(canonical(a) == canonical(b)
                          for a, b in zip(official_receipts, rerun_receipts))
    after_rerun = receipt_rows(desk.store)

    batch = desk.batch(tickets, actor)
    readback_receipts = batch['results']
    batch_matches = all(canonical(a) == canonical(b)
                        for a, b in zip(official_receipts, readback_receipts))
    after_readback = receipt_rows(desk.store)

    ledger = {
        'receipt_rows_before_official_phase': before_official,
        'receipt_rows_after_official': after_official,
        'receipt_rows_after_official_rerun': after_rerun,
        'receipt_rows_after_readback': after_readback,
        'official_sheets_issued': len(tickets),
        'official_rerun_identical': rerun_identical,
        'readback_batch_matches_official': batch_matches,
        'no_new_rows_on_rerun': after_rerun == after_official,
        'no_new_rows_on_readback': after_readback == after_official,
        'batch_reconciliation': batch['reconciliation'],
    }
    return official_receipts, readback_receipts, ledger


def build_readback(pkg, gate, readback_receipts):
    rows = []
    gate_by_trip = {d['trip_id']: d for d in gate['decisions']}
    for spec, receipt in zip(pkg['trips'], readback_receipts):
        compact = compact_receipt(receipt)
        coverage = _coverage(compact['stop_codes'], spec['agreed_stops'])
        used_new = compact['profile'] == pkg['sorting_versions']['new_profile']
        row = {
            'trip_id': spec['trip_id'],
            'title': spec['title'],
            'biz_zones': spec['biz_zones'],
            'ticket_file': spec['ticket'],
            'cursor': compact['cursor'],
            'generation': compact['generation'],
            'edition_digest': compact['edition_digest'],
            'ranking_version': compact['ranking_version'],
            'profile_actually_used': compact['profile'],
            'used_new_sorting': used_new,
            'used_legacy_guard': compact['profile'] == pkg['sorting_versions']['guard_profile'],
            'status': compact['status'],
            'load_sheet': [{'load_order': item['load_order'], 'id': item['id'],
                            'collect': item['collect'], 'weight_kg': item['weight_kg'],
                            'capacity_l': item['capacity_l']} for item in receipt.get('items', ())],
            'agreed_stops': spec['agreed_stops'],
            'signed_stops': compact['stop_codes'],
            'agreed_coverage': coverage,
            'release_disposition': gate_by_trip[spec['trip_id']]['disposition'],
        }
        rows.append(row)
    return {'batch_size': len(rows), 'same_appointment_batch': pkg['trips'][0]['ticket'],
            'rows': rows,
            'new_sorting_trips': [r['trip_id'] for r in rows if r['used_new_sorting']],
            'guard_trips': [r['trip_id'] for r in rows if r['used_legacy_guard']]}


def render_markdown(receipt):
    def codes(values):
        return '、'.join(values) if values else '无'

    lines = []
    lines.append(f"# 当班放行回执 · {receipt['release_id']}")
    lines.append('')
    lines.append(f"- 班次：{receipt['shift_date']} {receipt['shift_name']}")
    lines.append(f"- 放行结论：**{receipt['verdict_text']}**")
    lines.append(f"- 规则发布：{receipt['entry']['entry_point']} → cursor={receipt['entry']['cursor_after']} "
                 f"generation={receipt['entry']['generation']} digest=`{receipt['entry']['edition_digest'][:16]}…`")
    lines.append(f"- 回执指纹：`{receipt['receipt_fingerprint'][:16]}…`")
    lines.append('')
    lines.append('## 一、趟车回读：同一批预约实际使用的排序')
    lines.append('')
    lines.append('| 趟车 | 业务区 | 实际 profile | 排序版本 | cursor | 用新版 | 约定点覆盖 |')
    lines.append('|---|---|---|---|---|---|---|')
    for row in receipt['trip_readback']['rows']:
        cov = '全部覆盖' if row['agreed_coverage']['all_covered'] else f"缺 {codes(row['agreed_coverage']['missing'])}"
        lines.append(f"| {row['trip_id']} | {'+'.join(row['biz_zones'])} | `{row['profile_actually_used']}` "
                     f"| {row['ranking_version']} | {row['cursor']} | {'是' if row['used_new_sorting'] else '否'} | {cov} |")
    lines.append('')
    lines.append('## 二、放行判定证据')
    lines.append('')
    for decision in receipt['gate']['decisions']:
        lines.append(f"### {decision['trip_id']} · {decision['title']}")
        blocks = '是' if decision['blocks_north_launch'] else '否'
        lines.append(f"- 处置：`{decision['disposition']}`（profile=`{decision['profile']}`；"
                     f"是否拖住北区上线：{blocks}）")
        if decision['disposition'] == 'release-new-profile':
            old = decision['legacy_counterfactual']; new = decision['new_counterfactual']
            lines.append(f"- 旧版 `{old['ranking_version']}` 装车 {old['item_count']} 件 / {old['stops']} 个取件点；"
                         f"新版 `{new['ranking_version']}` 装车 {new['item_count']} 件 / {new['stops']} 个取件点"
                         f"（多搬 {new['item_count'] - old['item_count']} 件）。")
            lines.append(f"- 约定取件点覆盖：{codes(decision['agreed_coverage']['covered'])}；"
                         f"缺失：{codes(decision['agreed_coverage']['missing'])}。")
        else:
            new = decision['new_version_counterfactual']; guard = decision['guard_counterfactual']
            lines.append(f"- 裸新版 `{new['ranking_version']}` 结果取件点：{codes(new['stop_codes'])}；"
                         f"**会漏掉南区约定点：{codes(decision['south_loss_under_new'])}**。")
            lines.append(f"- 保护档 `{guard['ranking_version']}` 结果取件点：{codes(guard['stop_codes'])}；"
                         f"约定点覆盖 {codes(decision['agreed_coverage']['covered'])}，"
                         f"缺失：{codes(decision['agreed_coverage']['missing'])}。")
        lines.append('')
    lines.append('## 三、边界不变量')
    inv = receipt['invariants']
    bf = inv['late_backfill']
    lines.append(f"- 晚到补录 `{bf['record_id']}`：预约时段 {bf['appointment_slot']}（预约开始 {bf['appointment_begin']}），"
                 f"送达绑定 updated={bf['arrival_updated']}；历史试算 at={bf['historical_trial_at']} "
                 f"未计入该补录：{'是' if bf['excluded'] else '否'}；两次重跑结果一致：{'是' if bf['rerun_identical'] else '否'}。")
    led = inv['trial_ledger']
    no_growth = led['no_new_rows_on_rerun'] and led['no_new_rows_on_readback']
    lines.append(f"- 试算全部内存封口，回执表行数：试算前 {led['receipt_rows_before_trials']} → 试算重跑后 "
                 f"{led['receipt_rows_after_trials']}（增量 {led['trial_row_delta']}）；"
                 f"正式装车单 {led['official_sheets_issued']} 张，正式重跑/同批回读后行数 "
                 f"{led['receipt_rows_after_official_rerun']}/{led['receipt_rows_after_readback']}，"
                 f"重跑不新增正式装车单：{'是' if no_growth else '否'}。")
    lines.append('')
    lines.append('## 四、当班正式装车单')
    lines.append('')
    lines.append('| 趟车 | 回执 | 状态 | 装车顺序（件@取件点） |')
    lines.append('|---|---|---|---|')
    for sheet in receipt['official_sheets']:
        order = '；'.join(f"{it['load_order']}:{it['id']}@{it['collect']}" for it in sheet['items'])
        lines.append(f"| {sheet['trip_id']} | `{sheet['receipt_id'][:12]}` | {sheet['status']} | {order} |")
    lines.append('')
    lines.append('> 本回执由 `liftshare.shift_release` 经回收规则发布后的同一套决策链路生成；'
                 '发布历史见 `versions.json`，分模块证据见 `gate_evidence.json`、`trial_rerun.json`、`readback_report.json`。')
    return '\n'.join(lines) + '\n'


def run_release(desk, pkg, actor, out_dir):
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    timeline = desk.store.timeline()
    expected_cursor = pkg['expected_cursors']['release']
    if not timeline or timeline[0]['cursor'] != expected_cursor:
        raise InputError(
            f"release cursor {expected_cursor} not found at head; run the publication entry first "
            f"(seed_shift.json / publish_backfill.json / publish_v2.json)")
    (out_dir / 'versions.json').write_text(
        json.dumps(timeline, ensure_ascii=False, indent=2), encoding='utf-8')

    shift_frame, _ = desk.store.frame(pkg['timeline']['shift_decision_at'])
    count_before_trials = receipt_rows(desk.store)
    trial = run_trial_phase(desk, pkg, actor)
    count_after_trials = receipt_rows(desk.store)
    trial['ledger'] = {'receipt_rows_before_trials': count_before_trials,
                       'receipt_rows_after_trials': count_after_trials,
                       'trial_row_delta': count_after_trials - count_before_trials}
    (out_dir / 'trial_rerun.json').write_text(
        json.dumps(trial, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    if not trial['rerun_identical'] or not trial['backfill_excluded_from_trials'] \
            or not trial['arrival_crop_audit']['backfill_excluded_by_updated_crop']:
        raise InputError('historical trial invariant failed: rerun mismatch or late backfill leaked')

    gate = run_gate_phase(desk, pkg, actor, shift_frame)
    (out_dir / 'gate_evidence.json').write_text(
        json.dumps(gate, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    if not gate['all_checks_passed']:
        failed = [c['id'] for c in gate['checks'] if not c['passed']]
        raise InputError(f"release gate checks failed: {failed}")

    official_receipts, readback_receipts, ledger = run_official_and_readback(desk, pkg, actor, out_dir)
    ledger['receipt_rows_before_trials'] = count_before_trials
    ledger['receipt_rows_after_trials'] = count_after_trials
    ledger['trial_row_delta'] = count_after_trials - count_before_trials
    (out_dir / 'ledger_counts.json').write_text(
        json.dumps(ledger, ensure_ascii=False, indent=2), encoding='utf-8')
    if not (ledger['official_rerun_identical'] and ledger['readback_batch_matches_official']
            and ledger['no_new_rows_on_rerun'] and ledger['no_new_rows_on_readback']):
        raise InputError('official sheet idempotency invariant failed')

    readback = build_readback(pkg, gate, readback_receipts)
    (out_dir / 'readback_report.json').write_text(
        json.dumps(readback, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')

    mixed_decision = next(d for d in gate['decisions']
                          if d['disposition'] == 'pin-guard-profile')
    north_decisions = [d for d in gate['decisions'] if d['disposition'] == 'release-new-profile']
    all_agreed_after_release = all(
        row['agreed_coverage']['all_covered'] for row in readback['rows'])
    south_stops = pkg['trips'][2]['south_agreed_stops']
    south_loss_text = '、'.join(mixed_decision['south_loss_under_new']) or '无'
    verdict = 'RELEASE_NORTH_WITH_GUARD'
    verdict_text = (
        f"准予 {pkg['shift_date']} {pkg['shift_name']}：北区单跑趟车 "
        f"{', '.join(readback['new_sorting_trips'])} 当班启用新版排序 "
        f"{pkg['sorting_versions']['new_release']}（收车前可多搬同区家具）；"
        f"南北混跑趟车 {mixed_decision['trip_id']} 不切换裸新版，固定使用 "
        f"{pkg['sorting_versions']['guard_profile']} 约约保护档，南区约定取件点 "
        f"{'、'.join(south_stops)} 与北区约定点全部按约签单；"
        f"裸新版在该趟车上会漏掉 {south_loss_text}，由趟车级护栏隔离，该趟车不拖住北区上线。")

    entry_row = next(row for row in timeline if row['cursor'] == expected_cursor)
    receipt_doc = {
        'receipt_kind': 'shift-release-clearance-receipt',
        'release_id': pkg['release_id'],
        'title': pkg['title'],
        'shift_date': pkg['shift_date'],
        'shift_name': pkg['shift_name'],
        'issued_at_clock': pkg['timeline']['shift_decision_at'],
        'actor': pkg['actor'],
        'entry': {
            'entry_point': 'liftshare.cli publish / POST /publications（回收规则发布入口）',
            'publication_files': pkg['publication_files'],
            'expected_cursor': pkg['expected_cursors']['release'],
            'effective': pkg['timeline']['release_effective'],
            'cursor_after': entry_row['cursor'],
            'generation': entry_row['generation'],
            'operation': entry_row['operation'],
            'edition_digest': shift_frame.pickup_revision.digest,
        },
        'rule_versions': {
            'seed_cursor': pkg['expected_cursors']['seed'],
            'backfill_cursor': pkg['expected_cursors']['backfill'],
            'release_cursor': pkg['expected_cursors']['release'],
            'legacy_production': pkg['sorting_versions']['legacy_production'],
            'new_release': pkg['sorting_versions']['new_release'],
            'profiles': sorted((shift_frame.data.get('config', {}).get('ranking', {})
                                .get('profiles') or {}).keys()),
        },
        'verdict': verdict,
        'verdict_text': verdict_text,
        'north_launch': {
            'released': True,
            'new_sorting_trips': readback['new_sorting_trips'],
            'gain_evidence': [
                {'trip_id': d['trip_id'],
                 'legacy_items': d['legacy_counterfactual']['item_count'],
                 'new_items': d['new_counterfactual']['item_count'],
                 'gain_items': d['new_counterfactual']['item_count'] - d['legacy_counterfactual']['item_count']}
                for d in north_decisions],
        },
        'mixed_trip_decision': {
            'trip_id': mixed_decision['trip_id'],
            'blocks_north_launch': False,
            'disposition': mixed_decision['disposition'],
            'profile': mixed_decision['profile'],
            'new_version_would_miss_south_stops': mixed_decision['south_loss_under_new'],
            'guard_signed_stops': mixed_decision['guard_counterfactual']['stop_codes'],
            'agreed_coverage': mixed_decision['agreed_coverage'],
        },
        'invariants': {
            'late_backfill': {
                'record_id': pkg['late_backfill']['record_id'],
                'arrival_updated': pkg['late_backfill']['arrival_updated'],
                'appointment_begin': pkg['late_backfill']['appointment_begin'],
                'appointment_slot': pkg['late_backfill']['appointment_slot'],
                'historical_trial_at': pkg['late_backfill']['historical_trial_at'],
                'excluded': trial['backfill_excluded_from_trials']
                           and trial['arrival_crop_audit']['backfill_excluded_by_updated_crop'],
                'rerun_identical': trial['rerun_identical'],
            },
            'agreed_pickups_not_reduced': {
                'all_official_trips_cover_agreed': all_agreed_after_release,
                'per_trip': [{'trip_id': r['trip_id'],
                              'all_covered': r['agreed_coverage']['all_covered'],
                              'missing': r['agreed_coverage']['missing']}
                             for r in readback['rows']],
            },
            'trial_ledger': ledger | {
                'receipt_rows_before_trials': count_before_trials,
                'receipt_rows_after_trials': count_after_trials,
                'trial_row_delta': count_after_trials - count_before_trials,
            },
        },
        'gate': gate,
        'trial_rerun': trial,
        'trip_readback': readback,
        'official_sheets': [
            {'trip_id': spec['trip_id'], 'receipt_id': receipt.get('receipt'),
             'status': receipt.get('status'), 'cursor': receipt.get('cursor'),
             'profile': (receipt.get('ordering') or {}).get('ranking_policy', {}).get('profile'),
             'ranking_version': (receipt.get('ordering') or {}).get('ranking_policy', {}).get('ranking_version'),
             'items': receipt.get('items', [])}
            for spec, receipt in zip(pkg['trips'], official_receipts)],
        'checks': gate['checks'],
    }
    receipt_doc['receipt_fingerprint'] = fingerprint(
        {k: v for k, v in receipt_doc.items() if k != 'receipt_fingerprint'})

    (out_dir / 'shift_release_receipt.json').write_text(
        json.dumps(receipt_doc, ensure_ascii=False, indent=2, allow_nan=False), encoding='utf-8')
    (out_dir / 'shift_release_receipt.md').write_text(render_markdown(receipt_doc), encoding='utf-8')
    return receipt_doc, {'out_dir': out_dir}


def main(argv=None):
    parser = argparse.ArgumentParser(description='当班放行回执编排（新版排序）')
    parser.add_argument('--db', default='state/decisions.sqlite')
    parser.add_argument('--dir', default='ops/shift-20261202')
    parser.add_argument('--actor', default='lift-desk')
    parser.add_argument('--role', action='append', default=['logistics'])
    args = parser.parse_args(argv)

    pkg = load_package(args.dir)
    actor = RouteCoordinator(args.actor, frozenset(args.role), True)
    desk = LiftDesk(args.db, clock=lambda: pkg['timeline']['shift_decision_at'])
    receipt, paths = run_release(desk, pkg, actor, Path(args.dir) / 'out')
    summary = {
        'receipt': str(Path(args.dir) / 'out' / 'shift_release_receipt.json'),
        'markdown': str(Path(args.dir) / 'out' / 'shift_release_receipt.md'),
        'verdict': receipt['verdict'],
        'fingerprint': receipt['receipt_fingerprint'],
        'new_sorting_trips': receipt['trip_readback']['new_sorting_trips'],
        'guard_trips': receipt['trip_readback']['guard_trips'],
        'checks_passed': sum(1 for c in receipt['checks'] if c['passed']),
        'checks_total': len(receipt['checks']),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
