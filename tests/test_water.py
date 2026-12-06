import json
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from water import audit, backwash, contact, dosing, filtration, handover, inventory, operations, ports, store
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
        for module in (audit, backwash, contact, dosing, filtration, handover, inventory, operations, ports, store):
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
