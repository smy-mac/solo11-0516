"""Public application entry points shared by CLI and fixture execution."""
from functools import partial

from . import backwash, contact, dosing, filtration, handover, inventory, setup
from .store import number, require


def evidence(book, request, group, kind):
    entity_kind = request['entity']
    supported = {'filter': ('filter_cell', 'washwater_basin', 'wash_source'),
                 'contact': ('water_parcel', 'contact_lane', 'chemical_batch'),
                 'reservoir': ('reservoir_cell', 'port')}
    require(entity_kind in supported[group], 'invalid_entity_kind')
    entity = book.get(entity_kind, request['target'])
    version = entity.get('version')
    if entity_kind == 'water_parcel' and 'attempt' in entity:
        version = book.get('path_attempt', entity['attempt'])['version']
    require(version == request['version'], 'version_mismatch', current=version)
    record = dict(entity=entity_kind, target=request['target'], version=version, at=request['at'],
                  data=request['data'])
    if kind == 'observation':
        record['measured'] = number(request['measured'], integer=True)
        require(record['measured'] <= request['at'], 'future_observation')
    book.put(kind, request['command'], record, new=True)
    return dict(evidence=record)


GROUPS = {
    'filter': dict(run=filtration.run, backwash=backwash.backwash, dispose=backwash.dispose,
                   recover=backwash.recover),
    'contact': dict(receive=contact.receive, dose=dosing.dose, advance=contact.advance,
                    assess=contact.assess, reroute=contact.reroute, discharge=contact.discharge,
                    switch=setup.lane_switch),
    'reservoir': dict(admit=inventory.admit, transfer=inventory.transfer, isolate=inventory.isolate,
                      reopen=inventory.reopen, draw=inventory.draw, switch=inventory.switch,
                      valve=inventory.set_port,
                      handover_open=handover.open_order, handover_add=handover.add_items,
                      handover_continue=handover.continue_round, handover_close=handover.close_order,
                      handover=handover.handover),
}
for name, handlers in GROUPS.items():
    handlers['setup'] = partial(setup.setup, group=name)
    handlers['observe'] = partial(evidence, group=name, kind='observation')
    handlers['plan'] = partial(evidence, group=name, kind='plan')


def submit(book, group, operation, request):
    return book.execute(group, operation, request, GROUPS[group][operation],
                        actual=operation not in {'setup', 'observe', 'plan'})
