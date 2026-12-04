"""Append-only correction of a recorded zero-flow dwell.

A correction is accepted only for a parcel still at the outlet of a completed
attempt and not yet handed over.  It cites one ``mode == 'dwell'`` practice
record of that attempt (the ``contact_interval`` row keyed by the dwell
advance action) and pins the record currently adopted for that dwell.  Only
shortening of the dwell's start or end is allowed; every other confirmed
action keeps its actual time, order and attribution.

The vacated part of the dwell span is settled with the *waiting* rate of the
attempt's frozen contact rule (the same basis the engine uses for intervals
outside proved segment flow).  The whole chain after the changed dwell is
then replayed with exact arithmetic: later doses keep their original actual
input (no second chemical-stock deduction and no re-judgement against the
batch's current state), and later contact segments are recomputed from the
changed starting concentration.  The correction only appends a sourced record
and balanced adjustment ledger entries; the original interval, dose and
assessment rows are never rewritten.

Daily signing convention (no request mode is needed): an assessment signs
that the attempt satisfies the frozen rule's CT and outlet-residual
thresholds.  A correction carries a traceable recomputation; the inlet
handoff re-adjudicates the corrected facts against the same frozen rule and
binds the original assessment, the corrections relied upon and the
recomputation record into the admission evidence.
"""
from fractions import Fraction

from .inventory import age, balance
from .store import ident, load, number, require

ZERO = Fraction(0)


def _dose_at(book, seq):
    row = book.db.execute('SELECT receipt FROM event WHERE seq=?', (seq,)).fetchone()
    if row is None or not row[0]:
        return None
    receipt = load(row[0])
    return number(receipt['at'], integer=True)


def chain_steps(book, attempt_key):
    """All interval/dose evidence rows of one attempt in commit order."""
    steps = []
    for cid, record, seq in book.items('contact_interval'):
        if record.get('attempt') == attempt_key:
            steps.append((seq, 'interval', cid, record))
    for did, record, seq in book.items('dose_event'):
        if record.get('attempt') == attempt_key:
            steps.append((seq, 'dose', did, record))
    steps.sort(key=lambda item: item[0])
    return steps


def replay_chain(book, steps, anchor_seq, anchor, rule, segments,
                 target_id=None, override=None, initial_demand=0):
    """Replay evidence after the anchor ``enter``.

    The anchor is the enter record that proved occupancy of the corrected
    dwell's segment; its stored balance is the exact state at the entry
    instant.  When ``override=(new_start, new_end)`` is given for
    ``target_id`` the targeted dwell uses the shortened bounds; otherwise the
    originally recorded bounds are replayed (a fidelity baseline that must
    reproduce the persisted attempt/parcel state).

    Returns ``(state, trace, totals)`` with exact ``Fraction`` arithmetic.
    """
    state = dict(V=anchor['V'], M=anchor['M'], A=anchor['A'],
                 clock=number(anchor['end']), demand=initial_demand,
                 dosed=False, deficit=initial_demand, CT=ZERO)
    totals = dict(decay_M=ZERO, demand_M=ZERO, time_A=ZERO, dose_M=ZERO)
    trace = []
    for seq, kind, sid, record in steps:
        if seq <= anchor_seq:
            continue
        if kind == 'dose':
            at = _dose_at(book, seq)
            if at is None:
                at = state['clock']
            wait_loss, wait_gain = age(state, at, rule['waiting'])
            totals['decay_M'] += wait_loss
            totals['time_A'] += wait_gain
            effective = number(record['effective'])
            demand = state['deficit'] if state['dosed'] else state['demand']
            available = effective + state['M']
            consumed = min(available, demand)
            state['M'] = available - consumed
            state['deficit'] = demand - consumed
            state['dosed'] = True
            totals['demand_M'] += consumed
            totals['dose_M'] += effective
            trace.append(dict(kind='dose', id=sid, seq=seq, at=at,
                              batch=record.get('batch'), volume=record.get('volume'),
                              effective=effective, consumed=consumed,
                              deficit=state['deficit'], balance=balance(state)))
            continue

        start = number(record['start'])
        end = number(record['end'])
        if sid == target_id and override is not None:
            start, end = override
        segment = segments[record['segment']]
        # Gap before this interval (including the prefix freed by shortening
        # the dwell start) settles at the frozen waiting rate.
        wait_loss, wait_gain = age(state, start, rule['waiting'])
        totals['decay_M'] += wait_loss
        totals['time_A'] += wait_gain
        initial_concentration = state['M'] / state['V']
        rate = segment['k']
        duration = end - start
        useful = min(duration, initial_concentration / rate) if rate else duration
        ct = ((initial_concentration
               + max(ZERO, initial_concentration - rate * useful)) * useful / 2)
        seg_loss, seg_gain = age(state, end, rate)
        totals['decay_M'] += seg_loss
        totals['time_A'] += seg_gain
        state['CT'] += ct
        trace.append(dict(kind='interval', id=sid, seq=seq, mode=record['mode'],
                          segment=record['segment'], start=start, end=end,
                          wait_loss=wait_loss, wait_gain=wait_gain,
                          CT=ct, loss=seg_loss, gain=seg_gain, total_CT=state['CT'],
                          balance=balance(state)))
    return state, trace, totals


def _superseded(book, dwell_id):
    for cid, record, _ in book.items('correction'):
        if record.get('dwell') == dwell_id:
            return cid
    return None


def correct(book, request):
    from .contact import confirmed, eligibility

    key = ident(request['target'])
    action = ident(request['action'])
    # The dwell practice is named by its contact_interval action id; ``record``
    # is accepted as the explicit "currently adopted record" spelling.
    dwell_id = ident(request.get('dwell') or request.get('record'))
    new_start = number(request['start'])
    new_end = number(request['end'])

    parcel = book.get('water_parcel', key)
    # Corrections only reach parcels still waiting at the outlet, unhanded.
    require(parcel['location'] == 'outlet', 'parcel_not_correctable',
            location=parcel['location'])
    attempt_key = parcel['attempt']
    attempt = book.get('path_attempt', attempt_key)
    book.match(request, attempt)
    require(attempt['state'] == 'complete', 'attempt_not_complete', state=attempt['state'])

    dwell = book.get('contact_interval', dwell_id)
    require(dwell.get('mode') == 'dwell', 'dwell_record_invalid', mode=dwell.get('mode'))
    require(dwell.get('parcel') == key and dwell.get('attempt') == attempt_key,
            'dwell_record_invalid', dwell=dwell_id)
    replaced_by = _superseded(book, dwell_id)
    require(replaced_by is None, 'dwell_record_superseded', corrected_by=replaced_by)

    old_start = number(dwell['start'])
    old_end = number(dwell['end'])
    require(old_start <= new_start < new_end <= old_end,
            'invalid_correction_interval', old_start=old_start, old_end=old_end,
            new_start=new_start, new_end=new_end)
    require(new_start > old_start or new_end < old_end, 'correction_not_shorter')

    rule = book.version('contact', attempt['version'])
    segments = {segment['id']: segment for segment in rule['segments']}
    require(dwell['segment'] in segments, 'wrong_segment', segment=dwell['segment'])

    steps = chain_steps(book, attempt_key)
    dwell_seq = next(seq for seq, kind, sid, _ in steps if kind == 'interval' and sid == dwell_id)
    anchors = [(seq, record) for seq, kind, sid, record in steps
               if kind == 'interval' and record.get('mode') == 'enter'
               and record.get('segment') == dwell['segment'] and seq <= dwell_seq]
    require(anchors, 'unproved_occupancy', segment=dwell['segment'])
    anchor_seq, anchor = max(anchors, key=lambda item: item[0])

    initial_demand = parcel.get('demand', 0)
    # Fidelity baseline: replaying the recorded bounds must reproduce the
    # current persisted balances and CT before any adjustment is appended.
    base_state, base_trace, base_totals = replay_chain(
        book, steps, anchor_seq, anchor, rule, segments,
        target_id=dwell_id, override=None, initial_demand=initial_demand)
    require(base_state['M'] == parcel['M'] and base_state['A'] == parcel['A']
            and base_state['CT'] == attempt['CT'], 'recompute_basis_mismatch',
            replay=dict(M=base_state['M'], A=base_state['A'], CT=base_state['CT']),
            ledger=dict(M=parcel['M'], A=parcel['A'], CT=attempt['CT']))

    new_state, trace, totals = replay_chain(
        book, steps, anchor_seq, anchor, rule, segments,
        target_id=dwell_id, override=(new_start, new_end),
        initial_demand=initial_demand)

    # Balanced adjustment entries that carry the parcel ledger account from
    # the recorded chain to the recomputed corrected truth, by account class.
    adj_decay = base_totals['decay_M'] - totals['decay_M']
    adj_demand = base_totals['demand_M'] - totals['demand_M']
    adj_time = totals['time_A'] - base_totals['time_A']
    if adj_decay:
        book.move('loss:decay', f'parcel:{key}', M=adj_decay)
    if adj_demand:
        book.move('loss:demand', f'parcel:{key}', M=adj_demand)
    if adj_time:
        book.move('external:time', f'parcel:{key}', A=adj_time)

    confirmed(attempt, request['at'])
    attempt['CT'] = new_state['CT']
    attempt.setdefault('corrections', []).append(action)
    updated_parcel = dict(parcel, M=new_state['M'], A=new_state['A'],
                          clock=new_state['clock'], deficit=new_state['deficit'])
    blockers = eligibility(updated_parcel, attempt, rule)
    record = dict(
        parcel=key, attempt=attempt_key, lane=attempt.get('lane'), dwell=dwell_id,
        segment=dwell['segment'], rule_version=attempt['version'], at=request['at'],
        signing='frozen_threshold', threshold=rule['CT'], minimum=rule['minimum'],
        settlement='waiting_rate',
        adopted_record=dict(id=dwell_id, start=old_start, end=old_end,
                            CT=dwell.get('CT'), total_CT=dwell.get('total_CT')),
        correction=dict(start=new_start, end=new_end),
        old=dict(CT=base_state['CT'], M=parcel['M'], A=parcel['A'],
                 balance=balance(parcel)),
        new=dict(CT=new_state['CT'], M=new_state['M'], A=new_state['A'],
                 balance=balance(updated_parcel)),
        adjustments=dict(decay_M=adj_decay, demand_M=adj_demand, time_A=adj_time),
        blockers=blockers, qualified=not blockers,
        trace=trace, baseline_trace=base_trace)
    book.put('correction', action, record, new=True)
    book.put('water_parcel', key, updated_parcel)
    book.put('path_attempt', attempt_key, attempt)
    return dict(record, CT=new_state['CT'], M=new_state['M'], A=new_state['A'],
                V=new_state['V'], CT_before=base_state['CT'],
                blockers=blockers, qualified=not blockers)
