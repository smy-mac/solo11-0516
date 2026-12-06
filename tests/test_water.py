import json
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from water import audit, backwash, contact, dosing, filtration, inventory, operations, ports, store
from water.demo import SCENARIOS, Scenario, demo

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable or str(Path('/proc/self/exe').resolve())


class WaterTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'water.sqlite'
        self.book = self.enterContext(store.Book(self.path))
        self.book.init()
        self.s = Scenario(self.book, 'fixture')

    def state(self, kind, name):
        return self.book.get(kind, self.s.key(name))

    def command(self, action, target, version, at, **payload):
        return dict(command=action, action=action, target=self.s.key(target),
                    version=self.s.key(version), at=at, **payload)

    def submit(self, group, action, request):
        return operations.submit(self.book, group, action, request)

    def test_00_imported_modules(self):
        for module in (audit, backwash, contact, dosing, filtration, inventory, operations, ports, store):
            print(f'{module.__name__}.__file__ = {module.__file__}', flush=True)
            self.assertTrue(Path(module.__file__).resolve().is_relative_to(ROOT))

    def test_independent_and_linked_replays(self):
        for name in SCENARIOS:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'fresh.sqlite'
                with store.Book(path) as book:
                    book.init()
                    first = demo(book, name)
                    baseline = audit.audit(book)
                    self.assertTrue(first['ok'], first['discrepancies'])
                with store.Book(path) as book:
                    book.init()
                    self.assertEqual(first, demo(book, name))
                    self.assertEqual(baseline, audit.audit(book))
                    receipts = first['receipts']
                    self.assertEqual([r['seq'] for r in receipts], list(range(1, len(receipts) + 1)))
                    if 'failure' in name or 'recovery' in name or 'stale' in name:
                        self.assertTrue(any(r['status'] == 'rejected' for r in receipts))
                    if name.startswith('filter-to-tap'):
                        self.assertEqual(receipts[-1]['moved']['V'], 5)
                        self.assertEqual(len(book.items('admission')), 1)
                    if name.startswith('wash-loop'):
                        self.assertEqual(receipts[-1]['H'], 12)
                        self.assertEqual(book.get('washwater_basin', name + ':waste')['V'], 4)
                    if name == 'cell-reopen':
                        self.assertEqual(receipts[-1]['before'], dict(V=20, M=40, A=60))

    def test_filter_interval_and_wash_obligations(self):
        s = self.s
        s.filter_setup(capacity=20)
        self.assertEqual(s.run(volume=11, expect='head_limit')['upper_volume'], 10)
        self.assertEqual(self.state('filter_cell', 'sand')['clock'], 0)
        self.assertEqual(s.run()['H'], 12)
        self.assertEqual(s.wash(1, 2, expect='weak_wash')['intensity'], Fraction(1, 2))
        first = s.wash(3, 4)
        self.assertEqual((first['removed'], first['S'], first['H'], first['earliest_recover']), (4, 6, 8, 7))
        second = s.call('filter', 'backwash', 'sand', 7, 'w1', cycle=s.key('cycle'),
                        start=6, end=7, volume=2, basin=s.key('waste'), source=s.key('truck'))
        self.assertEqual(second['continuous'], 1)
        s.recover(10, 'wash_incomplete')
        self.assertEqual(self.state('filter_cell', 'sand')['clock'], 7)
        last = s.call('filter', 'backwash', 'sand', 8, 'w1', cycle=s.key('cycle'),
                      start=7, end=8, volume=2, basin=s.key('waste'), source=s.key('truck'))
        self.assertEqual(last['continuous'], 2)
        s.recover(9, 'settling')
        s.recover(10)
        self.assertEqual(self.state('washwater_basin', 'waste')['V'], 10)

    def test_contact_dwell_fractional_and_cross_zero(self):
        s = self.s
        s.contact_setup(minimum=0, ct=dict(n=1, d=2), cross_zero=True)
        s.seed('contact_seed', 'p', 10, 10, 0, demand=0)
        s.receive(0)
        s.flow('x', 0, 1, expect='unproved_occupancy', mode='dwell', flow=0)
        s.flow('x', 0, 0, mode='enter', flow=0)
        half = dict(n=1, d=2)
        first = s.flow('x', 0, half, mode='dwell', flow=0, at=1)
        self.assertEqual((first['CT'], first['M']), (Fraction(3, 8), 5))
        s.flow('x', 0, 3, expect='interval_already_settled')
        s.flow('x', half, dict(n=7, d=2), at=4)
        result = s.call('contact', 'assess', 'p', 4, 'c1')
        self.assertEqual((result['CT'], result['M'], result['A']), (Fraction(1, 2), 0, 40))
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_frozen_versions_and_rejected_clock(self):
        s = self.s
        s.reservoir_setup(k=1, minimum=2, maximum_age=20)
        s.admitted_seed('one', 10, 50, 0)
        s.setup('reservoir', 'reservoir', 'r2', 'r2', k=0, minimum=2, maximum_age=20)
        s.draw(4, 1, expect='low_residual')
        self.assertEqual(self.state('water_inventory', 'A')['clock'], 0)
        projected = audit.show(self.book, kind='reservoir_cell', identity=s.key('A'), at=2)['objects'][0]
        self.assertEqual((projected['residual'], projected['mean_age']), (3, 2))
        self.assertEqual(self.state('water_inventory', 'A')['clock'], 0)
        switched = s.call('reservoir', 'switch', 'A', 2, 'r1', new_version=s.key('r2'))
        self.assertEqual(switched['balance'], dict(V=10, M=30, A=20))
        s.draw(4, 1, expect='version_mismatch')
        draw = s.call('reservoir', 'draw', 'A', 4, 'r2', volume=1, port=s.key('tap'))
        self.assertEqual(draw['moved'], dict(V=1, M=3, A=4))
        self.assertEqual(self.state('reservoir_cell', 'B')['version'], s.key('r1'))

    def test_identity_repeats_and_source_collision(self):
        s = self.s
        s.filter_setup()
        request = self.command('actual-run', 'sand', 'f1', 1, start=0, end=1, volume=1, flow=1,
                               concentration=dict(n=2, d=2), parcel=s.key('p'))
        first = self.submit('filter', 'run', request)
        alias = dict(request, command='second-envelope', concentration=dict(n=1, d=1))
        self.assertEqual(first, self.submit('filter', 'run', alias))
        with self.assertRaisesRegex(store.Reject, 'identity_conflict'):
            self.submit('filter', 'run', dict(alias, volume=2))
        self.assertEqual(self.state('filter_cell', 'sand')['S'], 1)
        s.reservoir_setup()
        s.call('reservoir', 'setup', 'forged', 1, 'r1', kind='reservoir_seed', expect='duplicate_source',
               data=dict(source=s.key('p'), certificate=s.key('proof'), V=1, M=5, A=0, waiting=0, minimum=0))
        self.assertEqual(len(self.book.items('water_parcel')), 1)

    def test_port_locality_quality_and_transfer(self):
        s = self.s
        s.reservoir_setup()
        s.admitted_seed('aged', 10, 30, 50)
        s.admitted_seed('low', 30, 30, 0, 'B', 'in-B')
        self.assertEqual(s.draw(0, 1, expect='high_age')['blockers'], ['high_age'])
        self.assertEqual(s.draw(0, 1, 'B', 'tap-B', 'low_residual')['blockers'], ['low_residual'])
        s.admitted_seed('fresh', 10, 30, 0)
        moved = s.call('reservoir', 'transfer', 'A', 0, 'r1', destination=s.key('B'), port=s.key('AB'), volume=1)
        self.assertEqual(moved['debit'], dict(V=1, M=3, A=Fraction(5, 2)))
        self.assertEqual(moved['credit'], moved['debit'])
        s.call('reservoir', 'valve', 'tap', 0, 'r1', open=False)
        s.draw(0, 1, expect='port_closed')
        self.assertEqual(self.state('water_inventory', 'B')['V'], 31)
        self.assertTrue(audit.audit(self.book)['ok'])

    def wash_setup(self):
        s = self.s
        s.filter_setup()
        s.reservoir_setup(minimum=0, maximum_age=30)
        s.admitted_seed('one', 4, 4, 0)
        s.run()
        wash = self.command('wash-act', 'sand', 'w1', 3, cycle=s.key('cycle'), start=1, end=3,
                            volume=4, basin=s.key('waste'), cell=s.key('A'), port=s.key('wash'))
        draw = self.command('draw-act', 'A', 'r1', 3, volume=4, port=s.key('tap'))
        return wash, draw

    def test_storage_interruption_rolls_back_and_same_action_retries(self):
        wash, _ = self.wash_setup()

        def interrupt(stage):
            self.assertEqual(stage, 'after_wash_withdrawal')
            raise RuntimeError('simulated interruption')

        baseline = audit.audit(self.book)
        with store.Book(self.path, checkpoint=interrupt) as book:
            with self.assertRaisesRegex(RuntimeError, 'simulated interruption'):
                operations.submit(book, 'filter', 'backwash', wash)
        self.assertEqual(baseline, audit.audit(self.book))
        with store.Book(self.path) as reopened:
            receipt = operations.submit(reopened, 'filter', 'backwash', wash)
        self.assertEqual(receipt['actual_volume'], 4)
        self.assertEqual(self.state('washwater_basin', 'waste')['M'], 4)
        self.assertEqual(self.state('water_inventory', 'A')['V'], 0)
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_two_process_orders_and_wash_continuation(self):
        for wash_first in (False, True):
            with self.subTest(wash_first=wash_first), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'race.sqlite'
                with store.Book(path) as book:
                    book.init()
                    s = Scenario(book, 'race')
                    s.filter_setup()
                    s.reservoir_setup(minimum=0, maximum_age=30)
                    s.admitted_seed('one', 4, 4, 0)
                    s.run()
                    wash = dict(command='wash', action='wash', target=s.key('sand'), version=s.key('w1'),
                                at=3, start=1, end=3, cycle=s.key('cycle'), volume=4, basin=s.key('waste'),
                                cell=s.key('A'), port=s.key('wash'))
                    draw = dict(command='draw', action='draw', target=s.key('A'), version=s.key('r1'), at=3,
                                volume=4, port=s.key('tap'))
                    requests = [('filter', 'backwash', wash), ('reservoir', 'draw', draw)]
                    if not wash_first:
                        requests.reverse()
                    results = []
                    for group, operation, request in requests:
                        filename = Path(directory) / f'{operation}.json'
                        filename.write_text(json.dumps(request))
                        process = subprocess.run([PYTHON, '-B', '-m', 'water', '--db', str(path), group,
                                                  operation, '--file', str(filename)], check=False,
                                                 capture_output=True, text=True, cwd=ROOT)
                        results.append((process.returncode, json.loads(process.stdout)))
                    self.assertEqual([r[0] for r in results], [0, 2])
                    self.assertEqual([r[1]['actual_volume'] for r in results], [4, 0])
                    self.assertEqual(book.get('washwater_basin', s.key('waste'))['V'], 4 if wash_first else 0)
                    if not wash_first:
                        self.assertEqual(len(book.items('wash_event')), 0)
                        s.admitted_seed('replacement', 4, 4, 0, at=3)
                        s.wash(3, 4, cell=True)
                    s.recover(5 if wash_first else 7)
                    self.assertEqual(book.get('filter_cell', s.key('sand'))['state'], 'ready')
                    self.assertTrue(audit.audit(book)['ok'])

    def test_simultaneous_writers_serialize(self):
        wash, draw = self.wash_setup()
        programs = []
        self.book.db.execute('BEGIN IMMEDIATE')
        try:
            for group, operation, request in [('filter', 'backwash', wash), ('reservoir', 'draw', draw)]:
                filename = self.path.parent / f'{operation}.json'
                filename.write_text(json.dumps(request))
                programs.append(subprocess.Popen([PYTHON, '-B', '-m', 'water', '--db', str(self.path),
                                                  group, operation, '--file', str(filename)],
                                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                                 text=True, cwd=ROOT))
        finally:
            self.book.db.rollback()
        results = []
        for program in programs:
            stdout, stderr = program.communicate(timeout=20)
            self.assertEqual(stderr, '')
            results.append((program.returncode, json.loads(stdout)))
        self.assertEqual(sorted(code for code, _ in results), [0, 2])
        accepted = [r for code, r in results if code == 0][0]
        refused = [r for code, r in results if code == 2][0]
        self.assertLess(accepted['seq'], refused['seq'])
        self.assertEqual(self.state('washwater_basin', 'waste')['V'], 4 if accepted['group'] == 'filter' else 0)
        self.assertEqual(self.state('water_inventory', 'A')['V'], 0)
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_observation_plan_and_frozen_filter(self):
        s = self.s
        s.filter_setup()
        s.run()
        s.setup('filter', 'filter', 'new', 'new', H0=1, a=2, Hmax=30, demand=0)
        for operation in ('observe', 'plan'):
            payload = dict(command=operation, target=s.key('sand'), version=s.key('f1'), at=20,
                           entity='filter_cell', data={'note': 'synthetic'})
            if operation == 'observe':
                payload['measured'] = 0
            self.assertEqual(self.submit('filter', operation, payload)['status'], 'success')
        self.assertEqual(self.state('filter_cell', 'sand')['clock'], 1)
        self.assertEqual(self.state('filter_cell', 'sand')['H'], 12)
        s.wash(1, 4)
        s.recover(5)
        self.assertEqual(s.run(5, 4, parcel='next')['H'], 12)


def handover_requests(policy):
    """Replayable shift record for the temporary-calibration handover.

    Two stoppages S=1 then S=2, registered ranges H0 in [2,4], a in [1,2].
    The H=21/4 late reading contradicts the already accepted H=6 reading and
    must stay rejected.  Production verdicts then follow the chosen daily
    policy, followed by a wash and the two recovery attempts.
    """
    prefix = f'handover-{policy}'
    requests = []

    def setup(kind, target, version, data):
        requests.append(dict(command=f'{prefix}-setup-{kind}-{target}', group='filter',
                             operation='setup', target=target, at=0,
                             version=version, kind=kind, data=data))

    def call(command, group, operation, target, at, version, **payload):
        requests.append(dict(command=f'{prefix}-{command}', group=group, operation=operation,
                             target=target, at=at, version=version, **payload))

    setup('filter', 'f1', 'f1', dict(H0=2, a=1, Hmax=10, demand=1))
    setup('wash', 'w1', 'w1', dict(Srestore=2, area=2, Imin=1, b=2, continuous=1, settle=1))
    setup('filter_cell', 'sand', 'f1', dict(S=0))
    setup('washwater_basin', 'waste', 'w1', dict(capacity=40))
    setup('wash_source', 'truck', 'w1', dict(source=f'{prefix}-lot',
                                              certificate=f'{prefix}-proof', V=40, M=0))
    call('enable', 'filter', 'calibrate', 'sand', 0, 'f1',
         data=dict(kind='enable', policy=policy, H0=dict(lo=2, hi=4), a=dict(lo=1, hi=2)))
    # first real filtration: S 0 -> 1, one stopped-flow minute before the next run
    call('run-1', 'filter', 'run', 'sand', 2, 'f1', action=f'{prefix}-run-1',
         start=0, end=1, flow=1, volume=1, concentration=1, parcel=f'{prefix}-p1')
    # second real filtration: S 1 -> 2
    call('run-2', 'filter', 'run', 'sand', 4, 'f1', action=f'{prefix}-run-2',
         start=3, end=4, flow=1, volume=1, concentration=1, parcel=f'{prefix}-p2')
    # accepted reading from the second stoppage, H=6
    call('read-2', 'filter', 'calibrate', 'sand', 5, 'f1',
         data=dict(kind='reading', ref=f'{prefix}-run-2', minute=5, H=dict(lo=6, hi=6)))
    # late reading from the first stoppage: viable alone, jointly demands a=3/4
    call('read-1-late', 'filter', 'calibrate', 'sand', 5, 'f1',
         data=dict(kind='reading', ref=f'{prefix}-run-1', minute=2,
                   H=dict(lo=dict(n=21, d=4), hi=dict(n=21, d=4))))
    # 3 mL must be refused under either policy without moving the cell clock
    call('run-3-try', 'filter', 'run', 'sand', 6, 'f1', action=f'{prefix}-run-3-try',
         start=5, end=6, flow=3, volume=3, concentration=1, parcel=f'{prefix}-p3')
    volume = 2 if policy == 'joint' else 1
    call('run-signed', 'filter', 'run', 'sand', 8, 'f1', action=f'{prefix}-run-signed',
         start=6, end=7, flow=volume, volume=volume, concentration=1, parcel=f'{prefix}-p4')
    # one effective one-minute wash removes two solids
    call('wash', 'filter', 'backwash', 'sand', 15, 'w1', action=f'{prefix}-wash',
         cycle=f'{prefix}-cycle', start=14, end=15, volume=2,
         basin='waste', source='truck')
    # first recovery attempt: no reading attributed to this wash segment yet
    call('recover-empty', 'filter', 'recover', 'sand', 16, 'w1',
         action=f'{prefix}-recover-empty', cycle=f'{prefix}-cycle')
    # reading at settle completion: H=6 when S=2 (joint), H=5 when S=1 (box)
    call('read-wash', 'filter', 'calibrate', 'sand', 16, 'f1',
         data=dict(kind='reading', ref=f'{prefix}-wash', minute=16,
                   H=dict(lo=6 if policy == 'joint' else 5,
                          hi=6 if policy == 'joint' else 5)))
    call('recover-ok', 'filter', 'recover', 'sand', 16, 'w1',
         action=f'{prefix}-recover-ok', cycle=f'{prefix}-cycle')
    return requests


def play_handover(book, policy):
    receipts = []
    snapshots = {}
    for request in handover_requests(policy):
        request = dict(request)
        group, operation = request.pop('group'), request.pop('operation')
        receipts.append(operations.submit(book, group, operation, request))
        if request['command'].endswith('run-3-try'):
            snapshots['refusal'] = dict(
                clock=book.get('filter_cell', 'sand')['clock'],
                filter_runs=len(book.items('filter_run')),
                parcels=len(book.items('water_parcel')))
        if request['command'].endswith('recover-empty'):
            snapshots['recover_empty'] = dict(
                state=book.get('filter_cell', 'sand')['state'],
                parcels=len(book.items('water_parcel')),
                basin_V=book.get('washwater_basin', 'waste')['V'],
                basin_S=book.get('washwater_basin', 'waste')['S'])
    return receipts, snapshots


class TemporaryCalibrationTest(unittest.TestCase):
    POLICIES = ('joint', 'box')

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / 'handover.sqlite'
        self.book = self.enterContext(store.Book(self.path))
        self.book.init()

    def test_handover_verdicts_for_both_policies(self):
        for policy in self.POLICIES:
            with self.subTest(policy=policy):
                path = self.path.parent / f'handover-{policy}.sqlite'
                with store.Book(path) as book:
                    book.init()
                    receipts, snapshots = play_handover(book, policy)
                    marker = f'handover-{policy}-'
                    by_suffix = {r['command'][len(marker):]: r for r in receipts}
                    signed_volume = 2 if policy == 'joint' else 1
                    solids = 2 + signed_volume
                    # the late reading is rejected but remains queryable as a receipt
                    conflict = by_suffix['read-1-late']
                    self.assertEqual((conflict['status'], conflict['reason']),
                                     ('rejected', 'conflicting_reading'))
                    self.assertEqual(conflict['evidence'], 1)
                    self.assertEqual(conflict['S'], 1)
                    self.assertEqual(conflict['H']['lo'], Fraction(21, 4))
                    history = {r['command']: r for r in audit.history(book)}
                    self.assertIn(f'handover-{policy}-read-1-late', history)
                    refused = by_suffix['run-3-try']
                    self.assertEqual((refused['status'], refused['reason']),
                                     ('rejected', 'head_limit'))
                    self.assertEqual(refused['upper_volume'], signed_volume)
                    expected_upper = 12 if policy == 'joint' else 14
                    self.assertEqual(refused['head_upper'], expected_upper)
                    # the over-limit refusal neither advances the cell clock nor books a run
                    self.assertEqual(snapshots['refusal'],
                                     dict(clock=by_suffix['run-2']['at'],
                                          filter_runs=2, parcels=2))
                    # signed batch and wash-due transition
                    signed = by_suffix['run-signed']
                    self.assertEqual(signed['status'], 'success')
                    self.assertEqual((signed['volume'], signed['S'], signed['state']),
                                     (signed_volume, solids, 'wash_due'))
                    self.assertEqual(signed['evidence']['readings'], 1)
                    self.assertEqual(signed['evidence']['policy'], policy)
                    # wash books water and solids regardless of the earlier refusal
                    wash = by_suffix['wash']
                    self.assertEqual((wash['removed'], wash['S'], wash['continuous']),
                                     (2, solids - 2, 1))
                    self.assertEqual(book.get('washwater_basin', 'waste')['V'], 2)
                    self.assertEqual(book.get('washwater_basin', 'waste')['S'], 2)
                    # first recovery lacks this-segment reading; booked wash stays intact
                    empty = by_suffix['recover-empty']
                    self.assertEqual((empty['status'], empty['reason']),
                                     ('rejected', 'missing_calibration_reading'))
                    self.assertEqual(empty['ref'], f'handover-{policy}-wash')
                    self.assertEqual((empty['settle_from'], empty['settle_deadline']), (15, 16))
                    self.assertEqual(snapshots['recover_empty'],
                                     dict(state='recovering', parcels=3, basin_V=2, basin_S=2))
                    # the settle reading is accepted and the second recovery restarts service
                    reading = by_suffix['read-wash']
                    self.assertEqual(reading['status'], 'success')
                    self.assertEqual(reading['evidence']['S'], solids - 2)
                    recovered = by_suffix['recover-ok']
                    self.assertEqual((recovered['status'], recovered['state']),
                                     ('success', 'ready'))
                    self.assertEqual(recovered['evidence']['reading']['ref'],
                                     f'handover-{policy}-wash')
                    self.assertTrue(audit.audit(book)['ok'])

    def test_rejected_conflict_survives_reopen(self):
        path = self.path.parent / 'reopen.sqlite'
        with store.Book(path) as book:
            book.init()
            for request in handover_requests('joint'):
                request = dict(request)
                group, operation = request.pop('group'), request.pop('operation')
                operations.submit(book, group, operation, request)
                if request['command'] == 'handover-joint-read-1-late':
                    break
        with store.Book(path) as reopened:
            reopened.init()
            cal = reopened.get('calibration', 'sand')
            self.assertEqual(len(cal['readings']), 1)
            self.assertEqual(cal['readings'][0]['ref'], 'handover-joint-run-2')
            conflict = next(r for r in audit.history(reopened)
                            if r['command'] == 'handover-joint-read-1-late')
            self.assertEqual((conflict['status'], conflict['reason']),
                             ('rejected', 'conflicting_reading'))
            # replaying the identical late envelope returns the stored receipt
            replay = next(request for request in handover_requests('joint')
                          if request['command'] == 'handover-joint-read-1-late')
            replay = dict(replay)
            group, operation = replay.pop('group'), replay.pop('operation')
            repeated = operations.submit(reopened, group, operation, replay)
            self.assertEqual(repeated, {k: v for k, v in conflict.items() if k != 'commands'})

    def test_extra_wash_rebases_settle_and_reading_attribution(self):
        s = Scenario(self.book, 'rebase')
        s.calibration_setup()
        first = s.call('filter', 'run', 'sand', 2, 'f1', start=0, end=1, flow=1, volume=1,
                       concentration=1, parcel=s.key('p1'))
        second = s.call('filter', 'run', 'sand', 4, 'f1', start=3, end=4, flow=1, volume=1,
                        concentration=1, parcel=s.key('p2'))
        s.reading(second['action'], 5, 6, 6)
        s.call('filter', 'run', 'sand', 8, 'f1', start=6, end=7, flow=2, volume=2,
               concentration=1, parcel=s.key('p4'))
        wash_one = s.call('filter', 'backwash', 'sand', 15, 'w1', cycle=s.key('cycle'),
                          start=14, end=15, volume=2, basin=s.key('waste'), source=s.key('truck'))
        s.reading(wash_one['action'], 16, 6, 6)
        self.assertEqual(s.recover(16)['state'], 'ready')
        # soil the cell again and open a new wash cycle: the old segment reading is stale
        s.call('filter', 'run', 'sand', 18, 'f1', start=17, end=18, flow=1, volume=1,
               concentration=1, parcel=s.key('p5'))
        wash_two = s.call('filter', 'backwash', 'sand', 20, 'w1', cycle=s.key('cycle-2'),
                          start=19, end=20, volume=2, basin=s.key('waste'), source=s.key('truck'))
        refusal = s.call('filter', 'recover', 'sand', 21, 'w1',
                         cycle=s.key('cycle-2'), expect='missing_calibration_reading')
        self.assertEqual(refusal['ref'], wash_two['action'])
        # the old segment cannot be back-filled once a later wash has started
        stale = s.reading(wash_one['action'], 21, 6, 6, expect='reading_out_of_window')
        self.assertEqual((stale['after'], stale['before'], stale['minute']), (15, 17, 21))
        s.reading(wash_two['action'], 21, 5, 5)
        self.assertEqual(s.call('filter', 'recover', 'sand', 21, 'w1',
                                cycle=s.key('cycle-2'))['state'], 'ready')
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_reading_window_and_register_guards(self):
        s = Scenario(self.book, 'guards')
        s.calibration_setup()
        first = s.call('filter', 'run', 'sand', 2, 'f1', start=0, end=1, flow=1, volume=1,
                       concentration=1, parcel=s.key('p1'))
        second = s.call('filter', 'run', 'sand', 4, 'f1', start=3, end=4, flow=1, volume=1,
                        concentration=1, parcel=s.key('p2'))
        for minute in (1, 3):
            self.assertEqual(s.reading(first['action'], minute, 3, 3,
                                       expect='reading_out_of_window')['reason'],
                             'reading_out_of_window')
        self.assertEqual(s.reading(second['action'], 5, 6, 6, at=4,
                                   expect='future_observation')['reason'], 'future_observation')
        self.assertEqual(s.reading('missing-action', 5, 6, 6,
                                   expect='unknown_entity')['reason'], 'unknown_entity')
        self.assertEqual(s.reading(second['action'], 5, 7, 6,
                                   expect='invalid_calibration_range')['reason'],
                         'invalid_calibration_range')
        second_enable = s.calibration('enable', dict(H0=dict(lo=2, hi=4), a=dict(lo=1, hi=2)),
                                      at=4, expect='duplicate_entity')
        self.assertEqual(second_enable['reason'], 'duplicate_entity')
        self.assertEqual(s.calibration('enable', dict(policy='loose',
                                                       H0=dict(lo=2, hi=4),
                                                       a=dict(lo=1, hi=2)), at=4,
                                       expect='invalid_policy')['reason'], 'invalid_policy')
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_uncalibrated_cell_keeps_original_procedures(self):
        s = Scenario(self.book, 'plain')
        s.filter_setup()
        run = s.run()
        self.assertIsNone(run['evidence'])
        self.assertEqual((run['H'], run['S'], run['state']), (12, 10, 'wash_due'))
        s.wash(1, 4)
        recovered = s.recover(5)
        self.assertEqual((recovered['state'], recovered['evidence']), ('ready', None))
        projection = audit.show(self.book, kind='filter_cell', identity=s.key('sand'),
                                concentration=1)['objects'][0]
        self.assertNotIn('calibration', projection)
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_projection_uses_calibrated_upper_volume(self):
        s = Scenario(self.book, 'project')
        s.calibration_setup(policy='box')
        first = s.call('filter', 'run', 'sand', 2, 'f1', start=0, end=1, flow=1, volume=1,
                       concentration=1, parcel=s.key('p1'))
        second = s.call('filter', 'run', 'sand', 4, 'f1', start=3, end=4, flow=1, volume=1,
                        concentration=1, parcel=s.key('p2'))
        s.reading(second['action'], 5, 6, 6)
        projection = audit.show(self.book, kind='filter_cell', identity=s.key('sand'),
                                concentration=1)['objects'][0]
        self.assertEqual(projection['upper_volume'], 1)
        self.assertEqual(projection['head_upper'], 8)
        self.assertEqual(projection['calibration']['readings'], 1)
        self.assertIn(first['action'], {key for key, _, _ in self.book.items('filter_run')})
        self.assertEqual(self.book.get('calibration', s.key('sand'))['readings'][0]['ref'],
                         second['action'])
        zero = audit.show(self.book, kind='filter_cell', identity=s.key('sand'),
                          concentration=0)['objects'][0]
        self.assertIsNone(zero['upper_volume'])
        half = audit.show(self.book, kind='filter_cell', identity=s.key('sand'),
                          concentration=dict(n=1, d=2))['objects'][0]
        self.assertEqual(half['upper_volume'], 2)

    def test_cli_handover_replay_on_fresh_sqlite(self):
        directory = self.path.parent
        for policy in self.POLICIES:
            with self.subTest(policy=policy):
                db_path = directory / f'cli-{policy}.sqlite'
                init_process = subprocess.run(
                    [PYTHON, '-B', '-m', 'water', '--db', str(db_path), 'init'],
                    check=False, capture_output=True, text=True, cwd=ROOT)
                self.assertEqual(init_process.returncode, 0, init_process.stderr)
                payloads = []
                for request in handover_requests(policy):
                    request = dict(request)
                    group, operation = request.pop('group'), request.pop('operation')
                    filename = directory / f'{policy}-{request["command"]}.json'
                    filename.write_text(json.dumps(request), encoding='utf-8')
                    process = subprocess.run(
                        [PYTHON, '-B', '-m', 'water', '--db', str(db_path), group,
                         operation, '--file', str(filename)], check=False,
                        capture_output=True, text=True, cwd=ROOT)
                    self.assertEqual(process.stderr, '', process.stderr)
                    payloads.append((operation, json.loads(process.stdout)))
                signed_volume = 2 if policy == 'joint' else 1
                self.assertEqual([r['status'] for op, r in payloads
                                  if op != 'setup'].count('rejected'), 3)
                refused = next(r for op, r in payloads if r['command'].endswith('run-3-try'))
                self.assertEqual(refused['upper_volume'], signed_volume)
                recovered = next(r for op, r in payloads if r['command'].endswith('recover-ok'))
                self.assertEqual(recovered['state'], 'ready')
                audit_report = subprocess.run(
                    [PYTHON, '-B', '-m', 'water', '--db', str(db_path), 'audit'],
                    check=False, capture_output=True, text=True, cwd=ROOT)
                self.assertEqual(audit_report.returncode, 0)
                self.assertTrue(json.loads(audit_report.stdout)['ok'])
