"""Offline scenarios submitted through the same public command dispatcher."""
from .audit import audit
from .operations import submit


class Scenario:
    def __init__(self, book, name):
        self.book, self.name = book, name
        self.receipts = []

    def key(self, name):
        return f'{self.name}:{name}'

    def call(self, group, operation, target, at, version, *, expect='ok', **payload):
        action = self.key(f'event-{len(self.receipts) + 1}')
        request = dict(command=action, target=self.key(target), at=at, version=self.key(version), **payload)
        if operation != 'setup':
            request['action'] = action
        receipt = submit(self.book, group, operation, request)
        self.receipts.append(receipt)
        if receipt['reason'] != expect:
            raise ValueError(f'{self.name} {operation}: expected {expect}, got {receipt}')
        return receipt

    def setup(self, group, kind, target, version, **data):
        return self.call(group, 'setup', target, 0, version, kind=kind, data=data)

    def filter_setup(self, capacity=4):
        self.setup('filter', 'filter', 'f1', 'f1', H0=2, a=1, Hmax=12, demand=1)
        self.setup('filter', 'wash', 'w1', 'w1', Srestore=6, area=2, Imin=1, b=2, continuous=2, settle=2)
        self.setup('filter', 'filter_cell', 'sand', 'f1')
        self.setup('filter', 'washwater_basin', 'waste', 'w1', capacity=capacity)
        self.setup('filter', 'wash_source', 'truck', 'w1', source=self.key('truck-lot'),
                   certificate=self.key('truck-proof'), V=30, M=0)

    def run(self, start=0, volume=10, expect='ok', parcel='p'):
        return self.call('filter', 'run', 'sand', start + 1, 'f1', expect=expect,
                         start=start, end=start + 1, flow=volume, volume=volume,
                         parcel=self.key(parcel), concentration=1)

    def wash(self, start, volume, *, cell=False, expect='ok'):
        source = dict(cell=self.key('A'), port=self.key('wash')) if cell else dict(source=self.key('truck'))
        return self.call('filter', 'backwash', 'sand', start + 2, 'w1', expect=expect,
                         cycle=self.key('cycle'), start=start, end=start + 2,
                         basin=self.key('waste'), volume=volume, observation='synthetic', **source)

    def recover(self, at, expect='ok'):
        return self.call('filter', 'recover', 'sand', at, 'w1', cycle=self.key('cycle'), expect=expect)

    def contact_setup(self, *, waiting=0, minimum=2, ct=12, cross_zero=False):
        half = dict(n=1, d=2)
        segments = ([dict(id='x', volume=30, k=1)] if cross_zero else
                    [dict(id='x', volume=20, k=half), dict(id='y', volume=20, k=half)])
        self.setup('contact', 'contact', 'c1', 'c1', minimum=minimum, CT=ct,
                   waiting=waiting, segments=segments)
        self.setup('contact', 'contact_lane', 'lane', 'c1')
        for batch, concentration, expires in [('drug', 50, 100), ('weak', 5, 100), ('old', 50, 1)]:
            self.setup('contact', 'chemical_batch', batch, 'c1', stock=10, concentration=concentration, expires=expires)

    def seed(self, kind, name, V, M, A, *, at=0, **extras):
        group, version = ('contact', 'c1') if kind == 'contact_seed' else ('reservoir', 'r1')
        self.call(group, 'setup', name, at, version, kind=kind,
                  data=dict(V=V, M=M, A=A, source=self.key(f'lot-{name}'),
                            certificate=self.key(f'proof-{name}'), **extras))

    def receive(self, at):
        return self.call('contact', 'receive', 'p', at, 'c1', lane=self.key('lane'))

    def dose(self, at, batch='drug', expect='ok', volume=1):
        return self.call('contact', 'dose', 'p', at, 'c1', batch=self.key(batch), volume=volume, expect=expect)

    def flow(self, segment, start, end, *, expect='ok', mode='flow', flow=10, at=None):
        return self.call('contact', 'advance', 'p', end if at is None else at, 'c1', expect=expect,
                         segment=segment, start=start, end=end, mode=mode, flow=flow)

    def treat(self, minute):
        self.flow('x', minute, minute + 2)
        self.flow('y', minute + 2, minute + 4)
        return self.call('contact', 'assess', 'p', minute + 4, 'c1')

    def bypass(self, at):
        return self.call('contact', 'advance', 'p', at, 'c1', mode='bypass', position=self.key('siding'),
                         expect='observed_bypass')

    def reroute(self, at):
        return self.call('contact', 'reroute', 'p', at, 'c1', lane=self.key('lane'))

    def reservoir_setup(self, *, minimum=2, maximum_age=4, k=0):
        self.setup('reservoir', 'reservoir', 'r1', 'r1', k=k, minimum=minimum, maximum_age=maximum_age)
        for key in ('A', 'B'):
            self.setup('reservoir', 'reservoir_cell', key, 'r1', capacity=60)
        for name, use, cell in [('tap', 'tap', 'A'), ('wash', 'wash', 'A'), ('tap-B', 'tap', 'B'),
                                ('in', 'inlet', 'A'), ('in-B', 'inlet', 'B'), ('recovery', 'recovery', 'A')]:
            endpoint = 'destination' if use in ('inlet', 'recovery') else 'source'
            self.setup('reservoir', 'port', name, 'r1', use=use, open=True, **{endpoint: self.key(cell)})
        self.setup('reservoir', 'port', 'AB', 'r1', use='transfer', open=True,
                   source=self.key('A'), destination=self.key('B'))

    def admitted_seed(self, name, V, M, A, cell='A', port='in', at=0):
        self.seed('reservoir_seed', name, V, M, A, waiting=0, minimum=0, at=at)
        return self.admit(at, name, cell, port)

    def admit(self, at, parcel='p', cell='A', port='in', expect='ok'):
        return self.call('reservoir', 'admit', cell, at, 'r1', parcel=self.key(parcel),
                         port=self.key(port), expect=expect)

    def draw(self, at, volume, cell='A', port='tap', expect='ok'):
        return self.call('reservoir', 'draw', cell, at, 'r1', volume=volume, port=self.key(port), expect=expect)


def filter_normal(s):
    s.filter_setup()
    s.run()
    s.run(1, 1, 'filter_unavailable')
    s.wash(1, 4)
    s.recover(4, 'settling')
    s.recover(5)
    s.run(5, 1, parcel='after')


def filter_failure(s):
    s.filter_setup()
    s.run(volume=11, expect='head_limit')
    s.run()
    s.wash(1, 0, expect='invalid_number')
    s.wash(1, 2, expect='weak_wash')
    s.wash(3, 4, expect='waste_capacity')
    s.call('filter', 'dispose', 'waste', 3, 'w1', volume=2)
    s.wash(3, 4)
    s.recover(7)


def contact_normal(s):
    s.contact_setup()
    s.seed('contact_seed', 'p', 10, 0, 0, demand=10)
    s.receive(0)
    s.dose(0)
    return s.treat(0)


def contact_failure(s):
    s.contact_setup()
    s.seed('contact_seed', 'p', 10, 0, 0, demand=10)
    s.receive(0)
    s.dose(1, 'old', 'batch_expired')
    s.dose(0, 'weak', 'demand_unmet')
    s.flow('x', 0, 2, expect='demand_unmet')
    s.dose(0, 'weak')
    s.dose(0)
    s.flow('x', 0, 2)
    s.flow('y', 2, 3, expect='short_or_long_flow')
    s.bypass(3)
    s.reroute(3)
    s.dose(3)
    s.treat(3)


def reservoir_normal(s):
    s.reservoir_setup()
    s.admitted_seed('one', 10, 20, 40)
    s.admitted_seed('two', 10, 40, 0)
    return s.draw(0, 5)


def reservoir_failure(s):
    s.reservoir_setup(k=dict(n=1, d=2))
    s.admitted_seed('one', 10, 30, 0)
    s.admitted_seed('two', 30, 90, 0, 'B', 'in-B')
    s.draw(0, 11, expect='insufficient_water')
    s.call('reservoir', 'transfer', 'B', 0, 'r1', destination=s.key('A'), port=s.key('AB'), volume=1,
           expect='wrong_direction')
    s.draw(3, 1, expect='low_residual')
    s.draw(2, 10)
    s.draw(2, 1, expect='empty_cell')
    s.draw(2, 1, 'B', 'tap-B')


def filter_to_tap(s, shortcut=False, stale=False):
    s.filter_setup()
    s.contact_setup(waiting=1 if stale else 0)
    s.reservoir_setup(maximum_age=30)
    s.run()
    s.receive(1)
    s.dose(1)
    if shortcut:
        s.flow('x', 1, 3)
        s.bypass(3)
        s.admit(3, expect='contact_not_qualified')
        s.reroute(3)
        s.dose(3)
    minute = 3 if shortcut else 1
    s.treat(minute)
    if stale:
        s.admit(minute + 5, expect='low_outlet_residual')
        s.reroute(minute + 5)
        s.dose(minute + 5)
        minute += 5
        s.treat(minute)
    s.admit(minute + 4)
    s.draw(minute + 4, 5)


def wash_loop(s, fault=False):
    s.filter_setup()
    s.reservoir_setup(minimum=0, maximum_age=30)
    s.admitted_seed('one', 4, 4, 0)
    s.run()
    if fault:
        s.wash(1, 2, expect='weak_wash')
        s.wash(3, 4, cell=True, expect='waste_capacity')
        s.call('filter', 'dispose', 'waste', 3, 'w1', volume=2)
    start = 3 if fault else 1
    s.wash(start, 4, cell=True)
    s.draw(start + 2, 4, expect='empty_cell')
    s.recover(start + 4)
    s.run(start + 4, 4, parcel='after')


def cell_reopen(s, recycled=False):
    s.reservoir_setup()
    s.admitted_seed('one', 10, 10, 60)
    s.admitted_seed('two', 10, 30, 0, 'B', 'in-B')
    s.draw(0, 1, expect='low_residual')
    s.call('reservoir', 'isolate', 'A', 0, 'r1')
    s.draw(0, 1, 'B', 'tap-B')
    s.contact_setup()
    s.seed('contact_seed', 'p', 10, 0, 0, demand=10)
    s.receive(0)
    s.dose(0)
    s.bypass(0)
    s.admit(0, port='recovery', expect='contact_not_qualified')
    if recycled:
        s.reroute(0)
        s.dose(0, 'weak')
        s.treat(0)
        s.call('reservoir', 'valve', 'recovery', 4, 'r1', open=True)
        s.admit(4, port='recovery')
        s.call('reservoir', 'reopen', 'A', 4, 'r1', ports=[s.key('tap')], expect='low_residual')
        s.admitted_seed('fresh', 30, 120, 0, port='recovery', at=4)
        minute = 4
    else:
        s.admitted_seed('fresh', 10, 30, 0, port='recovery')
        minute = 0
    s.call('reservoir', 'reopen', 'A', minute, 'r1', ports=[s.key('tap')])
    s.draw(minute, 5)


def handover_pqr(s):
    # Two empty cells with the brief's exact capacities and named inlets.
    s.setup('reservoir', 'reservoir', 'r1', 'r1', k=0, minimum=1, maximum_age=999)
    s.setup('reservoir', 'reservoir_cell', 'A', 'r1', capacity=6)
    s.setup('reservoir', 'reservoir_cell', 'B', 'r1', capacity=4)
    s.setup('reservoir', 'port', 'inA', 'r1', use='inlet', open=True,
            destination=s.key('A'))
    s.setup('reservoir', 'port', 'inB', 'r1', use='inlet', open=True,
            destination=s.key('B'))
    s.setup('reservoir', 'port', 'tapA', 'r1', use='tap', open=True, source=s.key('A'))
    s.seed('reservoir_seed', 'P', 4, 8, 0, waiting=0, minimum=0)
    s.seed('reservoir_seed', 'Q', 6, 12, 0, waiting=0, minimum=0)
    s.seed('reservoir_seed', 'R', 2, 4, 0, waiting=0, minimum=0)
    # Round 1: P may use A or B; Q only A; R only A.  Exact max packing is
    # P->B (4) + Q->A (6) = 10 mL, leaving R pending.
    opened = s.call('reservoir', 'handover_open', 'sheet', 0, 'sheet-v1',
                    items=[dict(parcel=s.key('P'), ports=[s.key('inA'), s.key('inB')]),
                           dict(parcel=s.key('Q'), ports=[s.key('inA')]),
                           dict(parcel=s.key('R'), ports=[s.key('inA')])])
    assert opened['selected_total'] == 10
    assert [(a['parcel'], a['cell']) for a in opened['admitted']] == [
        (s.key('P'), s.key('B')), (s.key('Q'), s.key('A'))]
    # Next minute a real 2 mL draw frees A's capacity; quality and clock allow it.
    s.draw(1, 2, cell='A', port='tapA')
    # Fixed policy: the sheet exclusively owns pending R; the legacy entry refuses.
    s.call('reservoir', 'admit', 'A', 1, 'r1', parcel=s.key('R'), port=s.key('inA'),
           expect='parcel_handed_over')
    # Continuing the original order settles R for the new minute (+2 mL).
    continued = s.call('reservoir', 'handover_continue', 'sheet', 1, 'sheet-v1')
    assert continued['selected_total'] == 2
    assert [(a['parcel'], a['cell'], a['volume']) for a in continued['admitted']] == [
        (s.key('R'), s.key('A'), 2)]


SCENARIOS = {
    'filter-normal': filter_normal, 'filter-failure': filter_failure,
    'contact-normal': contact_normal, 'contact-failure': contact_failure,
    'reservoir-normal': reservoir_normal, 'reservoir-failure': reservoir_failure,
    'filter-to-tap': filter_to_tap, 'filter-to-tap-recovery': lambda s: filter_to_tap(s, shortcut=True),
    'filter-to-tap-stale': lambda s: filter_to_tap(s, stale=True),
    'wash-loop': wash_loop, 'wash-loop-recovery': lambda s: wash_loop(s, fault=True),
    'cell-reopen': cell_reopen, 'cell-reopen-recovery': lambda s: cell_reopen(s, recycled=True),
    'handover-pqr': handover_pqr,
}


def demo(book, name):
    scenario = Scenario(book, name)
    SCENARIOS[name](scenario)
    result = audit(book)
    return dict(scenario=name, receipts=scenario.receipts, ok=result['ok'], discrepancies=result['discrepancies'])
