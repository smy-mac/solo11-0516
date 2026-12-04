"""Named chemical batch recalls, supply interlocks and witnessed waste transfer."""
from .inventory import account, balance
from .store import advance_clock, ident, number, require

LOCKED = 'recall_locked'


def recalled(book, batch_key):
    return book.get('chemical_batch', batch_key).get('recalled', False)


def tainted(book, key):
    return book.get('reservoir_cell', key).get('tainted', 0) or 0


def guard_normal_supply(book, key):
    require(not tainted(book, key), LOCKED, cell=key, tainted=tainted(book, key))


def guard_recalled_batch(book, batch_key):
    require(not recalled(book, batch_key), 'batch_recalled', batch=batch_key)


def guard_parcel(book, parcel_key):
    parcel = book.get('water_parcel', parcel_key)
    require(not parcel.get('tainted'), 'parcel_recalled', parcel=parcel_key)


def batch_parcels(book, batch_key):
    """Distinct parcels with at least one settled dose from the batch, in ledger order."""
    keys = []
    for _, event, _ in book.items('dose_event'):
        if event['batch'] == batch_key and event['parcel'] not in keys:
            keys.append(event['parcel'])
    return keys


def trace(book, parcels):
    """Locate the recalled water by replaying settled reservoir movements in ledger order."""
    cell_shares = {}
    movements = []
    entries = []
    for kind in ('admission', 'mix_transfer', 'draw_event', 'wash_event'):
        for key, record, seq in book.items(kind):
            entries.append((seq, kind, key, record))
    for seq, kind, key, record in sorted(entries):
        if kind == 'admission':
            parcel = record['parcel']
            if parcel in parcels:
                share = number(record['moved']['V'])
                if share:
                    cell_shares[record['cell']] = cell_shares.get(record['cell'], 0) + share
                    movements.append(dict(kind=kind, id=key, parcel=parcel, cell=record['cell'],
                                          share=share))
        elif kind == 'mix_transfer':
            source = record['source']
            share = (cell_shares.get(source, 0) * number(record['debit']['V'])
                     / number(record['before']['V']))
            if share:
                cell_shares[source] -= share
                destination = record['destination']
                cell_shares[destination] = cell_shares.get(destination, 0) + share
                movements.append(dict(kind=kind, id=key, source=source, destination=destination,
                                      volume=record['debit']['V'], share=share))
        else:
            withdrawal = record.get('withdrawal', record)
            if 'cell' not in withdrawal or 'before' not in withdrawal:
                continue
            cell = withdrawal['cell']
            share = (cell_shares.get(cell, 0) * number(withdrawal['moved']['V'])
                     / number(withdrawal['before']['V']))
            if share:
                cell_shares[cell] -= share
                movements.append(dict(kind=kind, id=key, cell=cell,
                                      volume=withdrawal['moved']['V'], share=share))
    return cell_shares, movements


def recall(book, request):
    batch_key = request['target']
    batch = book.get('chemical_batch', batch_key)
    book.match(request, batch)
    advance_clock(batch, request['at'])
    require(not batch.get('recalled'), 'batch_recalled', batch=batch_key)
    parcels = batch_parcels(book, batch_key)
    cell_shares, movements = trace(book, parcels)
    cells = {}
    for key, share in cell_shares.items():
        if not share:
            continue
        cell = book.get('reservoir_cell', key)
        cell['tainted'] = cell.get('tainted', 0) + share
        book.put('reservoir_cell', key, cell)
        cells[key] = dict(share=share, tainted=cell['tainted'])
    for parcel_key in parcels:
        parcel = book.get('water_parcel', parcel_key)
        if parcel['location'] in ('lane', 'outlet', 'isolated'):
            parcel['tainted'] = True
            book.put('water_parcel', parcel_key, parcel)
    batch['recalled'] = True
    batch['recalled_at'] = request['at']
    batch['recall_action'] = request['action']
    book.put('chemical_batch', batch_key, batch)
    record = dict(batch=batch_key, parcels=parcels, cells=cells, movements=movements,
                  affected=sum(m['share'] for m in movements if m['kind'] == 'admission'),
                  held=sum(cells[key]['share'] for key in cells))
    book.put('recall_event', request['action'], record, new=True)
    return record


def interlock(book, key):
    """Whether ordinary supply is currently held for the cell, and what is still owed."""
    cell = book.get('reservoir_cell', key)
    tainted = cell.get('tainted', 0) or 0
    return dict(held=bool(tainted), tainted=tainted,
                pending_clearance=bool(tainted) and bool(cell.get('awaiting')),
                cleared=cell.get('cleared', 0) or 0)


def release(book, request):
    key = request['target']
    cell, body, rule = account(book, key, request['at'])
    book.match(request, cell)
    tainted = cell.get('tainted', 0) or 0
    require(tainted, 'no_recall_hold', cell=key)
    require(cell.get('awaiting'), 'recall_not_drained', cell=key, tainted=tainted,
            volume=body['V'])
    cell['tainted'] = 0
    cell['awaiting'] = False
    cell['cleared'] = (cell.get('cleared', 0) or 0) + tainted
    book.put('reservoir_cell', key, cell)
    book.put('water_inventory', key, body)
    return dict(cell=key, cleared=cell['cleared'], tainted=0)


def drain(book, request):
    key = request['target']
    cell, body, rule = account(book, key, request['at'])
    book.match(request, cell)
    tainted = cell.get('tainted', 0) or 0
    require(tainted, 'no_recall_hold', cell=key)
    witness = ident(request['witness'])
    destination = ident(request['destination'])
    volume = number(request['volume'], positive=True)
    require(volume == body['V'], 'partial_recall_drain', volume=body['V'])
    moved = balance(body)
    body.update(V=0, M=0, A=0)
    cell['awaiting'] = True
    cell['drained'] = (cell.get('drained', 0) or 0) + tainted
    book.put('reservoir_cell', key, cell)
    book.put('water_inventory', key, body)
    book.move(f'cell:{key}', f'discard:{destination}', **moved)
    record = dict(cell=key, destination=destination, witness=witness, moved=moved,
                  tainted=tainted, drained=cell['drained'])
    book.put('recall_drain', request['action'], record, new=True)
    return record
