import json
import subprocess
import sys
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from water import audit, operations, store

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable or str(Path('/proc/self/exe').resolve())


class Ledger:
    """Request builder over one ledger for blending topologies."""

    def __init__(self, path):
        self.path = Path(path)
        self.book = store.Book(self.path)
        self.book.init()
        self.count = 0

    def close(self):
        self.book.db.close()

    def submit(self, group, operation, target, version, at, expect='ok', **payload):
        self.count += 1
        action = f'act-{self.count}'
        request = dict(command=action, target=target, version=version, at=at, **payload)
        if operation != 'setup':
            request['action'] = action
        receipt = operations.submit(self.book, group, operation, request)
        if receipt['reason'] != expect:
            raise AssertionError(f'{operation}: expected {expect}, got {receipt}')
        return receipt

    def setup(self, group, target, version, kind, at=0, **data):
        return self.submit(group, 'setup', target, version, at, kind=kind, data=data)

    def quote(self, target, version, at, expect='ok', **payload):
        self.count += 1
        request = dict(command=f'quote-{self.count}', target=target, version=version, at=at, **payload)
        self.book.db.execute('BEGIN')
        try:
            receipt = operations.query(self.book, 'reservoir', 'quote', request)
        finally:
            self.book.db.rollback()
        if receipt['reason'] != expect:
            raise AssertionError(f'quote: expected {expect}, got {receipt}')
        return receipt

    def inventory(self, key):
        return self.book.get('water_inventory', key)


def reservoir_rule(ledger, version='r1', k=0, minimum=2, maximum_age=32):
    ledger.setup('reservoir', version, version, 'reservoir',
                 k=k, minimum=minimum, maximum_age=maximum_age)


def cell(ledger, key, capacity, version='r1', at=0):
    ledger.setup('reservoir', key, version, 'reservoir_cell', at=at, capacity=capacity)


def port(ledger, key, version='r1', at=0, **data):
    ledger.setup('reservoir', key, version, 'port', at=at, **data)


def fill(ledger, parcel, cell_key, V, M, A, at=0, inlet=None, version='r1'):
    ledger.setup('reservoir', parcel, version, 'reservoir_seed', at=at,
                 source=f'lot-{parcel}', certificate=f'proof-{parcel}',
                 V=V, M=M, A=A, waiting=0, minimum=0)
    ledger.submit('reservoir', 'admit', cell_key, version, at, parcel=parcel, port=inlet)


class ChainQuoteTest(unittest.TestCase):
    """U -> R -> D chain: the intermediate cell must mix before it qualifies."""

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.ledger = Ledger(Path(directory) / 'chain.sqlite')
        self.addCleanup(self.ledger.close)
        ledger = self.ledger
        reservoir_rule(ledger, maximum_age=100)
        cell(ledger, 'U', 10)
        cell(ledger, 'R', 4)
        cell(ledger, 'D', 100)
        port(ledger, 'UR', use='transfer', source='U', destination='R', open=True)
        port(ledger, 'RD', use='transfer', source='R', destination='D', open=True)
        port(ledger, 'tap-U', use='tap', source='U', open=True)
        port(ledger, 'tap-D', use='tap', source='D', open=True)
        for name in 'URD':
            port(ledger, f'in-{name}', use='inlet', destination=name, open=True)
        fill(ledger, 'pU', 'U', 10, 60, 0, inlet='in-U')
        fill(ledger, 'pR', 'R', 2, 0, 0, inlet='in-R')
        fill(ledger, 'pD', 'D', 2, 0, 0, inlet='in-D')

    def quote_D(self, limit, expect='ok'):
        return self.ledger.quote('D', 'r1', 0, port='tap-D', volume=1, expect=expect,
                                 ports=['UR', 'RD'], max_transfers=2, limit=limit)

    def test_limit_below_minimum_has_no_plan(self):
        receipt = self.quote_D(5, expect='no_feasible_plan')
        self.assertEqual(receipt['status'], 'success')
        self.assertFalse(receipt['feasible'])
        self.assertEqual(receipt['reason'], 'no_feasible_plan')
        self.assertEqual(receipt['limit'], 5)

    def test_minimum_plan_mixes_intermediate_first(self):
        receipt = self.quote_D(6)
        self.assertTrue(receipt['feasible'])
        self.assertEqual(receipt['total_volume'], 6)
        self.assertEqual([(hop['port'], hop['source'], hop['destination'], hop['volume'])
                          for hop in receipt['hops']],
                         [('UR', 'U', 'R', 2), ('RD', 'R', 'D', 4)])
        self.assertEqual(receipt['target_after'], dict(V=6, M=12, A=0))
        self.assertEqual(receipt['draw'], dict(port='tap-D', volume=1))

    def test_dispensable_target_needs_zero_transfer(self):
        receipt = self.ledger.quote('U', 'r1', 0, port='tap-U', volume=1,
                                    ports=['UR', 'RD'], max_transfers=2, limit=6)
        self.assertTrue(receipt['feasible'])
        self.assertEqual(receipt['total_volume'], 0)
        self.assertEqual(receipt['hops'], [])

    def test_quote_leaves_no_trace(self):
        before = {name: self.ledger.inventory(name) for name in 'URD'}
        counts = []
        for table in ('event', 'command', 'ledger'):
            counts.append(self.ledger.book.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
        self.quote_D(6)
        self.quote_D(5, expect='no_feasible_plan')
        self.ledger.quote('U', 'r1', 0, port='tap-U', volume=1,
                          ports=['UR', 'RD'], max_transfers=2, limit=6)
        self.assertEqual({name: self.ledger.inventory(name) for name in 'URD'}, before)
        after = []
        for table in ('event', 'command', 'ledger'):
            after.append(self.ledger.book.db.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0])
        self.assertEqual(after, counts)
        self.assertTrue(audit.audit(self.ledger.book)['ok'])

    def test_blend_executes_hops_and_audit_reconciles(self):
        quote = self.quote_D(6)
        hops = [dict(port=hop['port'], volume=hop['volume']) for hop in quote['hops']]
        blend = self.ledger.submit('reservoir', 'blend', 'D', 'r1', 0,
                                   port='tap-D', volume=1, hops=hops)
        self.assertEqual(blend['status'], 'success')
        self.assertEqual(blend['total_volume'], 6)
        self.assertEqual([hop['debit'] for hop in blend['hops']],
                         [dict(V=2, M=12, A=0), dict(V=4, M=12, A=0)])
        for hop in blend['hops']:
            self.assertEqual(hop['credit'], hop['debit'])
        self.assertEqual(blend['target_after'], dict(V=6, M=12, A=0))
        draw = self.ledger.submit('reservoir', 'draw', 'D', 'r1', 0, port='tap-D', volume=1)
        self.assertEqual(draw['moved'], dict(V=1, M=2, A=0))
        legacy = self.ledger.submit('reservoir', 'transfer', 'U', 'r1', 0,
                                    destination='R', port='UR', volume=1)
        self.assertEqual(legacy['debit'], dict(V=1, M=6, A=0))
        self.assertTrue(audit.audit(self.ledger.book)['ok'])

    def test_zero_hop_blend_confirms_draw_condition(self):
        receipt = self.ledger.submit('reservoir', 'blend', 'U', 'r1', 0,
                                     port='tap-U', volume=1, hops=[])
        self.assertEqual(receipt['status'], 'success')
        self.assertEqual(receipt['total_volume'], 0)
        self.assertEqual(receipt['hops'], [])
        self.assertTrue(audit.audit(self.ledger.book)['ok'])


class TieBreakTest(unittest.TestCase):
    """Two equally cheap orders: the default prefers the post-blend age margin."""

    def make_ledger(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        ledger = Ledger(Path(directory) / 'tie.sqlite')
        self.addCleanup(ledger.close)
        reservoir_rule(ledger, maximum_age=32)
        for name in 'BXY':
            cell(ledger, name, 60)
            port(ledger, f'in-{name}', use='inlet', destination=name, open=True)
        port(ledger, 'XB', use='transfer', source='X', destination='B', open=True)
        port(ledger, 'YB', use='transfer', source='Y', destination='B', open=True)
        port(ledger, 'tap-B', use='tap', source='B', open=True)
        fill(ledger, 'pB', 'B', 10, 0, 400, inlet='in-B')
        fill(ledger, 'pX', 'X', 10, 60, 240, inlet='in-X')
        fill(ledger, 'pY', 'Y', 10, 30, 0, inlet='in-Y')
        return ledger

    def test_default_order_prefers_age_margin(self):
        ledger = self.make_ledger()
        quote = ledger.quote('B', 'r1', 0, port='tap-B', volume=1,
                             ports=['XB', 'YB'], max_transfers=2, limit=7)
        self.assertTrue(quote['feasible'])
        self.assertEqual(quote['total_volume'], 7)
        self.assertEqual([(hop['port'], hop['volume']) for hop in quote['hops']],
                         [('XB', 5), ('YB', 2)])
        self.assertEqual(quote['target_after'], dict(V=17, M=36, A=520))
        self.assertEqual(quote['margins'], dict(age=Fraction(24, 17), residual=Fraction(2, 17)))
        again = ledger.quote('B', 'r1', 0, port='tap-B', volume=1,
                             ports=['XB', 'YB'], max_transfers=2, limit=7)
        self.assertEqual(dict(again, command=quote['command']), quote)
        short = ledger.quote('B', 'r1', 0, port='tap-B', volume=1, expect='no_feasible_plan',
                             ports=['XB', 'YB'], max_transfers=2, limit=6)
        self.assertFalse(short['feasible'])
        hops = [dict(port=hop['port'], volume=hop['volume']) for hop in quote['hops']]
        blend = ledger.submit('reservoir', 'blend', 'B', 'r1', 0,
                              port='tap-B', volume=1, hops=hops)
        self.assertEqual(blend['target_after'], dict(V=17, M=36, A=520))
        ledger.submit('reservoir', 'draw', 'B', 'r1', 0, port='tap-B', volume=1)
        follow = ledger.submit('reservoir', 'draw', 'B', 'r1', 1, port='tap-B', volume=1)
        self.assertEqual(follow['status'], 'success')
        self.assertEqual(follow['moved']['V'], 1)
        self.assertTrue(audit.audit(ledger.book)['ok'])

    def test_alternative_tied_plan_ages_out(self):
        ledger = self.make_ledger()
        blend = ledger.submit('reservoir', 'blend', 'B', 'r1', 0, port='tap-B', volume=1,
                              hops=[dict(port='XB', volume=6), dict(port='YB', volume=1)])
        self.assertEqual(blend['target_after'], dict(V=17, M=39, A=544))
        ledger.submit('reservoir', 'draw', 'B', 'r1', 0, port='tap-B', volume=1)
        refused = ledger.submit('reservoir', 'draw', 'B', 'r1', 1, port='tap-B', volume=1,
                                expect='high_age')
        self.assertEqual(refused['status'], 'rejected')
        self.assertEqual(refused['blockers'], ['high_age'])
        self.assertTrue(audit.audit(ledger.book)['ok'])


class BackwashInterplayTest(unittest.TestCase):
    """A quote never locks water: an intervening backwash must fail the order."""

    def make_ledger(self, name):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        ledger = Ledger(Path(directory) / name)
        self.addCleanup(ledger.close)
        reservoir_rule(ledger, maximum_age=32)
        for cell_name in 'BXY':
            cell(ledger, cell_name, 60)
            port(ledger, f'in-{cell_name}', use='inlet', destination=cell_name, open=True)
        port(ledger, 'XB', use='transfer', source='X', destination='B', open=True)
        port(ledger, 'YB', use='transfer', source='Y', destination='B', open=True)
        port(ledger, 'tap-B', use='tap', source='B', open=True)
        port(ledger, 'wash-X', use='wash', source='X', open=True)
        ledger.setup('filter', 'f1', 'f1', 'filter', H0=2, a=1, Hmax=12, demand=1)
        ledger.setup('filter', 'w1', 'w1', 'wash',
                     Srestore=6, area=2, Imin=1, b=2, continuous=2, settle=2)
        ledger.setup('filter', 'sand', 'f1', 'filter_cell')
        ledger.setup('filter', 'waste', 'w1', 'washwater_basin', capacity=20)
        fill(ledger, 'pB', 'B', 10, 0, 300, at=0, inlet='in-B')
        fill(ledger, 'pX', 'X', 10, 60, 140, at=0, inlet='in-X')
        fill(ledger, 'pY', 'Y', 10, 30, 0, at=10, inlet='in-Y')
        return ledger

    def test_backwash_invalidates_quote_and_replay_is_idempotent(self):
        ledger = self.make_ledger('with-wash.sqlite')
        quote = ledger.quote('B', 'r1', 10, port='tap-B', volume=1,
                             ports=['XB', 'YB'], max_transfers=2, limit=7)
        self.assertTrue(quote['feasible'])
        self.assertEqual([(hop['port'], hop['volume']) for hop in quote['hops']],
                         [('XB', 5), ('YB', 2)])
        self.assertEqual(quote['target_after'], dict(V=17, M=36, A=520))
        self.assertEqual(ledger.inventory('B'), dict(V=10, M=0, A=300, clock=0))
        self.assertEqual(ledger.inventory('X'), dict(V=10, M=60, A=140, clock=0))
        self.assertEqual(ledger.inventory('Y'), dict(V=10, M=30, A=0, clock=10))
        wash = ledger.submit('filter', 'backwash', 'sand', 'w1', 10, cycle='c1',
                             start=8, end=10, volume=6, basin='waste', cell='X', port='wash-X')
        self.assertEqual(wash['status'], 'success')
        self.assertEqual(wash['actual_volume'], 6)
        self.assertEqual(ledger.inventory('X'), dict(V=4, M=24, A=96, clock=10))
        self.assertEqual(ledger.book.get('washwater_basin', 'waste')['V'], 6)
        self.assertEqual(ledger.book.get('washwater_basin', 'waste')['M'], 36)
        hops = [dict(port=hop['port'], volume=hop['volume']) for hop in quote['hops']]
        refused = ledger.submit('reservoir', 'blend', 'B', 'r1', 10, port='tap-B', volume=1,
                                hops=hops, expect='insufficient_water')
        self.assertEqual(refused['status'], 'rejected')
        self.assertEqual(refused['upper_volume'], 4)
        reordered = ledger.submit('reservoir', 'blend', 'B', 'r1', 10, port='tap-B', volume=1,
                                  hops=[dict(port='YB', volume=2), dict(port='XB', volume=5)],
                                  expect='insufficient_water')
        self.assertEqual(reordered['status'], 'rejected')
        self.assertEqual(ledger.inventory('Y'), dict(V=10, M=30, A=0, clock=10))
        self.assertEqual(ledger.inventory('B'), dict(V=10, M=0, A=300, clock=0))
        self.assertEqual(ledger.inventory('X'), dict(V=4, M=24, A=96, clock=10))
        self.assertEqual(ledger.book.get('washwater_basin', 'waste')['V'], 6)
        self.assertEqual(len(ledger.book.items('blend_execution')), 0)
        self.assertTrue(audit.audit(ledger.book)['ok'])

        other = self.make_ledger('without-wash.sqlite')
        same = other.quote('B', 'r1', 10, port='tap-B', volume=1,
                           ports=['XB', 'YB'], max_transfers=2, limit=7)
        self.assertEqual(same['hops'], quote['hops'])
        request = dict(command='blend-1', action='blend-1', target='B', version='r1', at=10,
                       port='tap-B', volume=1,
                       hops=[dict(port=hop['port'], volume=hop['volume']) for hop in same['hops']])
        first = operations.submit(other.book, 'reservoir', 'blend', request)
        self.assertEqual(first['status'], 'success')
        self.assertEqual(first['total_volume'], 7)
        self.assertEqual([hop['debit'] for hop in first['hops']],
                         [dict(V=5, M=30, A=120), dict(V=2, M=6, A=0)])
        self.assertEqual(other.inventory('B'), dict(V=17, M=36, A=520, clock=10))
        other.close()

        reopened = Ledger(other.path)
        self.addCleanup(reopened.close)
        replay = operations.submit(reopened.book, 'reservoir', 'blend', request)
        self.assertEqual(replay, first)
        self.assertEqual(reopened.inventory('B'), dict(V=17, M=36, A=520, clock=10))
        self.assertEqual(reopened.inventory('X'), dict(V=5, M=30, A=120, clock=10))
        self.assertEqual(reopened.inventory('Y'), dict(V=8, M=24, A=0, clock=10))
        draw = operations.submit(reopened.book, 'reservoir', 'draw',
                                 dict(command='draw-1', action='draw-1', target='B',
                                      version='r1', at=10, port='tap-B', volume=1))
        self.assertEqual(draw['status'], 'success')
        self.assertEqual(draw['moved']['V'], 1)
        self.assertTrue(audit.audit(reopened.book)['ok'])


class CliTest(unittest.TestCase):
    """Quote, blend, draw and audit through the command-line entry."""

    def test_quote_blend_draw_audit_over_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'cli.sqlite'
            ledger = Ledger(path)
            reservoir_rule(ledger, maximum_age=100)
            cell(ledger, 'U', 10)
            cell(ledger, 'R', 4)
            cell(ledger, 'D', 100)
            port(ledger, 'UR', use='transfer', source='U', destination='R', open=True)
            port(ledger, 'RD', use='transfer', source='R', destination='D', open=True)
            port(ledger, 'tap-D', use='tap', source='D', open=True)
            for name in 'URD':
                port(ledger, f'in-{name}', use='inlet', destination=name, open=True)
            fill(ledger, 'pU', 'U', 10, 60, 0, inlet='in-U')
            fill(ledger, 'pR', 'R', 2, 0, 0, inlet='in-R')
            fill(ledger, 'pD', 'D', 2, 0, 0, inlet='in-D')
            ledger.close()

            def run(*args, request=None):
                argv = [PYTHON, '-B', '-m', 'water', '--db', str(path), *args]
                if request is not None:
                    filename = Path(directory) / f'request-{run.count}.json'
                    run.count += 1
                    filename.write_text(json.dumps(request), encoding='utf-8')
                    argv += ['--file', str(filename)]
                process = subprocess.run(argv, check=False, capture_output=True, text=True, cwd=ROOT)
                self.assertEqual(process.stderr, '')
                return process.returncode, json.loads(process.stdout)

            run.count = 0
            code, quote = run('reservoir', 'quote', request=dict(
                command='q1', target='D', version='r1', at=0, port='tap-D', volume=1,
                ports=['UR', 'RD'], max_transfers=2, limit=6))
            self.assertEqual(code, 0)
            self.assertTrue(quote['feasible'])
            self.assertEqual(quote['total_volume'], 6)
            code, short = run('reservoir', 'quote', request=dict(
                command='q2', target='D', version='r1', at=0, port='tap-D', volume=1,
                ports=['UR', 'RD'], max_transfers=2, limit=5))
            self.assertEqual(code, 0)
            self.assertFalse(short['feasible'])
            code, shown = run('show', '--kind', 'water_inventory', '--id', 'D')
            self.assertEqual(code, 0)
            self.assertEqual(shown['objects'][0]['state']['clock'], 0)
            code, blend = run('reservoir', 'blend', request=dict(
                command='b1', action='b1', target='D', version='r1', at=0, port='tap-D',
                volume=1, hops=[dict(port='UR', volume=2), dict(port='RD', volume=4)]))
            self.assertEqual(code, 0)
            self.assertEqual(blend['total_volume'], 6)
            code, replay = run('reservoir', 'blend', request=dict(
                command='b1', action='b1', target='D', version='r1', at=0, port='tap-D',
                volume=1, hops=[dict(port='UR', volume=2), dict(port='RD', volume=4)]))
            self.assertEqual(code, 0)
            self.assertEqual(replay, blend)
            code, draw = run('reservoir', 'draw', request=dict(
                command='d1', action='d1', target='D', version='r1', at=0,
                port='tap-D', volume=1))
            self.assertEqual(code, 0)
            self.assertEqual(store.normalize(draw['moved']), dict(V=1, M=2, A=0))
            code, report = run('audit')
            self.assertEqual(code, 0)
            self.assertTrue(report['ok'])


if __name__ == '__main__':
    unittest.main()
