"""Local temporary-ledger unittest for continuable reservoir intake handover sheets.

Covers every numeric acceptance in the task brief:
* exact maximum-volume first round (P->B 4 mL, Q->A 6 mL = 10 mL, R pending);
* adding a parcel to the same original order and idempotent replay of round 1;
* the chosen exclusive-occupancy policy for legacy ``reservoir admit`` plus
  continuation after a real 2 mL draw (final A=6, B=4, history preserved);
* current-minute residual re-check that expires R at the next minute;
* close releasing pending attachment and the double-attachment invariant;
* whole-round rollback on a mid-round technical failure with same-id retry;
* the CLI business entry point as a subprocess.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from water import audit, operations, store
from water import handover
from water.demo import Scenario

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable or str(Path('/proc/self/exe').resolve())


class HandoverTest(unittest.TestCase):
    def setUp(self):
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(self.directory) / 'handover.sqlite'
        self.book = self.enterContext(store.Book(self.path))
        self.book.init()
        self._counter = 0

    def cid(self, prefix):
        self._counter += 1
        return f'{prefix}-{self._counter}'

    def setup(self, group, kind, target, version, data, at=0):
        request = dict(command=self.cid('setup'), target=target, at=at, version=version,
                       kind=kind, data=data)
        return operations.submit(self.book, group, 'setup', request)

    def op(self, group, operation, target, version, at, **payload):
        identity = self.cid(operation)
        request = dict(command=identity, action=identity, target=target, at=at,
                       version=version, **payload)
        return operations.submit(self.book, group, operation, request), request

    def seed(self, parcel, volume, mass, age_moment, *, waiting, minimum, at=0):
        self.setup('reservoir', 'reservoir_seed', parcel, 'r1',
                   dict(source=f'lot-{parcel}', certificate=f'proof-{parcel}',
                        V=volume, M=mass, A=age_moment, waiting=waiting, minimum=minimum),
                   at=at)

    def build_pqr(self, *, r=None):
        """Two empty cells A cap 6 / B cap 4 with named inlets and an A tap.

        P=4 (may use A or B), Q=6 (A only).  R=2 (A only); the caller can
        override R's handover decay/minimum to model the expiry ledger.
        """
        self.setup('reservoir', 'reservoir', 'r1', 'r1',
                   dict(k=0, minimum=1, maximum_age=999))
        self.setup('reservoir', 'reservoir_cell', 'A', 'r1', dict(capacity=6))
        self.setup('reservoir', 'reservoir_cell', 'B', 'r1', dict(capacity=4))
        self.setup('reservoir', 'port', 'inA', 'r1',
                   dict(use='inlet', open=True, destination='A'))
        self.setup('reservoir', 'port', 'inB', 'r1',
                   dict(use='inlet', open=True, destination='B'))
        self.setup('reservoir', 'port', 'tapA', 'r1',
                   dict(use='tap', open=True, source='A'))
        self.seed('P', 4, 8, 0, waiting=0, minimum=0)
        self.seed('Q', 6, 12, 0, waiting=0, minimum=0)
        r = r or dict(volume=2, mass=4, age=0, waiting=0, minimum=0)
        self.seed('R', r['volume'], r['mass'], r['age'],
                  waiting=r['waiting'], minimum=r['minimum'])

    def open_pqr(self, *, with_r=False, action='open-sheet', command='open-sheet'):
        items = [dict(parcel='P', ports=['inA', 'inB']),
                 dict(parcel='Q', ports=['inA'])]
        if with_r:
            items.append(dict(parcel='R', ports=['inA']))
        request = dict(command=command, action=action, target='sheet1', at=0,
                       version='sheet-v1', items=items)
        return operations.submit(self.book, 'reservoir', 'handover_open', request), request

    def cell(self, key):
        return self.book.get('water_inventory', key)

    def admission_parcels(self):
        return sorted(record['parcel'] for _, record, _ in self.book.items('admission'))

    # -- 1. First-round optimum, append to the same order, replay -------------

    def test_round1_max_packing_append_and_replay_returns_original(self):
        self.build_pqr()  # R exists as a parcel but is not on the sheet yet
        receipt, open_request = self.open_pqr()
        self.assertEqual(receipt['status'], 'success')
        self.assertEqual(receipt['round'], 1)
        self.assertEqual(receipt['selected_total'], 10)
        self.assertEqual([(a['parcel'], a['cell'], a['port'], a['volume'])
                          for a in receipt['admitted']],
                         [('P', 'B', 'inB', 4), ('Q', 'A', 'inA', 6)])
        self.assertEqual(receipt['pending'], [])
        self.assertEqual(self.cell('A')['V'], 6)
        self.assertEqual(self.cell('B')['V'], 4)
        self.assertEqual(self.admission_parcels(), ['P', 'Q'])
        self.assertTrue(audit.audit(self.book)['ok'])

        # Add R (only allowed through A) to the SAME original order.
        add_receipt, _ = self.op('reservoir', 'handover_add', 'sheet1', 'sheet-v1', 0,
                                 items=[dict(parcel='R', ports=['inA'])])
        self.assertEqual(add_receipt['added'], ['R'])
        self.assertEqual(add_receipt['pending'], ['R'])
        order = self.book.get('handover_order', 'sheet1')
        self.assertEqual([(item['parcel'], item['state']) for item in order['items']],
                         [('P', 'admitted'), ('Q', 'admitted'), ('R', 'pending')])
        # Appending is manifest-only: no intake, no clock movement.
        self.assertEqual(self.cell('A')['V'], 6)
        self.assertEqual(self.cell('B')['V'], 4)
        self.assertEqual(self.admission_parcels(), ['P', 'Q'])
        events_before = self.book.db.execute('SELECT COUNT(*) FROM event').fetchone()[0]

        # Reopen the ledger and resend the exact first-round submission.
        with store.Book(self.path) as reopened:
            replay = operations.submit(reopened, 'reservoir', 'handover_open',
                                        dict(open_request))
            self.assertEqual(replay, receipt)
            self.assertEqual(len(reopened.items('admission')), 2)
            self.assertTrue(audit.audit(reopened)['ok'])
        self.assertEqual(self.book.db.execute('SELECT COUNT(*) FROM event').fetchone()[0],
                         events_before)
        self.assertEqual(self.admission_parcels(), ['P', 'Q'])

    # -- 2. Chosen policy: exclusive occupancy, legacy reject then continue -----

    def test_exclusive_policy_legacy_rejected_then_continue_adds_R(self):
        self.build_pqr()
        first, _ = self.open_pqr(with_r=True)
        self.assertEqual(first['selected_total'], 10)
        self.assertEqual([(a['parcel'], a['cell'], a['port']) for a in first['admitted']],
                         [('P', 'B', 'inB'), ('Q', 'A', 'inA')])
        r_pending = [row for row in first['pending'] if row['parcel'] == 'R'][0]
        self.assertTrue(r_pending['eligible'])
        self.assertEqual(r_pending['blockers'], [])
        self.assertEqual(self.cell('A')['V'], 6)
        self.assertEqual(self.cell('B')['V'], 4)

        # Next minute: really draw 2 mL from A's open tap; quality/clock allow it.
        draw, draw_request = self.op('reservoir', 'draw', 'A', 'r1', 1,
                                     volume=2, port='tapA')
        self.assertEqual(draw['status'], 'success')
        self.assertEqual(draw['actual_volume'], 2)
        self.assertEqual(draw['moved']['V'], 2)
        self.assertEqual(self.book.get('draw_event', draw_request['action'])['moved']['V'], 2)
        self.assertEqual(self.cell('A')['V'], 4)

        # Old entrance tries to take the pending R into A: exclusive policy rejects.
        legacy, legacy_request = self.op('reservoir', 'admit', 'A', 'r1', 1,
                                         parcel='R', port='inA')
        self.assertEqual(legacy['status'], 'rejected')
        self.assertEqual(legacy['reason'], 'parcel_handed_over')
        self.assertEqual(legacy['order'], 'sheet1')
        self.assertEqual(legacy['registered_ports'], ['inA'])
        self.assertIn('handover_continue', legacy['hint'])
        self.assertEqual(self.cell('A')['V'], 4)
        self.assertEqual(self.admission_parcels(), ['P', 'Q'])
        self.assertEqual(self.book.db.execute(
            'SELECT COUNT(*) FROM ledger WHERE seq=?', (legacy['seq'],)).fetchone()[0], 0)

        # Continue the original sheet with the new confirmation minute.
        cont, _ = self.op('reservoir', 'handover_continue', 'sheet1', 'sheet-v1', 1)
        self.assertEqual(cont['status'], 'success')
        self.assertEqual(cont['round'], 2)
        self.assertEqual(cont['selected_total'], 2)
        self.assertEqual([(a['parcel'], a['cell'], a['port'], a['volume'])
                          for a in cont['admitted']],
                         [('R', 'A', 'inA', 2)])
        self.assertEqual(cont['pending'], [])

        # Final inventory: A back to 6, B stays 4; P/Q intakes and the draw persist.
        self.assertEqual(self.cell('A')['V'], 6)
        self.assertEqual(self.cell('B')['V'], 4)
        self.assertEqual(self.cell('A')['M'], 12)
        self.assertEqual(self.cell('B')['M'], 8)
        order = self.book.get('handover_order', 'sheet1')
        by_parcel = {item['parcel']: item for item in order['items']}
        for parcel, cell, port in [('P', 'B', 'inB'), ('Q', 'A', 'inA'), ('R', 'A', 'inA')]:
            item = by_parcel[parcel]
            self.assertEqual(item['state'], 'admitted')
            self.assertEqual((item['cell'], item['port']), (cell, port))
            record = self.book.get('admission', item['admission'])
            self.assertEqual(record['parcel'], parcel)
            self.assertEqual(record['cell'], cell)
        self.assertEqual(len(self.book.items('draw_event')), 1)
        self.assertEqual(len(self.book.items('admission')), 3)
        self.assertTrue(audit.audit(self.book)['ok'])

    # -- 3. Expiry ledger: exact threshold at round 1, below limit next minute -

    def test_expired_R_fails_current_handover_recheck_and_stays_pending(self):
        # R starts exactly at the outlet residual limit (M = V*minimum = 2) with
        # strictly positive waiting decay (1 ug/(mL*min)).
        self.build_pqr(r=dict(volume=2, mass=2, age=0, waiting=1, minimum=1))
        first, _ = self.open_pqr(with_r=True)
        r_round1 = [row for row in first['pending'] if row['parcel'] == 'R'][0]
        self.assertTrue(r_round1['eligible'], r_round1)
        self.assertEqual(r_round1['projected'], {'V': 2, 'M': 2, 'A': 0})
        self.assertEqual(first['selected_total'], 10)

        # Free A's capacity with the real 2 mL draw at minute 1.
        draw, _ = self.op('reservoir', 'draw', 'A', 'r1', 1, volume=2, port='tapA')
        self.assertEqual(draw['actual_volume'], 2)
        self.assertEqual(self.cell('A')['V'], 4)

        # Directly continue: the current-minute handover re-check must reject R.
        cont, _ = self.op('reservoir', 'handover_continue', 'sheet1', 'sheet-v1', 1)
        self.assertEqual(cont['selected_total'], 0)
        self.assertEqual(cont['admitted'], [])
        self.assertEqual(len(cont['pending']), 1)
        r_now = cont['pending'][0]
        self.assertEqual(r_now['parcel'], 'R')
        self.assertFalse(r_now['eligible'])
        self.assertEqual(r_now['blockers'], ['low_outlet_residual'])
        self.assertEqual(r_now['projected']['M'], 0)

        # The freed slot does not help: A stays at the post-draw 4 mL.
        self.assertEqual(self.cell('A')['V'], 4)
        self.assertEqual(self.cell('B')['V'], 4)
        self.assertEqual(self.admission_parcels(), ['P', 'Q'])
        # The searched-but-unselected attempt did not consume R, advance its clock
        # or write any ledger entry for the round.
        r_parcel = self.book.get('water_parcel', 'R')
        self.assertEqual((r_parcel['V'], r_parcel['M'], r_parcel['A'], r_parcel['clock']),
                         (2, 2, 0, 0))
        self.assertEqual(self.book.db.execute(
            'SELECT COUNT(*) FROM ledger WHERE seq=?', (cont['seq'],)).fetchone()[0], 0)
        order = self.book.get('handover_order', 'sheet1')
        r_item = next(item for item in order['items'] if item['parcel'] == 'R')
        self.assertEqual(r_item['state'], 'pending')
        self.assertEqual(r_item['last_blockers'], ['low_outlet_residual'])
        self.assertTrue(audit.audit(self.book)['ok'])

    # -- 4. Close releases attachment; double attachment is rejected ------------

    def test_close_releases_pending_and_keeps_history_traceable(self):
        self.setup('reservoir', 'reservoir', 'r1', 'r1',
                   dict(k=0, minimum=0, maximum_age=999))
        self.setup('reservoir', 'reservoir_cell', 'A', 'r1', dict(capacity=6))
        self.setup('reservoir', 'port', 'inA', 'r1',
                   dict(use='inlet', open=True, destination='A'))
        self.setup('reservoir', 'port', 'tapA', 'r1',
                   dict(use='tap', open=True, source='A'))
        self.seed('X', 6, 12, 0, waiting=0, minimum=0)
        self.seed('Y', 2, 4, 0, waiting=0, minimum=0)
        first, _ = self.op('reservoir', 'handover_open', 'sheet1', 'sheet-v1', 0,
                           items=[dict(parcel='X', ports=['inA']),
                                  dict(parcel='Y', ports=['inA'])])
        self.assertEqual([a['parcel'] for a in first['admitted']], ['X'])
        self.assertEqual([p['parcel'] for p in first['pending']], ['Y'])

        closed, _ = self.op('reservoir', 'handover_close', 'sheet1', 'sheet-v1', 1)
        self.assertEqual(closed['status'], 'closed')
        self.assertEqual([row['parcel'] for row in closed['released']], ['Y'])
        self.assertEqual([row['parcel'] for row in closed['admitted']], ['X'])
        self.assertEqual(self.book.get('handover_order', 'sheet1')['status'], 'closed')

        # The attachment is gone: the legacy procedure works again for Y once
        # capacity is freed by a real draw of X.
        draw, _ = self.op('reservoir', 'draw', 'A', 'r1', 2, volume=4, port='tapA')
        self.assertEqual(draw['actual_volume'], 4)
        legacy, _ = self.op('reservoir', 'admit', 'A', 'r1', 2,
                            parcel='Y', port='inA')
        self.assertEqual(legacy['status'], 'success')
        self.assertEqual(legacy['moved']['V'], 2)
        self.assertEqual(self.cell('A')['V'], 4)
        self.assertEqual(handover.pending_orders_for_parcel(self.book, 'Y'), [])
        self.assertEqual(len(self.book.items('admission')), 2)
        # X's handover admission remains traceable on the closed sheet.
        x_item = next(i for i in self.book.get('handover_order', 'sheet1')['items']
                      if i['parcel'] == 'X')
        self.assertEqual(self.book.get('admission', x_item['admission'])['parcel'], 'X')
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_pending_parcel_cannot_attach_to_two_open_orders(self):
        self.setup('reservoir', 'reservoir', 'r1', 'r1',
                   dict(k=0, minimum=0, maximum_age=999))
        self.setup('reservoir', 'reservoir_cell', 'A', 'r1', dict(capacity=5))
        self.setup('reservoir', 'port', 'inA', 'r1',
                   dict(use='inlet', open=True, destination='A'))
        self.seed('Z', 10, 20, 0, waiting=0, minimum=0)
        first, _ = self.op('reservoir', 'handover_open', 'sheet1', 'sheet-v1', 0,
                           items=[dict(parcel='Z', ports=['inA'])])
        self.assertEqual(first['selected_total'], 0)
        self.assertEqual(first['pending'][0]['blockers'], ['cell_capacity'])

        duplicate, _ = self.op('reservoir', 'handover_open', 'sheet2', 'sheet-v2', 0,
                               items=[dict(parcel='Z', ports=['inA'])])
        self.assertEqual(duplicate['status'], 'rejected')
        self.assertEqual(duplicate['reason'], 'parcel_handed_over')
        self.assertEqual(duplicate['order'], 'sheet1')
        self.assertFalse(any(oid == 'sheet2' for oid, _, _ in self.book.items('handover_order')))

        legacy, _ = self.op('reservoir', 'admit', 'A', 'r1', 0, parcel='Z', port='inA')
        self.assertEqual(legacy['reason'], 'parcel_handed_over')

        closed, _ = self.op('reservoir', 'handover_close', 'sheet1', 'sheet-v1', 1)
        self.assertEqual([r['parcel'] for r in closed['released']], ['Z'])
        # After release a new sheet may attach Z (it will still miss capacity).
        second, _ = self.op('reservoir', 'handover_open', 'sheet2', 'sheet-v2', 1,
                            items=[dict(parcel='Z', ports=['inA'])])
        self.assertEqual(second['status'], 'success')
        self.assertEqual(second['pending'][0]['parcel'], 'Z')
        self.assertTrue(audit.audit(self.book)['ok'])

    # -- 5. Deterministic tie-break and unified dispatcher --------------------

    def test_equal_volume_tie_uses_repeatable_lexicographic_choice(self):
        cells = ['A', 'B']
        free = {'A': 4, 'B': 4}
        items = [dict(parcel='X', volume=4, options=[
            dict(port='pA', cell='A', blockers=[]),
            dict(port='pB', cell='B', blockers=[])])]
        total, decision = handover.solve_packing(items, cells, free)
        self.assertEqual(total, 4)
        self.assertEqual(decision, [('X', 'A', 'pA')])
        again_total, again_decision = handover.solve_packing(items, cells, free)
        self.assertEqual((again_total, again_decision), (total, decision))

    def test_unified_handover_dispatcher_modes(self):
        self.build_pqr()
        opened = operations.submit(self.book, 'reservoir', 'handover', dict(
            command='u-open', action='u-open', target='u-sheet', at=0,
            version='u-v1', mode='open',
            items=[dict(parcel='P', ports=['inB']), dict(parcel='Q', ports=['inA'])]))
        self.assertEqual(opened['selected_total'], 10)
        continued = operations.submit(self.book, 'reservoir', 'handover', dict(
            command='u-cont', action='u-cont', target='u-sheet', at=1,
            version='u-v1', mode='continue'))
        self.assertEqual(continued['round'], 2)
        closed = operations.submit(self.book, 'reservoir', 'handover', dict(
            command='u-close', action='u-close', target='u-sheet', at=2,
            version='u-v1', mode='close'))
        self.assertEqual(closed['status'], 'closed')
        self.assertTrue(audit.audit(self.book)['ok'])

    # -- 5b. Real contact-corridor parcels go through the contact projection ----

    def test_handover_round_for_contact_qualified_parcels(self):
        # Reservoir side with the brief's cell/port layout (unprefixed ids).
        self.setup('reservoir', 'reservoir', 'r1', 'r1',
                   dict(k=0, minimum=0, maximum_age=999))
        self.setup('reservoir', 'reservoir_cell', 'A', 'r1', dict(capacity=6))
        self.setup('reservoir', 'reservoir_cell', 'B', 'r1', dict(capacity=4))
        self.setup('reservoir', 'port', 'inA', 'r1',
                   dict(use='inlet', open=True, destination='A'))
        self.setup('reservoir', 'port', 'inB', 'r1',
                   dict(use='inlet', open=True, destination='B'))
        # Contact side under its own scenario prefix, one lane shared sequentially.
        s = Scenario(self.book, 'hoct')
        s.contact_setup(waiting=0, minimum=1, ct=12)
        s.seed('contact_seed', 'P', 4, 0, 0, demand=10)
        s.call('contact', 'receive', 'P', 0, 'c1', lane=s.key('lane'))
        s.call('contact', 'dose', 'P', 0, 'c1', batch=s.key('drug'), volume=1)
        s.call('contact', 'advance', 'P', 2, 'c1', segment='x', start=0, end=2,
               mode='flow', flow=10)
        s.call('contact', 'advance', 'P', 4, 'c1', segment='y', start=2, end=4,
               mode='flow', flow=10)
        assess_p = s.call('contact', 'assess', 'P', 4, 'c1')
        self.assertTrue(assess_p['qualified'], assess_p)
        # Q follows on the released lane, minutes 4..8.
        s.seed('contact_seed', 'Q', 6, 0, 0, demand=10)
        s.call('contact', 'receive', 'Q', 4, 'c1', lane=s.key('lane'))
        s.call('contact', 'dose', 'Q', 4, 'c1', batch=s.key('drug'), volume=1)
        s.call('contact', 'advance', 'Q', 6, 'c1', segment='x', start=4, end=6,
               mode='flow', flow=10)
        s.call('contact', 'advance', 'Q', 8, 'c1', segment='y', start=6, end=8,
               mode='flow', flow=10)
        assess_q = s.call('contact', 'assess', 'Q', 8, 'c1')
        self.assertTrue(assess_q['qualified'], assess_q)

        receipt, _ = self.op('reservoir', 'handover_open', 'sheet-ct', 'sheet-ct-v1', 8,
                              items=[dict(parcel=s.key('P'), ports=['inA', 'inB']),
                                     dict(parcel=s.key('Q'), ports=['inA'])])
        self.assertEqual(receipt['selected_total'], 10)
        self.assertEqual([(a['parcel'].split(':')[-1], a['cell'], a['port'], a['volume'])
                          for a in receipt['admitted']],
                         [('P', 'B', 'inB', 4), ('Q', 'A', 'inA', 6)])
        for admitted in receipt['admitted']:
            self.assertIn('attempt', admitted['evidence'])  # contact recheck evidence
        self.assertEqual(self.cell('A')['V'], 6)
        self.assertEqual(self.cell('B')['V'], 4)
        p_parcel = self.book.get('water_parcel', s.key('P'))
        self.assertEqual(self.book.get('path_attempt', p_parcel['attempt'])['state'],
                         'admitted')
        self.assertTrue(audit.audit(self.book)['ok'])

    # -- 6. Mid-round technical failure rolls the whole round back ------------

    def test_fault_mid_round_rolls_back_and_same_identity_retries(self):
        self.build_pqr()
        baseline = audit.audit(self.book)
        open_request = dict(command='fault-open', action='fault-open', target='sheet1',
                            at=0, version='sheet-v1',
                            items=[dict(parcel='P', ports=['inA', 'inB']),
                                   dict(parcel='Q', ports=['inA'])])
        stages = []

        def interrupt(stage):
            if stage == 'after_handover_admission':
                stages.append(stage)
                raise RuntimeError('simulated handover interruption')

        with store.Book(self.path, checkpoint=interrupt) as fault_book:
            with self.assertRaisesRegex(RuntimeError, 'simulated handover interruption'):
                operations.submit(fault_book, 'reservoir', 'handover_open', open_request)
        self.assertEqual(len(stages), 1)
        self.assertEqual(audit.audit(self.book), baseline)
        self.assertEqual(self.book.db.execute(
            'SELECT COUNT(*) FROM handover_order').fetchone()[0], 0)
        self.assertEqual(len(self.book.items('admission')), 0)
        self.assertEqual(self.cell('A')['V'], 0)
        self.assertEqual(self.cell('B')['V'], 0)

        # Same command/action identity retried on a fresh connection succeeds.
        with store.Book(self.path) as retry_book:
            receipt = operations.submit(retry_book, 'reservoir', 'handover_open',
                                        dict(open_request))
        self.assertEqual(receipt['selected_total'], 10)
        self.assertEqual([(a['parcel'], a['cell']) for a in receipt['admitted']],
                         [('P', 'B'), ('Q', 'A')])
        self.assertEqual(len(self.book.items('admission')), 2)
        self.assertTrue(audit.audit(self.book)['ok'])

    # -- 7. CLI entry point as a subprocess against a local temp ledger -------

    def write_file(self, name, payload):
        path = Path(self.directory) / name
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    def run_cli(self, *args):
        proc = subprocess.run(
            [PYTHON, '-B', '-m', 'water', '--db', str(self.path), *args],
            check=False, capture_output=True, text=True, cwd=ROOT, timeout=30)
        self.assertEqual(proc.stderr, '', proc.stderr)
        return proc

    def test_cli_handover_open_draw_reject_continue_and_audit(self):
        self.build_pqr()
        open_file = self.write_file('open.json', dict(
            command='cli-open', action='cli-open', target='cli-sheet', at=0,
            version='cli-v1',
            items=[dict(parcel='P', ports=['inA', 'inB']),
                   dict(parcel='Q', ports=['inA']),
                   dict(parcel='R', ports=['inA'])]))
        proc = self.run_cli('reservoir', 'handover_open', '--file', str(open_file))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        opened = json.loads(proc.stdout)
        self.assertEqual(opened['selected_total'], 10)
        self.assertEqual({a['parcel']: (a['cell'], a['port']) for a in opened['admitted']},
                         {'P': ('B', 'inB'), 'Q': ('A', 'inA')})
        self.assertEqual([p['parcel'] for p in opened['pending']], ['R'])

        draw_file = self.write_file('draw.json', dict(
            command='cli-draw', action='cli-draw', target='A', at=1, version='r1',
            volume=2, port='tapA'))
        proc = self.run_cli('reservoir', 'draw', '--file', str(draw_file))
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(json.loads(proc.stdout)['actual_volume'], 2)

        legacy_file = self.write_file('legacy.json', dict(
            command='cli-legacy', action='cli-legacy', target='A', at=1, version='r1',
            parcel='R', port='inA'))
        proc = self.run_cli('reservoir', 'admit', '--file', str(legacy_file))
        self.assertEqual(proc.returncode, 2)
        rejected = json.loads(proc.stdout)
        self.assertEqual(rejected['reason'], 'parcel_handed_over')
        self.assertEqual(rejected['order'], 'cli-sheet')

        continue_file = self.write_file('continue.json', dict(
            command='cli-cont', action='cli-cont', target='cli-sheet', at=1,
            version='cli-v1'))
        proc = self.run_cli('reservoir', 'handover_continue', '--file', str(continue_file))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        continued = json.loads(proc.stdout)
        self.assertEqual(continued['selected_total'], 2)
        self.assertEqual([(a['parcel'], a['cell'], a['volume']) for a in continued['admitted']],
                         [('R', 'A', 2)])

        proc = self.run_cli('audit')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertTrue(report['ok'], report['discrepancies'])
        self.assertEqual(self.cell('A')['V'], 6)
        self.assertEqual(self.cell('B')['V'], 4)

        show_proc = self.run_cli('reservoir', 'show', '--kind', 'handover_order',
                                 '--id', 'cli-sheet')
        self.assertEqual(show_proc.returncode, 0, show_proc.stderr)
        shown = json.loads(show_proc.stdout)
        self.assertEqual(shown['objects'][0]['id'], 'cli-sheet')
        # Only the two order-target commands (open, continue) carry the sheet id;
        # the draw and the rejected legacy admit target cell A.
        self.assertEqual([r['operation'] for r in shown['receipts']],
                         ['handover_open', 'handover_continue'])


if __name__ == '__main__':
    unittest.main()
