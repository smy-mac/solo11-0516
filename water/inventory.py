"""Independent fully mixed cells and atomic volume/mass/age transfers."""
from . import ports
from .store import advance_clock, ident, number, require


def inventory(book, key):
    return book.get('water_inventory', key)


def age(body, at, rate):
    elapsed = advance_clock(body, at)
    loss = min(body['M'], rate * body['V'] * elapsed)
    gain = body['V'] * elapsed
    body['M'] -= loss
    body['A'] += gain
    return loss, gain


def account(book, key, at, *, project=False):
    cell = book.get('reservoir_cell', key)
    body = inventory(book, key)
    rule = book.version('reservoir', cell['version'])
    loss, gain = age(body, at, rule['k'])
    if not project:
        book.move(f'cell:{key}', 'loss:decay', M=loss)
        book.move('external:time', f'cell:{key}', A=gain)
    return cell, body, rule


def ratios(body):
    return {name: number(body[field]) / body['V'] if body['V'] else None
            for name, field in [('residual', 'M'), ('mean_age', 'A')]}


def failures(body, rule):
    if not body['V']:
        return ['empty_cell']
    values = ratios(body)
    reasons = []
    if values['residual'] < rule['minimum']:
        reasons.append('low_residual')
    if values['mean_age'] > rule['maximum_age']:
        reasons.append('high_age')
    return reasons


def quality(body, rule):
    reasons = failures(body, rule)
    require(not reasons, reasons[0] if reasons else 'ok', blockers=reasons)


def balance(body):
    return {field: body[field] for field in 'VMA'}


def take(body, volume):
    require(volume <= body['V'], 'insufficient_water', upper_volume=body['V'])
    ratio = number(volume) / body['V']
    moved = dict(V=volume, M=body['M'] * ratio, A=body['A'] * ratio)
    for key in moved:
        body[key] -= moved[key]
    return moved


def add(cell, body, moved):
    require(body['V'] + moved['V'] <= cell['capacity'], 'cell_capacity',
            upper_volume=cell['capacity'] - body['V'])
    for key in moved:
        body[key] += moved[key]


def withdraw(book, key, port, purpose, volume, at, destination, *, request=None, start=None):
    cell, body, rule = account(book, key, at)
    if request is not None:
        book.match(request, cell)
    connection = ports.connection(book, port, source=key, uses={purpose}, at=at, start=start)
    require(not cell['isolated'], 'cell_isolated')
    quality(body, rule)
    before = balance(body)
    moved = take(body, volume)
    book.put('water_inventory', key, body)
    book.move(f'cell:{key}', destination, **moved)
    return dict(port=port, port_version=connection['version'], cell=key, moved=moved,
                before=before, after=balance(body), actual_volume=volume)


def draw(book, request):
    volume = number(request['volume'], integer=True, positive=True)
    record = withdraw(book, request['target'], request['port'], 'tap', volume,
                      request['at'], f"supply:{request['action']}", request=request)
    book.put('draw_event', request['action'], record, new=True)
    return record


def admit_one(book, *, cell_key, port_key, parcel_key, at, record_key):
    """Authoritative single-parcel intake adjudication shared by ``reservoir admit``
    and handover rounds: cell clock/decay, port direction/open/clock, the contact
    handover re-check with waiting decay, and shared cell capacity."""
    from .contact import handoff
    cell, body, _ = account(book, cell_key, at)
    connection = ports.connection(book, port_key, target=cell_key,
                                  uses={'recovery'} if cell['isolated'] else {'inlet', 'recovery'}, at=at)
    source, evidence = handoff(book, parcel_key, at, cell_key)
    moved = balance(source)
    add(cell, body, moved)
    book.put('water_inventory', cell_key, body)
    book.move(f'parcel:{parcel_key}', f'cell:{cell_key}', **moved)
    record = dict(parcel=parcel_key, cell=cell_key, moved=moved, port=port_key,
                  port_version=connection['version'], evidence=evidence, after=balance(body))
    book.put('admission', record_key, record, new=True)
    return record


def admit(book, request):
    key = request['target']
    parcel = ident(request['parcel'])
    # Fixed policy: an open handover sheet exclusively owns its pending parcels.
    from .handover import guard_legacy_admit
    guard_legacy_admit(book, parcel)
    cell = book.get('reservoir_cell', key)
    book.match(request, cell)
    return admit_one(book, cell_key=key, port_key=request['port'], parcel_key=parcel,
                     at=request['at'], record_key=request['action'])


def transfer(book, request):
    key, destination = request['target'], ident(request['destination'])
    require(key != destination, 'wrong_direction')
    volume = number(request['volume'], integer=True, positive=True)
    src, a, rule = account(book, key, request['at'])
    dst, b, _ = account(book, destination, request['at'])
    book.match(request, src)
    require(not src['isolated'], 'cell_isolated')
    quality(a, rule)
    connection = ports.connection(book, request['port'], source=key, target=destination,
                                  uses={'recovery_transfer'} if dst['isolated'] else {'transfer', 'recovery_transfer'}, at=request['at'])
    before = balance(a)
    moved = take(a, volume)
    add(dst, b, moved)
    book.put('water_inventory', key, a)
    book.put('water_inventory', destination, b)
    book.move(f'cell:{key}', f'cell:{destination}', **moved)
    record = dict(source=key, destination=destination, debit=moved, credit=moved,
                  port=request['port'], port_version=connection['version'], before=before,
                  after=balance(a), destination_after=balance(b))
    book.put('mix_transfer', request['action'], record, new=True)
    return record


def valve_state(book, request, isolated):
    key = request['target']
    cell, body, rule = account(book, key, request['at'])
    book.match(request, cell)
    require(cell['isolated'] != isolated, 'wrong_cell_state')
    if isolated:
        ports.close_outlets(book, key, request['at'])
    else:
        quality(body, rule)
        keys = request['ports']
        require(isinstance(keys, list) and keys, 'invalid_ports')
        for port_key in keys:
            port = book.get('port', port_key)
            require(port['source'] == key and port['use'] in ports.OUTLETS | {'recovery_transfer'}, 'wrong_direction')
            advance_clock(port, request['at'])
            port['open'] = True
            book.put('port', port_key, port)
    cell['isolated'] = isolated
    book.put('reservoir_cell', key, cell)
    book.put('water_inventory', key, body)
    return dict(isolated=isolated, **ratios(body))


def isolate(book, request):
    return valve_state(book, request, True)


def reopen(book, request):
    return valve_state(book, request, False)


def switch(book, request):
    key = request['target']
    cell, body, _ = account(book, key, request['at'])
    book.match(request, cell)
    version = ident(request['new_version'])
    book.version('reservoir', version)
    cell['version'] = version
    book.put('reservoir_cell', key, cell)
    book.put('water_inventory', key, body)
    return dict(new_version=version, balance=balance(body))


def set_port(book, request):
    key = request['target']
    port = book.get('port', key)
    book.match(request, port)
    advance_clock(port, request['at'])
    configuration = book.version(f'port:{key}', request.get('new_version', port['version']))
    desired = request['open']
    require(type(desired) is bool, 'invalid_valve')
    if configuration['source'] is not None and desired:
        source = book.get('reservoir_cell', configuration['source'])
        require(not source['isolated'], 'cell_isolated')
    port.update(configuration, open=desired, version=request.get('new_version', port['version']))
    book.put('port', key, port)
    return dict(port=port)
