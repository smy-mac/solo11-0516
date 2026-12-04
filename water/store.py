"""Exact values, durable identities, and transactional command dispatch."""
import json
import re
import sqlite3
from fractions import Fraction

from .receipt_index import ensure_receipt_schema, remember_receipt

KINDS = ('filter_cell filter_run wash_event wash_cycle washwater_basin wash_source '
         'disposal contact_lane water_parcel chemical_batch dose_event contact_interval '
         'path_attempt assessment reservoir_cell water_inventory port mix_transfer '
         'draw_event admission observation plan version').split()


class Reject(Exception):
    def __init__(self, reason, **details):
        self.reason, self.details = reason, details


def require(condition, reason, **details):
    if not condition:
        raise Reject(reason, **details)


def ident(value):
    require(isinstance(value, str) and re.fullmatch(r'[\w.:-]+', value), 'invalid_id')
    return value


def number(value, integer=False, positive=False):
    if type(value) is int:
        result = Fraction(value)
    elif not integer and isinstance(value, dict) and set(value) == {'n', 'd'}:
        require(type(value['n']) is int and type(value['d']) is int and value['d'] > 0,
                'invalid_number')
        result = Fraction(value['n'], value['d'])
    elif not integer and isinstance(value, Fraction):
        result = value
    else:
        raise Reject('invalid_number')
    require(result > 0 if positive else result >= 0, 'invalid_number')
    return int(result) if integer else result


def encode(value):
    if isinstance(value, Fraction):
        return {'n': value.numerator, 'd': value.denominator}
    raise TypeError(type(value).__name__)


def decode(obj):
    if set(obj) == {'n', 'd'}:
        return Fraction(obj['n'], obj['d'])
    return obj


def normalize(value):
    if isinstance(value, dict):
        if (set(value) == {'n', 'd'} and type(value['n']) is int
                and type(value['d']) is int and value['d'] > 0):
            return Fraction(value['n'], value['d'])
        return {key: normalize(item) for key, item in value.items()}
    if isinstance(value, list):
        return [normalize(item) for item in value]
    return value


def dump(value):
    return json.dumps(value, default=encode, sort_keys=True, ensure_ascii=False, allow_nan=False)


def load(value):
    return json.loads(value, object_hook=decode)


def advance_clock(entity, at):
    require(at >= entity['clock'], 'time_reversal', clock=entity['clock'])
    delta = at - entity['clock']
    entity['clock'] = at
    return delta


class Book:
    def __init__(self, path, *, checkpoint=None):
        self.db = sqlite3.connect(path, isolation_level=None, timeout=15)
        self.db.execute('PRAGMA foreign_keys=ON')
        self.checkpoint = checkpoint or (lambda _: None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.db.close()

    def init(self):
        self.db.execute('BEGIN IMMEDIATE')
        try:
            self.db.execute('CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY CHECK(version=1))')
            self.db.execute('INSERT OR IGNORE INTO schema_version VALUES (1)')
            self.db.execute('CREATE TABLE IF NOT EXISTS event (seq INTEGER PRIMARY KEY, action TEXT UNIQUE, signature TEXT NOT NULL, receipt TEXT)')
            self.db.execute('CREATE TABLE IF NOT EXISTS command (id TEXT PRIMARY KEY, seq INTEGER NOT NULL REFERENCES event(seq), signature TEXT NOT NULL)')
            self.db.execute('CREATE TABLE IF NOT EXISTS source (id TEXT PRIMARY KEY, seq INTEGER NOT NULL REFERENCES event(seq), kind TEXT NOT NULL, quantity TEXT NOT NULL)')
            self.db.execute('CREATE TABLE IF NOT EXISTS ledger (seq INTEGER REFERENCES event(seq), account TEXT NOT NULL, unit TEXT NOT NULL, amount TEXT NOT NULL)')
            for kind in KINDS:
                self.db.execute(f'CREATE TABLE IF NOT EXISTS {kind} (id TEXT PRIMARY KEY, seq INTEGER NOT NULL REFERENCES event(seq), data TEXT NOT NULL)')
            ensure_receipt_schema(self.db)
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def get(self, kind, key):
        ident(key)
        assert kind in KINDS
        row = self.db.execute(f'SELECT data FROM {kind} WHERE id=?', (key,)).fetchone()
        require(row is not None, 'unknown_entity', entity=kind, id=key)
        return load(row[0])

    def items(self, kind):
        assert kind in KINDS
        return [(key, load(data), seq) for key, data, seq in self.db.execute(
            f'SELECT id,data,seq FROM {kind} ORDER BY id')]

    def put(self, kind, key, data, *, new=False):
        ident(key)
        assert kind in KINDS
        if new:
            require(not self.db.execute(f'SELECT 1 FROM {kind} WHERE id=?', (key,)).fetchone(),
                    'duplicate_entity', entity=kind, id=key)
            self.db.execute(f'INSERT INTO {kind} VALUES (?,?,?)', (key, self.seq, dump(data)))
        else:
            cursor = self.db.execute(f'UPDATE {kind} SET seq=?,data=? WHERE id=?', (self.seq, dump(data), key))
            require(cursor.rowcount == 1, 'unknown_entity', entity=kind, id=key)

    def origin(self, key, kind, quantity):
        ident(key)
        require(not self.db.execute('SELECT 1 FROM source WHERE id=?', (key,)).fetchone(), 'duplicate_source')
        self.db.execute('INSERT INTO source VALUES (?,?,?,?)', (key, self.seq, kind, dump(quantity)))

    def move(self, source, target, **amounts):
        for unit, amount in amounts.items():
            if amount:
                self.db.executemany('INSERT INTO ledger VALUES (?,?,?,?)',
                                    [(self.seq, source, unit, dump(-amount)),
                                     (self.seq, target, unit, dump(amount))])

    def version(self, kind, key):
        return self.get('version', f'{kind}:{ident(key)}')

    def match(self, request, entity):
        require(request['version'] == entity['version'], 'version_mismatch', current=entity['version'])

    def execute(self, group, operation, request, handler, *, actual=True):
        require(isinstance(request, dict), 'invalid_request')
        command = ident(request.get('command'))
        target = ident(request.get('target'))
        at = number(request.get('at'), integer=True)
        version = ident(request.get('version'))
        action = ident(request.get('action')) if actual else None
        require(actual or 'action' not in request, 'unexpected_action')
        payload = {k: v for k, v in request.items() if k != 'command'}
        signature = dump(normalize([group, operation, payload]))
        self.db.execute('BEGIN IMMEDIATE')
        try:
            # Books written by older versions may lack the receipt projection;
            # create it inside this transaction so the write can maintain it.
            ensure_receipt_schema(self.db)
            existing = self.db.execute('SELECT seq,signature FROM command WHERE id=?', (command,)).fetchone()
            if existing is None and action is not None:
                existing = self.db.execute('SELECT seq,signature FROM event WHERE action=?', (action,)).fetchone()
            if existing is not None:
                seq, previous = existing
                require(previous == signature, 'identity_conflict', seq=seq)
                self.db.execute('INSERT OR IGNORE INTO command VALUES (?,?,?)', (command, seq, signature))
                receipt = load(self.db.execute('SELECT receipt FROM event WHERE seq=?', (seq,)).fetchone()[0])
            else:
                self.seq = self.db.execute('INSERT INTO event(action,signature) VALUES (?,?)', (action, signature)).lastrowid
                self.db.execute('INSERT INTO command VALUES (?,?,?)', (command, self.seq, signature))
                self.db.execute('SAVEPOINT business')
                try:
                    result = handler(self, request)
                except (Reject, KeyError, TypeError) as error:
                    self.db.execute('ROLLBACK TO business')
                    if not isinstance(error, Reject):
                        error = Reject('invalid_payload', field=str(error))
                    result = dict(status='rejected', reason=error.reason, **error.details)
                    if operation in ('backwash', 'draw'):
                        result['actual_volume'] = 0
                self.db.execute('RELEASE business')
                receipt = dict(status='success', reason='ok')
                receipt.update(result)
                receipt.update(seq=self.seq, command=command, action=action, target=target, at=at,
                               version=version, group=group, operation=operation)
                self.db.execute('UPDATE event SET receipt=? WHERE seq=?', (dump(receipt), self.seq))
                remember_receipt(self.db, self.seq, receipt)
            self.db.commit()
            return receipt
        except BaseException:
            self.db.rollback()
            raise
