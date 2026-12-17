# agentic.md — ctpbee fork: architecture, conventions, and local changes

Working notes for AI agents and developers on this local editable checkout of
[ctpbee](https://github.com/ctpbee/ctpbee). **Violating the conventions below
silently corrupts tick data or breaks hot-path throughput.**

## What this fork feeds

This checkout is the market-data engine of the local "hive" stack:

- `hive_recorder` (in the `hive` repo) embeds a `CtpbeeApi` extension and
  streams every tick to the hive gRPC server;
- `ctpbee.date.trade_dates` is the source of the futures trading calendar
  (via `hive/extral_update/update_trading_date.py` → hft DB `trading_date`
  table, and as the recorder's in-process gate `_is_trading_time`);
- `.ctpbee/contract/*.json` feeds `hive_tool`'s `contracts` table
  (pricetick / multiplier for slippage and PnL).

Changes here are **upstreamable by design**: minimal diffs, behavior-preserving,
English comments explaining motivation and equivalence.

## Architecture map

```
C++ CTP callbacks (interface/<broker>/md_api.py, td_api.py)
  └─ onRtnDepthMarketData → build TickData → Event → blinker signal
       common_signals.tick_signal            (module-level, tick/bar/timer)
       app.app_signal.<event>_signal         (per-app: order/trade/...)
  └─ Recorder (record.py, the data center)
       process_tick_event (@call decorator, helpers.py)
       ├─ LocalPositionManager.update_tick (data_handle/local_position.py,
       │    one dict lookup; PositionHolding recomputes pnl only when the
       │    price / position signature changed — see changelog 2026-08-21b)
       ├─ app.tools[*].on_tick(tick)
       └─ app._extensions → CtpbeeApi subclasses (e.g. hive_recorder)
```

| Module | Role |
|---|---|
| `app.py` | `CtpBee` container: config, extensions, tools, engine lifecycle |
| `interface/ctp`, `ctp_rohon`, `ctp_mini` | Broker adapters (MD = market data, TD = trading). The three `md_api.py` copies share the same tick-parsing shape — keep them in sync |
| `constant.py` | `Entity` data objects (`TickData`/`OrderData`/...) under `@frozen` attribute protection; `Event` |
| `record.py` | `Recorder`: latest tick/order/trade per symbol, local position manager, fan-out to tools + extensions |
| `signals.py` | blinker signals; common (tick/bar/timer) vs per-app |
| `helpers.py` | `call` decorator (event → extension dispatch), shared utilities, `build_tick_datetime` |
| `func.py` | `Hickey` 7×24 process manager (`auth_time` session gating; hive_recorder shifts open times by −300 s), legacy `get_current_trade_day` (hive uses its own calendar) |
| `date.py` | `trade_dates` list (1990 → **2027-12-31**), O(1) membership/index and shared session calendar; 2027 is rule-derived pending annual exchange notices |

## Hot-path optimization (2026-08-21, this branch)

Per-tick Python-side fixed cost: **~412 µs → ~3.4 µs** (~120×). Two changes:

1. **`build_tick_datetime()` in `helpers.py`** replaces the per-tick
   `datetime.strptime` in all three interfaces:
   - caches the `(year, month, day)` tuple per `ActionDay` (constant within a
     session; cache grows a few entries per day, keyed by `date.today()` for
     the fallback so midnight rolls over automatically);
   - direct `datetime(...)` construction (~0.3 µs vs ~3.7 µs);
   - **millisecond quantization to 100 ms is preserved deliberately**
     (`int(UpdateMillisec / 100)` legacy semantics: 550 ms → `".5"` → 500 ms).
     Changing to full ms precision is a downstream contract decision
     (dedup keys, minute-bar boundaries), not a free fix;
   - DCE branch (`use_today=True`): ActionDay is the trading day on DCE, so
     local today + UpdateTime is used (upstream issue #165);
   - empty/invalid ActionDay falls back to today — the old code raised
     `ValueError` here, the only intentional behavior delta.
2. **`constant.py`**:
   - `__set_attr__` (the `@frozen` guard) now reads the caller function name
     via `sys._getframe(1).f_code.co_name` instead of
     `inspect.getframeinfo(...)`: identical semantics (same frame's function
     name, same underscore-prefix allow rule, same error message),
     ~14 µs → <1 µs per attribute write;
   - `Entity.__init__` writes constructor kwargs with one
     `self.__dict__.update(mapping)` instead of ~40 `setattr` calls —
     equivalent because the guard always allowed `__init__` writes straight
     into `__dict__`; protection after construction is unchanged.

Benchmarks (Windows, Python 3.13): datetime parse 3.7 → 0.3 µs (11×);
`TickData` construction 408 → 3.1 µs (130×).

### Verified equivalence

`tests/test_hotpath_optimization.py` (run `python tests/test_hotpath_optimization.py`,
no DB / no broker needed): 10/10 checks. The legacy `strptime` implementation
is inlined as the oracle: 100 ms quantization matrix (0/49/50/99/100/550/999),
DCE branch, cache isolation across ActionDays, `@frozen` allow/deny by caller
name, TickData 40-field construction + `__post_init__` `local_symbol` +
`_to_dict`. Import smoke covers all three interfaces (no circular imports).

## Backtest hot path (2026-09-22, this branch)

The 2026-08-21 sweep only covered the **live** market-data path. The looper
(`PATTERN="looper"`) had two per-bar fixed costs on top of that, and they were
bigger by two orders of magnitude:

1. **`VessData.last_bar()` in `looper/data.py`** attempted
   `from data_api import Tick, Kline` **once per replayed bar/tick**. `data_api`
   is an optional package that was never open-sourced (see the `todo` in
   `app.add_basic_info`), so in practice the import always fails — and a
   **failed import is not cached in `sys.modules`**: every attempt walks the
   whole `PathFinder` chain, joining and `stat`-ing each `sys.path` entry.
   cProfile on origin/dev: **9.1 `nt.stat` per replayed bar** (179,823 calls for
   19,800 bars), 76% of the profiled time in `nt.stat` alone and ~93% inside
   `importlib._bootstrap._find_and_load`. The probe result is now cached on
   first use (`data_api_types()`, empty tuple when unavailable, so the
   `isinstance` call site needs no branch).
2. **Trade-day resolution at the end of `LocalLooper.__call__`** linearly
   scanned the 8800-entry `trade_dates` list 1-2 times per tick plus a
   `strptime` — 40-46 µs (day session) / 49-60 µs (night session) per bar.
   Extracted as `trade_day_of()` on top of new O(1) primitives in `date.py`
   (`is_trade_date` / `trade_date_index` over a lazily built `{date: index}`
   map) and memoized per `(calendar day, night session)`, so a whole backtest
   resolves each day at most twice. The date conversion inside is pure
   arithmetic — `date(*map(int, s.split("-")))` — because `date.fromisoformat`
   is 3.7+ while `setup.py` declares 3.6 support (it even installs the
   `dataclasses` backport for 3.6); on 3.6 the night/holiday branch would have
   raised `AttributeError` for every night bar.

Benchmarks (Windows, Python 3.11.16, synthetic minute bars, best of 2-3 reps;
the isolated rows are printed by `tests/test_backtest_hotpath.py` itself, the
end-to-end rows by timing `CtpBee.start()` over a synthetic replay — the
per-call numbers are syscall/cache dependent, so treat them as ranges):

| dataset | origin/dev | + probe cache | + trade-day O(1) |
|---|---|---|---|
| 72,600 bars, 1 contract | 90.7-93.0 s (1.25-1.28 ms/bar) | 4.27 s (59 µs/bar) — 21× | **1.13-1.17 s (16 µs/bar) — ~80×** |
| same, no-op strategy instead of a counting one | 80.8-81.9 s (1.12 ms/bar) | — | **1.11-1.14 s (15.5 µs/bar) — 72×** |
| 139,800 bars, 2 contracts | 177 s | — | **3 s** — 59× |
| trade-day block, isolated | 37.6-45.5 µs (day) / 48.7-60.0 µs (night) | — | 0.11-0.14 µs (≈300-500×) |
| `data_api` probe, isolated | 1.1-1.8 ms/bar | 0.037 µs (cached) | ≤1 probe per process |

**Wall-clock numbers scale with background load.** The rows above come from a
single earlier session; re-measuring the 72,600-bar row on the same machine at
~30 % concurrent CPU gave origin/dev 109.5-138.5 s and this branch 1.36-1.47 s
(19-20 µs/bar), i.e. absolute time drifts up to ~50 % while the paired ratio
stays 77-101×. Quote the rows as ranges; the load-independent claim is the
mechanism — one failing `import` and one 8800-entry linear scan taken out of
the per-bar loop, each measured in isolation.

### Verified equivalence

`tests/test_backtest_hotpath.py` (32 checks) inlines **both** pre-optimization
implementations as oracles and verifies on three levels: exhaustive unit
equivalence (all 8800 calendar dates × 5 session buckets, and every natural day
2025-01-01…2027-01-04 × 5 buckets, comparing return values **and** exception
type+message — 925 exception cases included), observability of the caches (a
`meta_path` counter shows 1 path search per 5000 replayed bars vs 1 per bar
before), and an **end-to-end differential backtest**: the same two-contract,
multi-settlement, long+short run executed by the new code and by the restored
old code, asserting identical `daily_life`, identical trade blotter (uuid order
ids excluded) and identical final balance.

Known pre-existing calendar edges the suite locks instead of fixing: a night
bar on the last covered calendar day (now `2027-12-31`) raises `IndexError`, and a
non-trading day whose predecessor is also non-trading raises `ValueError`.
The first-bar order `AttributeError` was fixed on 2026-11-06: settlement sees
the previous timestamp, then matching and strategy callbacks see the current
timestamp. Orders and fills now carry the current row's time.

## Async roadmap (Phase 0 landed 2026-10-10)

CTP callbacks arrive on C++ threads; an asyncio loop cannot be entered from
there, so "make everything await" is not the design question — the bridge is.
Measured on Python 3.13 / Windows Proactor (uvloop on Linux cuts the boundary
cost ~5-10x):

| design | per-event cost | verdict |
|---|---|---|
| sync blinker dispatch (status quo, 3 receivers) | ~2 µs | baseline |
| naive bridge: `call_soon_threadsafe` per event | ~20 µs median single-call | hot-path regression ~10x, rejected |
| **mailbox + batched wake** (`ctpbee/aio.py`) | producer delta ~1.1 µs, drain ~0.2 µs amortized | adopted |

Phases:

- **Phase 0 (landed)** — `ctpbee.aio.AsyncFeed`: a plain blinker receiver with
  a bounded mailbox and coalesced wakes. A short shared lock protects mailbox
  capacity, counters and wake ownership across producers; filters and loop
  scheduling execute outside that lock. The loop drains at most `batch_size`
  events per callback (default 1024) into a bounded `asyncio.Queue` with
  drop-oldest. `mailbox_maxsize` defaults to `maxsize`; mailbox eviction is
  counted in both `mailbox_dropped` and `dropped`. Consumers write
  `async for event in feed:` on the owning loop. `close()` may be forwarded
  from another running loop and waits for the final drain/stop marker;
  cancelling the caller does not cancel cleanup. Overlapping reads fail
  explicitly. No existing dispatch path is changed.
- **Phase 1 (landed 2026-11-06)** — `engine_method="async"` creates an
  `AsyncRecorder` and an `AsyncEngine` on the caller's running loop. Sync and
  async callbacks/tools are awaited sequentially after recorder state updates.
  Timers/account queries and Redis relay workers are loop tasks. Native
  connect/close run in an executor; **the order path stays a direct synchronous
  call**. Market and reliable events have separate bounded FIFO lanes merged
  by arrival sequence. Market overflow evicts old market data only; reliable
  overflow retains the triggering event, rejects subsequent input, disables
  new orders and surfaces `AsyncEngineOverflow` while shutting down. Lifecycle
  operations are owner-loop operations; `app.stop()` is a thread-safe request.
  See `docs/async-engine.md` and the offline `examples/async_backtest.py`.
- **Async replay (landed)** — the existing synchronous data iterators feed
  the async engine one row at a time, waiting for all callbacks and nested
  order events before advancing. Concurrent starts share one replay task.
  Native async data sources (`add_data` over `__aiter__`) remain future work.

Wake ownership (2026-11-06 follow-up): append and wake-flag checks are in the
same metadata critical section. A drain retains wake ownership while a batch
is processed, then either schedules a continuation or releases the flag under
that same lock. Never invoke a user filter, a blinker disconnect or a loop
scheduling method while holding it. This replaces the earlier GIL-dependent
flag pairing and also protects exact multi-producer eviction counts.

## Conventions and known edges (read before touching)

- **`@frozen` rule**: only callers whose function name starts with `_` may
  write `Entity` attributes. Do not weaken the guard; bulk `__init__` writes
  are equivalent precisely because `__init__` was always allowed.
- **DCE timestamps use the local machine date** (`date.today()`) — assumes a
  Beijing-time host. Same class of assumption exists in hive-side code.
- **CTP "no price" sentinels pass through raw** (bid/ask ≈ DBL_MAX on
  limit-locked markets) — normalize downstream if a consumer cares.
- **`date.py` calendar expires 2027-12-31**: after that date the recorder's
  `_is_trading_time`, `update_trading_date.py`, and the `TradingCalendar`
  fallback silently stop recognizing trading days. Replace the calendar source
  (hft `trading_date` table is the intended single source of truth) or bump
  the list before 2028. The 243 dates for 2027 follow the official State Council
  holidays and exchange weekday rules; annual 2027 exchange notices were not
  available in the 2026-11-17 review and must still be reconciled. See
  `docs/trading-calendar-2027.md`. Never add weekend makeup workdays as day
  sessions. Calendar eligibility for night-capable products requires an open
  next weekday (Friday uses Monday); holiday eves and their following early
  mornings are closed. Preserve the original 8800-date prefix through 2026.
- **Replay completeness changed on 2026-11-06**: `VessData` now delivers every
  source's final row and continues other sources until all are exhausted.
  Earlier versions stopped the whole replay at the first exhausted source.
  Historical backtest results can change; the differential suite uses a slow
  oracle with this intentional correction, while preserving its original
  oracle for import-cache checks. Sources may be generators; empty sources
  are skipped, entirely empty input and duplicate symbols raise `ValueError`.
- **Keep the three `md_api.py` copies in sync**; shared helpers
  (`build_tick_datetime`) prevent drift for the parsing path.
- **No optional-dependency `import` inside per-tick / per-bar loops.** A
  *failing* import is never cached in `sys.modules`, so it re-walks `sys.path`
  with a `stat` per entry on every iteration (9 `nt.stat` per replayed bar,
  ~80% of backtest wall time until 2026-09-22). Probe once and cache the
  outcome.
- **`trade_dates` lookups must go through `date.is_trade_date` /
  `date.trade_date_index`**, not `x in trade_dates` / `trade_dates.index(x)`:
  the list has 9043 entries (preserving the 8800-entry 1990–2026 prefix) and any per-tick linear scan shows up immediately in
  profiles.
- **Per-bar / per-tick code may only use APIs available in the oldest
  interpreter `setup.py` claims (3.6 — it even installs the `dataclasses`
  backport for it).** `date.fromisoformat` / `datetime.fromisoformat` are 3.7+
  and would raise `AttributeError` on every night-session bar; build the date
  arithmetically instead — `date(*map(int, s.split("-")))`.
  `tests/test_backtest_hotpath.py` D4 guards this at source level.

## Test infrastructure (hard rule: every change must land with passing tests)

All suites are standalone scripts (no pytest dependency, no CTP callback, no
real Redis): `python tests/<name>.py` exits non-zero on failure.

| Suite | Checks | Covers |
|---|---|---|
| `test_hotpath_optimization.py` | 10 | `build_tick_datetime` equivalence vs legacy strptime oracle, frozen guard semantics, TickData bulk init |
| `test_position_hotpath.py` | 4 | local-position skip-on-unchanged (3000-step randomized oracle, staleness guard, skip observability) |
| `test_dispatcher.py` | 11 | Dispatcher relay hardening (queue isolation, failure containment, LRU, overflow drop) |
| `test_tool_register.py` | 15 | standalone tool_register primitive (order/dedup/unregister, isolation, key isolation, snapshot) + Tool integration |
| `test_config_env.py` | 8 | `Config.from_envvars` (override, typed parsing, fallback, strict mode, prefix) |
| `test_backtest_hotpath.py` | 33 | O(1) calendar primitives and exhaustive trade-day equivalence, import-cache observability, optional `data_api` conversion, end-to-end comparison against a slow oracle with corrected tail delivery: identical settlements, trades, balance and full input count |
| `test_upper_layers.py` | 66 | end-to-end upper-layer simulation with a FakeApp + isolated global signals: constant data objects & frozen protection, Recorder event flow (tick/order/trade/position/account/contract/last, INSTRUMENT_INDEPEND, active-order bookkeeping, init-once), local position deep cases (SHFE vs non-SHFE close priority, frozen spill, order splitting, yesterday conversion), DDDR/UDDR serialization round-trips, Hickey session windows / trade-day derivation, CtpbeeApi `__call__`/`route`/`register`/`subscribe`, Config loaders |
| `test_review_fixes.py` | 16 | 2026-10-10 review fixes: suspend/enable actually freezing dispatch, `_reset_init` re-firing `on_init`, `route()` per-instance map isolation, looper `cancel_order`/`cancel_all` (frozen guard + margin/fee release), per-contract matching (no cross-month fills), `close_position_by_amount` end-to-end, `SIM_PRIMARY_CASH`, `clear_all` completeness, `_to_df` explicit columns, `result()` plot-free, `get_result` non-negative elapsed |
| `test_async_feed.py` | 17 | `AsyncFeed` mailbox bridge (async Phase 0): cross-thread delivery on real tick signal, single-producer ordering, drop-oldest with slow consumer, loop-side filter, multi-signal merge, non-interference with sync blinker receivers, `close()` semantics (disconnect / drain / sentinel), stress conservation (`consumed+qsize+dropped+filtered+filter_errors == received`), loop-closed safety on producer, auto-start on first iteration; review regressions: sentinel forced through a full queue on close, raising filter must not kill the drain (flag unstranding), `async for` on a closed-never-started feed; benchmark: producer delta vs bare signal |
| `test_perf_equiv.py` | 12 | second perf sweep equivalence: `covert_datetime` fast path vs inline dual-strptime oracle (58 string cases incl. single-digit fields, `.%f`, garbage — values **and** exception types; int timestamps; datetime passthrough), `TickData`/`BarData` single-split `__post_init__` vs oracle (derived fields, no-dot IndexError, symbol+exchange construction), `_alpha_of` memo vs old expression, `_COMMON_SIGNALS`/`_TICK_SIGNAL` singleton identity across all three `md_api` copies, `match_deal` empty-pending zero side effects, end-to-end complete bar-for-bar replay equality |
| `test_examples_strategies.py` | 15 | example strategy symbol normalization, incremental spread bars and simulated order gating |
| `test_review_20261106.py` | 19 | complete multi-source replay and iterator protocol, generator/empty/duplicate inputs, first-bar order and current fill timestamps, pending-mailbox close/overflow/in-flight producer/iterator exhaustion/filter truth errors, Dispatcher full-queue shutdown/subscription cleanup/reconnect, interface reload |
| `test_async_safety.py` | 18 | owner-loop validation, transactional start, bounded producer backlog, fair batch draining, sync-filter validation, single-consumer enforcement, cross-loop close, cancellation-safe cleanup, multi-producer ordering/coalesced wakes/conservation, closed-loop cleanup, payload finalizers outside the metadata lock, accurate engine support message |
| `test_async_engine.py` | 30 | native cross-thread events, ordered awaited callbacks/tools, direct order submission, market vs reliable overflow, task-based timers/queries/Redis, startup rollback and cancellation, reload, close cancellation/timeouts, scoped current_app in callbacks/tasks/native lifecycle, private timers, async del_app, concurrent replay starts and complete sync/async differential backtest |
| `test_console_shutdown.py` | 8 | both runners under real Windows Ctrl+C/Ctrl+Break in dedicated hidden consoles, startup/backtest interruption, programmatic stop, handler restoration and thread relay cleanup; subprocesses assert clean exit with no leftover threads |
| `test_native_lifecycle.py` | 4 | all six CTP/mini/Rohon MD/TD adapters: release before login/after disconnect, no release before creation, failed connect cleanup, idempotence and release retry; native methods mocked |
| `test_review_regressions.py` | 8 | SIGINT under Event.wait's lock, deferred stop callbacks and latch reset, concurrent runners exiting out of order, signal fan-out, native local order-ID routing across all gateways, cancel index updates, dotted and numeric bare IDs |
| `test_relay_subscribers.py` | 22 | thread/async relay admission by market-channel subscriptions, idle dropping without Redis hot-path calls, disconnect/backlog discard and fresh-only reconnect, publish receiver counts, Redis failure/recovery, independent order forwarding, concurrent producer/disconnect, background worker shutdown, cancellation, interval validation, both stale-response interleavings and backlog disposal outside the callback lock |
| `test_relay_startup.py` | 14 | thread/async dispatcher PING, NUMSUB and order SUBSCRIBE acknowledgement before native initialization; connection/permission/ack timeout failures on both start and run entries, cleanup/cancellation, reuse of the confirmed subscription, console stop before account connect, API mode skipping Redis |
| `test_trading_calendar_2027.py` | 21 | unchanged historical prefix hash; every 2026/2027 date, month counts, weekends/makeup closures, 18 weekday holidays, bidirectional holiday/year transitions and bounds, preholiday nights, first-day recovery, Friday/Saturday attribution, all valid 2027 night mappings, process margins, custom windows and run_forever integration |

351 checks in total across the 20 suites. The perf-equivalence replay now
expects the complete input, including final rows (2026-11-06 correction).

Behavioral quirks locked by characterization (see suite comments):
`PositionData.local_position_id` uses `str(enum)` (`ag2612.SHFE.Direction.LONG`);
`OrderData`/`CancelRequest` both accept string and enum exchanges (the
CancelRequest enum-only trap was fixed via `_exchange_code`, changelog
2026-08-21i);
`main_contract_mapping` keys strip digits from the whole local_symbol
(`ag2612.SHFE` → `AG.SHFE`). Formerly `DDDR.encode→parse` was not
self-consistent — fixed (see changelog 2026-08-21g).

## Changelog

| Date | Change |
|---|---|
| 2026-11-17 | Append 243 rule-derived 2027 trading dates (Jan 4–Dec 31), retaining the original 8800-date prefix exactly and validating all 2026 dates against the exchange notice. Sources: published 2027 State Council holidays plus exchange weekday/holiday rules; annual exchange-specific 2027 notices still require review. Weekend makeup workdays stay closed. Shared session eligibility fixes holiday-eve night/early-morning admission; Friday nights and Saturday early mornings remain valid, including run_forever. Existing process margins and looper attribution semantics remain. Negative get_day_from offsets no longer wrap from the oldest date into the newest year. Added 21 calendar/session checks; all 351 checks across 20 suites pass. See docs/trading-calendar-2027.md. |
| 2026-11-06h | Dispatcher startup now validates Redis PING, tick NUMSUB and an acknowledged order SUBSCRIBE before connecting native accounts; failed checks close resources and report endpoint/cause. Only Mode.DISPATCHER requires this; Mode.API skips Redis. Reuse the confirmed subscription, poll reads with finite waits for clean stop and old-client idle compatibility, disable implicit sync command retries and configure socket timeouts. Async startup has an overall timeout, preserves cancellation and closes both resources on failure. Console polling precedes native thread initialization. Fixed review findings: positive async publish replies cannot reopen a disconnected gate, stale positive NUMSUB replies are rejected by state generation, and thread backlog disposal runs outside the callback lock after swapping queues. Original review probes now show zero queued ticks with zero subscribers and callback wait about 0.01 ms instead of 41.84 ms. Added 14 startup checks plus 3 concurrency regressions; all 330 checks across 19 suites pass. |
| 2026-11-06g | Thread and async market relays now admit ticks only while `PUBSUB NUMSUB TICK_KERNEL` reports direct subscribers. Background checks default to 0.5 s (`RELAY_SUBSCRIBER_INTERVAL`); tick callbacks never query Redis. Zero publish receivers, failed checks/publishes and shutdown disable admission and discard pending relay ticks. Thread admission and clearing share a short lock; async monitoring is an owner-loop task. Existing local clients use SUBSCRIBE; pattern-only subscriptions are not counted. Order forwarding and local recorder/strategy processing remain independent. Added 19 offline subscriber lifecycle/error/concurrency checks and extended async engine integration; all 313 checks across 18 suites pass, including real Windows console control events. |
| 2026-11-06f | Fixed three confirmed review findings. Console handlers only set a lock-free latch; runner polls/watchers invoke stop outside the signal handler. Main-thread runners share one process registration and restore the original handlers after the last exit, regardless of exit order; one signal stops all of them. Relay maps normalize native local IDs to bare string keys, shared with callbacks and cancellations; the test trader now returns the real local-ID format. All seven initial reproduction checks failed before the fix; with numeric-ID coverage there are eight new checks, 294 total across 17 suites. |
| 2026-11-06e | Native shutdown follow-up: all six CTP/mini/Rohon adapters track API creation and share `close_native_api`, so close releases resources before login and after disconnect as well as while connected. Mini TD close is implemented; successful close is idempotent and failed release remains retryable. No tick parsing changes. Four regression checks cover all six implementations with mocked native calls; total 286 checks across 16 suites. |
| 2026-11-06d | Added a common blocking `app.run()` console entry for thread and async engines, main-thread signal handling with Windows-compatible polling, SIGINT/SIGBREAK/SIGTERM handling and restoration. Thread shutdown now stops/joins refresh and relay workers cooperatively, closes interfaces and unregisters recorder callbacks; startup and backtest loops honor stop requests. Async-owned tasks and native executor calls carry their app context; timers do not subscribe to legacy global broadcasts. Added 8 console checks (including real Windows control events) and 2 additional async integration cases. Total 282 checks across 15 suites. See `docs/console-shutdown.md`. |
| 2026-11-06c | Implemented the async engine, async recorder/strategy and tool dispatch, task-local app context, safe native startup/shutdown, per-app async refresh/timers, task-based Redis relay, and serial async backtest replay with shared concurrent starts. Reliable events have fail-closed capacity handling; action.send_order remains synchronous and is disabled during failure/shutdown/reload. Added lifecycle APIs, offline example and `docs/async-engine.md`; async del_app releases exactly once outside the registry lock. Added 28 integration checks; total 272 across 14 suites, with sync/async settlements, trades and balance compared. Native CTP and Redis servers were simulated. |
| 2026-11-06b | Async follow-up: 10 failures reproduced across 13 initial safety scenarios. Bound the producer mailbox (default capacity = delivery maxsize), count pre-delivery drops separately, protect producer metadata with a short lock, drain bounded batches to yield the loop, validate start/iteration ownership, roll back failed signal connections, reject async predicates, enforce one pending consumer, await owner-side completion on cross-loop close and shield cleanup from cancellation, discard/disconnect after owner-loop closure. Discarded payload references are released outside the lock to prevent reentrant finalizer deadlocks. Clarified that the async engine is not implemented. Added 18 safety checks; total 244 across 13 suites. The safety suite also passes with asyncio debug enabled; original hot-path benchmark still passes. See the review's async follow-up for overload semantics and remaining limits. |
| 2026-11-06 | Functional review: complete multi-source replay (including final rows), iterator/generator support and explicit empty/duplicate-source errors; initialize current looper time before matching/callbacks; flush AsyncFeed mailbox before stop marker, contain in-flight producers and filter truth-value failures, preserve iterator exhaustion; Dispatcher shutdown marker survives full queues, subscriptions close on failure/stop, reconnect backoff is interruptible; `reload()` resets the interface gate; discover packages so wheels include Rohon. Added 19 regressions and a full-count differential check, 226 checks across 12 suites pass. Wheel built and imported in isolation, including Rohon and report templates. See `docs/review-2026-11-06.md` for compatibility and remaining boundaries. |
| 2026-08-21 | Hot-path optimization: `build_tick_datetime` (+ActionDay cache) shared by ctp/ctp_rohon/ctp_mini; `@frozen` guard via `sys._getframe`; `Entity.__init__` bulk init. Equivalence suite `tests/test_hotpath_optimization.py` (10 checks) + benchmarks. No public API change; only behavior delta: empty ActionDay now falls back to today instead of raising. |
| 2026-08-21b | Position hot path (`data_handle/local_position.py`): `update_tick`/`update_bar` skip pnl recompute when inputs are unchanged — pnl is a pure function of `(last_price, pre_settlement, positions, avg prices, size)`; the signature is compared against **current** attributes so external mutations (trade/position callbacks, yesterday-holding conversion) always trigger a recompute on the next tick (no stale pnl). `LocalPositionManager.update_tick/update_bar` use a single dict lookup. Benchmarks (both-side positions): recompute 0.31 µs → skip 0.10 µs (3×; ~60-80% of real ticks carry an unchanged price). Equivalence suite `tests/test_position_hotpath.py` (4 checks: 3000-step random trade/tick oracle, staleness guard, skip observability, changing-price correctness). |
| 2026-08-21c | Dispatcher (`stream.py`, `Mode.DISPATCHER` Redis relay) reliability hardening — wire protocol and callback signatures unchanged: ① `on_tick` only enqueues (hot path); serialization + publish run on a background thread, bounded queue (100k) drops oldest on overflow with a running counter; ② all publications go through `_publish`, which throttles warnings and never raises — a Redis outage can no longer propagate into the CTP callback chain; ③ the upstream listen loop reconnects on a fixed 5 s backoff and isolates per-message failures (`_handle_upstream`) so one bad order no longer kills the listener thread; ④ `order_key_map` is a bounded LRU (10k; evicted ids fall back to the pre-existing default index 0); ⑤ `send_order` returning empty no longer pollutes the map; ⑥ `UDDR` parse failures are logged (throttled) instead of silently swallowed; ⑦ added `close()` for best-effort thread shutdown. Suite `tests/test_dispatcher.py` (11 checks, FakeRedis injection, no real Redis needed). |
| 2026-08-21d | `tool_register` extracted into a **standalone stdlib-only primitive** (`ctpbee/tool_register.py`) so other libraries can use it without importing the ctpbee app machinery — ctpbee's own `Tool` is now just its first consumer. The decorator accepts any hashable key (string / enum / None, not just `ToolRegisterType`); hooks receive the decorated method's **return value** (existing contract, now documented). Fixed in the process: `functools.wraps` preserved; snapshot iteration (register/unregister during a fire no longer raises `Set changed size`, takes effect next round); per-hook exception isolation with throttled logging (a bad hook can no longer propagate into the tick dispatch chain); ordered + deduplicated hook lists (sets previously gave nondeterministic order); lazy `_linked` creation (never-subscribed objects cost one `getattr`; underscore-named creation keeps frozen `Entity` hosts writable); `add_func` raises a clear `ValueError` on unknown types (was `None.add` AttributeError); `remove_func` added for symmetry; **base `Tool.on_tick/on_order/on_trade/on_position/on_account` are now decorated**, so `subscribe()` works out of the box (previously the mechanism never fired unless the user decorated their own subclass — a silent dead-end). New public helpers `register_tool_hook(obj, key, func)` / `unregister_tool_hook(obj, key, func)` exported from `ctpbee`; `from ctpbee.func import tool_register` keeps working via re-export. Suite `tests/test_tool_register.py` (15 checks: standalone plain-class usage, order/dedup/unregister, exception isolation, key isolation, snapshot semantics, zero-subscription path, wraps, Tool integration incl. base activation and explicit errors). |
| 2026-08-21e | `Config.from_envvars(prefix="CTPBEE_", silent=True)`: reads config from prefixed env vars — values JSON-parsed (bool/int/float/list/dict; `CONNECT_INFO` as a JSON string), unparseable values fall back to the raw string, keys must be uppercase after prefix stripping (consistent with `from_mapping`), `silent=False` raises on non-conforming entries. Recommended precedence: `from_json` then `from_envvars` so env overrides the file. Suite `tests/test_config_env.py` (8 checks). |
| 2026-08-21f | Comprehensive upper-layer simulation suite `tests/test_upper_layers.py` (61 checks, no CTP / no real Redis — FakeApp + isolated global signals). Covers the full Recorder event flow, local-position deep cases (close priority by exchange, frozen spill, SHFE order splitting, yesterday conversion), DDDR/UDDR serialization round-trips, Hickey session windows, trade-day derivation, CtpbeeApi dispatch (`__call__`, `route`, `register`, `subscribe`) and Config loaders. Established the standing rule: **every change lands with passing tests** (109 checks across 6 suites total). Characterization-locked upstream quirks are listed in the test-infrastructure section above. |
| 2026-08-21g | Fixed `DDDR.encode→parse` self-inconsistency (the long-standing `fixme`): `loads` restores `dumps`-produced payloads directly as entity objects, so `__parse__` now adopts the object as-is and only falls back to the key-sniffing reconstruction when the inner data is a plain dict (legacy hand-built payloads keep working). Round-trip checks for TickData/OrderData/TradeData/ContractData added to `test_upper_layers.py` (now 65 checks; 113 total across 6 suites). |
| 2026-08-21h | Replaced the five duplicated try/except exchange fallbacks in `constant.py` `__post_init__` methods with a single module helper `_exchange_code()` using the `getattr(exchange, "value", exchange)` idiom — enum takes `.value`, a plain string falls back to itself. Identical semantics (both paths already characterization-tested: string via A2, enum via A3), no exception machinery, one line per site. `CancelRequest` remains enum-only (documented quirk); switching it to `_exchange_code` as well would also fix the `create_cancel_request()` trap if desired. |
| 2026-08-21i | `CancelRequest.__post_init__` now uses `_exchange_code` — accepts string **and** enum exchanges, defusing the trap where `OrderData.create_cancel_request()` crashes on a string-exchange OrderData (`AttributeError: 'str' object has no attribute 'value'`). Test `test_upper_layers.py` A7 locks the string path (66 checks; 114 total across 6 suites). |
| 2026-08-21j | Examples medium-severity fixes (high-severity items intentionally left: test credentials in config.json and expired contract codes are user-maintained): ① `spread_arbitrage.calculate_spread` now appends exactly one spread per time-aligned minute (timestamp alignment + same-minute dedup via `_last_pair_dt`) instead of re-zipping the entire two-leg window on every bar (O(window) churn per bar; positional, not temporal, pairing); ② `atr_strategy.on_contract` enriches `instrument_set` with the `local_symbol` form — the `INSTRUMENT_INDEPEND` filter compares `event.data.local_symbol`, so a bare contract name silently dropped every tick; ③ `openctp_client` order gating: at most one action per 20 ticks (was: FOK order on nearly every tick) with local net-position tracking from `on_trade`. Suite `tests/test_examples_strategies.py` (15 checks; 129 total across 7 suites). |
| 2026-08-21k | User-facing HTML documentation `docs/index.html` (single file, terminal aesthetic, no build step): quickstart, config reference incl. `from_envvars`, architecture/event-flow diagram, strategy callbacks, order-action semantics (documents the `buy_close`=平多头 naming trap), standalone `tool_register`, looper backtest, performance characteristics, user caveats (calendar horizon 2026-12-31, 100 ms timestamp quantization, DCE local-date host assumption, CTP no-price sentinels, INSTRUMENT_INDEPEND local_symbol form), test suites. Entries added to root `README.md` and `examples/readme.md`. HTML tag balance verified; 7 suites still green (129 checks). |
| 2026-08-21l | Docs expanded per review: ① new "Tools usage" section (write a Tool subclass, with_tools/add_tool/get_tool, subscribe/remove_func via CtpbeeApi or the tool object, kline injection, plus the standalone primitive); ② full config.json demo; ③ examples showcase (login/ATR, run_arb spread, kline, looper backtest, openctp, strategy library); ④ bilingual zh/en with a sidebar toggle persisted in localStorage; ⑤ new "Data structures" section (TickData cumulative-volume semantics, OrderData/TradeData status machine and Δpos = direction × volume, PositionData yd/frozen/pn semantics, requests/enums). Section count 12; tag balance verified; suites still green. |
| 2026-09-22a | Backtest (looper) hot path: ① `VessData.last_bar` no longer runs `from data_api import Tick, Kline` once per replayed bar — the optional `data_api` package is unpublished, so that import always failed, and failed imports are not cached in `sys.modules` (each attempt re-walks `sys.path` with a `stat` per entry: cProfile on origin/dev shows 9.1 `nt.stat` per replayed bar — 179,823 calls for a 19,800-bar run, 76% of profiled time in `nt.stat` and ~93% inside `_find_and_load`). Probe now happens at most once and the result is cached (`data_api_types()`, empty tuple when unavailable); the `data_api → to_bumblebee()` branch keeps its semantics (`isinstance(nx, Tick) or isinstance(nx, Kline)` → the equivalent single `isinstance(nx, (Tick, Kline))`), including non-ImportError propagation and "a raising data_api is not cached as unavailable". ② `LocalLooper.__call__`'s trailing trade-day block (1-2 linear scans of the 8800-entry `trade_dates` + a `strptime` per tick, 40-60 µs) extracted as `trade_day_of()` over new O(1) primitives `date.is_trade_date` / `date.trade_date_index` (lazily built `{date: index}` map, so live-only processes pay nothing at import) and memoized per `(calendar day, night session)`. `get_day_from` uses the same primitive. Net effect on synthetic minute bars: 90.7-93.0 s → **1.13-1.17 s** (≈80×, 1.28 ms → 16 µs per bar; 72× with a no-op strategy instead of a counting one — 80.8-81.9 s → 1.11-1.14 s) for 72,600 bars, 177 s → **3 s** (59×) for a 139,800-bar two-contract run. Re-measured on the same host under ~30 % concurrent CPU: 109.5-138.5 s → 1.36-1.47 s, paired ratio 77-101× (see the benchmark note on load dependence). Behavior-preserving: both pre-optimization implementations are inlined as oracles in `tests/test_backtest_hotpath.py` (32 checks: exhaustive value+exception equivalence, cache observability, end-to-end differential backtest); the 2026-08-21d/2026-08-21j first-bar `LocalLooper.datetime` `AttributeError`, the calendar-horizon `IndexError` and the holiday `ValueError` are locked as characterization, not changed. Review follow-up (Copilot): the extracted date conversion is now `date(*map(int, s.split("-")))` instead of 3.7+ `date.fromisoformat` — `setup.py` declares 3.6 support, and on 3.6 the night/holiday branch would have raised `AttributeError` for every night bar; check D4 now guards the hot path at source level (still 32 checks). Suites: 161 checks across 8, all green. |
| 2026-10-10 | Functional-review fix sweep: 13 confirmed bugs, each reproduced with a failing script before fixing. New suite `tests/test_review_fixes.py` (16 checks); 177 checks across 9 suites, all green. ① `suspend_extension`/`enable_extension` were no-ops — `extension.__frozen` set inside class `CtpBee` name-mangles to `_CtpBee__frozen` while `CtpbeeApi.__call__` reads `_CtpbeeApi__frozen`; now routed through new `CtpbeeApi._set_frozen()`. ② `run_forever` reset a nonexistent `f_init` attribute — replaced by `CtpbeeApi._reset_init()` so `on_init` re-fires after weekend recovery. ③ `CtpbeeApi.route()` mutated the class-level `map` shared by every instance — `__init__` now copies it per instance. ④ Looper cancel path: `cancel_order` wrote `order.status` directly (rejected by the `@frozen` guard — backtest cancel always raised `AttributeError`) and `cancel_all` iterated dict *keys* setting `.status` on strings; both now use `__set_hole__`, release frozen margin/fee and update the local position. ⑤ `match_deal` matched orders at product-letter level (`ag2412`/`ag2501` both → `agSHFE`) so a pending order could fill at another month's price — now exact `local_symbol` comparison (differential backtest unaffected: it trades different products). ⑥ `Account.close_position_by_amount` iterated dict positions with attribute access and called `self.interface.action` which `LocalLooper` never provided (despite its own comment claiming so) — now `obj=True` PositionData plus new `LocalLooper.action`/`logger` properties forwarding to the app. ⑦ `Account.result` no longer `plt.show()`s on every call (blocked on matplotlib installs) nor swallows exceptions via `finally: return`. ⑧ `LooperYou.connect` called the float attribute `initial_capital` — now `update_params({"initial_capital": ...})`, `SIM_PRIMARY_CASH` works. ⑨ `Recorder.clear_all` also clears `main_contract_mapping` (unbounded append per EVENT_LAST), `local_contract_price_mapping`, `bar`, `logs`. ⑩ `Entity._to_df` passes explicit columns (`list.remove()` returned `None`; old behavior worked only by pandas accident). ⑪ `min_limit_order_volume` was mapped from `MaxLimitOrderVolume` in both ctp and ctp_rohon `td_api.py`; duplicate dead first `connect()` removed from ctp `td_api.py` (the second definition silently won). ⑫ `CtpBee.get_result` elapsed via `total_seconds()` (field-wise subtraction went negative across midnight). |
| 2026-10-10b | Async Phase 0: new `ctpbee/aio.py` `AsyncFeed` — a blinker-to-asyncio mailbox bridge that lets async consumers `async for event in feed` over any ctpbee signal without touching the sync hot path. Producer side (CTP callback thread) is `deque.append` + an atomically throttled wake (`call_soon_threadsafe` once per batch — measured median single-crossing ~21 µs on Windows Proactor, which is why naive per-event bridging was rejected: ~10x over the ~2 µs sync dispatch); drain runs on the loop into a bounded `asyncio.Queue` with drop-oldest. Measured producer delta vs bare signal ~1.1 µs/event, drain ~0.2 µs amortized. Wake-flag pairing documented in-module (producer `[append; read flag]`, drain `[flag=False; re-read mailbox]`) — reordering strands events. Suite `tests/test_async_feed.py` (14 checks incl. stress conservation `consumed+qsize+dropped+filtered == received` and a producer-cost benchmark); 191 checks across 10 suites. Exported as `ctpbee.AsyncFeed`. Phase 1 (`engine_method=async`, order path stays sync) and Phase 2 (async looper replay) sketched in the roadmap section. |
| 2026-10-10c | Review pass over the day's three commits found and fixed 3 defects in the new `AsyncFeed` (each reproduced with a failing script before fixing; suite now 17 checks, 194 total across 10): (1) `close()` with a full delivery queue swallowed the sentinel (`QueueFull: pass`) — the consumer drained the buffer then blocked on `get()` forever; the sentinel now evicts one oldest event to make room (loss of one stale datum buys guaranteed termination, consistent with drop-oldest; counted in `dropped`). (2) a raising user `filter` killed `_drain` mid-callback and left `_wake_pending` stuck True — every later event piled into the mailbox with no wake (feed silently dead). Filter exceptions are now caught per event (counted in a new `filter_errors` counter, throttled warning) and the drain body runs under try/finally so the flag is released and the mailbox rechecked no matter what. (3) `async for` on a never-started, closed feed raised `RuntimeError` from the implicit `start()` instead of terminating cleanly. Also documented: one consumer per feed; single-writer wake-flag pairing relies on the GIL (free-threaded builds need a lock if ever targeted). The other two commits (fix sweep `fcb8053`, README `92deccd`) were re-audited with no new findings. |
| 2026-10-10d | Released **1.8.1** (`ctpbee/__init__.py` is the single source of truth; `setup.py` reads it via regex, `docs/index.html` display version bumped along). Contents: the 13-bug fix sweep (`fcb8053`), AI-agent README pointer (`92deccd`), `AsyncFeed` blinker-to-asyncio mailbox bridge — async Phase 0 (`78dcb85`) — plus its same-day review fixes (`c52fd17`). 194 checks across 10 suites green. |
| 2026-10-10e | Second perf sweep (behavior-preserving; every change has an inline pre-change oracle in `tests/test_perf_equiv.py`, 12 checks; 206 across 11 suites, all green incl. the H1-H3 differential backtest): ① `Bumblebee.covert_datetime` gained a manual fast path for strict `YYYY-MM-DD HH:MM:SS` strings (~0.4 µs vs strptime ~3.3 µs; the function runs once per replayed bar) with byte-identical fallback to the old dual-strptime chain for `.%f`/odd input — 58-case oracle incl. exception-type equality. ② `LocalLooper.__call__` memoizes the product-alpha key per local_symbol (`_alpha_of`, bounded by contract count). ③ `LocalLooper.on_event` resolves bar/tick signals from a module-level dict instead of a per-bar `import` statement + f-string + attribute chain; app-level signals keep the dynamic lookup. ④ `match_deal` early-returns on empty pending (zero side effects before). ⑤ `TickData`/`BarData.__post_init__` splits local_symbol once and writes via `__dict__` (guard always allowed underscore callers; same precedent as the bulk `__init__` update). ⑥ all three `md_api.py` copies pre-bind `_TICK_SIGNAL` at module level (singleton object; connect/disconnect semantics unchanged). Measured: backtest replay 11.74 → ~7.1 µs/bar (**-40%**, string-datetime data), live dispatch 2.34 → 2.27 µs/tick plus ~0.05 µs in the CTP callback path. Also documented a pre-existing quirk (not fixed — it would change backtest results): `VessData.last_bar` runs `next()` before returning, so each data source's final bar is swallowed by the terminal `StopIteration`. blinker's own `send` costs ~0.86 µs/event (iscoroutinefunction check per receiver dominates) — external cost, left untouched. |
| 2026-10-10f | Review of the perf sweep (2d7df9c) found **two real divergence classes** in the `covert_datetime` fast path — both reproduced, both fixed, both locked by tests. The manual parser was more permissive than `strptime`: ① `int()` accepts what strptime rejects (`int('20_6')` = 206, `int(' 1')` = 1), silently turning inputs the old code rejected into wrong dates; ② field width/charset: %Y is exactly 4 `\d` digits (Unicode Nd accepted) while %m/%d/%H/%M/%S use ASCII `[0-9]` classes at 1-2 chars — so `'206-…'`/`'005'`/`'0２'` diverged. The fast path now carries an exact-acceptance guard (year: len 4 + isdigit; others: isascii + len 1-2 + isdigit; value ranges stay covered by the `datetime()` constructor falling back). `tests/test_perf_equiv.py` E1a grew adversarial cases plus a seeded 3000-case mutation fuzz (alphabet includes fullwidth digits, superscripts, whitespace, signs); a one-off 50 000-case fuzz with a wider alphabet reports **0 divergences** (values and exception types). Guarded fast path costs ~1.1 µs vs strptime 3.3 µs (net backtest gain stays ~36%: 11.74 → ~7.4 µs/bar). All 11 suites green. |
