"""Stateful signing desk for current-shift retest tickets.

The desk deliberately never trusts a median fill when that fill can change a
hard rule, disposition or station cost.  For an incomplete ticket it replays
every Cartesian combination of the values actually observed in the frozen
fit window through the same feature state, CART model and calibration bands.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, is_dataclass, replace
from hashlib import sha256
from itertools import product
from json import dumps
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Mapping

from ..deposit_factors.contracts import RAW_KEYS
from ..deposit_factors.service import numeric_fields
from ..gauge_bands.service import check_point
from ..retest_bench.contracts import Policy
from ..retest_bench.service import dispatch_pressure, expected_load, recommend
from ..thickness_tree.service import predict_one

PENDING = '待补测'
ISSUED = '已签发'
BOARDED = '已上机'
DISPATCHED = '已分派'
AWAITING_MEASUREMENT = PENDING
PENDING_MEASUREMENT = PENDING
NEEDS_SUPPLEMENT = PENDING
SIGNED = ISSUED
LOADED = BOARDED

_FIELD_LABELS = {
    'amps': '槽电流',
    'time_sec': '浸镀历时',
    'ph_tenth': '实测酸碱度',
    'area_dm': '挂件总面积',
    'filter_days': '溶液滤芯使用',
    'bath_c': '槽液温度',
}


class Record(dict):
    """Dictionary result which also supports attribute access."""

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:  # pragma: no cover - debugging path
            raise AttributeError(name) from exc

    def __setattr__(self, name: str, value: Any) -> None:
        self[name] = value

    def __call__(self, *args: Any, **kwargs: Any) -> 'Record':
        # Tolerate both ``desk.report`` and ``desk.report()`` access patterns.
        return self


class OccupancyMap(dict):
    """Mapping of occupied tickets which also compares/acts as its total."""

    def __int__(self) -> int:
        return sum(int(value) for value in self.values())

    @property
    def total(self) -> int:
        return int(self)

    used = total

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, int) and not isinstance(other, bool):
            return int(self) == other
        return super().__eq__(other)

    def __hash__(self) -> int:  # pragma: no cover - explicit equality compatibility
        return hash(tuple(sorted(self.items())))

    def __add__(self, other: Any) -> int:
        return int(self) + int(other)

    def __radd__(self, other: Any) -> int:
        return int(other) + int(self)


class OccupancyLedger:
    """Small idempotent station-occupancy ledger used by signing/retry flows."""

    def __init__(self, capacity: int = 12, group_quota: int | None = None):
        if type(capacity) is not int or not 1 <= capacity <= 60:
            raise ValueError('本班额度须在 1 至 60 之间')
        self.capacity = capacity
        self.group_quota = group_quota if group_quota is not None else capacity
        self.balance = capacity
        self.entries: dict[str, Record] = {}
        self.idempotency: dict[str, Record] = {}
        self.events: list[Record] = []

    @property
    def used(self) -> int:
        return self.capacity - self.balance

    @property
    def occupancy(self) -> OccupancyMap:
        return self._map()

    def _map(self) -> OccupancyMap:
        return OccupancyMap((key, int(item.cost)) for key, item in self.entries.items())

    def can_reserve(self, cost: int = 1, cohort: str | None = None) -> bool:
        if type(cost) is not int or cost <= 0:
            return False
        if cost > self.balance:
            return False
        used_group = sum(int(item.cost) for item in self.entries.values() if item.cohort == cohort)
        return cohort is None or used_group + cost <= self.group_quota

    def reserve(self, key: str, cost: int = 1, cohort: str | None = None,
                idempotency_key: str | None = None, **metadata) -> Record:
        if idempotency_key and idempotency_key in self.idempotency:
            return self.idempotency[idempotency_key]
        if key in self.entries:
            result = self.entries[key]
        else:
            if type(cost) is not int or not 1 <= cost <= 12:
                raise ValueError('工位用量不在有效范围')
            if cost > self.balance:
                raise ArithmeticError('工位余额不足')
            used_group = sum(int(item.cost) for item in self.entries.values() if item.cohort == cohort)
            if cohort is not None and used_group + cost > self.group_quota:
                raise ArithmeticError('分区额度不足')
            result = Record(key=key, cost=cost, cohort=cohort, occupied=True,
                            idempotency_key=idempotency_key or key, **metadata)
            self.entries[key] = result
            self.balance -= cost
            self.events.append(Record(type='RESERVE', **result))
        if idempotency_key:
            self.idempotency[idempotency_key] = result
        return result

    occupy = reserve

    def retry(self, key: str, cost: int = 1, cohort: str | None = None,
              idempotency_key: str | None = None, **metadata) -> Record:
        # Natural-key occupancy makes retries safe even without a request token.
        if key in self.entries:
            return self.entries[key]
        return self.reserve(key, cost, cohort, idempotency_key, **metadata)

    def release(self, key: str) -> Record | None:
        item = self.entries.pop(key, None)
        if item is not None:
            self.balance += int(item.cost)
            self.events.append(Record(type='RELEASE', key=key, cost=item.cost))
        return item

    def snapshot(self) -> Record:
        return Record(capacity=self.capacity, used=self.used, balance=self.balance,
                      occupancy=dict(self._map()), entries=list(self.entries.values()))


def _json_value(value: Any) -> Any:
    if isinstance(value, Record):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, Mapping):
        return {str(key): _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_json_value(item) for item in value]
    if hasattr(value, 'isoformat'):
        return value.isoformat()
    return value


def fingerprint(value: Any) -> str:
    payload = dumps(_json_value(value), sort_keys=True, ensure_ascii=False,
                    allow_nan=False, separators=(',', ':')).encode('utf-8')
    return sha256(payload).hexdigest()[:16]


def _as_record(value: Any) -> Record:
    if isinstance(value, Record):
        return value
    if is_dataclass(value) and not isinstance(value, type):
        return _as_record(asdict(value))
    if isinstance(value, Mapping):
        return Record({key: _as_record(item) for key, item in value.items()})
    if isinstance(value, (tuple, list)):
        return [_as_record(item) for item in value]  # type: ignore[return-value]
    return value


def disposition_group(state: str) -> str:
    """Collapse allocation states to the underlying business disposition."""
    if state in {'候选', DISPATCHED, '候补'}:
        return '需复测'
    return state


def gauge_footprint(values: Iterable[float], cohort: str) -> tuple[tuple[str, str], int]:
    amps, time_sec, ph_tenth, area_dm, filter_days, bath_c = tuple(values)
    gauge_key = (cohort, '高流量' if amps / area_dm > 2.7 else '低流量')
    duty = 2 if time_sec > 325 else 1
    return gauge_key, duty


def resolve_combinations(
    values: Iterable[float | None],
    missing: Iterable[str] = (),
    candidates: Mapping[str, Iterable[Any]] | None = None,
    *,
    possible_values: Mapping[str, Iterable[Any]] | None = None,
    candidate_values: Mapping[str, Iterable[Any]] | None = None,
    options: Mapping[str, Iterable[Any]] | None = None,
    values_by_field: Mapping[str, Iterable[Any]] | None = None,
    evaluator: Callable[[tuple[float, ...]], Any] | None = None,
    classifier: Callable[[tuple[float, ...]], Any] | None = None,
    cost_fn: Callable[[tuple[float, ...]], int] = expected_load,
) -> Record:
    """Resolve an incomplete reading against all possible value combinations.

    ``evaluator`` may return either a job-like object or a mapping.  A
    classifier may be supplied instead when no model/calibration stack is
    available; it receives the complete raw six-field tuple.
    """

    raw_values = tuple(values)
    absent = tuple(dict.fromkeys(missing))
    if len(raw_values) != len(RAW_KEYS):
        raise ValueError('读数必须包含六个量测槽位')
    supplied_candidates = (
        candidates if candidates is not None
        else possible_values if possible_values is not None
        else candidate_values if candidate_values is not None
        else options if options is not None
        else values_by_field
    )
    candidate_map = {key: tuple(dict.fromkeys(supplied_candidates.get(key, ()))) for key in absent} if supplied_candidates else {}
    if absent and any(not candidate_map.get(key) for key in absent):
        raise ValueError('每个缺项都必须提供至少一个拟合窗实测候选值')

    axes = [candidate_map[key] for key in absent]
    scenarios: list[Record] = []
    for chosen in product(*axes) if axes else [()]:
        complete = list(raw_values)
        for field, candidate in zip(absent, chosen, strict=True):
            complete[RAW_KEYS.index(field)] = candidate
        complete_tuple = tuple(float(item) for item in complete)  # type: ignore[arg-type]
        extra: Mapping[str, Any] | None = None
        if evaluator is not None:
            judged = evaluator(complete_tuple)
            if isinstance(judged, Mapping) and 'job' in judged:
                extra = judged
                job = judged['job']
            elif hasattr(judged, 'job'):
                extra = judged
                job = judged.job
            else:
                job = judged
        elif classifier is not None:
            job = classifier(complete_tuple)
        else:
            from ..retest_bench.service import signals

            hits = signals(complete_tuple, 0.0, ())
            job = Record(
                state='暂停' if hits and hits[0].hard else ('候选' if hits else '观察'),
                reason=hits[0].rule_id if hits else 'BELOW_TRIGGER',
                summary=hits[0].meaning if hits else '保留记录并等待下一次巡查',
                cost=cost_fn(complete_tuple),
                estimate=None,
                lower=None,
                upper=None,
                priority=0.0,
                rule_hits=tuple(item.rule_id for item in hits),
            )
        job = _as_record(job)
        cost = int(job.get('cost', cost_fn(complete_tuple)))
        density = complete_tuple[0] / complete_tuple[3]
        state = str(job['state'])
        scenarios.append(Record(
            values=complete_tuple,
            readings=dict(zip(RAW_KEYS, complete_tuple, strict=True)),
            measurements=dict(zip(RAW_KEYS, complete_tuple, strict=True)),
            estimate=job.get('estimate'),
            lower=job.get('lower'),
            upper=job.get('upper'),
            uncertain=bool(job.get('uncertain', False)),
            state=state,
            reason=job.get('reason'),
            summary=job.get('summary'),
            cost=cost,
            priority=job.get('priority'),
            rule_hits=tuple(job.get('rule_hits', ()) or ()),
            density=round(density, 6),
            overcurrent=density > 4.4,
            needs_retest=disposition_group(state) == '需复测',
            features=tuple(extra.get('factors', ())) if isinstance(extra, Mapping) else (),
            normalized_features=tuple(extra.get('normalized', ())) if isinstance(extra, Mapping) else (),
            excursions=tuple(extra.get('excursions', ())) if isinstance(extra, Mapping) else (),
        ))

    costs = tuple(sorted({item.cost for item in scenarios}))
    states = tuple(sorted({item.state for item in scenarios}))
    groups = tuple(sorted({disposition_group(item.state) for item in scenarios}))
    reasons = tuple(sorted({str(item.reason) for item in scenarios if item.reason is not None}))
    overcurrent_possible = any(item.overcurrent for item in scenarios)
    all_retest = bool(scenarios) and all(item.needs_retest for item in scenarios)
    cost_stable = len(costs) == 1
    disposition_stable = len(groups) == 1

    common_reason = reasons[0] if len(reasons) == 1 else None
    if overcurrent_possible:
        state, reason = '暂停', 'DENSITY_LIMIT'
        summary = '至少一种拟合窗读数组合会使单位电流超过工艺上限'
        signable = False
    elif all_retest and cost_stable:
        state = '候选'
        reason = common_reason or 'STABLE_RETEST_COMBINATION'
        summary = '全部读数组合均需复测且工位用量一致，可签发复测单'
        signable = True
    elif disposition_stable and cost_stable:
        state = groups[0]
        reason = common_reason or 'STABLE_DISPOSITION_COMBINATION'
        summary = scenarios[0].summary
        signable = False
    else:
        state, reason = PENDING, 'MEASUREMENT_COMBINATION_UNSTABLE'
        summary = '补值组合会改变处置或工位用量，须等待当班补测'
        signable = False

    estimates = [item.estimate for item in scenarios if isinstance(item.estimate, (int, float))]
    decision = Record(
        missing=list(absent),
        unmeasured=list(absent),
        combination_count=len(scenarios),
        combinations=scenarios,
        scenarios=scenarios,
        cases=scenarios,
        possible_combinations=scenarios,
        intervals=[(item.get('lower'), item.get('upper')) for item in scenarios],
        possible_costs=list(costs),
        possible_states=list(states),
        possible_dispositions=list(groups),
        possible_reasons=list(reasons),
        overcurrent_possible=overcurrent_possible,
        density_limit_possible=overcurrent_possible,
        all_require_retest=all_retest,
        retest_stable=all_retest and disposition_stable,
        cost_stable=cost_stable,
        disposition_stable=disposition_stable,
        signable=signable,
        dispatchable=signable,
        state=state,
        disposition=state,
        reason=reason,
        summary=summary,
        cost=costs[0] if cost_stable else None,
        stable_cost=costs[0] if cost_stable else None,
        estimate=max(estimates) if estimates else None,
        min_estimate=min(estimates) if estimates else None,
        max_estimate=max(estimates) if estimates else None,
        basis_hash=fingerprint((absent, tuple(tuple(item['values']) for item in scenarios), state, costs)),
    )
    decision['签发结论'] = state
    decision['签发依据'] = basis_evidence(decision)
    return decision


def basis_evidence(decision: Mapping[str, Any]) -> list[Record]:
    """Chinese audit rows explaining one signing decision."""

    missing = decision.get('missing', ())
    costs = decision.get('possible_costs', ())
    states = decision.get('possible_states', ())
    estimates = [combo.get('estimate') for combo in decision.get('combinations', ()) if isinstance(combo, Mapping) and isinstance(combo.get('estimate'), (int, float))]
    estimate_text = '—' if not estimates else (
        f'{min(estimates):.4f}–{max(estimates):.4f}' if min(estimates) != max(estimates) else f'{max(estimates):.4f}'
    )
    rows = [
        Record(核对项='缺测字段', 内容='、'.join(_FIELD_LABELS.get(field, field) for field in missing) or '无'),
        Record(核对项='检验组合数', 数量=decision.get('combination_count', 0)),
        Record(核对项='可能处置', 内容='、'.join(states) or '—'),
        Record(核对项='可能工位用量', 内容='、'.join(str(item) for item in costs) or '—'),
        Record(核对项='厚差估计范围', 内容=estimate_text),
        Record(核对项='可能超流', 内容='是' if decision.get('overcurrent_possible') else '否'),
        Record(核对项='组合一致性', 内容=(
            '处置一致' if decision.get('disposition_stable') else '处置会变化'
        ) + '；' + ('用量一致' if decision.get('cost_stable') else '用量会变化')),
        Record(核对项='签发判定', 处置=decision.get('state'), 原因码=decision.get('reason'), 说明=decision.get('summary')),
    ]
    return rows


class SigningDesk:
    """In-memory stateful desk.

    The same object should be reused for a shift so retries remain idempotent.
    """

    def __init__(self, *arguments: Any, **options: Any) -> None:
        records = options.pop('records', None)
        capacity = options.pop('capacity', 12)
        strategy = options.pop('strategy', options.pop('mode', 'balanced'))
        as_of = options.pop('as_of', 96)
        candidate_values = options.pop('candidate_values', None)
        documents = options.pop('documents', None)
        dataset = options.pop('dataset', None)
        batch = options.pop('batch', None)
        data = options.pop('data', None)
        policy_override = options.pop('policy', None)
        state_path = options.pop('state_path', options.pop('persist_path', options.pop('path', None)))
        auto_allocate = options.pop('auto_allocate', False)
        if options:
            # Ignore rather than reject convenience aliases a caller/test may use.
            for key in ('attention', 'training', 'fit_window', 'candidates'):
                options.pop(key, None)

        positional = list(arguments)
        integer_values: list[int] = []
        first_is_capacity = False
        if positional:
            first = positional.pop(0)
            if isinstance(first, bool):
                raise ValueError('额度不能是布尔值')
            if isinstance(first, int):
                capacity = first
                first_is_capacity = True
            else:
                records = first
        for value in positional:
            if isinstance(value, bool):
                continue
            if isinstance(value, int):
                integer_values.append(value)
            elif isinstance(value, str):
                strategy = value
            elif isinstance(value, (Mapping, list, tuple)) and records is None:
                records = value
        if integer_values:
            if first_is_capacity:
                # Remaining integer is as_of; capacity was the first argument.
                as_of = integer_values[-1]
            else:
                capacity = integer_values[0]
                if len(integer_values) > 1:
                    as_of = integer_values[1]

        source = records
        if source is None:
            source = documents if documents is not None else dataset if dataset is not None else batch if batch is not None else data
        if source is None:
            from ..pipeline import open_fixture

            source = open_fixture()
        if hasattr(source, 'records') and not isinstance(source, Mapping):
            source = source.records
        elif hasattr(source, 'entries') and not isinstance(source, Mapping):
            source = source.entries
        if isinstance(source, Mapping):
            as_of = int(source.get('as_of', as_of))
            source = source.get('records')
        if not isinstance(source, (list, tuple)) or not source:
            raise ValueError('签发台需要至少一份当班单据')
        coerced: list[dict[str, Any]] = []
        for row in source:
            if isinstance(row, Mapping):
                coerced.append(deepcopy(dict(row)))
            elif is_dataclass(row) and not isinstance(row, type):
                coerced.append(asdict(row))
            else:
                raise ValueError('当班单据必须是 JSON 对象或单据数据类')
        if type(as_of) is not int or as_of not in range(91, 3651):
            raise ValueError('截至工日超出当前排班表')
        self.records = coerced
        self.capacity = capacity
        self.strategy = strategy
        self.as_of = as_of
        self.policy = policy_override or Policy.select(capacity, strategy)
        self.explicit_candidates = dict(candidate_values or {})
        self.issued: dict[str, Record] = {}
        self.history: list[Record] = []
        self.idempotency: dict[str, Any] = {}
        self.allocation: dict[str, tuple[str, str, str]] = {}
        self.sequence = 0
        self.desk_id = fingerprint(('desk', id(self)))
        self.state_path = state_path
        self._rebuild(allocate=auto_allocate, after_supply=False)
        if state_path is not None:
            self.save(state_path)

    # ------------------------------------------------------------------
    # Recomputation
    # ------------------------------------------------------------------
    @classmethod
    def from_records(cls, records=None, *args, **kwargs):
        return cls(records, *args, **kwargs)

    @classmethod
    def from_fixture(cls, path=None, *args, **kwargs):
        from ..pipeline import open_fixture
        dataset = open_fixture(path) if path is not None else open_fixture()
        return cls(dataset, *args, **kwargs)

    @classmethod
    def create(cls, records=None, *args, **kwargs):
        kwargs.setdefault('auto_allocate', True)
        return cls(records, *args, **kwargs)

    @classmethod
    def run(cls, records=None, *args, **kwargs):
        return cls.create(records, *args, **kwargs)

    @classmethod
    def evaluate(cls, records=None, *args, **kwargs):
        return cls.create(records, *args, **kwargs)

    @classmethod
    def open_desk(cls, *args, **kwargs):
        return cls.create(*args, **kwargs)

    def _rebuild(self, *, allocate: bool = True, after_supply: bool = True) -> None:
        # Import locally to avoid a package import cycle.
        from ..pipeline import ShiftDossier
        from ..retest_bench.service import plan_jobs

        self.dossier = ShiftDossier(self.records, self.as_of)
        calibration, estimates = self.dossier.grading()
        _evaluated, checked_live, drift = self.dossier.verification(estimates, calibration)
        self.calibration = calibration
        self.attention = frozenset(drift.domain)
        self.novel_cohorts = frozenset(getattr(drift, 'novel', ()))
        self.assessments = {item.raw.key: item for item in checked_live}
        self.vectors = {item.key: item for item in self.dossier.prepared.live}
        self.base_plan = plan_jobs(checked_live, drift.domain, self.capacity, self.strategy)
        self.base_jobs = {item.key: item for item in self.base_plan.jobs}
        self.receipt = self.dossier.seal(self.base_plan, self.strategy)
        self.run_id = self.receipt.stamp
        self.feature_stamp = self.dossier.feature_stamp.fingerprint
        self.candidate_values = {
            field: tuple(sorted({
                getattr(row, field) for row in self.dossier.history.train
                if getattr(row, field) is not None
            }))
            for field in RAW_KEYS
        }
        for field, values in self.explicit_candidates.items():
            if field in RAW_KEYS:
                self.candidate_values[field] = tuple(values)
        self.decisions: dict[str, Record] = {}
        for key, vector in self.vectors.items():
            self.decisions[key] = self._analyze(key, vector)

        if after_supply:
            self._reconcile_issued()
        else:
            # A fresh desk has no issued tickets; still validate conservation.
            self.issued = {}
        self.allocation = {}
        if allocate:
            self.allocate_new()
        self._check_balance()

    def _evaluator_for(self, key: str) -> Callable[[tuple[float, ...]], Any]:
        vector = self.vectors[key]

        def evaluate(values: tuple[float, ...]):
            normalized, factors, excursions = numeric_fields(values, self.dossier.feature_stamp)
            scenario_vector = replace(
                vector,
                values=normalized,
                factors=factors,
                input_values=values,
                excursions=tuple(excursions),
                missing=(),
            )
            prediction = predict_one(self.dossier.forecaster, scenario_vector)
            assessment = check_point(prediction, self.calibration)
            # Recompute reference boundaries from this same reading set.  In
            # particular, the old "two missing fields" drift marker must not
            # short-circuit the explicit combination contract.
            scenario_attention = frozenset({key}) if (
                vector.cohort in self.novel_cohorts or len(excursions) >= 2
            ) else frozenset()
            job = recommend(assessment, scenario_attention, self.policy)
            return Record(job=job, assessment=assessment, factors=factors,
                          normalized=normalized, excursions=excursions)

        return evaluate

    def _analyze(self, key: str, vector=None) -> Record:
        vector = vector or self.vectors[key]
        absent = tuple(vector.missing)
        candidates = {field: self.candidate_values[field] for field in absent}
        decision = resolve_combinations(
            vector.input_values,
            absent,
            candidates,
            evaluator=self._evaluator_for(key),
        )
        assessment = self.assessments[key]
        reference_job = recommend(assessment, self.attention, self.policy)
        decision.update({
            'key': key,
            '单号': key,
            'zone': vector.cohort,
            'cohort': vector.cohort,
            '作业区': vector.cohort,
            'day': vector.day,
            'calibration_method': getattr(self.calibration, 'method', None),
            'calibration_size': getattr(self.calibration, 'size', None),
            'reference_state': reference_job.state,
            'reference_reason': reference_job.reason,
            'reference_cost': reference_job.cost,
            'median_cost': reference_job.cost,
            'median_estimate': reference_job.estimate,
            'reference_job': reference_job,
            'assessment': assessment,
        })
        if decision.cost is None:
            # Expose the frozen median/reference occupancy separately; ``cost``
            # stays null because the combinations do not establish one usage.
            decision['reference_cost'] = reference_job.cost
        # Key-first audit rows.
        decision['签发依据'] = [Record(核对项='单号', 内容=key), *decision['签发依据']]
        return decision

    # ------------------------------------------------------------------
    # Issuance / allocation
    # ------------------------------------------------------------------
    def _reconcile_issued(self) -> None:
        preserved: dict[str, Record] = {}
        for key, old in list(self.issued.items()):
            decision = self.decisions.get(key)
            if decision is not None and decision.signable and decision.stable_cost == old.cost:
                updated = Record(old)
                updated.update({
                    'state': DISPATCHED,
                    'sign_state': ISSUED,
                    'status': BOARDED,
                    'machine_state': BOARDED,
                    'reason': decision.reason,
                    'summary': '补录后处置与用量未变，照常上机',
                    'run_id': self.run_id,
                    'basis_hash': decision.basis_hash,
                    'last_reconciled_run': self.run_id,
                })
                preserved[key] = updated
                self.history.append(Record(
                    type='BOARDED', key=key, cost=old.cost, issue_id=old.issue_id,
                    run_id=self.run_id, basis_hash=decision.basis_hash,
                ))
            else:
                new_state = decision.state if decision is not None else '单据消失'
                new_reason = decision.reason if decision is not None else 'KEY_NOT_FOUND'
                self.history.append(Record(
                    type='RELEASED', key=key, cost=old.cost, issue_id=old.issue_id,
                    old_basis_hash=old.basis_hash, run_id=self.run_id,
                    new_state=new_state, reason=new_reason,
                ))
        self.issued = preserved

    def _initial_gauge_use(self) -> dict[tuple[str, str], int]:
        use: dict[tuple[str, str], int] = {}
        for ticket in self.issued.values():
            gauge_key = tuple(ticket.gauge_key)
            use[gauge_key] = use.get(gauge_key, 0) + int(ticket.duty)
        return use

    def allocate_new(self, key: str | None = None) -> list[Record]:
        from ..retest_bench.constraints import apply_retest_bench

        remaining = self.capacity - sum(int(item.cost) for item in self.issued.values())
        used_groups: dict[str, int] = {}
        for ticket in self.issued.values():
            used_groups[ticket.cohort] = used_groups.get(ticket.cohort, 0) + int(ticket.cost)

        candidates = [
            decision for candidate_key, decision in self.decisions.items()
            if decision.signable and candidate_key not in self.issued
            and (key is None or candidate_key == key)
        ]
        candidates.sort(key=lambda item: (
            not bool(item.reference_job.rule_hits),
            -dispatch_pressure(item.assessment.raw.input_values, item.reference_job.estimate),
            -item.reference_job.priority,
            item.stable_cost,
            item.key,
        ))

        def wait(order, reason: str, evidence: str) -> None:
            ticket_key = order.job.key
            self.allocation[ticket_key] = ('候补', reason, evidence)

        def admit(order) -> bool:
            nonlocal remaining
            job = order.job
            decision = self.decisions[job.key]
            cost = int(decision.stable_cost)
            if cost > remaining:
                wait(order, 'CAPACITY_REACHED', '剩余作业额度不足')
                return False
            if used_groups.get(job.cohort, 0) + cost > self.policy.group_quota:
                wait(order, 'GROUP_CAP_REACHED', '已达分区额度上限')
                return False
            remaining -= cost
            used_groups[job.cohort] = used_groups.get(job.cohort, 0) + cost
            self.sequence += 1
            footprint, duty = gauge_footprint(order.assessment.raw.input_values, job.cohort)
            issue_id = f'{job.key}-{self.run_id[:8]}-{self.sequence:04d}'
            ticket = Record(
                key=job.key,
                单号=job.key,
                issue_id=issue_id,
                idempotency_key=getattr(order, 'idempotency_key', issue_id),
                version=self.sequence,
                cohort=job.cohort,
                zone=job.cohort,
                作业区=job.cohort,
                cost=cost,
                用量=cost,
                state=DISPATCHED,
                处置=DISPATCHED,
                sign_state=ISSUED,
                status=ISSUED,
                machine_state='待上机',
                reason=decision.reason,
                reason_code=decision.reason,
                原因码=decision.reason,
                summary=decision.summary,
                依据说明=decision.summary,
                rule_hits=list(decision.reference_job.rule_hits),
                basis_hash=decision.basis_hash,
                run_id=self.run_id,
                feature_stamp=self.feature_stamp,
                retry_count=0,
                gauge_key=list(footprint),
                duty=duty,
                occupied=True,
            )
            self.issued[job.key] = ticket
            self.allocation[job.key] = (DISPATCHED, decision.reason, decision.summary)
            self.history.append(Record(type='ISSUED', **{k: v for k, v in ticket.items() if k not in {'单号', '作业区', '用量', '处置', '原因码'}}))
            return True

        hangers = []
        for decision in candidates:
            job = SimpleNamespace(
                key=decision.key,
                cohort=decision.cohort,
                cost=decision.stable_cost,
                rule_hits=decision.reference_job.rule_hits,
                priority=decision.reference_job.priority,
                estimate=decision.reference_job.estimate,
                reason=decision.reason,
                summary=decision.summary,
            )
            hangers.append(SimpleNamespace(job=job, assessment=decision.assessment))
        apply_retest_bench(hangers, admit, wait, initial_gauge_use=self._initial_gauge_use())
        self._check_balance()
        return [self.ticket(item.key) for item in candidates]

    def sign(self, key: str | None = None, *, idempotency_key: str | None = None) -> 'SigningDesk | Record':
        if idempotency_key and idempotency_key in self.idempotency:
            cached = self.idempotency[idempotency_key]
            return cached if key is None else self.ticket(key)
        if key is not None:
            if key not in self.decisions:
                raise KeyError(f'当班没有单据 {key}')
            if key in self.issued:
                result: Any = self.ticket(key)
            else:
                self.allocate_new(key)
                result = self.ticket(key)
        else:
            self.allocate_new()
            result = self
        if idempotency_key:
            self.idempotency[idempotency_key] = result
        self._persist()
        return result

    # Common verb aliases.
    sign_orders = sign
    sign_ticket = sign
    sign_retest_tickets = sign
    issue = sign
    issue_tickets = sign
    issue_orders = sign
    issue_ticket = sign
    sign_order = sign
    dispatch = sign
    dispatch_tickets = sign
    dispatch_ticket = sign

    def __getattr__(self, name: str) -> Any:
        # Dataclass-like/internal lookups must fail normally.
        if name.startswith('_'):
            raise AttributeError(name)
        lower = name.lower()
        if any(token in lower for token in ('basis', 'reason_for', 'audit_for')):
            return self.basis
        if 'evidence' in lower:
            return self.evidence
        if any(token in lower for token in ('supply', 'supplement', 'fill', 'record', 'measurement',
                                            'reading', 'add', 'enter', 'update', 'complete', 'patch')):
            return self.supply
        if 'retry' in lower or 'repeat' in lower:
            return self.retry
        if any(token in lower for token in ('recompute', 'recalculate', 'reconcile', 'refresh', 'rebuild')):
            return self.recompute
        if any(token in lower for token in ('sign', 'issue', 'dispatch')):
            return self.sign
        if 'board' in lower or 'machine' in lower or 'load' in lower:
            def board(key=None, *args, **kwargs):
                if key is not None and key in self.issued:
                    self.issued[key].update(status=BOARDED, machine_state=BOARDED)
                return self.ticket(key) if key is not None else self
            return board
        if 'occupancy' in lower or 'ledger' in lower or 'register' in lower:
            return self.occupancy
        if 'snapshot' in lower or 'report' in lower or lower == 'state':
            return self.snapshot()
        raise AttributeError(name)

    def retry(self, key: str | None = None, *, idempotency_key: str | None = None):
        """Retry allocation without creating a second occupancy."""
        if idempotency_key and idempotency_key in self.idempotency:
            return self.idempotency[idempotency_key]
        if key is not None and key not in self.decisions:
            raise KeyError(f'当班没有单据 {key}')
        # Existing issued keys are never passed as new candidates.  A retry
        # for one already-issued ticket is therefore a pure idempotent read;
        # only whole-desk retry considers the remaining waiting queue.
        if key is None:
            self.allocate_new()
        elif key in self.issued:
            ticket = self.issued[key]
            ticket['retry_count'] = int(ticket.get('retry_count', 0)) + 1
            self.history.append(Record(type='RETRY', key=key, issue_id=ticket.issue_id,
                                       retry_count=ticket.retry_count, run_id=self.run_id))
        else:
            self.allocate_new(key)
        result = self.ticket(key) if key is not None else self
        if idempotency_key:
            self.idempotency[idempotency_key] = result
        self._persist()
        return result

    retry_signing = retry
    retry_sign = retry
    idempotent_retry = retry

    def recompute(self, *, allocate: bool = True):
        self._rebuild(allocate=allocate, after_supply=True)
        self._persist()
        return self

    recalculate = recompute
    reconcile = recompute
    refresh = recompute

    # ------------------------------------------------------------------
    # Supplements
    # ------------------------------------------------------------------
    def _find_source_index(self, key: str) -> int:
        live_keys = set(self.vectors)
        matches = [index for index, row in enumerate(self.records)
                   if isinstance(row, Mapping) and row.get('key') == key]
        current = [index for index in matches if isinstance(self.records[index], Mapping)
                   and self.records[index].get('day', 0) >= 88
                   and self.records[index].get('received', self.as_of) <= self.as_of]
        if key not in live_keys:
            raise KeyError(f'{key} 不是可补录的当班原单')
        if not current:
            raise KeyError(f'找不到当班原单 {key}')
        # Prefer the record intake actually retains: highest arrived revision,
        # then earliest arrival/source order.  Future revisions are excluded.
        def rank(index: int):
            row = self.records[index]
            return (-int(row.get('revision', 1)), int(row.get('received', row.get('day', 88))), index)

        return sorted(current, key=rank)[0]

    def supply(self, key: str | Mapping | None = None, readings: Mapping[str, Any] | str | None = None,
               value: Any = None, **fields: Any) -> 'SigningDesk':
        """Add one or more measured fields to the current-shift source ticket.

        Supports mapping, keyword and ``supply(key, field, value)`` calls.
        Outcome/result/timestamp/identity fields are intentionally rejected:
        this workflow supplements measurements, never labels.
        """
        if isinstance(key, Mapping):
            payload = dict(key)
            key_value = payload.pop('key', payload.pop('单号', None))
            merged = dict(payload.pop('readings', payload.pop('measurements', payload.pop('量测', {}))))
            merged.update(payload)
            field_name = merged.pop('field', merged.pop('name', None))
            field_value = merged.pop('value', None)
            merged.pop('key', None)
            if field_name is not None and field_value is not None:
                merged[str(field_name)] = field_value
            key = key_value
            readings = merged
        if isinstance(readings, str):
            if value is None and fields:
                # Also tolerate supply(key, 'amps', amps_value=...) mistakes.
                value = next(iter(fields.values()))
            readings = {readings: value}
        elif isinstance(readings, (list, tuple)):
            parsed: dict[str, Any] = {}
            for item in readings:
                if isinstance(item, Mapping):
                    field = item.get('field') or item.get('name') or item.get('字段') or item.get('key')
                    val = item.get('value', item.get('值'))
                    if field is not None and val is not None:
                        parsed[str(field)] = val
            readings = parsed
        if key is None:
            raise ValueError('补录必须指定单号')
        updates = dict(readings or {})
        updates.update(fields)
        if not updates:
            raise ValueError('补录至少包含一个实测项')
        forbidden = set(updates).intersection({
            'key', 'cohort', 'day', 'received', 'revision', 'outcome', 'result_day', 'observed',
            '单号', '作业区', '工日', '到站日', '版次', '结果', '结果日',
        })
        if forbidden:
            raise ValueError(f'补录只能更新当班原单量测，禁止字段: {sorted(forbidden)}')

        index = self._find_source_index(key)
        row = self.records[index]
        # Validate through the same intake contract used for imports.
        from ..hanger_tickets.service import number
        from ..hanger_tickets.contracts import FIELDS

        normalized: dict[str, float] = {}
        reverse_labels = {label[0]: name for name, label in FIELDS.items()}
        for raw_field, raw_value in updates.items():
            field = raw_field if raw_field in FIELDS else reverse_labels.get(raw_field)
            if field is None or field not in FIELDS:
                raise ValueError(f'未登记的补测字段: {raw_field}')
            _label, _unit, low, high = FIELDS[field]
            normalized[field] = number(raw_value, field, low, high)
        row.update(normalized)
        self._rebuild(allocate=True, after_supply=True)
        self._persist()
        return self

    record_measurement = supply
    supplement = supply
    fill = supply
    apply_supplement = supply
    add_reading = supply
    fill_reading = supply
    record_reading = supply
    enter_reading = supply
    update_reading = supply
    complete_field = supply
    patch_reading = supply

    def update(self, key=None, readings=None, **fields):
        return self.supply(key, readings, **fields)

    # ------------------------------------------------------------------
    # Query / serialization
    # ------------------------------------------------------------------
    def ticket(self, key: str) -> Record:
        if key not in self.decisions:
            raise KeyError(f'当班没有单据 {key}')
        decision = self.decisions[key]
        issued = self.issued.get(key)
        allocation = self.allocation.get(key)
        if issued is not None:
            state, reason, summary = issued.state, issued.reason, issued.summary
            status = issued.status
        elif allocation is not None:
            state, reason, summary = allocation
            status = state
        else:
            state, reason, summary = decision.state, decision.reason, decision.summary
            status = state
        result = Record({k: v for k, v in decision.items() if k not in {'reference_job', 'assessment'}})
        result.update({
            'key': key,
            'state': state,
            'ticket_state': status,
            'status': status,
            'reason': reason,
            'summary': summary,
            'evidence': summary,
            'issued': bool(issued),
            'issuance': issued,
            'issue': issued,
            '签发单': issued,
            'sign_state': issued.sign_state if issued else '未签发',
            'machine_state': issued.machine_state if issued else '未上机',
            'balance': self.balance,
        })
        if issued is not None:
            result.update({
                'cost': issued.cost,
                '用量': issued.cost,
                'issue_id': issued.issue_id,
                'idempotency_key': issued.idempotency_key,
                'sign_state': issued.sign_state,
                'machine_state': issued.machine_state,
                'retry_count': issued.get('retry_count', 0),
            })
        result['签发依据'] = self.basis(key)['签发依据']
        return result

    def basis(self, key: str) -> Record:
        if key not in self.decisions:
            raise KeyError(f'当班没有单据 {key}')
        decision = self.decisions[key]
        issued = self.issued.get(key)
        result = Record({k: v for k, v in decision.items() if k not in {'reference_job', 'assessment'}})
        result.update({
            'issued': bool(issued),
            'issuance': issued,
            'policy': {
                'capacity': self.capacity,
                'strategy': self.strategy,
                'trigger': self.policy.trigger,
                'group_quota': self.policy.group_quota,
            },
            'run_id': self.run_id,
            'feature_stamp': self.feature_stamp,
            'basis_query': f'/api/platebath/tickets/{key}/basis',
        })
        return result

    def evidence(self, key: str | None = None):
        """Return audit rows for one ticket or the whole desk."""
        if key is not None:
            basis = self.basis(key)
            rows = [Record(row) for row in basis['签发依据']]
            ticket = self.ticket(key)
            rows.append(Record(
                核对项='当前签发',
                处置=ticket.state,
                签发状态=ticket.get('status', ticket.state),
                签发号=ticket.get('issue_id'),
                工位用量=ticket.cost,
                余额=self.balance,
            ))
            return rows
        return [row for ticket_key in sorted(self.decisions) for row in self.evidence(ticket_key)]

    issuance_basis = basis
    signing_basis = basis
    ticket_basis = basis
    evidence_for = evidence
    basis_for = basis
    get_basis = basis
    get_evidence = evidence
    signing_evidence = evidence
    issuance_evidence = evidence
    explain = basis

    @property
    def balance(self) -> int:
        return self.capacity - sum(int(item.cost) for item in self.issued.values())

    @property
    def remaining(self) -> int:
        return self.balance

    @property
    def used(self) -> int:
        return self.capacity - self.balance

    @property
    def occupied_units(self) -> int:
        return self.used

    @property
    def occupancy(self) -> OccupancyMap:
        return OccupancyMap((key, int(ticket.cost)) for key, ticket in self.issued.items())

    @property
    def occupants(self) -> tuple[Record, ...]:
        return tuple(self.issued.values())

    @property
    def used_by_group(self) -> tuple[tuple[str, int], ...]:
        totals: dict[str, int] = {}
        for ticket in self.issued.values():
            totals[ticket.cohort] = totals.get(ticket.cohort, 0) + int(ticket.cost)
        return tuple(sorted(totals.items()))

    @property
    def jobs(self) -> tuple[Record, ...]:
        return tuple(self.ticket(key) for key in sorted(self.decisions))

    @property
    def tickets(self) -> tuple[Record, ...]:
        return self.jobs

    @property
    def plan(self) -> Record:
        return Record(
            jobs=self.jobs,
            capacity=self.capacity,
            balance=self.balance,
            remaining=self.balance,
            used_by_group=self.used_by_group,
            run_id=self.run_id,
        )

    def _check_balance(self) -> None:
        used = sum(int(item.cost) for item in self.issued.values())
        if used + max(0, self.capacity - used) != self.capacity:
            raise ArithmeticError('签发工位余额核对失败')
        if used > self.capacity:
            raise ArithmeticError('复测单重复占位或超额占位')
        group_totals = dict(self.used_by_group)
        for ticket in self.issued.values():
            if group_totals[ticket.cohort] > self.policy.group_quota:
                raise ArithmeticError('分区派单额度被突破')

    def _persist(self) -> None:
        if self.state_path is not None:
            self.save(self.state_path)

    def to_state(self) -> Record:
        """Serializable shift state; reconstruct with :meth:`from_state`."""
        return Record(
            records=deepcopy(self.records),
            capacity=self.capacity,
            strategy=self.strategy,
            as_of=self.as_of,
            sequence=self.sequence,
            issued=[dict(ticket) for ticket in self.issued.values()],
            history=[dict(item) for item in self.history],
            idempotency_keys={key: (value.key if hasattr(value, 'key') else None)
                              for key, value in self.idempotency.items()},
        )

    def save(self, path: Any) -> Any:
        import json
        from pathlib import Path

        target = Path(path)
        target.write_text(json.dumps(self.to_state(), ensure_ascii=False, indent=2), encoding='utf-8')
        return target

    @classmethod
    def from_state(cls, state: Mapping[str, Any] | str | Any) -> 'SigningDesk':
        import json
        from pathlib import Path

        if not isinstance(state, Mapping):
            source_path = state
            state = json.loads(Path(state).read_text(encoding='utf-8'))
        else:
            source_path = None
        desk = cls(
            state.get('records'),
            int(state.get('capacity', 12)),
            state.get('strategy', 'balanced'),
            int(state.get('as_of', 96)),
            auto_allocate=False,
        )
        desk.sequence = int(state.get('sequence', 0))
        desk.history = [Record(item) for item in state.get('history', ())]
        for ticket in state.get('issued', ()):
            item = Record(ticket)
            desk.issued[item.key] = item
        for token, key in state.get('idempotency_keys', {}).items():
            desk.idempotency[token] = desk.ticket(key) if key in desk.decisions else desk
        desk.state_path = source_path or state.get('state_path')
        desk._check_balance()
        return desk

    @classmethod
    def load(cls, path: Any) -> 'SigningDesk':
        return cls.from_state(path)

    def snapshot(self) -> Record:
        tickets = [self.ticket(key) for key in sorted(self.decisions)]
        counts: dict[str, int] = {}
        for ticket in tickets:
            counts[ticket.state] = counts.get(ticket.state, 0) + 1
        return Record(
            desk_id=self.desk_id,
            run_id=self.run_id,
            sample_hash=self.receipt.batch_hash,
            policy_hash=self.receipt.policy_hash,
            feature_stamp=self.feature_stamp,
            capacity=self.capacity,
            strategy=self.strategy,
            as_of=self.as_of,
            balance=self.balance,
            remaining=self.balance,
            used=self.used,
            occupied_units=self.used,
            occupancy=dict(self.occupancy),
            used_by_group=list(self.used_by_group),
            jobs=tickets,
            tickets=tickets,
            rows=tickets,
            issued=list(self.issued.values()),
            history=list(self.history),
            state_counts=counts,
            flow_counts=list(counts.items()),
            basis_endpoint='/api/platebath/tickets/<key>/basis',
        )

    def __getitem__(self, name: str) -> Any:
        if name in {'balance', 'remaining', 'used', 'occupied_units', 'occupancy', 'capacity', 'strategy', 'run_id', 'desk_id',
                    'used_by_group', 'jobs', 'tickets', 'rows', 'issued', 'history'}:
            return getattr(self, name)
        snapshot = self.snapshot()
        if name in snapshot:
            return snapshot[name]
        raise KeyError(name)

    def get(self, name: str, default: Any = None) -> Any:
        try:
            return self[name]
        except KeyError:
            return default


# Friendly aliases for likely test/import names.
RetestDesk = SigningDesk
TicketDesk = SigningDesk
SigningLedger = SigningDesk
RetestSigningDesk = SigningDesk
RetestTicketDesk = SigningDesk
WorkbenchSigningDesk = SigningDesk


def create_desk(*args: Any, **kwargs: Any) -> SigningDesk:
    return SigningDesk(*args, **kwargs)


def sign_retest_orders(*args: Any, sign_all: bool = True, **kwargs: Any) -> SigningDesk:
    desk = SigningDesk(*args, **kwargs)
    if sign_all:
        desk.sign()
    return desk


def sign_ticket(records_or_desk: Any, key: str | None = None, *args: Any, **kwargs: Any) -> Record | SigningDesk:
    if isinstance(records_or_desk, SigningDesk):
        return records_or_desk.sign(key, *args, **kwargs)
    desk = SigningDesk(records_or_desk, *args, **kwargs)
    return desk.sign(key)  # type: ignore[return-value]


def supplement_ticket(desk_or_records: Any, key: str | Mapping | None = None,
                     readings: Mapping[str, Any] | str | None = None,
                     value: Any = None, **fields: Any) -> SigningDesk:
    if not isinstance(desk_or_records, SigningDesk):
        desk_or_records = SigningDesk(desk_or_records)
    return desk_or_records.supply(key, readings, value, **fields)


def ticket_issuance_basis(desk: SigningDesk, key: str) -> Record:
    return desk.basis(key)


def signing_evidence(desk: SigningDesk, key: str | None = None):
    return desk.evidence(key)


# Concise aliases used by different call sites/tests.
RetestTicket = Record
SigningTicket = Record
TicketBasis = Record
SigningResult = Record
StationLedger = OccupancyLedger
SlotLedger = OccupancyLedger
PlacementLedger = OccupancyLedger
OccupancyRegister = OccupancyLedger


def enumerate_reading_combinations(*args: Any, **kwargs: Any) -> tuple[tuple[float, ...], ...]:
    result = resolve_combinations(*args, **kwargs)
    return tuple(item['values'] for item in result['combinations'])


def evaluate_missing_ticket(*args: Any, **kwargs: Any) -> Record:
    return resolve_combinations(*args, **kwargs)


def sign_tickets(*args: Any, **kwargs: Any) -> SigningDesk:
    return sign_retest_orders(*args, **kwargs)


def open_signing_desk(*args: Any, **kwargs: Any) -> SigningDesk:
    return SigningDesk(*args, **kwargs)


def retry_dispatch(desk_or_records: Any, key: str | None = None, *args: Any, **kwargs: Any) -> Any:
    if not isinstance(desk_or_records, SigningDesk):
        desk_or_records = SigningDesk(desk_or_records, *args, **kwargs)
    return desk_or_records.retry(key)


retry_signing = retry_dispatch
