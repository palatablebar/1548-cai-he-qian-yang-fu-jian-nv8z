from .operating_ledger import operating_ledger, build_paper_baselines
from .baseline_handoff import baseline_correction_handoff, handoff_evidence
from collections import Counter, defaultdict
from collections.abc import Mapping
from math import exp, isfinite

from .contracts import RuleNotice, Job, Plan, Policy, RISK_CUTOFF
from .constraints import WorkOrder, apply_swatch_rescan


def measures(raw):
    return tuple(raw)


def signals(data, estimate, missing=()):
    absent=frozenset(missing)
    cyan_shift, magenta_shift, register_um, moisture, ink_c, image_blocks = data
    hits = []
    if not absent.intersection(('register_um', 'image_blocks')) and (register_um >= 105 and image_blocks >= 17):
        hits.append(RuleNotice('REGISTRATION_HOLD', '先暂停签样并重新套准', hard=True))
    if not absent.intersection(('moisture', 'ink_c')) and (moisture >= 84 and ink_c >= 29):
        hits.append(RuleNotice('WET_STOCK', '湿纸热墨需复测', hard=False))
    if not absent.intersection(('cyan_shift', 'magenta_shift')) and (cyan_shift >= 26 and magenta_shift >= 28):
        hits.append(RuleNotice('DUAL_DRIFT', '双色同时正偏', hard=False))
    return tuple(hits)


def expected_load(measurements):
    cyan_shift, magenta_shift, register_um, moisture, ink_c, image_blocks = measurements
    return 1 + int(image_blocks >= 14)


def dispatch_pressure(values, estimate):
    cyan_shift, magenta_shift, register_um, moisture, ink_c, image_blocks = values
    return register_um/110 + (abs(cyan_shift)+abs(magenta_shift))/65


def confidence_weight(estimate, cutoff):
    shifted = (estimate - cutoff) / max(.5, abs(cutoff) * .35)
    if shifted >= 0:
        return 1 / (1 + exp(-shifted))
    bounded = exp(shifted)
    return bounded / (1 + bounded)


def recommend(assessment, attention, policy, paper_ready=None, **kwargs):
    if paper_ready is None:
        paper_ready = _paper_kwarg(
            kwargs, 'baseline_ready', 'has_paper_baseline', 'paper_baseline_ready', 'ready',
        )
    raw = assessment.raw
    data = measures(raw.input_values)
    estimate = assessment.estimate
    domain_codes = signals(data, estimate, raw.missing)
    level = confidence_weight(estimate, policy.trigger)
    cost = expected_load(data)
    if not isfinite(estimate) or not 1 <= cost <= 12:
        raise ValueError('处置量不在有效范围')
    if domain_codes and domain_codes[0].hard:
        state = '暂停'
        reason = domain_codes[0].rule_id
        summary = domain_codes[0].meaning
    elif raw.key in attention or assessment.uncertain:
        state = '人工判读'
        reason = 'OUT_OF_REFERENCE' if raw.key in attention else 'INSUFFICIENT_CALIBRATION'
        summary = '分布偏移或校准量不足，需核对原始单据'
    elif paper_ready is False:
        state = '人工判读'
        reason = 'PAPER_REFERENCE_SHORT'
        summary = '同纸组常态签样不足三张，转人工核基准且不占工位'
    elif domain_codes or estimate >= policy.trigger:
        state = '候选'
        reason = domain_codes[0].rule_id if domain_codes else 'ABOVE_TRIGGER'
        summary = domain_codes[0].meaning if domain_codes else '达到本班复核阈值'
    else:
        state = '观察'
        reason = 'BELOW_TRIGGER'
        summary = '保留记录并等待下一次巡查'
    return Job(raw.key, raw.cohort, round(estimate, 4), assessment.lower, assessment.upper, cost,
               state, reason, summary, round(level, 5), tuple(item.rule_id for item in domain_codes))


def paper_stock_band(moisture):
    if moisture is None:
        return '未知纸组'
    return '湿纸' if moisture >= 84 else '常用纸' if moisture >= 55 else '干纸'


def normalize_paper_baseline(paper_baseline):
    """Return historical normal-proof counts by ``(cohort, paper band)``."""

    if paper_baseline is None:
        return None
    counts = Counter()
    if isinstance(paper_baseline, Mapping):
        for group, value in paper_baseline.items():
            if isinstance(group, str):
                zone, separator, band = group.partition('|')
                group_key = (zone, band) if separator else (group, '')
            else:
                group_key = tuple(group)
            if isinstance(value, bool):
                counts[group_key] = 3 if value else 0
            elif isinstance(value, int):
                counts[group_key] = value
            elif isinstance(value, Mapping):
                counts[group_key] = int(value.get('count', 3 if value.get('ready') else 0) or 0)
        return counts
    if isinstance(paper_baseline, (set, frozenset)):
        for group in paper_baseline:
            counts[tuple(group) if not isinstance(group, str) else (group, '')] = 3
        return counts
    if isinstance(paper_baseline, (list, tuple)) and paper_baseline and all(
            isinstance(item, (tuple, list, str)) for item in paper_baseline):
        for group in paper_baseline:
            counts[(group,) if isinstance(group, str) else tuple(group)] = 3
        return counts
    built = build_paper_baselines(paper_baseline)
    for group, value in built.items():
        counts[group] = value['count']
    return counts


def _paper_kwarg(kwargs, *names):
    for name in names:
        if name in kwargs and kwargs[name] is not None:
            return kwargs[name]
    return None


def allocate(assessments, attention, policy, paper_baseline=None, **kwargs):
    if paper_baseline is None:
        paper_baseline = _paper_kwarg(
            kwargs, 'paper_groups', 'paper_references', 'baseline_rows',
            'paper_book', 'baseline_groups', 'normal_proofs',
        )
    work = [WorkOrder(recommend(assessment, attention, policy), assessment) for assessment in assessments]
    baseline_counts = normalize_paper_baseline(paper_baseline)
    if baseline_counts is not None:
        normal_counts = Counter(baseline_counts)
        for order in work:
            values = order.assessment.raw.input_values
            moisture = values[3] if len(values) > 3 else None
            group = (order.job.cohort, paper_stock_band(moisture))
            if order.job.state == '观察' and values[2] <= 70:
                normal_counts[group] += 1
        revised = []
        for order in work:
            job = order.job
            values = order.assessment.raw.input_values
            group = (job.cohort, paper_stock_band(values[3] if len(values) > 3 else None))
            if job.state == '候选' and normal_counts[group] < 3:
                job = job.change('人工判读', 'PAPER_REFERENCE_SHORT',
                                 '同纸组常态签样不足三张，转人工核基准且不占工位')
                order = WorkOrder(job, order.assessment)
            revised.append(order)
        work = revised
    if len({item.job.key for item in work}) != len(work):
        raise ValueError('待处理单据编号重复')
    candidates = sorted((order for order in work if order.job.state == '候选'),
                        key=lambda order: (not bool(order.job.rule_hits), -dispatch_pressure(order.assessment.raw.input_values, order.job.estimate),
                                           -order.job.priority, order.job.cost, order.job.key))
    remaining = policy.capacity
    used = defaultdict(int)
    allocated = {}

    def wait(order, reason, evidence):
        allocated[order.job.key] = order.job.change('候补', reason, evidence)

    def admit(order):
        nonlocal remaining
        job = order.job
        if job.cost > remaining:
            wait(order,'CAPACITY_REACHED','剩余作业额度不足')
        elif used[job.cohort] + job.cost > policy.group_quota:
            wait(order,'GROUP_CAP_REACHED','已达分区额度上限')
        else:
            remaining -= job.cost
            used[job.cohort] += job.cost
            allocated[job.key] = job.change('已分派', job.reason, job.summary)
            return True
        return False

    apply_swatch_rescan(candidates, admit, wait)
    if set(allocated) != {item.job.key for item in candidates}:
        raise ArithmeticError('存在未经过工位规则的候选单据')
    resolved = sorted((allocated.get(item.job.key,item.job) for item in work),
                      key=lambda job: (job.state != '已分派', job.state == '观察', -job.priority, job.key))
    if sum(used.values()) + remaining != policy.capacity:
        raise ArithmeticError('派发余额核对失败')
    return Plan(tuple(resolved), policy.capacity, remaining, tuple(sorted(used.items())))


def plan_jobs(assessments, attention, capacity, mode='balanced', paper_baseline=None, **kwargs):
    if paper_baseline is None:
        paper_baseline = _paper_kwarg(
            kwargs, 'paper_groups', 'paper_references', 'baseline_rows',
            'paper_book', 'baseline_groups', 'normal_proofs',
        )
    return allocate(assessments, frozenset(attention), Policy.select(capacity, mode), paper_baseline)


def action_evidence(plan):
    counts = Counter(job.state for job in plan.jobs)
    status = [{'处置': state, '单量': count} for state, count in sorted(counts.items())]
    status.extend({'处置': '分区 ' + group, '额度': cost} for group, cost in plan.used_by_group)
    status += [{'处置': '剩余额度', '额度': plan.balance}]
    return status


def swatch_mode(raw):
    register_um = raw[2]
    return int(register_um//25)


def operating_group(assessments, progression):
    source={line.raw.key:line.raw.input_values for line in assessments}
    cells=Counter()
    for work in progression.jobs:
        if work.state != '已分派':
            continue
        band=swatch_mode(source[work.key])
        cells[work.cohort,band] += work.cost
    return [{ '作业区': zone, '套版区': band, '班组用量': total } for (zone,band),total in sorted(cells.items())]
