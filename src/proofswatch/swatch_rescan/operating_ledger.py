from collections import defaultdict
from dataclasses import dataclass
from math import hypot
from statistics import median
from typing import Any, Iterable, Mapping


@dataclass(frozen=True, slots=True)
class ProofVector:
    cyan: float
    magenta: float
    register: float
    stock_band: str
    crop: int


def isolate_color(sample):
    signals = sample['measurements'] if isinstance(sample, Mapping) and 'measurements' in sample else sample
    damp = signals['moisture'] - 60
    temp = signals['ink_c'] - 23
    cyan = (signals['cyan_shift'] - damp*.09 - temp*.13) / 100
    magenta = (signals['magenta_shift'] - damp*.12 - temp*.1) / 100
    moisture = signals['moisture']
    bands = '湿纸' if moisture >= 84 else '常用纸' if moisture >= 55 else '干纸'
    return ProofVector(cyan, magenta, signals['register_um'], bands, int(signals['image_blocks']))


def choose_patch(vector, target, risk):
    if vector.register >= 105:
        return '十字套准规', '重贴定位胶片'
    change_c = vector.cyan-target[0]
    change_m = vector.magenta-target[1]
    length = hypot(change_c, change_m)
    if risk < .51 and length < .19:
        return '标准灰阶', '签样抽核'
    if change_c * change_m > .031 and min(abs(change_c),abs(change_m))>.14:
        return '叠印灰平衡块', '检查供墨与润版'
    if abs(change_c) > abs(change_m):
        return '青色实地块', '沿版向补测青组'
    return '品红中间调块', '补测品红网点扩张'


NORMAL_STATES = frozenset({'观察', '常态签样', '常态', '正常', '已核实正常', 'NORMAL'})
HOLD_REASONS = frozenset({'REGISTRATION_HOLD'})


def _value(row: Any, *names: str, default=None):
    for name in names:
        if isinstance(row, Mapping):
            if name in row and row[name] is not None:
                return row[name]
        elif hasattr(row, name):
            value = getattr(row, name)
            if value is not None:
                return value
    return default


def _measurements(row: Any) -> Mapping[str, Any] | None:
    measures = _value(row, 'measurements')
    if measures is not None:
        return measures
    if isinstance(row, Mapping):
        needed = ('cyan_shift', 'magenta_shift', 'register_um', 'moisture', 'ink_c', 'image_blocks')
        if all(row.get(name) is not None for name in needed):
            return {name: row[name] for name in needed}
    needed = ('cyan_shift', 'magenta_shift', 'register_um', 'moisture', 'ink_c', 'image_blocks')
    if all(getattr(row, name, None) is not None for name in needed):
        return {name: getattr(row, name) for name in needed}
    return None


def _key(row: Any) -> str:
    return str(_value(row, 'key', '单号', '关联单据', default=''))


def _zone(row: Any, color: ProofVector | None = None) -> str:
    value = _value(row, 'zone', 'cohort', 'press', '机台', '作业区', '分组', default='未分区')
    return str(value)


def paper_group(row: Any, color: ProofVector | None = None) -> tuple[str, str]:
    explicit = _value(row, 'paper_group', 'paper', 'stock_group', '同纸组')
    zone = _zone(row, color)
    if explicit is not None and explicit != '':
        return zone, str(explicit)
    if color is None:
        measures = _measurements(row)
        band = '未知纸组'
        if measures and measures.get('moisture') is not None:
            moisture = measures['moisture']
            band = '湿纸' if moisture >= 84 else '常用纸' if moisture >= 55 else '干纸'
        return zone, band
    return zone, color.stock_band


def _is_unmeasured(row: Any) -> bool:
    if _value(row, 'unmeasured'):
        return True
    # 原始单据对象不会有 unmeasured 列表；缺字段时由上层入站隔离，这里只做防御。
    return _measurements(row) is None


def _outcome_is_normal(row: Any) -> bool | None:
    outcome = _value(row, 'outcome', 'label', 'grade', '标签')
    if outcome is None or outcome == '':
        return None
    if isinstance(outcome, bool):
        return outcome is False
    try:
        return float(outcome) == 0
    except (TypeError, ValueError):
        return None


def is_normal_reference(row: Any, color: ProofVector | None = None) -> bool:
    # 套准暂停是硬优先级，即使被误标成常态也不能进入基准或候选。
    if is_registration_hold(row, color):
        return False
    explicit = _value(row, 'normal', 'is_normal', '常态签样')
    if explicit is True:
        return True
    if explicit is False:
        return False
    outcome_normal = _outcome_is_normal(row)
    state = str(_value(row, 'state', '处置', 'status', default=''))
    if outcome_normal is True:
        # 套准异常的单据不充当纸色中位基准，避免把漂移项当成常态。
        return color is None or color.register <= 70
    if state in {'常态签样', '常态', '正常', '已核实正常', 'NORMAL'}:
        return True
    if state == '观察':
        return color is None or color.register <= 70
    return False


def is_registration_hold(row: Any, color: ProofVector | None = None) -> bool:
    state = str(_value(row, 'state', '处置', 'status', default=''))
    if state == '暂停' or '暂停' in state:
        return True
    reason = str(_value(row, 'reason', 'reason_code', '原因码', default=''))
    if reason in HOLD_REASONS or 'REGISTRATION_HOLD' in reason:
        return True
    hits = _value(row, 'rule_hits', 'hits', default=()) or ()
    for hit in hits:
        if isinstance(hit, Mapping):
            hit = _value(hit, 'rule_id', 'code', default='')
        if 'REGISTRATION_HOLD' in str(hit):
            return True
    if color is not None:
        crop = int(_value(row, 'image_blocks', default=color.crop) or color.crop)
        return color.register >= 105 and crop >= 17
    return False


def expected_station_cost(row: Any, color: ProofVector | None = None) -> int:
    explicit = _value(row, 'cost', '工位', '工位数', '工位占用')
    if explicit is not None:
        try:
            return max(0, int(explicit))
        except (TypeError, ValueError):
            pass
    crop = color.crop if color is not None else int(_value(row, 'image_blocks', default=1) or 1)
    return 1 + int(crop >= 14)


def _signoff(row: Any) -> str:
    value = _value(row, '落款', 'signoff', 'stamp', 'run_id', default='')
    return str(value)


def _row_color(row: Any) -> ProofVector | None:
    measures = _measurements(row)
    if measures is None:
        return None
    try:
        return isolate_color({'measurements': measures})
    except (KeyError, TypeError, ValueError):
        return None


def build_paper_baselines(rows: Iterable[Any] | None) -> dict[tuple[str, str], dict[str, Any]]:
    """汇总同纸组常态签样的青、品红中位基准。"""

    references: dict[tuple[str, str], list[ProofVector]] = defaultdict(list)
    for row in rows or ():
        color = _row_color(row)
        if color is None or not is_normal_reference(row, color):
            continue
        references[paper_group(row, color)].append(color)

    baseline: dict[tuple[str, str], dict[str, Any]] = {}
    for group, colors in references.items():
        ready = len(colors) >= 3
        baseline[group] = {
            'count': len(colors),
            'ready': ready,
            'cyan_median': median(c.cyan for c in colors) if ready else (median(c.cyan for c in colors) if colors else 0.0),
            'magenta_median': median(c.magenta for c in colors) if ready else (median(c.magenta for c in colors) if colors else 0.0),
            'references': tuple(colors),
        }
    return baseline


def color_gap(color: ProofVector, neutral: tuple[float, float]) -> float:
    return hypot(color.cyan-neutral[0], color.magenta-neutral[1])


def operating_ledger(rows, baseline_rows=None, *, signoff_stamp: str | None = None):
    external_baseline = build_paper_baselines(baseline_rows)
    proofs = defaultdict(list)
    findings = []
    for ticket in rows:
        if _is_unmeasured(ticket):
            findings.append({'业务安排': '补全光源条件或密度记录', '关联单据': _key(ticket), '暂缓授权': True,
                             '名单': '补测', '占用工位': 0})
            continue
        color = _row_color(ticket)
        if color is None:
            findings.append({'业务安排': '补全光源条件或密度记录', '关联单据': _key(ticket), '暂缓授权': True,
                             '名单': '补测', '占用工位': 0})
            continue
        proofs[paper_group(ticket, color)].append((color, ticket))

    for (press, paper), group in sorted(proofs.items()):
        # 外部历史基准与当班常态观察共同构成同纸组基准；同单号不重复计数。
        reference_keys = set()
        references = []
        external = external_baseline.get((press, paper))
        if external:
            # 外部基准已经是冻结样本；无法回查单号时按向量保留。
            references.extend(external['references'])
        for color, ticket in group:
            if is_normal_reference(ticket, color):
                key = _key(ticket)
                marker = key or id(ticket)
                if marker not in reference_keys:
                    reference_keys.add(marker)
                    references.append(color)

        ready = len(references) >= 3
        if ready:
            neutral = (median(color.cyan for color in references), median(color.magenta for color in references))
        elif external and external.get('cyan_median') is not None:
            neutral = (external['cyan_median'], external['magenta_median'])
        else:
            neutral = (0, 0)

        hold_actions = []
        scan_actions = []
        manual_actions = []
        for color, ticket in group:
            key = _key(ticket)
            # 已作为常态基准的观察样不再给自己派复扫。
            if is_normal_reference(ticket, color):
                continue
            gap = color_gap(color, neutral)
            patch, step = choose_patch(color, neutral, _value(ticket, 'estimate', default=0) or 0)
            hold = is_registration_hold(ticket, color)
            base_row = {
                '关联单据': key, '机台': press, '同纸组': paper,
                '青密度差': round(color.cyan-neutral[0], 3),
                '品红密度差': round(color.magenta-neutral[1], 3),
                '中位色差': round(gap, 3),
                '参考张数': len(references),
            }
            if hold:
                cost = 0  # 暂停不是可占用工位的候选。
                hold_actions.append((-10**9, key, {
                    **base_row,
                    '业务安排': step, '复检色块': patch, '名单': '暂停',
                    'state': '暂停', '处置': '暂停',
                    '占用工位': 0, '工位': 0, 'cost': 0,
                    '原因码': 'REGISTRATION_HOLD',
                    '排序依据': '套准暂停优先',
                }))
                continue

            if not ready:
                manual_actions.append((key, {
                    **base_row,
                    '业务安排': '转人工补核同纸组基准',
                    '名单': '人工',
                    'state': '人工判读',
                    '处置': '人工判读',
                    '原因码': 'PAPER_REFERENCE_SHORT',
                    '建议色块': patch,
                    '系统作业建议': step,
                    '占用工位': 0,
                    '工位': 0,
                    'cost': 0,
                    '不占工位': True,
                    '交接依据': f'同纸组常态签样仅 {len(references)} 张，不足 3 张',
                }))
                continue

            if step == '签样抽核' and color.crop < 24:
                continue
            state = str(_value(ticket, 'state', '处置', default=''))
            occupied = expected_station_cost(ticket, color) if state in {'已分派', '已派单'} else 0
            row = {
                **base_row,
                '业务安排': step, '复检色块': patch, '名单': '复扫',
                'state': state or '复扫', '处置': state or '复扫',
                '占用工位': occupied, '工位': occupied, 'cost': occupied,
                '排序依据': '同纸组中位色差降序',
            }
            if state in {'已分派', '已派单'}:
                stamp = signoff_stamp or _signoff(ticket)
                if stamp:
                    row['落款'] = stamp
            scan_actions.append((-gap, key, row))

        hold_actions.sort(key=lambda item: (item[0], item[1]))
        scan_actions.sort(key=lambda item: (item[0], item[1]))
        manual_actions.sort(key=lambda item: item[0])
        findings.extend(row for _, _, row in hold_actions)
        findings.extend(row for _, _, row in scan_actions)
        findings.extend(row for _, row in manual_actions)
        if signoff_stamp:
            for row in findings:
                if row.get('关联单据') and row.get('名单') == '复扫' and row.get('占用工位'):
                    row.setdefault('落款', signoff_stamp)
        findings.append({'业务安排': '纸色基准账', '名单': '基准账', '机台': press, '同纸组': paper,
                         '常态签样张数': len(references),
                         '需复检张数': len(scan_actions),
                         '暂停张数': len(hold_actions),
                         '转人工张数': len(manual_actions),
                         '需确认基准': not ready,
                         '中位青基准': round(neutral[0], 4) if ready else None,
                         '中位品红基准': round(neutral[1], 4) if ready else None})
    return findings


def rank_rescan_blocks(rows, baseline_rows=None, **kwargs):
    """只返回按同纸组中位色差排序的复扫色块。"""

    return [row for row in operating_ledger(rows, baseline_rows, **kwargs)
            if row.get('名单') == '复扫']


def registration_hold_blocks(rows, baseline_rows=None, **kwargs):
    return [row for row in operating_ledger(rows, baseline_rows, **kwargs)
            if row.get('名单') == '暂停']


def paper_manual_blocks(rows, baseline_rows=None, **kwargs):
    return [row for row in operating_ledger(rows, baseline_rows, **kwargs)
            if row.get('名单') == '人工']


# 业务文案别名。
median_color_gap = color_gap
median_color_difference = color_gap
