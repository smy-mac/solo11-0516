"""Frozen path attempts and exact, nonoverlapping contact evidence."""
from .inventory import age, balance
from .store import advance_clock, ident, number, require


def get_attempt(book, request):
    key = request['target']
    parcel = book.get('water_parcel', key)
    require(parcel['location'] in {'lane', 'outlet', 'isolated'}, 'wrong_parcel_location')
    attempt = book.get('path_attempt', parcel['attempt'])
    book.match(request, attempt)
    return parcel, attempt, book.version('contact', attempt['version'])


def wait(book, key, parcel, at, rate):
    loss, gain = age(parcel, at, rate)
    book.move(f'parcel:{key}', 'loss:decay', M=loss)
    book.move('external:time', f'parcel:{key}', A=gain)


def occupy(book, request, parcel, lane_key):
    lane = book.get('contact_lane', lane_key)
    version = request.get('path_version', request['version'])
    require(version == lane['version'], 'version_mismatch', current=lane['version'])
    rule = book.version('contact', version)
    require(lane['occupant'] is None, 'lane_occupied', occupant=lane['occupant'])
    require(parcel['V'] <= min(s['volume'] for s in rule['segments']), 'lane_capacity')
    advance_clock(lane, request['at'])
    key = request['target']
    attempt_key = request['action']
    lane['occupant'] = key
    parcel.update(location='lane', lane=lane_key, attempt=attempt_key, qualified=False)
    book.put('contact_lane', lane_key, lane)
    book.put('path_attempt', attempt_key, dict(version=version, parcel=key, lane=lane_key,
             index=0, CT=0, entered=None, state='active', confirmed=request['at']), new=True)
    book.put('water_parcel', key, parcel)
    return dict(attempt=attempt_key, location='lane', lane=lane_key, path_version=version)


def receive(book, request):
    key = request['target']
    parcel = book.get('water_parcel', key)
    require(parcel['location'] in {'filter', 'contact_seed'}, 'wrong_parcel_location')
    rule = book.version('contact', request['version'])
    wait(book, key, parcel, request['at'], rule['waiting'])
    parcel.update(dosed=False, deficit=parcel['demand'])
    return occupy(book, request, parcel, request['lane'])


def active_lane(book, key, attempt):
    lane = book.get('contact_lane', attempt['lane'])
    require(lane['occupant'] == key, 'lane_occupancy')
    return lane


def release(book, attempt, lane):
    lane['occupant'] = None
    book.put('contact_lane', attempt['lane'], lane)


def confirmed(attempt, at):
    require(at >= attempt['confirmed'], 'time_reversal', clock=attempt['confirmed'])
    attempt['confirmed'] = at


def advance(book, request):
    key = request['target']
    parcel, attempt, rule = get_attempt(book, request)
    require(parcel['location'] == 'lane', 'wrong_parcel_location')
    lane = active_lane(book, key, attempt)
    at = request['at']
    confirmed(attempt, at)
    mode = request.get('mode', 'flow')
    if mode == 'bypass':
        wait(book, key, parcel, at, rule['waiting'])
        position = ident(request['position'])
        reason = 'observed_bypass'
        attempt['state'] = 'bypassed'
        parcel.update(location='isolated', observed_position=position, qualified=False)
        advance_clock(lane, at)
        release(book, attempt, lane)
        book.put('contact_interval', request['action'], dict(mode=mode, parcel=key, attempt=parcel['attempt'],
                 position=position, end=at, CT=0), new=True)
        book.put('path_attempt', parcel['attempt'], attempt)
        book.put('water_parcel', key, parcel)
        return dict(status='accepted_unmet', reason=reason, location='isolated', CT=attempt['CT'])
    require((parcel['dosed'] and parcel['deficit'] == 0) or parcel['demand'] == 0,
            'demand_unmet', deficit=parcel['deficit'])
    segment = rule['segments'][attempt['index']]
    require(ident(request['segment']) == segment['id'], 'wrong_segment', expected=segment['id'])
    start = number(request['start'])
    require(max(parcel['clock'], lane['clock']) <= start <= at, 'interval_already_settled')
    first_entry = mode == 'enter'
    if first_entry:
        require(attempt['entered'] is None, 'already_entered')
        end, flow = start, 0
        wait(book, key, parcel, start, rule['waiting'])
        attempt['entered'] = segment['id']
        ct = loss = 0
    else:
        end = number(request['end'])
        require(start < end <= at, 'invalid_interval')
        flow = number(request['flow'])
        duration = end - start
        if mode == 'dwell':
            require(flow == 0, 'invalid_flow')
            require(attempt['entered'] == segment['id'], 'unproved_occupancy')
        else:
            require(mode == 'flow' and flow > 0, 'invalid_flow')
            require(duration * flow == segment['volume'], 'short_or_long_flow')
        wait(book, key, parcel, start, rule['waiting'])
        initial = number(parcel['M']) / parcel['V']
        rate = segment['k']
        useful = min(duration, initial / rate) if rate else duration
        ct = (initial + max(0, initial - rate * useful)) * useful / 2
        loss, gain = age(parcel, end, rate)
        book.move(f'parcel:{key}', 'loss:decay', M=loss)
        book.move('external:time', f'parcel:{key}', A=gain)
        attempt['CT'] += ct
        if mode == 'flow':
            attempt['index'] += 1
            attempt['entered'] = None
            if attempt['index'] == len(rule['segments']):
                attempt['state'] = 'complete'
                parcel['location'] = 'outlet'
    advance_clock(lane, end)
    if parcel['location'] == 'outlet':
        release(book, attempt, lane)
    else:
        book.put('contact_lane', attempt['lane'], lane)
    book.put('water_parcel', key, parcel)
    book.put('path_attempt', parcel['attempt'], attempt)
    record = dict(parcel=key, attempt=parcel['attempt'], mode=mode, segment=segment['id'],
                  start=start, end=end, flow=flow, CT=ct, total_CT=attempt['CT'], loss=loss,
                  location=parcel['location'], **balance(parcel))
    book.put('contact_interval', request['action'], record, new=True)
    return record


def eligibility(parcel, attempt, rule):
    return [reason for condition, reason in (
        (parcel['location'] == 'outlet' and attempt['index'] == len(rule['segments']), 'path_incomplete'),
        (attempt['CT'] >= rule['CT'], 'ct_shortfall'),
        (parcel['deficit'] == 0, 'demand_unmet'),
        (parcel['M'] >= parcel['V'] * rule['minimum'], 'low_outlet_residual'),
    ) if not condition]


def assess(book, request):
    key = request['target']
    parcel, attempt, rule = get_attempt(book, request)
    at = request['at']
    confirmed(attempt, at)
    if parcel['location'] != 'lane':
        wait(book, key, parcel, at, rule['waiting'])
    blockers = eligibility(parcel, attempt, rule)
    parcel['qualified'] = not blockers
    parcel['assessment'] = request['action']
    book.put('water_parcel', key, parcel)
    book.put('path_attempt', parcel['attempt'], attempt)
    record = dict(parcel=key, attempt=parcel['attempt'], qualified=not blockers, CT=attempt['CT'],
                  blockers=blockers, signing='frozen_threshold', threshold=rule['CT'],
                  rule_version=attempt['version'], **balance(parcel))
    book.put('assessment', request['action'], record, new=True)
    return dict(record, status='accepted_unmet' if blockers else 'success',
                reason=blockers[0] if blockers else 'ok')


def handoff(book, key, at, destination):
    parcel = book.get('water_parcel', key)
    if parcel['location'] == 'reservoir_seed':
        wait(book, key, parcel, at, parcel['waiting'])
        require(parcel['M'] >= parcel['V'] * parcel['minimum'], 'low_outlet_residual')
        evidence = dict(certificate=parcel['certificate'], source=parcel['source'], minimum=parcel['minimum'])
    else:
        require(parcel['location'] == 'outlet' and parcel['qualified'], 'contact_not_qualified')
        attempt = book.get('path_attempt', parcel['attempt'])
        confirmed(attempt, at)
        rule = book.version('contact', attempt['version'])
        wait(book, key, parcel, at, rule['waiting'])
        blockers = eligibility(parcel, attempt, rule)
        require(not blockers, blockers[0] if blockers else 'ok', blockers=blockers)
        attempt['state'] = 'admitted'
        book.put('path_attempt', parcel['attempt'], attempt)
        corrections = [cid for cid, record, _ in book.items('correction')
                       if record.get('parcel') == key and record.get('attempt') == parcel['attempt']]
        evidence = dict(attempt=parcel['attempt'], assessment=parcel['assessment'], CT=attempt['CT'],
                        version=attempt['version'], minimum=rule['minimum'],
                        signing='frozen_threshold', corrections=corrections,
                        recomputation=corrections[-1] if corrections else None)
    book.put('water_parcel', key, dict(parcel, location='admitted', destination=destination, V=0, M=0, A=0))
    return parcel, evidence


def reroute(book, request):
    key = request['target']
    parcel, attempt, rule = get_attempt(book, request)
    at = request['at']
    confirmed(attempt, at)
    wait(book, key, parcel, at, rule['waiting'])
    if parcel['location'] == 'lane':
        lane = active_lane(book, key, attempt)
        advance_clock(lane, at)
        release(book, attempt, lane)
    attempt['state'] = 'rerouted'
    book.put('path_attempt', parcel['attempt'], attempt)
    return occupy(book, request, parcel, request['lane'])


def discharge(book, request):
    key = request['target']
    parcel, attempt, rule = get_attempt(book, request)
    at = request['at']
    receiving = ident(request['destination'])
    confirmed(attempt, at)
    wait(book, key, parcel, at, rule['waiting'])
    if parcel['location'] == 'lane':
        lane = active_lane(book, key, attempt)
        advance_clock(lane, at)
        release(book, attempt, lane)
    attempt['state'] = 'discharged'
    moved = balance(parcel)
    book.move(f'parcel:{key}', f'discard:{receiving}', **moved)
    book.put('path_attempt', parcel['attempt'], attempt)
    book.put('water_parcel', key, dict(parcel, location='discharged', V=0, M=0, A=0, qualified=False))
    return dict(moved=moved, destination=receiving)


# Public correction entry (engine lives in water.correction; its contact
# imports are lazy so there is no import cycle).
from .correction import correct  # noqa: E402
