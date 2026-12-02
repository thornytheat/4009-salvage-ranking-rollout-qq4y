# 2026-12-02 当班放行：新版排序（sort-v2-density）北区上线

本目录是一次完整的当班放行作业包：从**回收规则发布入口**（`liftshare.cli publish`，
对应 `POST /publications`）发布新版排序，经历史试算与同批预约回读，产出
**当班放行回执** `out/shift_release_receipt.json`（可读版 `out/shift_release_receipt.md`）。

## 业务结论

- **北区单跑** `trip-north-01`、`trip-north-02` 当班启用新版 `sort-v2-density`：
  同一批预约、同一发布帧下，旧版 `sort-v1-diversity` 分别装 5 件/3 件，
  新版装 7 件/4 件（北车-01 多搬 2 件、北车-02 多搬 1 件），且五个/三个约定取件点全部保留，
  能在收车（clock 18000）前多搬。
- **南北混跑** `trip-mix-07`（同一趟车接南北两区）若直接切裸新版，密度簇
  （`north-density` 组 3 件北区大件）挤占 `limit=4`，回读结果只剩
  `N-EXTRA-1/N-EXTRA-2/N-EXTRA-3/S-AGREE-01`，**漏掉南区原约定取件点 `S-AGREE-02`**。
- 放行裁定：混跑趟车**不切裸新版**，固定使用发布内的 `v1-agreed` 约约保护档
  （密度簇每类至多 1 件、强多样性惩罚），正式装车单为
  `N-EXTRA-1、N-MIX-1（北）、S-AGREE-01、S-AGREE-02（南）`，三个约定点一个不少。
  风险由趟车级 profile 隔离，**该趟车不拖住北区上线**；回执判定
  `RELEASE_NORTH_WITH_GUARD`（带护栏放行）。

## 四条硬约束如何落实

| 任务要求 | 机制与证据 |
|---|---|
| 历史试算不得计入晚到补录，哪怕记录预约时间更早 | 补录 `bk-late-01` 预约时段 `[8800,10300]`、`begin=8400`，但到达/绑定 `updated=13500`；历史试算 at=11000 走 `frame(11000)` 只读到 cursor=1 旧档案，且 `domain.live()` 的 `updated<=at` 二次裁剪。`out/trial_rerun.json` 记录两次重跑完全一致、补录未出现；`arrival_crop_audit` 用 cursor=3 当前帧按 11000 重放仍裁掉补录。 |
| 放行后原本能按约签单的取件点不能少 | 闸门对每趟车比对 `agreed_stops` 与正式回执 `items[].collect`；`out/gate_evidence.json` 的 7 项检查全部通过，`out/readback_report.json` 中三趟 `agreed_coverage.all_covered=true`。 |
| 试算即使重跑，正式装车单也不新增 | 历史试算与 A/B 对比由 `liftshare.shift_release.compute_receipt` 在内存封口，不调用 `receipts` 落账；台账行数 试算前 0 → 试算后 0。正式 3 张装车单经 `LiftDesk.decide` 落账后，重跑 `decide` 与 `batch` 同批回读均命中 `(actor,request,cursor)` 幂等主键，行数稳定为 3；见 `out/ledger_counts.json`。`out/cli_sheets/` 是事后经 `cli load-plan` 重放的同一回执（与 `out/sheets/` 逐字节相等）。 |
| 拿同一批预约回读哪些趟车实际用了新版排序 | `tickets/*.json` 是同一批当班预约工单；发布配置 `config.ranking.profiles` 给每个 profile 一个版本号，回执 `ordering.ranking_policy` 记录实际 profile/版本/参数，`out/readback_report.json` 给出逐趟结论：`trip-north-01/02 → v2-density/sort-v2-density（用新版）`，`trip-mix-07 → v1-agreed/sort-v1-agreed（保护档，未用裸新版）`。 |

## 时间线（固定演练时钟，秒刻度，约定同 sample_data）

| clock | 事件 | 发布游标 |
|---|---|---|
| 6000 | `cli seed` 写入 19 条当班档案（北区 11 条、早班批 2 条、混跑 6 条）+ 旧版排序 | cursor 1 / generation 1 |
| 11000 | 历史试算时刻（operator 回放），晚到补录尚未到达 | 读 cursor 1 |
| 13500 | 晚到补录 `bk-late-01` 经 changes upsert 入库（`updated=13500`，预约时段更早） | cursor 2 / generation 2 |
| 14000 | 发布新版排序 `sort-v2-density` 与 `v1-diversity/v1-agreed/v2-density` 三个 profile | cursor 3 / generation 3 |
| 14400 | 当班决策：3 趟车正式装车单 + 同批回读 | receipts @ cursor 3 |
| 18000 | 收车截止 | — |

## 复现

```sh
bash scripts/solo-dev.sh                 # 可选：准备 .venv（标准库即可运行）
bash scripts/run_shift_release.sh        # 重建 state/decisions.sqlite 并跑完整流程
.venv/bin/python -m pytest -q            # 43 项测试（含 tests/test_shift_release.py）
```

脚本依次执行：`cli seed` → `cli publish publish_backfill.json` →
`cli publish publish_v2.json` → `python -m liftshare.shift_release`
（试算/闸门/正式单/回读/回执）→ 三趟 `cli load-plan` 回读 → `cli versions`。
数据库默认 `state/decisions.sqlite`（gitignore），可用 `DB=... RESET_DB=0` 复用。

也可手动查看证据：

```sh
PYTHONPATH=src .venv/bin/python -m liftshare.cli --db state/decisions.sqlite versions
cat ops/shift-20261202/out/shift_release_receipt.md
```

## 文件清单

- `seed_shift.json` — 种子档案（cursor 1，旧版排序），供 `cli seed --sample`
- `publish_backfill.json` — 晚到补录发布包（cursor 2）
- `publish_v2.json` — 新版排序与 profile 发布包（cursor 3）
- `shift_package.json` — 班次清单：趟车、业务区、约定取件点、时间线、裁定规则
- `tickets/trip-north-01.json`、`trip-north-02.json`、`trip-mix-07.json` — 同一批当班预约工单
- `trials/historical_trial_batch.json` — 历史试算批（at=11000，内存重跑）
- `out/` — 生成产物：放行回执（json/md）、闸门证据、试算重跑、台账计数、回读报告、
  正式装车单回执 `sheets/`、CLI 回放 `cli_sheets/`、发布历史 `versions*.json`

## 代码改动（向后兼容）

- `src/liftshare/route_diversity/service.py`：排序策略支持发布内命名 profiles 与
  `context.sort_profile` 趟车级选择，回执/诊断新增 `ordering.ranking_policy`
  （版本、profile、实际参数）；无 profiles 时行为与旧版完全一致（原 39 项测试不变）。
- `src/liftshare/shift_release.py`：当班放行编排（内存试算、A/B 闸门、幂等正式单、
  同批回读、回执与 Markdown 渲染）。
- `tests/test_shift_release.py`：本场景的端到端不变量测试（4 项）。
