"""Expiring chemical stock and a single demand obligation per parcel."""
from .contact import active_lane, confirmed, get_attempt, wait
from .recall import guard_recalled_batch
from .store import advance_clock, ident, number, require


def dose(book, request):
    key = request['target']
    parcel, attempt, rule = get_attempt(book, request)
    require(parcel['location'] == 'lane', 'wrong_parcel_location')
    batch_key = ident(request['batch'])
    batch = book.get('chemical_batch', batch_key)
    volume = number(request['volume'], integer=True, positive=True)
    at = request['at']
    require(at < batch['expires'], 'batch_expired')
    guard_recalled_batch(book, batch_key)
    require(volume <= batch['stock'], 'chemical_shortage', upper_volume=batch['stock'])
    lane = active_lane(book, key, attempt)
    if attempt['entered'] is not None:
        require(at == parcel['clock'], 'unsettled_dwell')
    confirmed(attempt, at)
    advance_clock(batch, at)
    advance_clock(lane, at)
    wait(book, key, parcel, at, rule['waiting'])
    batch['stock'] -= volume
    input_mass = batch['concentration'] * volume
    available = input_mass + parcel['M']
    demand = parcel['deficit'] if parcel['dosed'] else parcel['demand']
    consumed = min(available, demand)
    parcel.update(M=available - consumed, deficit=demand - consumed, dosed=True)
    book.move(f'chemical:{batch_key}', 'loss:chemical_stock', chemical=volume)
    book.move(f'chemical:{batch_key}', f'parcel:{key}', M=input_mass)
    book.move(f'parcel:{key}', 'loss:demand', M=consumed)
    book.put('chemical_batch', batch_key, batch)
    book.put('contact_lane', attempt['lane'], lane)
    book.put('water_parcel', key, parcel)
    book.put('path_attempt', parcel['attempt'], attempt)
    record = dict(parcel=key, attempt=parcel['attempt'], batch=batch_key, volume=volume,
                  effective=input_mass, consumed=consumed, deficit=parcel['deficit'], M=parcel['M'],
                  batch_remaining=batch['stock'])
    book.put('dose_event', request['action'], record, new=True)
    return dict(record, status='accepted_unmet' if parcel['deficit'] else 'success',
                reason='demand_unmet' if parcel['deficit'] else 'ok')
