"""Filter curves, deposition and independently identifiable production."""
from . import calibration
from .store import advance_clock, ident, number, require


def head(cell, curve):
    return curve['H0'] + curve['a'] * cell['S']


def remaining(cell, curve, concentration, cal=None):
    if cell['state'] != 'ready':
        return 0
    if cal is None:
        if head(cell, curve) >= curve['Hmax'] or not concentration:
            return 0 if head(cell, curve) >= curve['Hmax'] else None
        return int((curve['Hmax'] - head(cell, curve)) / (curve['a'] * concentration))
    if not concentration:
        return None
    limit = calibration.max_volume(cal, cell['S'], number(concentration), curve['Hmax'])
    return int(max(0, limit))


def interval(request, clock):
    start = number(request['start'], integer=True)
    end = number(request['end'], integer=True)
    require(clock <= start < end <= request['at'], 'invalid_interval', clock=clock)
    return start, end


def run(book, request):
    key = request['target']
    cell = book.get('filter_cell', key)
    book.match(request, cell)
    curve = book.version('filter', cell['version'])
    cal = calibration.active(book, key)
    start, end = interval(request, cell['clock'])
    volume = number(request['volume'], integer=True, positive=True)
    flow = number(request['flow'], positive=True)
    concentration = number(request['concentration'])
    require(volume == flow * (end - start), 'volume_mismatch')
    limit = remaining(cell, curve, concentration, cal)
    if cal is None:
        available = cell['state'] == 'ready' and head(cell, curve) < curve['Hmax']
        require(available, 'filter_unavailable', upper_volume=0)
        deposit = volume * concentration
        within = head(cell, curve) + curve['a'] * deposit <= curve['Hmax']
        require(within, 'head_limit', upper_volume=limit)
        evidence = None
    else:
        require(cell['state'] == 'ready', 'filter_unavailable', upper_volume=0)
        deposit = volume * concentration
        bound = calibration.head_upper(cal, cell['S'] + deposit)
        require(bound <= curve['Hmax'], 'head_limit', upper_volume=limit,
                evidence=calibration.summary(cal), head_upper=bound)
        evidence = calibration.summary(cal)
    advance_clock(cell, request['at'])
    cell['S'] += deposit
    cell['H'] = head(cell, curve)
    if cal is None and cell['H'] == curve['Hmax']:
        cell['state'] = 'wash_due'
    if cal is not None and calibration.head_upper(cal, cell['S']) == curve['Hmax']:
        cell['state'] = 'wash_due'
    parcel = ident(request['parcel'])
    book.origin(parcel, 'filter_run', volume)
    book.put('water_parcel', parcel, dict(V=volume, M=0, A=0, clock=end, birth=end,
             demand=curve['demand'] * volume, location='filter', source=key, version=cell['version']), new=True)
    book.put('filter_cell', key, cell)
    record = dict(version=cell['version'], parcel=parcel, filter=key, start=start, end=end,
                  volume=volume, flow=flow, concentration=concentration, deposited=deposit,
                  S=cell['S'], H=cell['H'])
    book.put('filter_run', request['action'], record, new=True)
    book.move('external:raw', f'parcel:{parcel}', V=volume)
    book.move('external:raw', f'filter:{key}', S=deposit)
    return dict(record, state=cell['state'], evidence=evidence)
