"""Real wash segments, waste capacity, disposal and restart obligations."""
from . import calibration
from .filtration import head, interval
from .inventory import balance, inventory, take, withdraw
from .store import advance_clock, ident, number, require


def obligations(book, cell):
    if cell['cycle'] is None or cell['state'] != 'recovering':
        return dict(earliest_recover=None)
    cycle = book.get('wash_cycle', cell['cycle'])
    rule = book.version('wash', cycle['version'])
    ready = cell['S'] <= rule['Srestore'] and cell['continuous'] >= rule['continuous']
    return dict(earliest_recover=cell['settle_from'] + rule['settle'] if ready else None,
                excess_solids=max(0, cell['S'] - rule['Srestore']),
                missing_minutes=max(0, rule['continuous'] - cell['continuous']))


def backwash(book, request):
    key = request['target']
    cell = book.get('filter_cell', key)
    cycle_key = ident(request['cycle'])
    require(cell['state'] in {'wash_due', 'recovering', 'ready'}, 'filter_unavailable')
    require(cell['state'] != 'recovering' or cell['cycle'] == cycle_key, 'wrong_wash_cycle')
    new = cell['state'] != 'recovering'
    cycle = (dict(version=request['version'], filter=key, status='active') if new
             else book.get('wash_cycle', cycle_key))
    book.match(request, cycle)
    rule = book.version('wash', cycle['version'])
    curve = book.version('filter', cell['version'])
    start, end = interval(request, cell['clock'])
    volume = number(request['volume'], integer=True, positive=True)
    basin_key = ident(request['basin'])
    basin = book.get('washwater_basin', basin_key)
    spare = basin['capacity'] - basin['V']
    external = 'source' in request
    require(external != ('cell' in request or 'port' in request), 'invalid_wash_source')
    source_key = ident(request['source'] if external else request['cell'])
    source = book.get('wash_source', source_key) if external else inventory(book, source_key)
    limit = min(source['V'], spare)
    require(volume <= limit, 'waste_capacity' if spare < volume else 'insufficient_water',
            upper_volume=limit, waste_free=spare, source_short=max(0, volume - source['V']))
    require(start >= max(source['clock'], basin['clock']), 'interval_already_settled')
    at = request['at']
    advance_clock(basin, at)
    waste = f'waste:{basin_key}'
    if external:
        advance_clock(source, at)
        moved = take(source, volume)
        book.put('wash_source', source_key, source)
        book.move(f'wash_source:{source_key}', waste, V=volume, M=moved['M'])
        withdrawal = dict(moved=moved, after=balance(source))
    else:
        withdrawal = withdraw(book, source_key, request['port'], 'wash', volume, at, waste, start=start)
        moved = withdrawal['moved']
        book.move(waste, 'loss:wash_age', A=moved['A'])
    book.checkpoint('after_wash_withdrawal')
    minutes = end - start
    intensity = number(volume) / minutes / rule['area']
    effective = intensity >= rule['Imin']
    removed = min(cell['S'], rule['b'] * minutes) if effective else 0
    prior = cell['continuous'] if not new and cell['settle_from'] == start else 0
    cell.update(S=cell['S'] - removed, continuous=prior + minutes if effective else 0,
                settle_from=end, cycle=cycle_key, state='recovering')
    cell['H'] = head(cell, curve)
    advance_clock(cell, at)
    basin['V'] += volume
    basin['M'] += moved['M']
    basin['S'] += removed
    book.move(f'filter:{key}', waste, S=removed)
    book.put('washwater_basin', basin_key, basin)
    book.put('wash_cycle', cycle_key, cycle, new=new)
    book.put('filter_cell', key, cell)
    record = dict(filter=key, cycle=cycle_key, version=cycle['version'], source=source_key,
                  basin=basin_key, volume=volume, actual_volume=volume, intensity=intensity,
                  start=start, end=end, removed=removed, S=cell['S'], H=cell['H'],
                  continuous=cell['continuous'], waste_free=spare-volume,
                  source_short=0, withdrawal=withdrawal, observation=request.get('observation'))
    book.put('wash_event', request['action'], record, new=True)
    return dict(record, **obligations(book, cell), status='success' if effective else 'accepted_unmet',
                reason='ok' if effective else 'weak_wash')


def dispose(book, request):
    key = request['target']
    basin = book.get('washwater_basin', key)
    book.match(request, basin)
    volume = number(request['volume'], integer=True, positive=True)
    advance_clock(basin, request['at'])
    require(volume <= basin['V'], 'insufficient_waste', upper_volume=basin['V'])
    ratio = number(volume) / basin['V']
    moved = dict(V=volume, M=basin['M'] * ratio, S=basin['S'] * ratio)
    for field in moved:
        basin[field] -= moved[field]
    book.put('washwater_basin', key, basin)
    book.move(f'waste:{key}', f"disposal:{request['action']}", **moved)
    book.put('disposal', request['action'], dict(basin=key, moved=moved), new=True)
    return dict(moved=moved, waste_free=basin['capacity'] - basin['V'])


def recover(book, request):
    key = request['target']
    cell = book.get('filter_cell', key)
    require(cell['state'] == 'recovering', 'wrong_filter_state')
    cycle = book.get('wash_cycle', cell['cycle'])
    book.match(request, cycle)
    require(request['cycle'] == cell['cycle'], 'wrong_wash_cycle')
    duties = obligations(book, cell)
    earliest = duties['earliest_recover']
    require(earliest is not None, 'wash_incomplete', **duties)
    require(request['at'] >= earliest, 'settling', **duties)
    curve = book.version('filter', cell['version'])
    cal = calibration.active(book, key)
    if cal is None:
        require(cell['H'] < curve['Hmax'], 'filter_unavailable')
        evidence = None
    else:
        action_id, last_event, _ = calibration.last_wash(book, key, cell['cycle'])
        rule = book.version('wash', cycle['version'])
        deadline = last_event['end'] + rule['settle']
        reading = next((item for item in cal['readings']
                        if item['ref'] == action_id and item['minute'] >= deadline), None)
        require(reading is not None, 'missing_calibration_reading', ref=action_id,
                settle_from=last_event['end'], settle_deadline=deadline, **duties)
        bound = calibration.head_upper(cal, cell['S'])
        require(bound < curve['Hmax'], 'filter_unavailable',
                evidence=calibration.summary(cal), head_upper=bound)
        evidence = dict(reading=reading, head_upper=bound, **calibration.summary(cal))
    advance_clock(cell, request['at'])
    cell['state'] = 'ready'
    cycle.update(status='recovered', recovered_at=request['at'])
    book.put('filter_cell', key, cell)
    book.put('wash_cycle', cell['cycle'], cycle)
    return dict(state='ready', cycle=cell['cycle'], evidence=evidence, **duties)
