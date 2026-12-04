"""补混试算与多跳调水实作。

`quote` 只读：从当前账况投影到申请分钟，在可用有向转格口内搜索总调水量
最小的跳序，或明确答复限额内无解。每跳为正整数毫升，同一毫升经过两跳计
两次调水量。每跳开始时按真实转格规则检查当下的来源、端口和目的容量，
允许中转格先混合、再成为下一跳的合格来源。末态用目标取水口的真实取水
条件检查拟取量，目标本来就能取时返回零调水。试算不推进实账时钟、不移
动库存、不留下实作分录。

同样省水的多张单按固定默认次序取舍：目标格补混后的水龄余量优先，其次
余氯余量，再其次笔数与端口申请序，申请人无需另填计算模式。

`blend` 实作：只能执行提交的那张顺序和调量。试算不锁水，执行在同一笔
写事务中逐跳按当时实账核对，并在落账前再次确认取水口确实能供出拟取量；
任一环节失败整单回滚。取水仍由 `reservoir draw` 另行办理。
"""
from . import ports
from .inventory import account, add, balance, failures, quality, ratios, take
from .store import ident, number, require


def quote(book, request):
    require(isinstance(request, dict), 'invalid_request')
    command = ident(request.get('command'))
    require('action' not in request, 'unexpected_action')
    key = ident(request.get('target'))
    at = number(request.get('at'), integer=True)
    version = ident(request.get('version'))
    cell = book.get('reservoir_cell', key)
    require(version == cell['version'], 'version_mismatch', current=cell['version'])
    tap_key = ident(request.get('port'))
    tap = book.get('port', tap_key)
    require(tap['use'] == 'tap', 'wrong_port_use')
    require(tap['source'] == key and tap['target'] is None, 'wrong_direction')
    volume = number(request.get('volume'), integer=True, positive=True)
    limit = number(request.get('limit'), integer=True)
    max_transfers = number(request.get('max_transfers'), integer=True)
    port_keys = request.get('ports')
    require(isinstance(port_keys, list), 'invalid_ports')
    port_keys = [ident(item) for item in port_keys]
    require(len(set(port_keys)) == len(port_keys), 'duplicate_port')

    cells = {}
    state = {}

    def load(cell_key):
        if cell_key not in cells:
            cell, body, rule = account(book, cell_key, at, project=True)
            cells[cell_key] = (cell, rule)
            state[cell_key] = body

    load(key)
    directed = {}
    for port_key in port_keys:
        port = book.get('port', port_key)
        require(port['use'] in ('transfer', 'recovery_transfer'), 'wrong_port_use')
        load(port['source'])
        load(port['target'])
        directed[port_key] = port
    usable = [(port_key, directed[port_key]) for port_key in port_keys
              if directed[port_key]['open'] and directed[port_key]['clock'] <= at]
    target_cell, target_rule = cells[key]
    tap_ready = tap['open'] and tap['clock'] <= at

    def goal(now):
        return (tap_ready and not target_cell['isolated']
                and not failures(now[key], target_rule) and volume <= now[key]['V'])

    def rank(total, now, sequence):
        body = now[key]
        return (total,
                body['A'] / body['V'] - target_rule['maximum_age'],
                target_rule['minimum'] - body['M'] / body['V'],
                len(sequence),
                tuple(sequence))

    best = {}

    def consider(total, now, sequence):
        current = rank(total, now, sequence)
        if not best or current < best['rank']:
            best.update(rank=current, total=total, sequence=list(sequence),
                        state={name: dict(body) for name, body in now.items()})

    def explore(now, sequence, total):
        if goal(now):
            consider(total, now, sequence)
            return
        if len(sequence) >= max_transfers or (best and total >= best['total']):
            return
        previous = sequence[-1][0] if sequence else None
        for port_key, port in usable:
            if port_key == previous:
                continue
            source, destination = port['source'], port['target']
            source_cell, source_rule = cells[source]
            destination_cell, _ = cells[destination]
            if source_cell['isolated']:
                continue
            uses = (('recovery_transfer',) if destination_cell['isolated']
                    else ('transfer', 'recovery_transfer'))
            if port['use'] not in uses:
                continue
            body = now[source]
            if failures(body, source_rule):
                continue
            budget = limit - total
            if best:
                budget = min(budget, best['total'] - total)
            upper = min(body['V'], destination_cell['capacity'] - now[destination]['V'], budget)
            for hop_volume in range(1, int(upper) + 1):
                ratio = number(hop_volume) / body['V']
                follow = {name: dict(entry) for name, entry in now.items()}
                moved = dict(V=hop_volume, M=body['M'] * ratio, A=body['A'] * ratio)
                for field, amount in moved.items():
                    follow[source][field] -= amount
                    follow[destination][field] += amount
                explore(follow, sequence + [(port_key, hop_volume)], total + hop_volume)

    explore(state, [], 0)
    base = dict(command=command, target=key, at=at, version=version, port=tap_key,
                volume=volume, limit=limit, max_transfers=max_transfers)
    if not best:
        return dict(status='success', feasible=False, reason='no_feasible_plan', **base)
    body = best['state'][key]
    hops = [dict(port=port_key, source=directed[port_key]['source'],
                 destination=directed[port_key]['target'], volume=hop_volume)
            for port_key, hop_volume in best['sequence']]
    return dict(status='success', feasible=True, reason='ok', hops=hops,
                total_volume=best['total'], target_after=balance(body),
                margins=dict(age=target_rule['maximum_age'] - body['A'] / body['V'],
                             residual=body['M'] / body['V'] - target_rule['minimum']),
                draw=dict(port=tap_key, volume=volume), **ratios(body), **base)


def blend(book, request):
    key = request['target']
    at = request['at']
    tap_key = ident(request['port'])
    volume = number(request['volume'], integer=True, positive=True)
    hops_request = request['hops']
    require(isinstance(hops_request, list), 'invalid_hops')
    plan = []
    for entry in hops_request:
        require(isinstance(entry, dict), 'invalid_hops')
        port_key = ident(entry.get('port'))
        hop_volume = number(entry.get('volume'), integer=True, positive=True)
        port = book.get('port', port_key)
        source, destination = port['source'], port['target']
        require(source is not None and destination is not None and source != destination,
                'wrong_direction')
        plan.append((port_key, hop_volume, source, destination))

    cells = {}
    bodies = {}

    def settle(cell_key):
        if cell_key not in cells:
            cell, body, rule = account(book, cell_key, at)
            cells[cell_key] = (cell, rule)
            bodies[cell_key] = body
        return cells[cell_key], bodies[cell_key]

    (target_cell, _), _ = settle(key)
    book.match(request, target_cell)
    hops = []
    total = 0
    for port_key, hop_volume, source, destination in plan:
        (source_cell, source_rule), source_body = settle(source)
        (destination_cell, _), destination_body = settle(destination)
        require(not source_cell['isolated'], 'cell_isolated')
        quality(source_body, source_rule)
        connection = ports.connection(
            book, port_key, source=source, target=destination,
            uses={'recovery_transfer'} if destination_cell['isolated']
            else {'transfer', 'recovery_transfer'}, at=at)
        before = balance(source_body)
        moved = take(source_body, hop_volume)
        add(destination_cell, destination_body, moved)
        book.move(f'cell:{source}', f'cell:{destination}', **moved)
        hops.append(dict(source=source, destination=destination, port=port_key,
                         port_version=connection['version'], volume=hop_volume,
                         debit=moved, credit=moved, before=before,
                         after=balance(source_body),
                         destination_after=balance(destination_body)))
        total += hop_volume
    (cell, rule), body = settle(key)
    connection = ports.connection(book, tap_key, source=key, uses={'tap'}, at=at)
    require(not cell['isolated'], 'cell_isolated')
    quality(body, rule)
    require(volume <= body['V'], 'insufficient_water', upper_volume=body['V'])
    for cell_key, body in bodies.items():
        book.put('water_inventory', cell_key, body)
    record = dict(target=key, port=tap_key, port_version=connection['version'],
                  volume=volume, hops=hops, total_volume=total,
                  target_after=balance(bodies[key]), **ratios(bodies[key]))
    book.put('blend_execution', request['action'], record, new=True)
    return record
