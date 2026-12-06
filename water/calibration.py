"""Temporary differential-pressure calibration for a single filter cell.

A cell keeps its nominal fixed curve (Hmax, chlorine demand and wash rules stay
bound to the registered versions).  While a temporary calibration is explicitly
enabled, filtration and recovery decisions use the provable upper head bound
over the (H0, a) pairs that remain jointly compatible with every accepted
stopped-flow reading.  The solids account S is never changed here: only real
filter runs and wash segments move solids.
"""
from .store import Reject, ident, number, require

POLICIES = ('joint', 'box')


def active(book, key):
    if book.db.execute('SELECT 1 FROM calibration WHERE id=?', (key,)).fetchone():
        return book.get('calibration', key)
    return None


def _constraints(cal):
    """Each row is c0*H0 + ca*a <= rhs, kept in exact rational arithmetic."""
    h0, slope = cal['H0'], cal['a']
    rows = [(-1, 0, -h0['lo']), (1, 0, h0['hi']),
            (0, -1, -slope['lo']), (0, 1, slope['hi'])]
    for reading in cal['readings']:
        s_value = reading['S']
        rows.append((1, s_value, reading['Hhi']))
        rows.append((-1, -s_value, -reading['Hlo']))
    return rows


def _intersection(left, right):
    c0, ca, _ = left
    d0, da, _ = right
    determinant = c0 * da - ca * d0
    if determinant == 0:
        return None
    h0 = (left[2] * da - ca * right[2]) / determinant
    a = (c0 * right[2] - left[2] * d0) / determinant
    return h0, a


def _satisfies(rows, h0, a):
    return all(c0 * h0 + ca * a <= rhs for c0, ca, rhs in rows)


def vertices(cal):
    rows = _constraints(cal)
    points = set()
    for i in range(len(rows)):
        for j in range(i + 1, len(rows)):
            point = _intersection(rows[i], rows[j])
            if point is not None and _satisfies(rows, *point):
                points.add(point)
    return points


def feasible(cal):
    return bool(vertices(cal))


def parameter_box(cal):
    points = vertices(cal)
    require(points, 'conflicting_reading')
    return dict(H0=dict(lo=min(h0 for h0, _ in points), hi=max(h0 for h0, _ in points)),
                a=dict(lo=min(a for _, a in points), hi=max(a for _, a in points)))


def head_upper(cal, s_value):
    """Provable upper bound on H0 + a*S under the registered daily policy."""
    points = vertices(cal)
    require(points, 'conflicting_reading')
    if cal['policy'] == 'box':
        h0_hi = max(h0 for h0, _ in points)
        a_hi = max(a for _, a in points)
        return h0_hi + a_hi * s_value
    return max(h0 + a * s_value for h0, a in points)


def max_volume(cal, s_value, concentration, hmax):
    """Largest integer volume keeping the provable head upper bound at Hmax."""
    points = vertices(cal)
    require(points, 'conflicting_reading')
    if cal['policy'] == 'box':
        h0_hi = max(h0 for h0, _ in points)
        a_hi = max(a for _, a in points)
        limit = (hmax - h0_hi - a_hi * s_value) / (a_hi * concentration)
    else:
        limit = min((hmax - h0 - a * s_value) / (a * concentration) for h0, a in points)
    return limit // 1


def summary(cal):
    box = parameter_box(cal)
    return dict(policy=cal['policy'], readings=len(cal['readings']),
                H0=box['H0'], a=box['a'])


def _action_history(book, key):
    actions = []
    for action_id, record, seq in book.items('filter_run'):
        if record['filter'] == key:
            actions.append((record['start'], record['end'], action_id, seq, record['S']))
    for action_id, record, seq in book.items('wash_event'):
        if record['filter'] == key:
            actions.append((record['start'], record['end'], action_id, seq, record['S']))
    return sorted(actions, key=lambda row: (row[0], row[3]))


def last_wash(book, key, cycle):
    rows = [(action_id, record, seq) for action_id, record, seq in book.items('wash_event')
            if record['filter'] == key and record['cycle'] == cycle]
    require(rows, 'unknown_entity', entity='wash_cycle', id=cycle)
    return max(rows, key=lambda row: (row[1]['end'], row[2]))


def _enable(book, request, cell):
    data = request['data']
    policy = data.get('policy', 'joint')
    require(policy in POLICIES, 'invalid_policy', policies=list(POLICIES))
    bounds = {}
    for name in ('H0', 'a'):
        interval = data[name]
        lo = number(interval['lo'])
        hi = number(interval['hi'])
        require(lo <= hi, 'invalid_calibration_range', parameter=name)
        bounds[name] = dict(lo=lo, hi=hi)
    require(bounds['H0']['lo'] >= 0 and bounds['a']['lo'] > 0,
            'invalid_calibration_range', parameter='a')
    cal = dict(version=cell['version'], clock=request['at'], policy=policy,
               H0=bounds['H0'], a=bounds['a'], readings=[])
    book.put('calibration', request['target'], cal, new=True)
    return dict(kind='enable', policy=policy, H0=cal['H0'], a=cal['a'], readings=0)


def _reading(book, request, cell):
    data = request['data']
    key = request['target']
    cal = book.get('calibration', key)
    reference = ident(data['ref'])
    minute = number(data['minute'], integer=True)
    require(minute <= request['at'], 'future_observation')
    interval = data['H']
    h_lo = number(interval['lo'])
    h_hi = number(interval['hi'])
    require(0 <= h_lo <= h_hi, 'invalid_calibration_range', parameter='H')
    history = _action_history(book, key)
    indexed = {row[2]: row for row in history}
    require(reference in indexed, 'unknown_entity', entity='filter_action', id=reference)
    _, end, _, _, s_value = indexed[reference]
    later = [row for row in history if row[0] > end]
    next_start = min((row[0] for row in later), default=None)
    require(end < minute and (next_start is None or minute < next_start),
            'reading_out_of_window', ref=reference, after=end,
            before=next_start, minute=minute)
    candidate = dict(cal)
    candidate['readings'] = [*cal['readings'],
                             dict(ref=reference, minute=minute, S=s_value,
                                  Hlo=h_lo, Hhi=h_hi)]
    if not feasible(candidate):
        box = parameter_box(cal)
        raise Reject('conflicting_reading', ref=reference, minute=minute, S=s_value,
                     H=dict(lo=h_lo, hi=h_hi), evidence=len(cal['readings']),
                     H0=box['H0'], a=box['a'])
    cal['readings'] = candidate['readings']
    cal['clock'] = request['at']
    book.put('calibration', key, cal)
    return dict(kind='reading', evidence=dict(ref=reference, minute=minute, S=s_value,
                                              H=dict(lo=h_lo, hi=h_hi)),
                **summary(cal))


def calibrate(book, request):
    key = request['target']
    cell = book.get('filter_cell', key)
    book.match(request, cell)
    data = request['data']
    require(isinstance(data, dict) and data.get('kind') in ('enable', 'reading'),
            'invalid_payload')
    if data['kind'] == 'enable':
        return _enable(book, request, cell)
    return _reading(book, request, cell)
