"""Directed connections and current valve eligibility."""
from .store import advance_clock, require

OUTLETS = {'tap', 'wash', 'transfer'}


def connection(book, key, *, source=None, target=None, uses, at, start=None):
    port = book.get('port', key)
    require(port['use'] in uses, 'wrong_port_use')
    require(port['source'] == source and port['target'] == target, 'wrong_direction')
    require(port['open'], 'port_closed')
    require(start is None or start >= port['clock'], 'interval_already_settled')
    advance_clock(port, at)
    book.put('port', key, port)
    return port


def close_outlets(book, cell, at):
    for key, port, _ in book.items('port'):
        if port['source'] == cell and port['use'] in OUTLETS | {'recovery_transfer'}:
            advance_clock(port, at)
            port['open'] = False
            book.put('port', key, port)
