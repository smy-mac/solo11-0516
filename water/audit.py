"""Read-only account reconciliation, receipt history and time projections."""
from collections import defaultdict

from .backwash import obligations
from .filtration import remaining
from .inventory import account, age, failures, ratios
from .store import KINDS, load, number, require


def history(book, *, identity=None, start=None, end=None):
    rows = []
    for seq, payload in book.db.execute('SELECT seq,receipt FROM event ORDER BY seq'):
        receipt = load(payload)
        if start is not None and receipt['at'] < start or end is not None and receipt['at'] > end:
            continue
        aliases = [row[0] for row in book.db.execute('SELECT id FROM command WHERE seq=? ORDER BY id', (seq,))]
        if identity is None or identity in [receipt['target'], receipt['action'], *aliases]:
            rows.append(dict(receipt, commands=aliases))
    return rows


def audit(book):
    accounts = defaultdict(lambda: defaultdict(int))
    journal = defaultdict(lambda: defaultdict(int))
    for seq, account_id, unit, amount in book.db.execute('SELECT * FROM ledger ORDER BY seq,rowid'):
        value = load(amount)
        accounts[account_id][unit] += value
        journal[seq][unit] += value
    errors = [dict(seq=seq, unit=unit, imbalance=value) for seq, units in journal.items()
              for unit, value in units.items() if value]
    for kind, prefix, units in [('filter_cell', 'filter', 'S'), ('wash_source', 'wash_source', 'VM'),
                                ('washwater_basin', 'waste', 'VMS'), ('water_parcel', 'parcel', 'VMA'),
                                ('water_inventory', 'cell', 'VMA'), ('chemical_batch', 'chemical', '')]:
        for key, obj, _ in book.items(kind):
            expected = ({unit: obj[unit] for unit in units} if units else
                        dict(chemical=obj['stock'], M=obj['stock'] * obj['concentration']))
            account_id = f'{prefix}:{key}'
            for unit, actual in expected.items():
                if accounts[account_id][unit] != actual or actual < 0:
                    errors.append(dict(account=account_id, unit=unit, actual=actual,
                                       ledger=accounts[account_id][unit]))
            if kind == 'water_parcel':
                lanes = [lane for lane, state, _ in book.items('contact_lane') if state['occupant'] == key]
                if lanes != ([obj['lane']] if obj['location'] == 'lane' else []):
                    errors.append(dict(parcel=key, occupied_lanes=lanes, location=obj['location']))
                admissions = [record for _, record, _ in book.items('admission') if record['parcel'] == key]
                if len(admissions) != int(obj['location'] == 'admitted'):
                    errors.append(dict(parcel=key, admissions=len(admissions)))
    pending_attachments = defaultdict(list)
    for order_id, order, _ in book.items('handover_order'):
        if order.get('status') == 'open':
            for item in order.get('items', []):
                if item['state'] == 'pending':
                    pending_attachments[item['parcel']].append(order_id)
                elif item['state'] == 'admitted':
                    row = book.db.execute('SELECT data FROM admission WHERE id=?',
                                          (item.get('admission'),)).fetchone()
                    if row is None:
                        errors.append(dict(handover_order=order_id, parcel=item['parcel'],
                                           problem='missing_admission', admission=item.get('admission')))
                    else:
                        record = load(row[0])
                        if record.get('parcel') != item['parcel'] or record.get('cell') != item.get('cell'):
                            errors.append(dict(handover_order=order_id, parcel=item['parcel'],
                                               problem='admission_mismatch'))
                    parcel_row = book.db.execute('SELECT data FROM water_parcel WHERE id=?',
                                                 (item['parcel'],)).fetchone()
                    if parcel_row is None or load(parcel_row[0]).get('location') != 'admitted':
                        errors.append(dict(handover_order=order_id, parcel=item['parcel'],
                                           problem='parcel_not_admitted'))
    for parcel, order_ids in pending_attachments.items():
        if len(order_ids) > 1:
            errors.append(dict(parcel=parcel, orders=order_ids, problem='double_handover_attachment'))
    for key, transfer, seq in book.items('mix_transfer'):
        for unit, value in transfer['debit'].items():
            entries = [(account, load(amount)) for account, amount in book.db.execute(
                'SELECT account,amount FROM ledger WHERE seq=? AND unit=? ORDER BY rowid', (seq, unit))]
            if (value != transfer['credit'][unit] or value and
                    entries[-2:] != [(f"cell:{transfer['source']}", -value),
                                     (f"cell:{transfer['destination']}", value)]):
                errors.append(dict(transfer=key, unit=unit))
    return dict(ok=not errors, discrepancies=errors, accounts=dict(accounts),
                origins=[dict(id=key, seq=seq, kind=kind, quantity=load(qty))
                         for key, seq, kind, qty in book.db.execute('SELECT * FROM source ORDER BY seq,id')],
                receipts=history(book))


def show(book, *, kind=None, identity=None, at=None, start=None, end=None, concentration=None):
    require(kind is None or kind in KINDS, 'invalid_entity_kind')
    objects = []
    all_cells = book.items('reservoir_cell')
    for table in [kind] if kind else KINDS:
        for key, state, seq in book.items(table):
            if identity is not None and identity != key:
                continue
            row = dict(kind=table, id=key, seq=seq, state=state)
            if table == 'filter_cell':
                row.update(obligations(book, state))
                if concentration is not None:
                    row['upper_volume'] = remaining(state, book.version('filter', state['version']), concentration)
            if table == 'washwater_basin':
                row['waste_free'] = state['capacity'] - state['V']
            if table == 'reservoir_cell':
                query_at = at if at is not None else book.get('water_inventory', key)['clock']
                _, body, rule = account(book, key, query_at, project=True)
                row.update(inventory=body, projected=at is not None, **ratios(body),
                           blockers=failures(body, rule), free_capacity=state['capacity'] - body['V'])
            if table == 'water_parcel':
                if state.get('attempt'):
                    attempt = book.get('path_attempt', state['attempt'])
                    row.update(attempt=attempt, version=attempt['version'])
                    if at is not None and state['location'] in ('lane', 'outlet', 'isolated'):
                        age(state, at, book.version('contact', attempt['version'])['waiting'])
                        row['projected'] = True
                elif at is not None and state['location'] == 'reservoir_seed':
                    age(state, at, state['waiting'])
                    row['projected'] = True
                row.update(ratios(state))
            if table == 'port':
                supply = []
                for cell_key, cell, _ in all_cells:
                    query_at = at if at is not None else book.get('water_inventory', cell_key)['clock']
                    _, body, rule = account(book, cell_key, query_at, project=True)
                    blockers = failures(body, rule)
                    if state['source'] != cell_key or state['use'] not in ('tap', 'wash'):
                        blockers += ['unreachable']
                    if cell['isolated']:
                        blockers += ['cell_isolated']
                    if not state['open']:
                        blockers += ['port_closed']
                    supply.append(dict(cell=cell_key, available=0 if blockers else body['V'],
                                       blocked=body['V'] if blockers else 0, blockers=blockers,
                                       free_capacity=cell['capacity'] - body['V'], **ratios(body)))
                row.update(supply=supply, projected=at is not None)
            objects.append(row)
    return dict(objects=objects, receipts=history(book, identity=identity, start=start, end=end))
