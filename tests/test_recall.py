"""药批撤用、供出联锁与见证排放的回归用例。

工作实例：P 团 8 mL 用药批 drug 实投后入 A，A 又收无关 4 mL，A 向原有 1 mL
无关水的 B 转 5 mL，B 取水 2 mL，A 供出 3 mL 反洗，A 再收 3 mL 无关水。
撤用时 A、B 分别留有 P 的 8/3 与 20/9 mL，B 的取水带走 10/9 mL，
A 的反洗带走 2 mL，四处合计 8 mL。
"""
import tempfile
import unittest
from fractions import Fraction
from pathlib import Path

from water import audit, operations, store


class Fixture:
    def __init__(self, book, prefix=''):
        self.book = book
        self.prefix = prefix
        self.count = 0

    def setup(self, group, kind, target, version, **data):
        self.count += 1
        request = dict(command=f'{self.prefix}setup-{self.count}', target=target, version=version,
                       at=0, kind=kind, data=data)
        receipt = operations.submit(self.book, group, 'setup', request)
        assert receipt['status'] == 'success', receipt
        return receipt

    def act(self, group, operation, target, version, at, command=None, action=None, **payload):
        self.count += 1
        action = action or f'{self.prefix}act-{self.count}'
        request = dict(command=command or action, action=action, target=target,
                       version=version, at=at, **payload)
        return operations.submit(self.book, group, operation, request)

    def seed_contact(self, name, V, M, demand):
        self.setup('contact', 'contact_seed', name, 'c1', V=V, M=M, A=0, demand=demand,
                   source=f'lot-{name}', certificate=f'proof-{name}')

    def seed_reservoir(self, name, V, M):
        self.setup('reservoir', 'reservoir_seed', name, 'r1', V=V, M=M, A=0, waiting=0,
                   minimum=1, source=f'lot-{name}', certificate=f'proof-{name}')


def plant(fx):
    fx.setup('contact', 'contact', 'c1', 'c1', waiting=0, CT=1, minimum=1,
             segments=[dict(id='x', volume=20, k=0)])
    fx.setup('contact', 'contact_lane', 'lane', 'c1')
    fx.setup('contact', 'chemical_batch', 'drug', 'c1', stock=10, concentration=50, expires=100)
    fx.setup('reservoir', 'reservoir', 'r1', 'r1', k=0, minimum=1, maximum_age=1000)
    for cell in 'ABC':
        fx.setup('reservoir', 'reservoir_cell', cell, 'r1', capacity=60)
    fx.setup('reservoir', 'port', 'tap-A', 'r1', use='tap', source='A', open=True)
    fx.setup('reservoir', 'port', 'wash-A', 'r1', use='wash', source='A', open=True)
    fx.setup('reservoir', 'port', 'tap-B', 'r1', use='tap', source='B', open=True)
    fx.setup('reservoir', 'port', 'tap-C', 'r1', use='tap', source='C', open=True)
    fx.setup('reservoir', 'port', 'in-A', 'r1', use='inlet', destination='A', open=True)
    fx.setup('reservoir', 'port', 'in-B', 'r1', use='inlet', destination='B', open=True)
    fx.setup('reservoir', 'port', 'in-C', 'r1', use='inlet', destination='C', open=True)
    fx.setup('reservoir', 'port', 'AB', 'r1', use='transfer', source='A', destination='B', open=True)
    fx.setup('filter', 'filter', 'f1', 'f1', H0=2, a=1, Hmax=12, demand=0)
    fx.setup('filter', 'wash', 'w1', 'w1', Srestore=6, area=2, Imin=1, b=2, continuous=2, settle=2)
    fx.setup('filter', 'filter_cell', 'sand', 'f1')
    fx.setup('filter', 'washwater_basin', 'basin', 'w1', capacity=30)


def history(fx):
    """撤用前已结账的实作：P 先投 drug 再入 A，之后转格、取水、反洗、补无关水。"""
    fx.seed_contact('P', 8, 80, 50)
    fx.act('contact', 'receive', 'P', 'c1', 0, lane='lane')
    dose = fx.act('contact', 'dose', 'P', 'c1', 0, batch='drug', volume=1)
    assert dose['status'] == 'success', dose
    fx.act('contact', 'advance', 'P', 'c1', 2, segment='x', start=0, end=2, flow=10)
    fx.act('contact', 'assess', 'P', 'c1', 2)
    fx.seed_reservoir('Q', 4, 40)
    fx.seed_reservoir('T', 1, 10)
    fx.act('reservoir', 'admit', 'A', 'r1', 2, parcel='P', port='in-A')
    fx.act('reservoir', 'admit', 'A', 'r1', 2, parcel='Q', port='in-A')
    fx.act('reservoir', 'admit', 'B', 'r1', 2, parcel='T', port='in-B')
    fx.act('reservoir', 'transfer', 'A', 'r1', 3, destination='B', port='AB', volume=5)
    fx.act('reservoir', 'draw', 'B', 'r1', 4, port='tap-B', volume=2)
    fx.act('filter', 'backwash', 'sand', 'w1', 5, cycle='cyc', start=4, end=5, volume=3,
           basin='basin', cell='A', port='wash-A')
    fx.seed_reservoir('R', 3, 30)
    fx.seed_reservoir('S', 3, 30)
    fx.act('reservoir', 'admit', 'A', 'r1', 6, parcel='R', port='in-A')
    fx.act('reservoir', 'admit', 'C', 'r1', 6, parcel='S', port='in-C')


def balances(book):
    return {key: {unit: book.get('water_inventory', key)[unit] for unit in 'VMA'}
            for key in 'ABC'}


class RecallTest(unittest.TestCase):
    def open_book(self, directory, name='recall.sqlite'):
        path = Path(directory) / name
        book = store.Book(path)
        book.init()
        return book, path

    def test_recall_trace_hold_and_witnessed_drain(self):
        with tempfile.TemporaryDirectory() as directory:
            book, path = self.open_book(directory)
            fx = Fixture(book)
            plant(fx)
            history(fx)
            self.assertTrue(audit.audit(book)['ok'])
            before = balances(book)
            self.assertEqual(before, {'A': dict(V=7, M=70, A=42),
                                      'B': dict(V=4, M=40, A=16),
                                      'C': dict(V=3, M=30, A=18)})
            stock = book.get('chemical_batch', 'drug')['stock']
            self.assertEqual(stock, 9)

            recall_request = dict(command='recall-1', action='recall-1', target='drug',
                                  version='c1', at=6)
            receipt = operations.submit(book, 'contact', 'recall', recall_request)
            self.assertEqual(receipt['status'], 'success')
            self.assertEqual(receipt['parcels'], ['P'])
            self.assertEqual(receipt['affected'], 8)
            self.assertEqual(receipt['held'], Fraction(44, 9))
            self.assertEqual(receipt['cells']['A']['share'], Fraction(8, 3))
            self.assertEqual(receipt['cells']['B']['share'], Fraction(20, 9))
            kinds = [m['kind'] for m in receipt['movements']]
            self.assertEqual(kinds, ['admission', 'mix_transfer', 'draw_event', 'wash_event'])
            shares = {m['kind']: m['share'] for m in receipt['movements']}
            self.assertEqual(shares, dict(admission=8, mix_transfer=Fraction(10, 3),
                                          draw_event=Fraction(10, 9), wash_event=2))
            carried = sum(m['share'] for m in receipt['movements']
                          if m['kind'] in ('draw_event', 'wash_event'))
            self.assertEqual(sum(c['share'] for c in receipt['cells'].values()) + carried, 8)

            # 撤用只改变当前可用性：体积、余氯质量、龄矩与库存不变
            self.assertEqual(balances(book), before)
            self.assertEqual(book.get('chemical_batch', 'drug')['stock'], stock)
            self.assertTrue(book.get('chemical_batch', 'drug')['recalled'])
            self.assertEqual(book.get('reservoir_cell', 'A')['tainted'], Fraction(8, 3))
            self.assertEqual(book.get('reservoir_cell', 'B')['tainted'], Fraction(20, 9))
            self.assertEqual(book.get('reservoir_cell', 'C').get('tainted', 0), 0)
            book.db.close()

            # 重开账簿：撤用前已结账的簿（冻结版写就）上继续办理
            with store.Book(path) as book:
                fx = Fixture(book, 're-')
                replay = operations.submit(book, 'contact', 'recall', recall_request)
                self.assertEqual(replay, receipt)
                alias = operations.submit(book, 'contact', 'recall',
                                          dict(recall_request, command='recall-1-alias'))
                self.assertEqual(alias, receipt)
                with self.assertRaisesRegex(store.Reject, 'identity_conflict'):
                    operations.submit(book, 'contact', 'recall', dict(recall_request, at=7))
                self.assertEqual(len(book.items('recall_event')), 1)
                self.assertEqual(book.get('reservoir_cell', 'A')['tainted'], Fraction(8, 3))

                # 受影响格的普通供出全部被联锁挡住，且不扣任何库存
                draw = fx.act('reservoir', 'draw', 'B', 'r1', 7, port='tap-B', volume=1)
                self.assertEqual((draw['status'], draw['reason']), ('rejected', 'recall_locked'))
                transfer = fx.act('reservoir', 'transfer', 'A', 'r1', 7, destination='B',
                                  port='AB', volume=1)
                self.assertEqual((transfer['status'], transfer['reason']),
                                 ('rejected', 'recall_locked'))
                wash = fx.act('filter', 'backwash', 'sand', 'w1', 7, cycle='cyc', start=6, end=7,
                              volume=1, basin='basin', cell='A', port='wash-A')
                self.assertEqual((wash['status'], wash['reason']), ('rejected', 'recall_locked'))
                self.assertEqual(book.get('washwater_basin', 'basin')['V'], 3)
                self.assertEqual(book.get('water_inventory', 'A')['V'], 7)
                self.assertEqual(book.get('water_inventory', 'B')['V'], 4)

                # 与该批无关的 C 格仍可取水
                draw_c = fx.act('reservoir', 'draw', 'C', 'r1', 7, port='tap-C', volume=1)
                self.assertEqual(draw_c['status'], 'success')
                self.assertEqual(draw_c['moved'], dict(V=1, M=10, A=7))

                # 撤用后正常投药不得再扣该批库存
                fx.seed_contact('P3', 4, 40, 4)
                fx.act('contact', 'receive', 'P3', 'c1', 7, lane='lane')
                dose = fx.act('contact', 'dose', 'P3', 'c1', 7, batch='drug', volume=1)
                self.assertEqual((dose['status'], dose['reason']), ('rejected', 'batch_recalled'))
                self.assertEqual(book.get('chemical_batch', 'drug')['stock'], 9)

                # 值班闭锁：未排清不得确认解除，确认前普通供出始终被扣住
                early = fx.act('reservoir', 'release', 'B', 'r1', 7)
                self.assertEqual((early['status'], early['reason']),
                                 ('rejected', 'recall_not_drained'))
                partial = fx.act('reservoir', 'drain', 'B', 'r1', 7, witness='duty-1',
                                 destination='waste-book', volume=3)
                self.assertEqual((partial['status'], partial['reason']),
                                 ('rejected', 'partial_recall_drain'))
                drained = fx.act('reservoir', 'drain', 'B', 'r1', 7, witness='duty-1',
                                 destination='waste-book', volume=4)
                self.assertEqual(drained['status'], 'success')
                self.assertEqual(drained['moved'], dict(V=4, M=40, A=28))
                self.assertEqual(drained['tainted'], Fraction(20, 9))
                self.assertEqual(balances(book)['B'], dict(V=0, M=0, A=0))
                held = fx.act('reservoir', 'draw', 'B', 'r1', 7, port='tap-B', volume=1)
                self.assertEqual((held['status'], held['reason']), ('rejected', 'recall_locked'))

                # 排清并补入无关合格水后仍扣住，直到值班员单独确认
                fx.seed_reservoir('U', 4, 40)
                fx.act('reservoir', 'admit', 'B', 'r1', 8, parcel='U', port='in-B')
                still = fx.act('reservoir', 'draw', 'B', 'r1', 8, port='tap-B', volume=1)
                self.assertEqual((still['status'], still['reason']), ('rejected', 'recall_locked'))
                hold = audit.show(book, kind='reservoir_cell', identity='B')['objects'][0]
                self.assertEqual(hold['recall_hold']['held'], True)
                release = fx.act('reservoir', 'release', 'B', 'r1', 8)
                self.assertEqual(release['status'], 'success')
                self.assertEqual(release['cleared'], Fraction(20, 9))
                hold = audit.show(book, kind='reservoir_cell', identity='B')['objects'][0]
                self.assertEqual(hold['recall_hold'],
                                 dict(held=False, tainted=0, pending_clearance=False,
                                      cleared=Fraction(20, 9)))
                draw_b = fx.act('reservoir', 'draw', 'B', 'r1', 8, port='tap-B', volume=1)
                self.assertEqual(draw_b['status'], 'success')
                self.assertEqual(draw_b['moved'], dict(V=1, M=10, A=8))

                # 撤用前的入池、取水、反洗实作及其评估凭据原样可查
                admission = [r for _, r, _ in book.items('admission') if r['parcel'] == 'P']
                self.assertEqual(len(admission), 1)
                self.assertEqual(admission[0]['moved']['V'], 8)
                assessment = book.get('assessment', admission[0]['evidence']['assessment'])
                self.assertTrue(assessment['qualified'])
                draws = sorted(r['moved']['V'] for _, r, _ in book.items('draw_event'))
                self.assertEqual(draws, [1, 1, 2])
                washes = [r for _, r, _ in book.items('wash_event')]
                self.assertEqual(washes[0]['withdrawal']['moved']['V'], 3)
                events = [r for _, r, _ in book.items('recall_event')]
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]['cells']['B']['share'], Fraction(20, 9))
                self.assertTrue(audit.audit(book)['ok'])

    def test_recalled_parcel_cannot_enter_after_reroute(self):
        with tempfile.TemporaryDirectory() as directory:
            book, _ = self.open_book(directory)
            fx = Fixture(book)
            plant(fx)
            fx.seed_contact('P2', 6, 60, 120)
            fx.act('contact', 'receive', 'P2', 'c1', 0, lane='lane')
            unmet = fx.act('contact', 'dose', 'P2', 'c1', 0, batch='drug', volume=1)
            self.assertEqual((unmet['status'], unmet['reason']), ('accepted_unmet', 'demand_unmet'))
            fx.act('contact', 'dose', 'P2', 'c1', 0, batch='drug', volume=1)
            fx.act('contact', 'reroute', 'P2', 'c1', 1, lane='lane')
            fx.act('contact', 'advance', 'P2', 'c1', 3, segment='x', start=1, end=3, flow=10)
            assess = fx.act('contact', 'assess', 'P2', 'c1', 3)
            self.assertEqual((assess['status'], assess['qualified']), ('success', True))

            # 确已扣药但当次未满足需氯量的实投同样认定该水团；同一水团只算一团
            receipt = fx.act('contact', 'recall', 'drug', 'c1', 4)
            self.assertEqual(receipt['status'], 'success')
            self.assertEqual(receipt['parcels'], ['P2'])
            self.assertEqual(receipt['cells'], {})

            # 同一水团改道后完成接触并合格，撤用后提交入池仍被拒绝
            admit = fx.act('reservoir', 'admit', 'A', 'r1', 4, parcel='P2', port='in-A')
            self.assertEqual((admit['status'], admit['reason']), ('rejected', 'parcel_recalled'))
            parcel = book.get('water_parcel', 'P2')
            self.assertEqual((parcel['location'], parcel['V'], parcel['M']), ('outlet', 6, 40))
            self.assertEqual(book.get('water_inventory', 'A')['V'], 0)

            # 撤用前的评估凭据原样查回；正常投药不再扣该批库存
            assessment = book.get('assessment', parcel['assessment'])
            self.assertTrue(assessment['qualified'])
            self.assertEqual(assessment['attempt'], parcel['attempt'])
            fx.seed_contact('P3', 4, 40, 4)
            fx.act('contact', 'receive', 'P3', 'c1', 5, lane='lane')
            dose = fx.act('contact', 'dose', 'P3', 'c1', 5, batch='drug', volume=1)
            self.assertEqual((dose['status'], dose['reason']), ('rejected', 'batch_recalled'))
            self.assertEqual(book.get('chemical_batch', 'drug')['stock'], 8)
            self.assertTrue(audit.audit(book)['ok'])

    def test_recall_on_reopened_legacy_book_and_duplicate_guard(self):
        """从冻结版已能写出的账开始：重开后办理撤用，重送不多计。"""
        with tempfile.TemporaryDirectory() as directory:
            book, path = self.open_book(directory)
            fx = Fixture(book)
            plant(fx)
            history(fx)
            book.db.close()
            with store.Book(path) as book:
                book.init()  # 与 CLI 重开账簿相同的幂等建表
                fx = Fixture(book)
                receipt = fx.act('contact', 'recall', 'drug', 'c1', 6)
                self.assertEqual(receipt['status'], 'success')
                self.assertEqual(receipt['held'], Fraction(44, 9))
                again = fx.act('contact', 'recall', 'drug', 'c1', 7)
                self.assertEqual((again['status'], again['reason']),
                                 ('rejected', 'batch_recalled'))
                self.assertEqual(len(book.items('recall_event')), 1)
                self.assertEqual(book.get('reservoir_cell', 'A')['tainted'], Fraction(8, 3))
                self.assertTrue(audit.audit(book)['ok'])


if __name__ == '__main__':
    unittest.main()
