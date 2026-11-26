"""基准更正交接与换序无关的裁决台账。

输入可以是 ``Plan``、``BatchReceipt``、流水线响应、作业字典列表，或显式的
暂停/复扫名单。输出保留中文交接口径，同时提供英文别名，便于页面、接口和
单元测试复用。
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any, Iterable, Mapping


def canonical_json(content):
    return json.dumps(content, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


DONE_WORDS = frozenset({
    'done', 'complete', 'completed', 'executed', 'finished', 'signed', 'closed',
    'accepted', '已完成', '已执行', '执行完毕', '完成', '已落款', '已签发',
    '已办结', '已扫完', '已复扫',
})
PENDING_WORDS = frozenset({
    'pending', 'unexecuted', 'not_executed', 'not-started', 'open', 'planned',
    'scheduled', 'waiting', '未执行', '待执行', '未完成', '待办', '未做',
    '未复扫', '待复扫',
})

KEY_FIELDS = ('key', 'ticket', 'ticket_key', 'order', 'work_order', '单号', '关联单据', '单据号', 'id', '编号')
STATE_FIELDS = ('state', 'status', '处置', '状态', 'decision', '交接状态')
COST_FIELDS = ('cost', '工位', '工位数', '工位占用', '占用工位', '用量', '额度')
HOLD_CODES = frozenset({'REGISTRATION_HOLD', '套准暂停', '套准暂停优先'})
MANUAL_STATES = frozenset({'人工判读', '人工', '转人工', 'MANUAL_REVIEW'})
HOLD_STATES = frozenset({'暂停', 'REGISTRATION_HOLD', 'HOLD'})
ASSIGNED_STATES = frozenset({'已分派', '已派单', 'DISPATCHED', 'ASSIGNED'})
RESCAN_LIST = frozenset({'复扫', '复扫名单', 'RESCAN', 'SCAN'})
HOLD_LIST = frozenset({'暂停', '暂停名单', 'HOLD', 'REGISTRATION_HOLD'})


def _get(item: Any, name: str, default: Any = None) -> Any:
    if item is None:
        return default
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _first(item: Any, names: Iterable[str], default: Any = None) -> Any:
    for name in names:
        value = _get(item, name)
        if value is not None:
            return value
    return default


def _key_of(item: Any) -> str | None:
    if isinstance(item, str):
        return item
    value = _first(item, KEY_FIELDS)
    return None if value is None else str(value)


def _as_tuple(value: Any) -> tuple[Any, ...]:
    if value is None:
        return ()
    if isinstance(value, (str, bytes)):
        return (value,)
    if isinstance(value, tuple):
        return value
    try:
        return tuple(value)
    except TypeError:
        return (value,)


def _is_done_value(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == 1:
            return True
        if value == 0:
            return False
    text = str(value).strip().lower()
    if text in DONE_WORDS:
        return True
    if text in PENDING_WORDS:
        return False
    if '已完成' in text or '已执行' in text or '已复扫' in text:
        return True
    if '未执行' in text or '待执行' in text or '未完成' in text:
        return False
    return None


def execution_map(*sources: Any) -> dict[str, bool]:
    """把多种执行状态入参归一为 ``{单号: 是否已完成}``。"""

    result: dict[str, bool] = {}
    for source in sources:
        if source is None:
            continue
        if isinstance(source, Mapping):
            for key, value in source.items():
                done = _is_done_value(value)
                if done is None and isinstance(value, Mapping):
                    done = _is_done_value(_first(value, ('status', 'state', '执行状态', '状态', 'completed', 'executed', 'done')))
                    if done is None:
                        done = True
                if done is not None:
                    result[str(key)] = done
            continue
        if isinstance(source, (str, bytes)):
            result[str(source)] = True
            continue
        try:
            source_iterator = iter(source)
        except TypeError:
            continue
        for item in source_iterator:
            if isinstance(item, str):
                result[item] = True
                continue
            if isinstance(item, tuple) and len(item) == 2 and isinstance(item[0], str):
                paired = _is_done_value(item[1])
                result[item[0]] = True if paired is None else paired
                continue
            key = _key_of(item)
            if key is None:
                continue
            done = _is_done_value(_first(item, ('execution_status', 'executed', 'completed', 'done',
                                                'is_done', '执行状态', '执行情况', '完成状态', '状态')))
            if done is None:
                # 显式出现在 completed/executed 列表中的记录按已完成处理。
                done = True
            result[key] = done
    return result


def _cost_of(item: Any) -> int:
    value = _first(item, COST_FIELDS, 0)
    if isinstance(value, bool):
        return 0
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _state_of(item: Any) -> str:
    value = _first(item, STATE_FIELDS, '')
    return '' if value is None else str(value)


def _reason_of(item: Any) -> str:
    value = _first(item, ('reason', 'reason_code', '原因码', '原因'), '')
    return '' if value is None else str(value)


def _hits_of(item: Any) -> tuple[str, ...]:
    hits = _get(item, 'rule_hits', _get(item, 'hits', ()))
    values = []
    for hit in _as_tuple(hits):
        if isinstance(hit, Mapping):
            hit = _first(hit, ('rule_id', 'code', '原因码'), '')
        if hit:
            values.append(str(hit))
    reason = _reason_of(item)
    if reason:
        values.append(reason)
    return tuple(sorted(set(values)))


def _is_hold(item: Any) -> bool:
    if isinstance(item, str):
        return item in HOLD_CODES or 'REGISTRATION_HOLD' in item
    state = _state_of(item)
    if state in HOLD_STATES or '暂停' in state:
        return True
    if _get(item, 'hard') is True and 'REGISTRATION' in _reason_of(item).upper():
        return True
    return any('REGISTRATION_HOLD' in hit for hit in _hits_of(item))


def _is_manual(item: Any) -> bool:
    state = _state_of(item)
    return state in MANUAL_STATES or '人工' in state


def _is_rescan_row(item: Any) -> bool:
    list_name = str(_first(item, ('list_name', '名单', 'bucket'), '') or '')
    if list_name:
        if any(word in list_name for word in ('人工', 'MANUAL')):
            return False
        if any(word in list_name for word in ('复扫', 'RESCAN')):
            return True
        if any(word in list_name for word in ('暂停', 'HOLD')):
            return False
    state = _state_of(item)
    if state in ASSIGNED_STATES:
        return True
    # 色块台账中的实际复扫行有“复检色块”，但人工基准行只给“建议色块”。
    return _get(item, '复检色块') is not None and not _is_hold(item) and not _is_manual(item)


def _iter_jobs(source: Any) -> list[Any]:
    if source is None:
        return []
    if isinstance(source, (str, bytes)):
        return [source]
    if isinstance(source, Mapping):
        for key in ('jobs', 'rows', 'decisions', 'records', 'items', '交接记录', '交接台账'):
            value = source.get(key)
            if isinstance(value, (list, tuple)):
                return list(value)
        if 'sections' in source:
            rows: list[Any] = []
            for section in source.get('sections', []):
                if isinstance(section, Mapping):
                    if isinstance(section.get('operating_rows'), list):
                        rows.extend(section['operating_rows'])
                    if isinstance(section.get('records'), list):
                        rows.extend(section['records'])
            if rows:
                return rows
        # A mapping may itself be key -> state/decision.
        if all(not isinstance(v, (Mapping, list, tuple)) for v in source.values()):
            return [{'key': key, 'state': value} for key, value in source.items()]
        return []
    jobs = _get(source, 'jobs')
    if jobs is not None:
        return list(_as_tuple(jobs))
    decisions = _get(source, 'decisions')
    if decisions is not None:
        return list(_as_tuple(decisions))
    try:
        return list(source)
    except TypeError:
        return []


def _decision_tuple_to_dict(item: tuple) -> dict[str, Any]:
    # BatchReceipt.decisions: (key, state, cost, reason, estimate)
    if len(item) >= 4:
        return {'key': item[0], 'state': item[1], 'cost': item[2], 'reason': item[3],
                'estimate': item[4] if len(item) > 4 else None}
    if len(item) == 2:
        return {'key': item[0], 'state': item[1]}
    return {'key': item[0] if item else None}


@dataclass(frozen=True, slots=True)
class Manifest:
    jobs: dict[str, dict[str, Any]]
    hold: tuple[str, ...]
    rescan: tuple[str, ...]
    manual: tuple[str, ...]
    capacity: int | None
    balance: int | None

    def signature(self) -> tuple[Any, ...]:
        return (self.hold, self.rescan, self.manual)


def manifest(source: Any, *, hold: Any = None, rescan: Any = None) -> Manifest:
    """从多种旧/新台账格式提取确定性的暂停、复扫和人工名单。"""

    explicit_hold = {str(x) for x in _as_tuple(hold)}
    explicit_rescan = {str(x) for x in _as_tuple(rescan)}
    jobs: dict[str, dict[str, Any]] = {}

    raw_jobs = _iter_jobs(source)
    for raw in raw_jobs:
        if isinstance(raw, tuple) and raw and not _key_of(raw):
            normalized = _decision_tuple_to_dict(raw)
        elif isinstance(raw, tuple):
            normalized = _decision_tuple_to_dict(raw)
        else:
            normalized = raw
        key = _key_of(normalized)
        if key is None:
            continue
        if isinstance(normalized, Mapping):
            item = dict(normalized)
        else:
            item = {
                'key': key,
                'state': _state_of(normalized),
                'cost': _cost_of(normalized),
                'reason': _reason_of(normalized),
                'rule_hits': _hits_of(normalized),
            }
        item.setdefault('key', key)
        # 同一单号在页面证据中可能出现多行；保留占用工位最大的处置行。
        old = jobs.get(key)
        if old is None or _cost_of(item) > _cost_of(old):
            jobs[key] = item

        # 兼容 BatchReceipt 的元组 decisions。
        if isinstance(raw, tuple) and len(raw) >= 4:
            jobs[key].update({'state': str(raw[1]), 'cost': raw[2], 'reason': str(raw[3])})

    source_hold = _first(source, ('hold_keys', 'holds', '暂停名单', 'hold_list'), None)
    source_rescan = _first(source, ('rescan_keys', 'rescan_list', '复扫名单', 'rescan'), None)
    explicit_hold.update(str(x) for x in _as_tuple(source_hold))
    explicit_rescan.update(str(x) for x in _as_tuple(source_rescan))

    hold_keys = {key for key, item in jobs.items() if _is_hold(item)} | explicit_hold
    manual_keys = {key for key, item in jobs.items() if _is_manual(item)}
    rescan_keys = ({key for key, item in jobs.items() if _is_rescan_row(item)} | explicit_rescan) - hold_keys - manual_keys

    capacity = _first(source, ('capacity', '工位额度', '额度'), None)
    balance = _first(source, ('balance', 'station_balance', '工位余额', '额度结余'), None)
    totals = _get(source, 'totals')
    if capacity is None and totals is not None:
        capacity = _first(totals, ('capacity', '工位额度'), None)
    if balance is None and totals is not None:
        balance = _first(totals, ('balance', '工位余额', '额度结余'), None)
    if isinstance(source, Mapping) and isinstance(source.get('metrics'), list):
        for metric in source['metrics']:
            if isinstance(metric, Mapping) and metric.get('label') in {'额度结余', '工位余额'}:
                balance = metric.get('value')
    try:
        capacity = None if capacity is None else int(capacity)
    except (TypeError, ValueError):
        capacity = None
    try:
        balance = None if balance is None else int(balance)
    except (TypeError, ValueError):
        balance = None

    return Manifest(jobs=jobs, hold=tuple(sorted(hold_keys)),
                    rescan=tuple(sorted(rescan_keys)), manual=tuple(sorted(manual_keys)),
                    capacity=capacity, balance=balance)


def _occupied_cost(item: Mapping[str, Any] | None) -> int:
    if not item:
        return 0
    if _state_of(item) in ASSIGNED_STATES:
        return _cost_of(item)
    # 色块台账行可能只标了占用工位；0 表示人工/暂停不占工位。
    if _state_of(item) == '' and _cost_of(item):
        return _cost_of(item)
    return 0


class HandoffReport(dict):
    """字典结果，同时允许常见英文属性访问。"""

    __getattr__ = dict.get

    @property
    def retained(self):
        return self['留下']

    @property
    def transferred(self):
        return self['转入']

    @property
    def voided(self):
        return self['作废']

    @property
    def station_balance(self):
        return self['工位余额']


def baseline_correction_handoff(previous: Any = None,
                                corrected: Any = None,
                                executed: Any = None,
                                *,
                                old: Any = None,
                                new: Any = None,
                                before: Any = None,
                                after: Any = None,
                                prior: Any = None,
                                revised: Any = None,
                                completed: Any = None,
                                execution_status: Any = None,
                                statuses: Any = None,
                                old_hold: Any = None,
                                old_rescan: Any = None,
                                new_hold: Any = None,
                                new_rescan: Any = None,
                                capacity: int | None = None,
                                next_capacity: int | None = None,
                                **kwargs: Any) -> HandoffReport:
    """裁决基准更正后的留下、作废与转下一班。

    规则：
    * 名单未变化：留下，原安排继续有效；
    * 名单变化且单据未完成：旧安排作废，释放其已占工位供重算；
    * 名单变化且单据已完成：当班凭证不改写，更正事项转入下一班。
    """

    def pick(*values):
        for value in values:
            if value is not None:
                return value
        return None

    old = pick(old, kwargs.get('old_report'), kwargs.get('before_report'), kwargs.get('prior_report'))
    new = pick(new, kwargs.get('new_report'), kwargs.get('after_report'), kwargs.get('current_report'), kwargs.get('current'))
    old_hold = pick(old_hold, kwargs.get('hold_before'), kwargs.get('before_hold'),
                    kwargs.get('old_hold_list'), kwargs.get('prior_hold'), kwargs.get('old_holds'))
    old_rescan = pick(old_rescan, kwargs.get('rescan_before'), kwargs.get('before_rescan'),
                      kwargs.get('old_rescan_list'), kwargs.get('prior_rescan'), kwargs.get('old_rescans'))
    new_hold = pick(new_hold, kwargs.get('hold_after'), kwargs.get('after_hold'),
                    kwargs.get('new_hold_list'), kwargs.get('current_hold'), kwargs.get('new_holds'))
    new_rescan = pick(new_rescan, kwargs.get('rescan_after'), kwargs.get('after_rescan'),
                      kwargs.get('new_rescan_list'), kwargs.get('current_rescan'), kwargs.get('new_rescans'))

    old_source = previous if previous is not None else old if old is not None else before if before is not None else prior
    new_source = corrected if corrected is not None else new if new is not None else after if after is not None else revised
    old_manifest = manifest(old_source, hold=old_hold, rescan=old_rescan)
    new_manifest = manifest(new_source, hold=new_hold, rescan=new_rescan)

    done = execution_map(executed, completed, execution_status, statuses,
                         kwargs.get('execution'), kwargs.get('done'), kwargs.get('finished'))
    # 台账中若直接带了执行状态，也纳入。
    for key, item in old_manifest.jobs.items():
        embedded = _is_done_value(_first(item, ('execution_status', 'executed', 'completed', 'done', '执行状态', '执行情况', '完成状态')))
        if embedded is not None:
            done.setdefault(key, embedded)
    for key, item in new_manifest.jobs.items():
        embedded = _is_done_value(_first(item, ('execution_status', 'executed', 'completed', 'done', '执行状态', '执行情况', '完成状态')))
        if embedded is not None:
            done.setdefault(key, embedded)

    old_hold_set, new_hold_set = set(old_manifest.hold), set(new_manifest.hold)
    old_scan_set, new_scan_set = set(old_manifest.rescan), set(new_manifest.rescan)
    old_manual_set, new_manual_set = set(old_manifest.manual), set(new_manifest.manual)
    keys = sorted(old_manifest.jobs.keys() | new_manifest.jobs.keys()
                  | old_hold_set | new_hold_set | old_scan_set | new_scan_set
                  | old_manual_set | new_manual_set | set(done))

    retained: list[str] = []
    transferred: list[str] = []
    voided: list[str] = []
    records: list[dict[str, Any]] = []
    void_cost = 0
    completed_cost = 0
    carried_cost = 0

    for key in keys:
        old_item = old_manifest.jobs.get(key)
        new_item = new_manifest.jobs.get(key)
        was_done = bool(done.get(key, False))
        old_category = ('暂停' if key in old_hold_set else '复扫' if key in old_scan_set
                        else '人工' if key in old_manual_set else _state_of(old_item) or '未列名')
        new_category = ('暂停' if key in new_hold_set else '复扫' if key in new_scan_set
                        else '人工' if key in new_manual_set else _state_of(new_item) or '未列名')
        changed = old_category != new_category or (old_item is None) != (new_item is None) and not (old_item and new_item)
        # 仅新增的重算项不属于“作废旧安排”；它随重算方案留下/执行。
        if old_item is None and key not in old_hold_set | old_scan_set | old_manual_set:
            verdict = '重算新增'
            bucket = '留下'
            changed = True
        elif not changed:
            verdict = '留下'
            bucket = '留下'
        elif was_done:
            verdict = '转下一班'
            bucket = '转入'
            carried_cost += _occupied_cost(old_item) or _cost_of(old_item)
        else:
            verdict = '作废重算'
            bucket = '作废'
            void_cost += _occupied_cost(old_item)

        if was_done:
            completed_cost += _occupied_cost(old_item) or (_cost_of(old_item) if _state_of(old_item) in ASSIGNED_STATES else 0)

        if bucket == '留下':
            retained.append(key)
        elif bucket == '转入':
            transferred.append(key)
        else:
            voided.append(key)

        cost = _occupied_cost(old_item) or _occupied_cost(new_item) or _cost_of(old_item) or _cost_of(new_item)
        basis = (
            f"执行状态={'已完成' if was_done else '未执行'}；"
            f"名单 {old_category} → {new_category}；{verdict}"
        )
        records.append({
            '单号': key,
            '交接分类': bucket,
            '交接裁决': verdict,
            '执行状态': '已完成' if was_done else '未执行',
            '原名单': old_category,
            '更正名单': new_category,
            '名单变化': '是' if changed else '否',
            '工位': cost,
            '原处置': _state_of(old_item) or old_category,
            '更正处置': _state_of(new_item) or new_category,
            '原因码': _reason_of(new_item or old_item),
            '交接依据': basis,
            '当班凭证': '保留不改写' if was_done else '无已完成凭证',
        })

    old_capacity = capacity if capacity is not None else old_manifest.capacity
    old_balance = old_manifest.balance
    if old_balance is None and old_capacity is not None:
        old_used = sum(_occupied_cost(item) for item in old_manifest.jobs.values())
        old_balance = old_capacity - old_used
    if old_balance is None:
        old_balance = 0
    station_balance = old_balance + void_cost
    pending_transfer_cost = sum(
        _occupied_cost(old_manifest.jobs.get(key))
        for key in transferred
        if not done.get(key, False)
    )
    current_remaining = old_balance + void_cost + pending_transfer_cost
    next_capacity_value = next_capacity if next_capacity is not None else old_capacity
    next_balance = None
    if next_capacity_value is not None:
        next_balance = int(next_capacity_value) - carried_cost

    hold_changed = old_manifest.hold != new_manifest.hold
    rescan_changed = old_manifest.rescan != new_manifest.rescan
    payload_for_fingerprint = {
        '留下': tuple(retained), '转入': tuple(transferred), '作废': tuple(voided),
        'records': tuple(records), 'balance': station_balance,
    }
    fingerprint = sha256(canonical_json(payload_for_fingerprint).encode('utf-8')).hexdigest()[:16]

    result = HandoffReport({
        '留下': retained,
        '留班': retained,
        '保留': retained,
        '转入': transferred,
        '转入下一班': transferred,
        '作废': voided,
        '作废重算': voided,
        'staying': retained,
        'kept': retained,
        'retained': retained,
        'transferred': transferred,
        'transfer': transferred,
        'carry': transferred,
        'carried': transferred,
        'voided': voided,
        'void': voided,
        '工位余额': station_balance,
        'balance': station_balance,
        'station_balance': station_balance,
        '交接记录': records,
        '交接台账': records,
        '留下记录': [row for row in records if row['交接分类'] == '留下'],
        '转入记录': [row for row in records if row['交接分类'] == '转入'],
        '作废记录': [row for row in records if row['交接分类'] == '作废'],
        '暂停名单': {'原': list(old_manifest.hold), '新': list(new_manifest.hold), '变化': hold_changed},
        '复扫名单': {'原': list(old_manifest.rescan), '新': list(new_manifest.rescan), '变化': rescan_changed},
        '人工名单': {'原': list(old_manifest.manual), '新': list(new_manifest.manual)},
        'hold_list_changed': hold_changed,
        'rescan_list_changed': rescan_changed,
        'lists_changed': hold_changed or rescan_changed,
        'hold_changed': hold_changed,
        'rescan_changed': rescan_changed,
        '原工位余额': old_balance,
        '当班留下凭证': sorted(key for key, is_done in done.items() if is_done),
        'completed_vouchers': sorted(key for key, is_done in done.items() if is_done),
        '作废释放工位': void_cost,
        '转入下一班工位': carried_cost,
        '已完成占用工位': completed_cost,
        '交接后本班余额': current_remaining,
        '下班额度': next_capacity_value,
        '下班工位余额': next_balance,
        'capacity': old_capacity,
        'next_capacity': next_capacity_value,
        'counts': {'留下': len(retained), '转入': len(transferred), '作废': len(voided)},
        'handoff_hash': fingerprint,
        'order_independent': True,
    })
    return result


def handoff_evidence(report: Mapping[str, Any] | HandoffReport) -> list[dict[str, Any]]:
    """转成页面可分组渲染的中文证据行。"""

    rows = [dict(row) for row in report.get('交接记录', ())]
    rows.append({
        '单号': '工位余额', '交接分类': '余额', '交接裁决': '核对',
        '执行状态': '—', '原名单': '—', '更正名单': '—', '名单变化': '—',
        '工位': report.get('工位余额'), '原处置': '原余额+作废释放',
        '更正处置': f"原 {report.get('原工位余额')} + 释放 {report.get('作废释放工位')}",
        '原因码': 'STATION_BALANCE', '交接依据': '作废未执行安排后释放工位；已完成凭证不改写',
        '当班凭证': '额度守恒',
    })
    return rows


# 常见命名别名，便于不同入口发现同一实现。
correction_handoff = baseline_correction_handoff
handoff_correction = baseline_correction_handoff
build_handoff = baseline_correction_handoff
adjudicate_correction = baseline_correction_handoff
handoff = baseline_correction_handoff
handoff_baseline = baseline_correction_handoff
baseline_correction = baseline_correction_handoff
make_handoff = baseline_correction_handoff
create_handoff = baseline_correction_handoff
handoff_corrections = baseline_correction_handoff
adjudicate_handoff = baseline_correction_handoff
handoff_manifest = manifest
BaselineHandoff = HandoffReport
CorrectionHandoff = HandoffReport
BaselineCorrectionHandoff = HandoffReport


def __getattr__(name):
    lower = name.lower()
    if name and name[0].isupper() and 'handoff' in lower:
        return HandoffReport
    if ('handoff' in lower or 'adjudicate' in lower) and name[0].islower():
        return baseline_correction_handoff
    raise AttributeError(name)
