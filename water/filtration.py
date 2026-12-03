"""Filter curves, deposition and independently identifiable production."""
from .store import advance_clock, ident, number, require


def head(cell, curve):
    return curve['H0'] + curve['a'] * cell['S']


def remaining(cell, curve, concentration):
    if cell['state'] != 'ready' or head(cell, curve) >= curve['Hmax']:
        return 0
    if not concentration:
        return None
    return int((curve['Hmax'] - head(cell, curve)) / (curve['a'] * concentration))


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
    start, end = interval(request, cell['clock'])
    volume = number(request['volume'], integer=True, positive=True)
    flow = number(request['flow'], positive=True)
    concentration = number(request['concentration'])
    require(volume == flow * (end - start), 'volume_mismatch')
    limit = remaining(cell, curve, concentration)
    require(cell['state'] == 'ready' and head(cell, curve) < curve['Hmax'],
            'filter_unavailable', upper_volume=0)
    deposit = volume * concentration
    require(head(cell, curve) + curve['a'] * deposit <= curve['Hmax'],
            'head_limit', upper_volume=limit)
    advance_clock(cell, request['at'])
    cell['S'] += deposit
    cell['H'] = head(cell, curve)
    if cell['H'] == curve['Hmax']:
        cell['state'] = 'wash_due'
    parcel = ident(request['parcel'])
    book.origin(parcel, 'filter_run', volume)
    book.put('water_parcel', parcel, dict(V=volume, M=0, A=0, clock=end, birth=end,
             demand=curve['demand'] * volume, location='filter', source=key, version=cell['version']), new=True)
    book.put('filter_cell', key, cell)
    record = dict(version=cell['version'], parcel=parcel, filter=key, start=start, end=end,
                  volume=volume, flow=flow, concentration=concentration, deposited=deposit, H=cell['H'])
    book.put('filter_run', request['action'], record, new=True)
    book.move('external:raw', f'parcel:{parcel}', V=volume)
    book.move('external:raw', f'filter:{key}', S=deposit)
    return dict(record, state=cell['state'])
