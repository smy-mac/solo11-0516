"""Durable, decode-once index for the receipt fast path.

The authoritative ledger lives in ``event`` (the full receipt JSON) and
``command`` (report-number envelopes, many per event).  Scanning every
``event`` row and decoding every receipt to answer one identifier/minute
lookup is what the handover fast path avoids.

``receipt_index`` is a small materialized projection of the fields used by
the lookup (``at`` / ``target`` / ``action`` / group).  It is rebuilt once
for books written by older versions and kept up to date inside the same
transaction as new events.  The table is purely a cache: dropping it and
running :func:`prepare_receipt_index` reproduces it from ``event``.
"""
import hashlib
import json

#: Auxiliary projection and the seek indexes used by the receipt page query.
SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS receipt_index (
        seq    INTEGER PRIMARY KEY REFERENCES event(seq),
        at     INTEGER NOT NULL,
        target TEXT NOT NULL,
        action TEXT,
        grp    TEXT NOT NULL DEFAULT ''
    )
    """,
    'CREATE INDEX IF NOT EXISTS ri_at_seq ON receipt_index(at, seq)',
    'CREATE INDEX IF NOT EXISTS ri_target_seq ON receipt_index(target, seq)',
    'CREATE INDEX IF NOT EXISTS ri_action_seq ON receipt_index(action, seq)',
    # Report envelopes are keyed by id; pagination also reads the envelopes
    # of the page's events by seq, so give that lookup a seek index too.
    'CREATE INDEX IF NOT EXISTS idx_command_seq ON command(seq, id)',
    'CREATE TABLE IF NOT EXISTS receipt_index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)',
)

#: Candidate events for one identifier.  Each branch is an index equality
#: seek: the receipt target, the implementation action number, or any
#: report/command number.  ``UNION`` de-duplicates an event that matches
#: several ways; the outer range/group filters keep minute bounds inclusive.
MATCH_SQL = """
SELECT ri.seq   AS seq,
       ri.at    AS at,
       ri.target AS target,
       ri.action AS action,
       ri.grp   AS grp
FROM (
    SELECT seq FROM receipt_index WHERE target = ?
    UNION
    SELECT seq FROM receipt_index WHERE action = ?
    UNION
    SELECT seq FROM command WHERE id = ?
) AS matched
JOIN receipt_index AS ri ON ri.seq = matched.seq
WHERE (? IS NULL OR ri.at >= ?)
  AND (? IS NULL OR ri.at <= ?)
  AND (? IS NULL OR ri.grp = ?)
ORDER BY ri.seq
"""


def ensure_receipt_schema(db):
    """Create the auxiliary index objects. Safe inside an open transaction."""
    for statement in SCHEMA_STATEMENTS:
        db.execute(statement)


def prepare_receipt_index(db):
    """Create the index and backfill every event missing from it.

    The backfill decodes receipt JSON inside SQLite (``json_extract``) once
    per old event -- the allowed one-time local preparation.  When no
    transaction is active the preparation is committed independently so the
    index survives the read-only ``show`` transaction used afterwards.
    """
    own_transaction = not db.in_transaction
    if own_transaction:
        db.execute('BEGIN IMMEDIATE')
    try:
        ensure_receipt_schema(db)
        cursor = db.execute(
            """
            INSERT INTO receipt_index (seq, at, target, action, grp)
            SELECT e.seq,
                   CAST(json_extract(e.receipt, '$.at') AS INTEGER),
                   json_extract(e.receipt, '$.target'),
                   json_extract(e.receipt, '$.action'),
                   COALESCE(json_extract(e.receipt, '$.group'), '')
            FROM event AS e
            LEFT JOIN receipt_index AS ri ON ri.seq = e.seq
            WHERE ri.seq IS NULL
            """
        )
        backfilled = cursor.rowcount if cursor.rowcount is not None and cursor.rowcount >= 0 else 0
        db.execute('INSERT OR REPLACE INTO receipt_index_meta (key, value) VALUES (?, ?)',
                    ('prepared', '1'))
        if own_transaction:
            db.execute('COMMIT')
    except BaseException:
        if own_transaction:
            db.execute('ROLLBACK')
        raise
    total = db.execute('SELECT COUNT(*) FROM receipt_index').fetchone()[0]
    return {'backfilled': backfilled, 'indexed': total}


def ensure_receipt_ready(db):
    """Make the fast path usable.

    The full decode-once backfill runs only until the durable ``prepared``
    marker is set; afterwards new events are projected synchronously by the
    write path and a page query performs only index seeks.  Dropping the
    auxiliary tables (or opening a frozen book) simply removes the marker and
    triggers the one-time preparation again.
    """
    ensure_receipt_schema(db)
    marker = db.execute("SELECT value FROM receipt_index_meta WHERE key = 'prepared'").fetchone()
    if marker is None:
        return prepare_receipt_index(db)
    return {'backfilled': 0, 'indexed': db.execute('SELECT COUNT(*) FROM receipt_index').fetchone()[0]}


def remember_receipt(db, seq, receipt):
    """Project one freshly written receipt into the index (same transaction)."""
    db.execute(
        'INSERT OR REPLACE INTO receipt_index (seq, at, target, action, grp) '
        'VALUES (?, ?, ?, ?, ?)',
        (int(seq), int(receipt['at']), receipt['target'], receipt.get('action'),
         receipt.get('group', '') or ''),
    )


def match_rows(db, identity, start=None, end=None, group=None):
    """Return ordered ``(seq, at, target, action, group)`` match rows."""
    params = (identity, identity, identity, start, start, end, end, group, group)
    return [tuple(row) for row in db.execute(MATCH_SQL, params)]


def aliases_for(db, seqs):
    """Return ``{seq: [command id, ...]}`` with ids ordered per event."""
    result = {seq: [] for seq in seqs}
    if not seqs:
        return result
    placeholders = ','.join('?' for _ in seqs)
    rows = db.execute(
        f'SELECT seq, id FROM command WHERE seq IN ({placeholders}) ORDER BY seq, id',
        list(seqs),
    )
    for seq, command_id in rows:
        result.setdefault(seq, []).append(command_id)
    return result


def fingerprint(rows, aliases):
    """Stable hash of the complete committed match set.

    Covers the ordered event seqs, their minute/target/action projection and
    *every* report number attached to each event, so a late-added report
    number on an already paged event changes the fingerprint.
    """
    material = [
        [seq, at, target, action, aliases.get(seq, [])]
        for seq, at, target, action, _grp in rows
    ]
    canonical = json.dumps(material, sort_keys=True, separators=(',', ':'),
                          ensure_ascii=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def explain(db, sql, params=()):
    """Return the ``EXPLAIN QUERY PLAN`` lines for a statement."""
    return [row[-1] for row in db.execute('EXPLAIN QUERY PLAN ' + sql, params)]
