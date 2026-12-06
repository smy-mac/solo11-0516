"""Continuable intake handover sheets (入池交接单).

A handover order (``handover_order``) names the water parcels waiting at the
contact outlet and the named inlet ports each parcel is allowed to use.
Opening the order immediately runs round 1; ``handover_continue`` reports a
new confirmation minute against the same order id.  Each round re-reads the
current ledger and solves an exact maximum-total-volume packing of the still
pending parcels: every chosen parcel enters exactly one cell as a whole and
several parcels may share a cell's remaining capacity.  Equal-volume optima
are resolved by a deterministic lexicographic selection.

Only the chosen parcels are touched.  Feasibility is first evaluated with a
pure waiting-decay projection (no clock advance, no ledger entries); the
selected intakes then go through ``inventory.admit_one``, i.e. the same
port / isolation / cell-clock / capacity adjudication and the same
``contact.handoff`` residual re-check at the handover minute as the legacy
``reservoir admit`` entry.

Fixed policy for the legacy entry: **exclusive occupancy**.  A parcel that is
still pending on an open order can only be settled by that order's rounds;
``reservoir admit`` rejects with ``parcel_handed_over`` and enough detail to
take over (continue the order at a new minute, or close it to release the
attachment).  Closing an order releases every remaining pending parcel;
admitted parcels and their admission receipts stay traceable.  Parcels with no
open order attachment keep the original admit procedure unchanged.
"""
from functools import lru_cache

from . import contact, inventory
from .store import Reject, ident, require

ORDER_KIND = 'handover_order'
OPEN = 'open'
CLOSED = 'closed'
PENDING = 'pending'
ADMITTED = 'admitted'


# ---------------------------------------------------------------------------
# Request parsing and attachment invariants
# ---------------------------------------------------------------------------

def parse_items(request):
    """Normalize the sheet manifest: ``items`` of ``{parcel, port|ports}``."""
    raw = request.get('items')
    require(isinstance(raw, list) and raw, 'invalid_items')
    items, seen_parcels = [], set()
    for row in raw:
        require(isinstance(row, dict), 'invalid_items')
        parcel = ident(row['parcel'])
        require(parcel not in seen_parcels, 'duplicate_parcel', parcel=parcel)
        seen_parcels.add(parcel)
        ports = row.get('ports')
        if ports is None:
            ports = [row['port']] if 'port' in row else None
        if isinstance(ports, str):
            ports = [ports]
        require(isinstance(ports, list) and ports, 'invalid_ports', parcel=parcel)
        normalized, seen_ports = [], set()
        for value in ports:
            port = ident(value)
            require(port not in seen_ports, 'duplicate_port', parcel=parcel, port=port)
            seen_ports.add(port)
            normalized.append(port)
        items.append(dict(parcel=parcel, ports=normalized))
    return items


def pending_orders_for_parcel(book, parcel, *, exclude=None):
    """Open order ids on which ``parcel`` is still attached as pending."""
    found = []
    for oid, order, _ in book.items(ORDER_KIND):
        if oid == exclude or order.get('status') != OPEN:
            continue
        if any(item['parcel'] == parcel and item['state'] == PENDING
               for item in order.get('items', [])):
            found.append(oid)
    return found


def guard_legacy_admit(book, parcel):
    """Exclusive-occupancy policy invoked by the legacy ``reservoir admit``."""
    for oid, order, _ in book.items(ORDER_KIND):
        if order.get('status') != OPEN:
            continue
        for item in order.get('items', []):
            if item['parcel'] == parcel and item['state'] == PENDING:
                require(False, 'parcel_handed_over', order=oid,
                        registered_ports=item['ports'],
                        hint='use reservoir handover_continue with the order id and a new '
                             '"at", or reservoir handover_close to release the parcel')


def _require_free_attachment(book, rows, *, order_id):
    for row in rows:
        others = pending_orders_for_parcel(book, row['parcel'], exclude=order_id)
        if others:
            raise Reject('parcel_handed_over', parcel=row['parcel'], order=others[0],
                         hint='a pending parcel cannot be attached to two open handover orders')


# ---------------------------------------------------------------------------
# Pure, side-effect-free adjudication projection at the confirmation minute
# ---------------------------------------------------------------------------

def project_parcel(book, parcel, at):
    """Project waiting decay to ``at`` without mutating the parcel or ledger.

    Returns ``(projected_parcel_or_None, blockers, info)``.  Mirrors the two
    branches of ``contact.handoff`` (registered reservoir seed vs. completed
    contact path) and ``contact.eligibility``.
    """
    if at < parcel['clock']:
        return None, ['time_reversal'], {}
    elapsed = at - parcel['clock']
    if parcel['location'] == 'reservoir_seed':
        rate, minimum = parcel['waiting'], parcel['minimum']
        loss = min(parcel['M'], rate * parcel['V'] * elapsed)
        projected = dict(parcel)
        projected['M'] = parcel['M'] - loss
        projected['A'] = parcel['A'] + parcel['V'] * elapsed
        blockers = ([] if projected['M'] >= parcel['V'] * minimum
                    else ['low_outlet_residual'])
        return projected, blockers, dict(mode='reservoir_seed', waiting=rate, minimum=minimum)
    if parcel['location'] != 'outlet' or not parcel.get('qualified'):
        return None, ['contact_not_qualified'], {}
    attempt = book.get('path_attempt', parcel['attempt'])
    if at < attempt['confirmed']:
        return None, ['time_reversal'], {}
    rule = book.version('contact', attempt['version'])
    rate = rule['waiting']
    loss = min(parcel['M'], rate * parcel['V'] * elapsed)
    projected = dict(parcel)
    projected['M'] = parcel['M'] - loss
    projected['A'] = parcel['A'] + parcel['V'] * elapsed
    blockers = contact.eligibility(projected, attempt, rule)
    return projected, blockers, dict(mode='contact', waiting=rate, minimum=rule['minimum'],
                                     CT=attempt['CT'])


def probe_port(book, port_id, at, cell_cache, body_cache):
    """Pure replica of the ``ports.connection`` admission checks plus capacity.

    Returns ``(cell_key, blockers, option_info)``.  The named port determines
    the destination cell (inlet/recovery ports carry ``target``).
    """
    port = book.get('port', port_id)
    blockers = []
    if port['use'] not in ('inlet', 'recovery'):
        blockers.append('wrong_port_use')
    if port.get('source') is not None or port.get('target') is None:
        blockers.append('wrong_direction')
    if not port['open']:
        blockers.append('port_closed')
    if at < port['clock']:
        blockers.append('time_reversal')
    cell_key = port.get('target')
    cell = cell_cache.get(cell_key) if cell_key is not None else None
    if cell_key is not None and cell is None:
        cell = book.get('reservoir_cell', cell_key)
        cell_cache[cell_key] = cell
    body = body_cache.get(cell_key) if cell_key is not None else None
    if cell_key is not None and body is None:
        body = book.get('water_inventory', cell_key)
        body_cache[cell_key] = body
    free = cell['capacity'] - body['V'] if cell is not None else None
    if cell is not None:
        allowed_uses = {'recovery'} if cell['isolated'] else {'inlet', 'recovery'}
        if port['use'] not in allowed_uses and 'wrong_port_use' not in blockers:
            blockers.append('wrong_port_use')
    return cell_key, blockers, dict(port=port_id, port_use=port['use'], open=port['open'],
                                     cell=cell_key, free_capacity=free)


def evaluate_round(book, order, at):
    """Snapshot every pending parcel/port option at ``at``; no writes."""
    cell_cache, body_cache = {}, {}
    evaluations, solver_items = [], []
    all_cells = set()
    for item in order['items']:
        if item['state'] != PENDING:
            continue
        parcel = book.get('water_parcel', item['parcel'])
        projected, parcel_blockers, info = project_parcel(book, parcel, at)
        options = []
        for port_id in item['ports']:
            cell_key, port_blockers, option = probe_port(
                book, port_id, at, cell_cache, body_cache)
            blockers = list(port_blockers)
            if cell_key is not None:
                all_cells.add(cell_key)
                if option['free_capacity'] is not None and parcel['V'] > option['free_capacity']:
                    blockers.append('cell_capacity')
            options.append(dict(**option, volume=parcel['V'], blockers=blockers))
        # A quality/path blocker of the parcel itself makes every port option
        # non-admissible this minute; the pure projection must gate selection
        # so such a parcel stays pending instead of reaching the authoritative
        # admission and failing the whole round.
        feasible = [opt for opt in options if not opt['blockers'] and not parcel_blockers]
        projected_balance = None
        if projected is not None:
            projected_balance = {field: projected[field] for field in 'VMA'}
        evaluations.append(dict(parcel=item['parcel'], volume=parcel['V'],
                                parcel_blockers=parcel_blockers, projection=info,
                                projected=projected_balance, options=options,
                                eligible=bool(feasible)))
        solver_items.append(dict(parcel=item['parcel'], volume=parcel['V'], options=feasible))
    return evaluations, solver_items, sorted(all_cells), cell_cache, body_cache


def solve_packing(solver_items, cell_order, free_by_cell):
    """Exact max-total-volume multiple-choice packing with deterministic tie-break.

    DP over parcels in sorted id order and per-cell used capacities.  Among
    equal-total solutions the lexicographically smallest canonical decision
    tuple ``((parcel, cell, port), ...)`` wins, so repeated runs (and replays
    of the same minute) choose the same placement.
    """
    index = {cell: i for i, cell in enumerate(cell_order)}
    caps = tuple(free_by_cell[cell] for cell in cell_order)
    items = sorted(solver_items, key=lambda entry: entry['parcel'])

    @lru_cache(maxsize=None)
    def best(i, used):
        if i == len(items):
            return 0, ()
        total, decision = best(i + 1, used)  # leave this parcel pending
        entry = items[i]
        for option in entry['options']:
            ci = index[option['cell']]
            if used[ci] + entry['volume'] > caps[ci]:
                continue
            moved = list(used)
            moved[ci] += entry['volume']
            suffix_total, suffix_decision = best(i + 1, tuple(moved))
            candidate_total = entry['volume'] + suffix_total
            candidate_decision = ((entry['parcel'], option['cell'], option['port']),) + suffix_decision
            if (candidate_total > total or
                    (candidate_total == total and candidate_decision < decision)):
                total, decision = candidate_total, candidate_decision
        return total, decision

    total, decision = best(0, tuple(0 for _ in cell_order))
    return total, list(decision)


# ---------------------------------------------------------------------------
# Round execution and receipts
# ---------------------------------------------------------------------------

def _pending_row(ev):
    blockers = sorted(set(ev['parcel_blockers']
                          + [reason for opt in ev['options'] for reason in opt['blockers']]))
    return dict(parcel=ev['parcel'], volume=ev['volume'], eligible=ev['eligible'],
                blockers=blockers, projected=ev['projected'],
                options=[dict(port=opt['port'], cell=opt['cell'], volume=opt['volume'],
                              free_capacity=opt['free_capacity'], blockers=opt['blockers'])
                         for opt in ev['options']])


def run_round(book, order, request, round_no, oid):
    at = request['at']
    evaluations, solver_items, cell_order, cell_cache, body_cache = evaluate_round(book, order, at)
    free_by_cell = {cell: cell_cache[cell]['capacity'] - body_cache[cell]['V']
                    for cell in cell_order}
    selected_total, decisions = solve_packing(solver_items, cell_order, free_by_cell)
    chosen = {parcel: (cell, port) for parcel, cell, port in decisions}

    admitted = []
    for item in order['items']:
        if item['state'] != PENDING or item['parcel'] not in chosen:
            continue
        cell_key, port_id = chosen[item['parcel']]
        record_key = f"{request['action']}:{item['parcel']}"
        record = inventory.admit_one(
            book, cell_key=cell_key, port_key=port_id, parcel_key=item['parcel'],
            at=at, record_key=record_key)
        # Fault injection hook used by the rollback unittest; any technical
        # failure here propagates and the dispatcher rolls the whole round back.
        book.checkpoint('after_handover_admission')
        item.update(state=ADMITTED, cell=cell_key, port=port_id, admission=record_key,
                    round=round_no, at=at, volume=record['moved']['V'], last_blockers=None)
        admitted.append(dict(parcel=record['parcel'], cell=record['cell'], port=record['port'],
                             volume=record['moved']['V'], admission=record_key,
                             port_version=record['port_version'], moved=record['moved'],
                             evidence=record['evidence'], after=record['after']))

    pending = []
    for ev in evaluations:
        item = next(it for it in order['items'] if it['parcel'] == ev['parcel'])
        if ev['parcel'] in chosen:
            continue
        row = _pending_row(ev)
        pending.append(row)
        if item['state'] == PENDING:
            item['last_at'] = at
            item['last_blockers'] = row['blockers'] or None
    order['rounds'] = round_no

    return dict(order=oid, round=round_no, at=at, selected_total=selected_total,
                admitted=admitted, pending=pending, order_status=order['status'])


# ---------------------------------------------------------------------------
# Public business operations (registered in operations.GROUPS['reservoir'])
# ---------------------------------------------------------------------------

def open_order(book, request):
    """Create the sheet and process round 1 in the same command transaction."""
    oid = ident(request['target'])
    version = ident(request['version'])
    rows = parse_items(request)
    require(book.db.execute('SELECT 1 FROM handover_order WHERE id=?', (oid,)).fetchone() is None,
            'duplicate_entity', entity=ORDER_KIND, id=oid)
    _require_free_attachment(book, rows, order_id=oid)
    for row in rows:
        parcel = book.get('water_parcel', row['parcel'])
        require(parcel['location'] != ADMITTED, 'parcel_already_admitted', parcel=row['parcel'])
    order = dict(version=version, status=OPEN, created_at=request['at'], rounds=0,
                 items=[dict(parcel=row['parcel'], ports=row['ports'], state=PENDING,
                             round=None, at=None, last_blockers=None) for row in rows])
    receipt = run_round(book, order, request, 1, oid)
    book.put(ORDER_KIND, oid, order, new=True)
    return receipt


def add_items(book, request):
    """Append newly named parcels/entrances to an open sheet (manifest only)."""
    oid = ident(request['target'])
    order = book.get(ORDER_KIND, oid)
    book.match(request, order)
    require(order['status'] == OPEN, 'order_closed', order=oid)
    rows = parse_items(request)
    existing = {item['parcel']: item for item in order['items']}
    added = []
    for row in rows:
        parcel_id = row['parcel']
        require(parcel_id not in existing, 'duplicate_parcel', parcel=parcel_id, order=oid)
        _require_free_attachment(book, [row], order_id=oid)
        parcel = book.get('water_parcel', parcel_id)
        require(parcel['location'] != ADMITTED, 'parcel_already_admitted', parcel=parcel_id)
        order['items'].append(dict(parcel=parcel_id, ports=row['ports'], state=PENDING,
                                   round=None, at=None, last_blockers=None))
        existing[parcel_id] = order['items'][-1]
        added.append(parcel_id)
    book.put(ORDER_KIND, oid, order)
    return dict(order=oid, status=OPEN, added=added,
                pending=[item['parcel'] for item in order['items'] if item['state'] == PENDING],
                admitted=[item['parcel'] for item in order['items'] if item['state'] == ADMITTED])


def continue_round(book, request):
    """Report a new confirmation minute and process the next round."""
    oid = ident(request['target'])
    order = book.get(ORDER_KIND, oid)
    book.match(request, order)
    require(order['status'] == OPEN, 'order_closed', order=oid)
    round_no = int(order.get('rounds', 0)) + 1
    receipt = run_round(book, order, request, round_no, oid)
    book.put(ORDER_KIND, oid, order)
    return receipt


def close_order(book, request):
    """Close the sheet and release the attachment of every remaining parcel."""
    oid = ident(request['target'])
    order = book.get(ORDER_KIND, oid)
    book.match(request, order)
    require(order['status'] == OPEN, 'order_closed', order=oid)
    order['status'] = CLOSED
    order['closed_at'] = request['at']
    released, admitted = [], []
    for item in order['items']:
        if item['state'] == PENDING:
            released.append(dict(parcel=item['parcel'], ports=item['ports'],
                                 last_blockers=item.get('last_blockers')))
        else:
            admitted.append(dict(parcel=item['parcel'], cell=item.get('cell'),
                                 port=item.get('port'), admission=item.get('admission'),
                                 round=item.get('round')))
    book.put(ORDER_KIND, oid, order)
    return dict(order=oid, status=CLOSED, closed_at=request['at'],
                released=released, admitted=admitted)


def handover(book, request):
    """Unified entry: ``mode`` in open/add/continue/close (default open)."""
    mode = request.get('mode', 'open')
    if mode == 'open':
        return open_order(book, request)
    if mode == 'add':
        return add_items(book, request)
    if mode in ('continue', 'round', 'next'):
        return continue_round(book, request)
    if mode == 'close':
        return close_order(book, request)
    raise Reject('invalid_handover_mode', mode=mode)


# Readable aliases for direct library use.
create_order = open_order
append_parcels = add_items
submit_round = continue_round
finish_order = close_order
