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


class DwellCorrectionHandoverTest(unittest.TestCase):
    """交班记录：零流量驻留更正、全链复算、门槛签字与入池裁决。"""

    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.directory / 'correction.sqlite'
        self.book = self.enterContext(store.Book(self.path))
        self.book.init()
        self.prefix = 'shift'

    def k(self, name):
        return f'{self.prefix}:{name}'

    def submit(self, group, operation, request):
        return operations.submit(self.book, group, operation, request)

    def request(self, action, target, version, at, **payload):
        result = dict(command=self.k(action), action=self.k(action),
                      target=self.k(target), version=self.k(version), at=at)
        result.update(payload)
        return result

    def setup_request(self, action, target, version, at, kind, data):
        return dict(command=self.k(action), target=self.k(target),
                    version=self.k(version), at=at, kind=kind, data=data)

    def build_shift_ledger(self, ct_threshold):
        """10 mL 水团：M=40,A=0,demand=0；等待衰减 0；单段 x 容积 10、k=1；
        原驻留 [0,2)，分钟 2 实投 +10，[2,3) 流完整段；出口下限 1。"""
        self.submit('contact', 'setup', self.setup_request(
            'rule', 'c', 'c', 0, 'contact',
            dict(waiting=0, CT=ct_threshold, minimum=1,
                 segments=[dict(id='x', volume=10, k=1)])))
        self.submit('contact', 'setup', self.setup_request(
            'lane-setup', 'lane', 'c', 0, 'contact_lane', {}))
        self.submit('contact', 'setup', self.setup_request(
            'batch-setup', 'drug', 'c', 0, 'chemical_batch',
            dict(stock=10, concentration=10, expires=100)))
        self.submit('contact', 'setup', self.setup_request(
            'seed', 'p', 'c', 0, 'contact_seed',
            dict(V=10, M=40, A=0, demand=0, source=self.k('lot'),
                 certificate=self.k('proof'))))
        self.submit('reservoir', 'setup', self.setup_request(
            'res-rule', 'r', 'r', 0, 'reservoir',
            dict(k=0, minimum=2, maximum_age=40)))
        self.submit('reservoir', 'setup', self.setup_request(
            'cell-setup', 'A', 'r', 0, 'reservoir_cell', dict(capacity=60)))
        self.submit('reservoir', 'setup', self.setup_request(
            'port-setup', 'in', 'r', 0, 'port',
            dict(use='inlet', open=True, destination=self.k('A'))))
        self.submit('contact', 'receive', self.request(
            'recv', 'p', 'c', 0, lane=self.k('lane')))
        self.submit('contact', 'advance', self.request(
            'enter', 'p', 'c', 0, mode='enter', segment='x', start=0))
        dwell = self.submit('contact', 'advance', self.request(
            'dwell', 'p', 'c', 2, mode='dwell', segment='x', start=0, end=2, flow=0))
        dose = self.submit('contact', 'dose', self.request(
            'dose', 'p', 'c', 2, batch=self.k('drug'), volume=1))
        flow = self.submit('contact', 'advance', self.request(
            'flow', 'p', 'c', 3, mode='flow', segment='x', start=2, end=3, flow=10))
        assess = self.submit('contact', 'assess', self.request(
            'assess', 'p', 'c', 3))
        return dict(dwell=dwell, dose=dose, flow=flow, assess=assess)

    def correct_dwell(self, *, action='corr1', at=3, start=1, end=2, dwell='dwell'):
        return self.submit('contact', 'correct', self.request(
            action, 'p', 'c', at, dwell=self.k(dwell), start=start, end=end))

    def admit_at(self, at=4, *, action='admit4', cell='A', port='in', parcel='p'):
        return self.submit('reservoir', 'admit', self.request(
            action, cell, 'r', at, parcel=self.k(parcel), port=self.k(port)))

    def test_correction_recomputes_chain_replays_and_rejects_stale_record(self):
        self.build_shift_ledger(8)
        original = self.book.get('assessment', self.k('assess'))
        self.assertEqual((original['CT'], original['M'], original['A'], original['qualified']),
                         (Fraction(17, 2), Fraction(20), Fraction(30), True))
        self.assertEqual(original['signing'], 'frozen_threshold')
        # 原实绩与原核定留在账上，数值不被改写。
        old_dwell = self.book.get('contact_interval', self.k('dwell'))
        self.assertEqual((old_dwell['start'], old_dwell['end'], old_dwell['CT'],
                          old_dwell['total_CT'], old_dwell['M']),
                         (Fraction(0), Fraction(2), Fraction(6), Fraction(6), Fraction(20)))
        old_flow = self.book.get('contact_interval', self.k('flow'))
        self.assertEqual((old_flow['CT'], old_flow['total_CT'], old_flow['M']),
                         (Fraction(5, 2), Fraction(17, 2), Fraction(20)))
        self.assertEqual(self.book.get('dose_event', self.k('dose'))['effective'], 10)

        correction_request = self.request(
            'corr1', 'p', 'c', 3, dwell=self.k('dwell'), start=1, end=2)
        corr = self.submit('contact', 'correct', correction_request)
        self.assertEqual(corr['status'], 'success')
        # 更正回执：CT 7、余氯质量 30、龄矩 30（漏算实投后流动起始浓度会得到 6）。
        self.assertEqual((corr['CT'], corr['M'], corr['A'], corr['V']), (7, 30, 30, 10))
        self.assertEqual(corr['CT_before'], Fraction(17, 2))
        self.assertEqual(corr['adjustments'],
                         dict(decay_M=Fraction(10), demand_M=0, time_A=0))
        # 当前水团与尝试已是更正后的事实，原证据行保持原样。
        parcel = self.book.get('water_parcel', self.k('p'))
        attempt = self.book.get('path_attempt', parcel['attempt'])
        self.assertEqual((parcel['M'], parcel['A'], parcel['clock']),
                         (Fraction(30), Fraction(30), Fraction(3)))
        self.assertEqual(attempt['CT'], 7)
        self.assertEqual(attempt['corrections'], [self.k('corr1')])
        correction = self.book.get('correction', self.k('corr1'))
        self.assertEqual(correction['settlement'], 'waiting_rate')
        self.assertEqual((correction['new']['CT'], correction['new']['M'],
                          correction['new']['A']), (7, 30, 30))
        self.assertEqual(len(correction['trace']), 3)  # 更正驻留、原实投、后续流动
        # 关键：实投后那段流动必须按新起始浓度（4 而非 3）重算，
        # 两段各 7/2 合成 CT 7；只换驻留 CT 会错误得到 6。
        trace_intervals = [step for step in correction['trace'] if step['kind'] == 'interval']
        self.assertEqual([(step['id'], step['CT'], step['total_CT'])
                          for step in trace_intervals],
                         [(self.k('dwell'), Fraction(7, 2), Fraction(7, 2)),
                          (self.k('flow'), Fraction(7, 2), Fraction(7))])
        dose_trace = [step for step in correction['trace'] if step['kind'] == 'dose'][0]
        self.assertEqual((dose_trace['effective'], dose_trace['consumed']), (10, 0))
        # 更正 seq 只追加 decay 重分类调整，不触碰药库账户。
        adjustment_rows = [(account, unit, store.load(amount)) for account, unit, amount
                           in self.book.db.execute(
                               'SELECT account, unit, amount FROM ledger WHERE seq=? ORDER BY rowid',
                               (corr['seq'],))]
        self.assertEqual(sorted(adjustment_rows), sorted([
            ('loss:decay', 'M', Fraction(-10)),
            (f'parcel:{self.k("p")}', 'M', Fraction(10))]))
        self.assertFalse(any(account.startswith('chemical:') for account, _, _ in adjustment_rows))
        self.assertEqual(old_dwell['end'], Fraction(2))
        # 药库只扣过原实投那一笔，更正不再动药库。
        self.assertEqual(self.book.get('chemical_batch', self.k('drug'))['stock'], 9)
        self.assertEqual(len(self.book.items('dose_event')), 1)
        self.assertTrue(audit.audit(self.book)['ok'])

        # 重开账簿后原样重送同一更正，取回原回执，不产生新调整。
        with store.Book(self.path) as reopened:
            replay = operations.submit(reopened, 'contact', 'correct',
                                       dict(correction_request))
            self.assertEqual(replay, corr)
            self.assertEqual(len(reopened.items('correction')), 1)
            self.assertTrue(audit.audit(reopened)['ok'])

        # 另一个更正仍引用已被替代的原驻留记录：拒绝且不留余额调整。
        stale = self.correct_dwell(action='corr-stale', at=4, start=0, end=1)
        self.assertEqual(stale['status'], 'rejected')
        self.assertEqual(stale['reason'], 'dwell_record_superseded')
        self.assertEqual(stale['corrected_by'], self.k('corr1'))
        self.assertEqual(len(self.book.items('correction')), 1)
        self.assertEqual(self.book.db.execute(
            'SELECT COUNT(*) FROM ledger WHERE seq=?', (stale['seq'],)).fetchone()[0], 0)
        parcel = self.book.get('water_parcel', self.k('p'))
        self.assertEqual((parcel['M'], parcel['A']), (Fraction(30), Fraction(30)))
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_ct_threshold_eight_rejects_minute_four_admission(self):
        self.build_shift_ledger(8)
        corr = self.correct_dwell()
        self.assertEqual(corr['status'], 'success')
        self.assertEqual(corr['blockers'], ['ct_shortfall'])

        # 分钟 4 用原来的手续申请入池；目标格与入口条件均满足，仍须按更正后事实拒绝。
        admit = self.admit_at(4)
        self.assertEqual(admit['status'], 'rejected')
        self.assertEqual(admit['reason'], 'ct_shortfall')
        self.assertEqual(admit['blockers'], ['ct_shortfall'])
        cell = self.book.get('water_inventory', self.k('A'))
        self.assertEqual((cell['V'], cell['M'], cell['A'], cell['clock']), (0, 0, 0, 0))

        # 已入账的更正与原核定回执仍可查询。
        actions = [receipt['action'] for receipt in audit.history(self.book)]
        self.assertIn(self.k('assess'), actions)
        self.assertIn(self.k('corr1'), actions)
        shown = audit.show(self.book, kind='correction', identity=self.k('corr1'))
        self.assertEqual(len(shown['objects']), 1)
        self.assertEqual(shown['objects'][0]['state']['new']['CT'], 7)

        # 单独重办核定也报告 CT 不足；该拒绝不依赖调用者先查更正结果。
        recheck = self.submit('contact', 'assess', self.request('assess4', 'p', 'c', 4))
        self.assertEqual(recheck['status'], 'accepted_unmet')
        self.assertEqual(recheck['reason'], 'ct_shortfall')
        self.assertEqual((recheck['CT'], recheck['blockers']), (7, ['ct_shortfall']))
        self.assertFalse(self.book.get('water_parcel', self.k('p'))['qualified'])
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_threshold_seven_signing_admits_directly_with_traceable_basis(self):
        self.build_shift_ledger(7)
        credential = self.book.get('assessment', self.k('assess'))
        self.assertEqual((credential['CT'], credential['threshold'], credential['qualified']),
                         (Fraction(17, 2), 7, True))
        corr = self.correct_dwell()
        self.assertEqual((corr['CT'], corr['blockers'], corr['qualified']), (7, [], True))

        # 按门槛签字口径：同一入池申请直接收下，采用 CT=7 结论与分钟 4 实际余额。
        admit = self.admit_at(4)
        self.assertEqual(admit['status'], 'success', admit)
        self.assertEqual(admit['moved'], dict(V=10, M=Fraction(30), A=Fraction(40)))
        evidence = admit['evidence']
        self.assertEqual(evidence['signing'], 'frozen_threshold')
        self.assertEqual(evidence['assessment'], self.k('assess'))
        self.assertEqual(evidence['corrections'], [self.k('corr1')])
        self.assertEqual(evidence['recomputation'], self.k('corr1'))
        self.assertEqual(evidence['CT'], 7)

        cell = self.book.get('water_inventory', self.k('A'))
        self.assertEqual((cell['V'], cell['M'], cell['A']),
                         (10, Fraction(30), Fraction(40)))
        parcel = self.book.get('water_parcel', self.k('p'))
        self.assertEqual(parcel['location'], 'admitted')
        self.assertEqual(len(self.book.items('admission')), 1)

        # 成功移交只收一次 10 mL：重复申请被拒，目标库存不变。
        again = self.admit_at(5, action='admit5')
        self.assertEqual(again['status'], 'rejected')
        self.assertEqual(again['reason'], 'contact_not_qualified')
        self.assertEqual(len(self.book.items('admission')), 1)
        cell = self.book.get('water_inventory', self.k('A'))
        self.assertEqual((cell['V'], cell['M'], cell['A']),
                         (10, Fraction(30), Fraction(40)))

        # 原签字、所采信更正与维持结论的复算依据都能经现有查询流程取回。
        actions = [receipt['action'] for receipt in audit.history(self.book)]
        for action in ('assess', 'corr1', 'admit4'):
            self.assertIn(self.k(action), actions)
        admission = audit.show(self.book, kind='admission', identity=self.k('admit4'))
        self.assertEqual(admission['objects'][0]['state']['evidence']['recomputation'],
                         self.k('corr1'))
        corrections = audit.show(self.book, kind='correction')['objects']
        self.assertEqual([row['id'] for row in corrections], [self.k('corr1')])
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_admission_first_then_correction_is_adjudicated_on_committed_state(self):
        self.build_shift_ledger(7)
        admit = self.admit_at(4)
        self.assertEqual(admit['status'], 'success')
        self.assertEqual(admit['moved'], dict(V=10, M=Fraction(20), A=Fraction(40)))

        late = self.correct_dwell(action='corr-late', at=5)
        self.assertEqual(late['status'], 'rejected')
        self.assertEqual(late['reason'], 'parcel_not_correctable')
        self.assertEqual(late['location'], 'admitted')
        self.assertEqual(len(self.book.items('correction')), 0)
        cell = self.book.get('water_inventory', self.k('A'))
        self.assertEqual((cell['V'], cell['M'], cell['A']),
                         (10, Fraction(20), Fraction(40)))
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_end_shortening_settles_freed_suffix_at_waiting_rate(self):
        self.build_shift_ledger(7)
        # [0,2) -> [0,1)：缩出的 [1,2) 由后续实投时刻的等待结算口径承接。
        corr = self.correct_dwell(action='corr-end', start=0, end=1)
        self.assertEqual(corr['status'], 'success')
        self.assertEqual((corr['CT'], corr['M'], corr['A']), (7, 30, 30))
        self.assertEqual(corr['adjustments']['decay_M'], Fraction(10))
        parcel = self.book.get('water_parcel', self.k('p'))
        self.assertEqual((parcel['M'], parcel['A']), (Fraction(30), Fraction(30)))
        admit = self.admit_at(4, action='admit-end')
        self.assertEqual(admit['status'], 'success', admit)
        self.assertEqual(admit['moved'], dict(V=10, M=Fraction(30), A=Fraction(40)))
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_correction_does_not_rewind_lane_holding_next_parcel(self):
        self.build_shift_ledger(8)
        # 原水团已在分钟 3 流出并释放廊道；分钟 5 廊道收下下一团水。
        self.submit('contact', 'setup', self.setup_request(
            'seed2', 'p2', 'c', 0, 'contact_seed',
            dict(V=10, M=40, A=0, demand=0, source=self.k('lot2'),
                 certificate=self.k('proof2'))))
        recv2 = self.submit('contact', 'receive', self.request(
            'recv2', 'p2', 'c', 5, lane=self.k('lane')))
        self.assertEqual(recv2['status'], 'success')
        lane_before = self.book.get('contact_lane', self.k('lane'))
        self.assertEqual((lane_before['occupant'], lane_before['clock']),
                         (self.k('p2'), 5))
        # 分钟 6 才更正前一团的驻留：只动水团 p 的账，不碰廊道占用与时钟。
        corr = self.correct_dwell(action='corr-lane', at=6)
        self.assertEqual((corr['CT'], corr['M'], corr['A']), (7, 30, 30))
        lane_after = self.book.get('contact_lane', self.k('lane'))
        self.assertEqual((lane_after['occupant'], lane_after['clock']),
                         (self.k('p2'), 5))
        parcel = self.book.get('water_parcel', self.k('p'))
        self.assertEqual((parcel['location'], parcel['clock']), ('outlet', Fraction(3)))
        next_parcel = self.book.get('water_parcel', self.k('p2'))
        self.assertEqual(next_parcel['location'], 'lane')
        self.assertTrue(audit.audit(self.book)['ok'])

    def test_cli_correction_query_and_replay_through_public_command(self):
        cli_path = Path(self.directory) / 'cli-shift.sqlite'

        def run_cli(group, operation, request):
            filename = self.directory / f'cli-{request["command"].replace(":", "_")}.json'
            filename.write_text(json.dumps(request), encoding='utf-8')
            proc = subprocess.run(
                [PYTHON, '-B', '-m', 'water', '--db', str(cli_path), group, operation,
                 '--file', str(filename)], check=False, capture_output=True, text=True, cwd=ROOT)
            self.assertEqual(proc.stderr, '', proc.stderr)
            self.assertEqual(proc.returncode, 0, proc.stdout)
            return json.loads(proc.stdout)

        init = subprocess.run([PYTHON, '-B', '-m', 'water', '--db', str(cli_path), 'init'],
                              check=False, capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(init.returncode, 0, init.stderr)
        self.build_cli_chain(run_cli)

        corr_request = self.request('corr1', 'p', 'c', 3, dwell=self.k('dwell'), start=1, end=2)
        first = run_cli('contact', 'correct', corr_request)
        self.assertEqual(first['status'], 'success')
        self.assertEqual(first['CT'], {'n': 7, 'd': 1})
        self.assertEqual(first['M'], {'n': 30, 'd': 1})
        self.assertEqual(first['A'], {'n': 30, 'd': 1})
        # 新进程重开同一账簿、原样重送：取回原回执。
        replay = run_cli('contact', 'correct', corr_request)
        self.assertEqual(replay, first)

        admit = run_cli('reservoir', 'admit', self.request(
            'admit4', 'A', 'r', 4, parcel=self.k('p'), port=self.k('in')))
        self.assertEqual(admit['status'], 'success')
        self.assertEqual(admit['moved'],
                         dict(V=10, M={'n': 30, 'd': 1}, A={'n': 40, 'd': 1}))

        audit_proc = subprocess.run(
            [PYTHON, '-B', '-m', 'water', '--db', str(cli_path), 'audit'],
            check=False, capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(audit_proc.returncode, 0, audit_proc.stdout)
        self.assertTrue(json.loads(audit_proc.stdout)['ok'])
        show_proc = subprocess.run(
            [PYTHON, '-B', '-m', 'water', '--db', str(cli_path), 'contact', 'show',
             '--kind', 'correction'], check=False, capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(show_proc.returncode, 0, show_proc.stderr)
        shown = json.loads(show_proc.stdout)
        self.assertEqual([row['id'] for row in shown['objects']], [self.k('corr1')])

    def build_cli_chain(self, run_cli):
        run_cli('contact', 'setup', self.setup_request(
            'rule', 'c', 'c', 0, 'contact',
            dict(waiting=0, CT=7, minimum=1, segments=[dict(id='x', volume=10, k=1)])))
        run_cli('contact', 'setup', self.setup_request(
            'lane-setup', 'lane', 'c', 0, 'contact_lane', {}))
        run_cli('contact', 'setup', self.setup_request(
            'batch-setup', 'drug', 'c', 0, 'chemical_batch',
            dict(stock=10, concentration=10, expires=100)))
        run_cli('contact', 'setup', self.setup_request(
            'seed', 'p', 'c', 0, 'contact_seed',
            dict(V=10, M=40, A=0, demand=0, source=self.k('lot'), certificate=self.k('proof'))))
        run_cli('reservoir', 'setup', self.setup_request(
            'res-rule', 'r', 'r', 0, 'reservoir', dict(k=0, minimum=2, maximum_age=40)))
        run_cli('reservoir', 'setup', self.setup_request(
            'cell-setup', 'A', 'r', 0, 'reservoir_cell', dict(capacity=60)))
        run_cli('reservoir', 'setup', self.setup_request(
            'port-setup', 'in', 'r', 0, 'port',
            dict(use='inlet', open=True, destination=self.k('A'))))
        run_cli('contact', 'receive', self.request('recv', 'p', 'c', 0, lane=self.k('lane')))
        run_cli('contact', 'advance', self.request(
            'enter', 'p', 'c', 0, mode='enter', segment='x', start=0))
        run_cli('contact', 'advance', self.request(
            'dwell', 'p', 'c', 2, mode='dwell', segment='x', start=0, end=2, flow=0))
        run_cli('contact', 'dose', self.request(
            'dose', 'p', 'c', 2, batch=self.k('drug'), volume=1))
        run_cli('contact', 'advance', self.request(
            'flow', 'p', 'c', 3, mode='flow', segment='x', start=2, end=3, flow=10))
        run_cli('contact', 'assess', self.request('assess', 'p', 'c', 3))
