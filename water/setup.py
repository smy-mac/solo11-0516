"""Registration and validation of immutable rules and opening evidence."""
from .filtration import head
from .store import ident, number, require

RULES = {
    'filter': ('H0 a Hmax demand', 'a'),
    'wash': ('Srestore area Imin b continuous settle', 'area Imin continuous'),
    'contact': ('waiting CT minimum', ''),
    'reservoir': ('k minimum maximum_age', ''),
}


def fields(data, names, *, integer='', positive=''):
    return {key: number(data[key], integer=key in integer.split(), positive=key in positive.split())
            for key in names.split()}


def rule(book, kind, request):
    names, positives = RULES[kind]
    data = request['data']
    values = fields(data, names, positive=positives, integer='continuous settle' if kind == 'wash' else '')
    if kind == 'filter':
        require(values['Hmax'] > values['H0'], 'invalid_curve')
    if kind == 'contact':
        segments = data['segments']
        require(isinstance(segments, list) and segments, 'invalid_segments')
        values['segments'] = [dict(id=ident(s['id']), **fields(s, 'volume k', integer='volume', positive='volume'))
                              for s in segments]
        require(len({s['id'] for s in values['segments']}) == len(segments), 'duplicate_segment')
    require(request['target'] == request['version'], 'version_mismatch')
    book.put('version', f"{kind}:{request['version']}", values, new=True)


def seed(book, request, kind):
    data = request['data']
    key, at = request['target'], request['at']
    source = ident(data['source'])
    certificate = ident(data['certificate'])
    values = fields(data, 'V M', integer='V M', positive='V')
    if kind == 'wash_source':
        account = dict(values, A=0, source=source, certificate=certificate, clock=at,
                       version=request['version'])
    else:
        require(not any(parcel_id == source for parcel_id, _, _ in book.items('water_parcel')),
                'duplicate_source')
        if 'birth' in data:
            birth = number(data['birth'], integer=True)
            require(birth <= at and 'A' not in data, 'invalid_birth')
            values['A'] = values['V'] * (at - birth)
        else:
            birth = None
            values['A'] = number(data['A'], integer=True)
        account = dict(values, source=source, certificate=certificate, clock=at, birth=birth,
                       location=kind, version=request['version'])
        if kind == 'contact_seed':
            account['demand'] = number(data['demand'], integer=True)
        else:
            account.update(fields(data, 'waiting minimum'))
            require(account['M'] >= account['V'] * account['minimum'], 'low_outlet_residual')
    book.origin(source, kind, values)
    if kind != 'wash_source' and key != source:
        book.origin(key, 'parcel_identity', values['V'])
    book.put('wash_source' if kind == 'wash_source' else 'water_parcel', key, account, new=True)
    book.move(f'external:{source}', f'{"wash_source" if kind == "wash_source" else "parcel"}:{key}', **values)


def port(book, request, new):
    data = request['data']
    key, version = request['target'], request['version']
    use = data['use']
    require(use in ('tap', 'wash', 'transfer', 'recovery_transfer', 'inlet', 'recovery'), 'invalid_port_use')
    source, target = data.get('source'), data.get('destination')
    if use in ('inlet', 'recovery'):
        require(source is None and target is not None, 'wrong_direction')
    elif use in ('transfer', 'recovery_transfer'):
        require(source is not None and target is not None and source != target, 'wrong_direction')
    else:
        require(source is not None and target is None, 'wrong_direction')
    for endpoint in (source, target):
        if endpoint is not None:
            book.get('reservoir_cell', endpoint)
    config = dict(source=source, target=target, use=use)
    book.put('version', f'port:{key}:{version}', config, new=True)
    if new:
        opened = data['open']
        require(type(opened) is bool, 'invalid_valve')
        if opened and source is not None:
            require(not book.get('reservoir_cell', source)['isolated'], 'cell_isolated')
        book.put('port', key, dict(config, version=version, open=opened, clock=request['at']), new=True)
    else:
        book.get('port', key)


def setup(book, request, group):
    kind, data = request['kind'], request['data']
    key, version, at = request['target'], request['version'], request['at']
    require(isinstance(data, dict), 'invalid_payload')
    allowed = {'filter': ('filter', 'wash', 'filter_cell', 'washwater_basin', 'wash_source'),
               'contact': ('contact', 'contact_lane', 'chemical_batch', 'contact_seed'),
               'reservoir': ('reservoir', 'reservoir_cell', 'port', 'port_version', 'reservoir_seed')}
    require(kind in allowed[group], 'invalid_setup_kind')
    if kind in RULES:
        rule(book, kind, request)
    elif kind in ('wash_source', 'contact_seed', 'reservoir_seed'):
        seed(book, request, kind)
    elif kind in ('port', 'port_version'):
        port(book, request, kind == 'port')
    elif kind == 'filter_cell':
        curve = book.version('filter', version)
        solids = number(data.get('S', 0), integer=True)
        cell = dict(version=version, clock=at, S=solids, cycle=None, continuous=0, settle_from=None)
        cell['H'] = head(cell, curve)
        cell['state'] = 'ready' if cell['H'] < curve['Hmax'] else 'wash_due'
        book.put(kind, key, cell, new=True)
        book.move('external:opening', f'filter:{key}', S=solids)
    elif kind == 'washwater_basin':
        capacity = number(data['capacity'], integer=True, positive=True)
        book.put(kind, key, dict(capacity=capacity, V=0, M=0, S=0, version=version, clock=at), new=True)
    elif kind == 'contact_lane':
        book.version('contact', version)
        book.put(kind, key, dict(version=version, occupant=None, clock=at), new=True)
    elif kind == 'chemical_batch':
        batch = fields(data, 'stock concentration expires', integer='stock expires', positive='concentration')
        require(batch['expires'] > at, 'batch_expired')
        book.put(kind, key, dict(batch, version=version, clock=at), new=True)
        book.move('external:opening', f'chemical:{key}', chemical=batch['stock'],
                  M=batch['stock'] * batch['concentration'])
    elif kind == 'reservoir_cell':
        book.version('reservoir', version)
        capacity = number(data['capacity'], integer=True, positive=True)
        book.put(kind, key, dict(capacity=capacity, version=version, isolated=False), new=True)
        book.put('water_inventory', key, dict(V=0, M=0, A=0, clock=at), new=True)
    return dict(kind=kind)


def lane_switch(book, request):
    key = request['target']
    lane = book.get('contact_lane', key)
    book.match(request, lane)
    version = ident(request['new_version'])
    book.version('contact', version)
    require(lane['occupant'] is None, 'lane_occupied')
    from .store import advance_clock
    advance_clock(lane, request['at'])
    lane['version'] = version
    book.put('contact_lane', key, lane)
    return dict(new_version=version)
