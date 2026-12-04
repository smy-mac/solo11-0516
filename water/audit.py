"""Read-only account reconciliation, receipt history and time projections."""
import base64
import binascii
import json
from collections import defaultdict

from . import receipt_index as ri
from .backwash import obligations
from .filtration import remaining
from .inventory import account, age, failures, ratios
from .store import KINDS, Reject, load, number, require

CURSOR_VERSION = 1
PAGE_MODES = ('restart', 'snapshot')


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


def encode_cursor(payload):
    """Encode a self-contained continuation credential (safe for argv/files)."""
    raw = json.dumps(payload, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def decode_cursor(token):
    if not isinstance(token, str) or not token.strip():
        raise Reject('invalid_cursor')
    try:
        padded = token.strip() + '=' * (-len(token.strip()) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode('ascii')).decode('utf-8'))
    except (ValueError, TypeError, binascii.Error) as error:
        raise Reject('invalid_cursor', detail=str(error))
    if not isinstance(data, dict) or data.get('v') != CURSOR_VERSION:
        raise Reject('invalid_cursor')
    return data


def receipts_for_seqs(db, seqs, pinned_aliases=None):
    """Decode only the given page's receipts and attach their report numbers.

    With ``pinned_aliases`` (snapshot mode) the command lists captured on the
    first page are used instead of the live ``command`` table, so every page
    of one credential describes the same committed account state.
    """
    if not seqs:
        return []
    placeholders = ','.join('?' for _ in seqs)
    payloads = {
        seq: payload
        for seq, payload in db.execute(
            f'SELECT seq, receipt FROM event WHERE seq IN ({placeholders})', list(seqs))
    }
    if pinned_aliases is None:
        aliases = ri.aliases_for(db, list(seqs))
    else:
        aliases = {int(seq): list(ids) for seq, ids in pinned_aliases.items()}
    receipts = []
    for seq in seqs:
        payload = payloads.get(seq)
        require(payload is not None, 'receipt_missing', seq=seq)
        receipt = load(payload)
        receipts.append(dict(receipt, commands=list(aliases.get(seq, []))))
    return receipts


def _page_envelope(*, receipts, status, has_more, page_size, returned, cursor,
                  mode, identity, start, end, group, fingerprint,
                  restart_required=False, reason=None):
    return dict(
        receipts=receipts,
        cursor=cursor,
        has_more=has_more,
        status=status,
        reason=reason,
        restart_required=restart_required,
        mode=mode,
        page=dict(page_size=page_size, returned=returned),
        query=dict(identity=identity, start=start, end=end, group=group),
        fingerprint=fingerprint,
    )


def _restart_page(db, *, identity, start, end, group, page_size, token):
    """Change-detecting paging: any drift of the matched set invalidates the credential."""
    rows = ri.match_rows(db, identity, start, end, group)
    seqs = [row[0] for row in rows]
    aliases = ri.aliases_for(db, seqs)
    fingerprint = ri.fingerprint(rows, aliases)

    if token is not None:
        if token.get('fp') != fingerprint:
            # Entries or report numbers of this query changed since the first
            # page; the assembled pages can no longer be one point-in-time list.
            return _page_envelope(
                receipts=[], status='restart_required', has_more=False,
                page_size=page_size, returned=0, cursor=None, mode='restart',
                identity=identity, start=start, end=end, group=group,
                fingerprint=fingerprint, restart_required=True,
                reason='receipt_result_changed')
        page_seqs = [seq for seq in seqs if seq > token['after']][:page_size]
    else:
        page_seqs = seqs[:page_size]

    receipts = receipts_for_seqs(db, page_seqs)
    last = page_seqs[-1] if page_seqs else None
    has_more = bool(page_seqs) and any(seq > last for seq in seqs)
    if has_more:
        cursor = encode_cursor(dict(
            v=CURSOR_VERSION, mode='restart', id=identity, start=start, end=end,
            group=group, size=page_size, after=last, fp=fingerprint))
        status = 'ok'
    else:
        cursor = None
        status = 'complete'
    return _page_envelope(
        receipts=receipts, status=status, has_more=has_more,
        page_size=page_size, returned=len(receipts), cursor=cursor,
        mode='restart', identity=identity, start=start, end=end, group=group,
        fingerprint=fingerprint)


def _snapshot_page(db, *, identity, start, end, group, page_size, token):
    """Stable-snapshot paging: the first credential pins the whole match manifest."""
    if token is None:
        rows = ri.match_rows(db, identity, start, end, group)
        manifest_seqs = [row[0] for row in rows]
        aliases = ri.aliases_for(db, manifest_seqs)
        manifest_aliases = {str(seq): ids for seq, ids in aliases.items()}
        fingerprint = ri.fingerprint(rows, aliases)
        offset = 0
    else:
        manifest_seqs = list(token['seqs'])
        manifest_aliases = token.get('aliases', {})
        fingerprint = token.get('fp')
        offset = int(token.get('offset', 0))

    page_seqs = manifest_seqs[offset:offset + page_size]
    receipts = receipts_for_seqs(db, page_seqs, pinned_aliases=manifest_aliases)
    new_offset = offset + len(page_seqs)
    has_more = new_offset < len(manifest_seqs)
    if has_more:
        cursor = encode_cursor(dict(
            v=CURSOR_VERSION, mode='snapshot', id=identity, start=start, end=end,
            group=group, size=page_size, seqs=manifest_seqs,
            aliases=manifest_aliases, offset=new_offset, fp=fingerprint))
        status = 'ok'
    else:
        cursor = None
        status = 'complete'
    return _page_envelope(
        receipts=receipts, status=status, has_more=has_more,
        page_size=page_size, returned=len(receipts), cursor=cursor,
        mode='snapshot', identity=identity, start=start, end=end, group=group,
        fingerprint=fingerprint)


def receipt_page(book, *, identity=None, start=None, end=None, page_size=None,
                 cursor=None, mode='restart', group=None):
    """Index-backed receipt-only lookup with durable, cross-process paging.

    Selection semantics match :func:`history` exactly: ``identity`` matches the
    receipt target, the action number, or any report/command number; ``start``
    and ``end`` are inclusive minute bounds; each event is returned once in
    ``seq`` order; success and business-rejected receipts are both included and
    every receipt carries the complete ordered ``commands`` list.

    A cursor is an opaque credential that needs no live connection or process.
    Default ``mode='restart'`` returns ``status='restart_required'`` when the
    committed match set (including report numbers) drifts between pages.
    ``mode='snapshot'`` instead pins the first page's account view and keeps
    serving the original manifest.
    """
    db = book.db
    token = None
    if cursor is not None:
        token = decode_cursor(cursor)
        require(type(token.get('size')) is int and token['size'] >= 1, 'invalid_cursor')
        require(token.get('mode', 'restart') in PAGE_MODES, 'invalid_cursor')
        if token['mode'] == 'snapshot':
            require(isinstance(token.get('seqs'), list) and isinstance(token.get('offset'), int),
                    'invalid_cursor')
        else:
            require(type(token.get('after')) is int and isinstance(token.get('fp'), str),
                    'invalid_cursor')
        identity = token.get('id')
        start = token.get('start')
        end = token.get('end')
        group = token.get('group')
        page_size = token.get('size')
        mode = token.get('mode', 'restart')
    else:
        require(isinstance(identity, str) and identity.strip(), 'identity_required')
        require(type(page_size) is int and page_size >= 1, 'invalid_page_size')
        require(mode in PAGE_MODES, 'invalid_page_mode', modes=PAGE_MODES)
        for bound in (start, end):
            if bound is not None:
                number(bound, integer=True)

    # One-time (or self-healing) local index preparation; committed on its own
    # when this call does not already run inside a transaction.  Once the
    # durable prepared marker exists this is a no-op schema check.
    ri.ensure_receipt_ready(db)
    owns_transaction = not db.in_transaction
    if owns_transaction:
        # A single read snapshot covers fingerprint + page fetch.
        db.execute('BEGIN')
    try:
        if mode == 'snapshot':
            return _snapshot_page(db, identity=identity, start=start, end=end, group=group,
                                  page_size=page_size, token=token)
        return _restart_page(db, identity=identity, start=start, end=end, group=group,
                             page_size=page_size, token=token)
    finally:
        if owns_transaction:
            db.execute('ROLLBACK')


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


def show(book, *, kind=None, identity=None, at=None, start=None, end=None, concentration=None,
         page_size=None, cursor=None, mode='restart', group=None):
    if page_size is not None or cursor is not None:
        # Receipt-only index fast path: no entity objects are enumerated and
        # only the requested page's receipt JSON is decoded.
        return receipt_page(book, identity=identity, start=start, end=end,
                            page_size=page_size, cursor=cursor, mode=mode, group=group)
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
