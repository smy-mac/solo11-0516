"""Regression tests for the identifier/minute receipt fast path.

Covers the handover workflow from the task brief:

* old-ledger equivalence with ``audit.history`` (target / action / any
  report number, inclusive minute bounds, de-duplicated, seq ordered,
  success and business-rejected receipts, full command lists);
* index-backed paging with a durable cursor that survives a new process and
  an unrelated same-minute observation;
* late report numbers attached to an old action (the B-draw resent under the
  A cell id) and the before/after lists seen from the first page;
* change detection that forces a restart when a report number is added to a
  page-one receipt, plus the opt-in snapshot semantics;
* identical pages on a tidy small book and a large book grown with
  in-range non-matching observations, with query-plan and decode counts
  proving the page path never scans those events or decodes their objects;
* one-time index preparation on a book written by the frozen baseline;
* conflict/rollback of report envelopes and unchanged legacy CLI output.
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from water import audit, operations, receipt_index as ri, store

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable or str(Path('/proc/self/exe').resolve())
MINUTE = 7
BASELINE_SUBJECT = 'Verified Workbench V2 baseline'


def request(command, action, target, at=MINUTE, version='r1', **payload):
    """Build a public write request; setup/observe/plan omit ``action``."""
    result = dict(command=command, target=target, at=at, version=version)
    if action is not None:
        result['action'] = action
    result.update(payload)
    return result


def core_requests():
    """The prescribed local book: B draw first, then two A draws, same minute."""
    setup = [
        request('cmd-rule', None, 'r1', 0, kind='reservoir',
                data=dict(k=0, minimum=0, maximum_age=30)),
        request('cmd-cell-A', None, 'A', 0, kind='reservoir_cell', data=dict(capacity=60)),
        request('cmd-cell-B', None, 'B', 0, kind='reservoir_cell', data=dict(capacity=60)),
        request('cmd-port-tap-A', None, 'tap-A', 0, kind='port',
                data=dict(use='tap', open=True, source='A')),
        request('cmd-port-tap-B', None, 'tap-B', 0, kind='port',
                data=dict(use='tap', open=True, source='B')),
        request('cmd-port-in-A', None, 'in-A', 0, kind='port',
                data=dict(use='inlet', open=True, destination='A')),
        request('cmd-port-in-B', None, 'in-B', 0, kind='port',
                data=dict(use='inlet', open=True, destination='B')),
        request('cmd-seed-A', None, 'seed-A', 0, kind='reservoir_seed',
                data=dict(V=20, M=0, A=0, source='lot-A', certificate='proof-A',
                          waiting=0, minimum=0)),
        request('cmd-seed-B', None, 'seed-B', 0, kind='reservoir_seed',
                data=dict(V=20, M=0, A=0, source='lot-B', certificate='proof-B',
                          waiting=0, minimum=0)),
    ]
    admit_a = request('cmd-admit-A', 'adm-A', 'A', 0, parcel='seed-A', port='in-A')
    admit_b = request('cmd-admit-B', 'adm-B', 'B', 0, parcel='seed-B', port='in-B')
    b_draw = request('cmd-draw-B1', 'draw-B1', 'B', MINUTE, volume=5, port='tap-B')
    a1_draw = request('cmd-draw-A1', 'draw-A1', 'A', MINUTE, volume=5, port='tap-A')
    a2_draw = request('cmd-draw-A2', 'draw-A2', 'A', MINUTE, volume=5, port='tap-A')
    return setup, admit_a, admit_b, b_draw, a1_draw, a2_draw


def build_world(path, *, extra_b_observations=0, rejected_a_draw=False):
    """Create a handover book through the normal dispatcher; return key handles."""
    path = Path(path)
    setup, admit_a, admit_b, b_draw, a1_draw, a2_draw = core_requests()
    handles = dict(path=path, b_request=b_draw, a1_request=a1_draw, a2_request=a2_draw,
                   observation_seqs=[])
    with store.Book(path) as book:
        book.init()
        for req in setup:
            receipt = operations.submit(book, 'reservoir', 'setup', req)
            assert receipt['status'] == 'success', receipt
        assert operations.submit(book, 'reservoir', 'admit', admit_a)['status'] == 'success'
        assert operations.submit(book, 'reservoir', 'admit', admit_b)['status'] == 'success'
        b = operations.submit(book, 'reservoir', 'draw', b_draw)
        a1 = operations.submit(book, 'reservoir', 'draw', a1_draw)
        a2 = operations.submit(book, 'reservoir', 'draw', a2_draw)
        assert b['status'] == a1['status'] == a2['status'] == 'success'
        handles.update(b_seq=b['seq'], a1_seq=a1['seq'], a2_seq=a2['seq'])
        if rejected_a_draw:
            bad = request('cmd-draw-A3-over', 'draw-A3-over', 'A', MINUTE,
                          volume=11, port='tap-A')
            rejected = operations.submit(book, 'reservoir', 'draw', bad)
            assert rejected['status'] == 'rejected' and rejected['reason'] == 'insufficient_water'
            handles['rejected_seq'] = rejected['seq']
            handles['rejected_request'] = bad
        for i in range(extra_b_observations):
            obs = request(f'cmd-b-obs-{i:03d}', None, 'B', MINUTE,
                          entity='reservoir_cell', data={'note': f'noise-{i}'}, measured=0)
            receipt = operations.submit(book, 'reservoir', 'observe', obs)
            assert receipt['status'] == 'success', receipt
            handles['observation_seqs'].append(receipt['seq'])
        assert audit.audit(book)['ok']
    return handles


def collect_all(book, **kwargs):
    """Page through ``receipt_page`` until complete; return (pages, terminal)."""
    pages = []
    cursor = kwargs.pop('cursor', None)
    terminal = None
    for _ in range(10000):
        if cursor is not None:
            page = audit.receipt_page(book, cursor=cursor)
        else:
            page = audit.receipt_page(book, **kwargs)
        pages.append(page)
        if page['status'] == 'restart_required':
            terminal = 'restart_required'
            return pages, terminal
        cursor = page['cursor']
        if cursor is None:
            terminal = page['status']
            return pages, terminal
    raise AssertionError('pagination did not terminate')


class HandoverFastPathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.dir = Path(self.tmp)
        self.db = self.dir / 'handover.sqlite'

    def run_cli(self, *args, db=None, cwd=ROOT, env=None, check=True):
        cmd = [PYTHON, '-B', '-m', 'water', '--db', str(db or self.db), *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(cwd), env=env, timeout=60)
        try:
            payload = json.loads(proc.stdout)
        except json.JSONDecodeError:
            payload = None
        if check and proc.returncode != 0:
            self.fail(f'CLI failed ({proc.returncode}): {" ".join(cmd)}\n'
                      f'stdout={proc.stdout}\nstderr={proc.stderr}')
        return proc, payload

    def write_file(self, name, obj):
        path = self.dir / name
        path.write_text(json.dumps(obj, ensure_ascii=False), encoding='utf-8')
        return path

    def cli_show(self, *args, check=True):
        return self.run_cli('show', *args, check=check)

    # ------------------------------------------------------------------ #
    def test_equivalence_with_history_identifiers_and_rejected(self):
        handles = build_world(self.db, rejected_a_draw=True)
        with store.Book(self.db) as book:
            expected = audit.history(book, identity='A', start=MINUTE, end=MINUTE)
            self.assertEqual([r['seq'] for r in expected],
                             [handles['a1_seq'], handles['a2_seq'], handles['rejected_seq']])
            self.assertTrue(all(r['commands'] for r in expected))
            self.assertEqual(expected[-1]['status'], 'rejected')
            self.assertEqual(expected[-1]['reason'], 'insufficient_water')

            for size in (1, 2, 10):
                pages, terminal = collect_all(
                    book, identity='A', start=MINUTE, end=MINUTE, page_size=size)
                self.assertEqual(terminal, 'complete')
                collected = [r for page in pages for r in page['receipts']]
                self.assertEqual(collected, expected, f'page_size={size}')
                self.assertTrue(all(len(p['receipts']) <= size for p in pages))

            # Identifier may be the action number or any report number.
            for identity, seq in [('draw-B1', handles['b_seq']),
                                 ('cmd-draw-B1', handles['b_seq']),
                                 ('B', handles['b_seq'])]:
                page = audit.receipt_page(book, identity=identity, start=MINUTE,
                                          end=MINUTE, page_size=10)
                self.assertEqual([r['seq'] for r in page['receipts']], [seq], identity)
                self.assertEqual(page['status'], 'complete')

            # Minute bounds are inclusive; widening one minute keeps the same set.
            wide = audit.receipt_page(book, identity='A', start=MINUTE - 1, end=MINUTE + 1,
                                       page_size=10)
            self.assertEqual([r['seq'] for r in wide['receipts']],
                             [r['seq'] for r in expected])
            empty = audit.receipt_page(book, identity='A', start=MINUTE + 1, end=MINUTE + 2,
                                       page_size=10)
            self.assertEqual(empty['receipts'], [])
            self.assertEqual(empty['status'], 'complete')

            # A match via several aliases is still returned exactly once.
            b_page = audit.receipt_page(book, identity='cmd-draw-B1', start=MINUTE,
                                        end=MINUTE, page_size=1)
            self.assertEqual(len(b_page['receipts']), 1)

    def test_invalid_cursor_and_page_size(self):
        build_world(self.db)
        with store.Book(self.db) as book:
            with self.assertRaises(store.Reject) as ctx:
                audit.receipt_page(book, cursor='%%%not-a-cursor%%%')
            self.assertEqual(ctx.exception.reason, 'invalid_cursor')
            with self.assertRaises(store.Reject) as ctx:
                audit.receipt_page(book, identity='A', start=MINUTE, end=MINUTE)
            self.assertEqual(ctx.exception.reason, 'invalid_page_size')
            with self.assertRaises(store.Reject):
                audit.receipt_page(book, identity='A', start=MINUTE, end=MINUTE, page_size=0)
            with self.assertRaises(store.Reject):
                audit.receipt_page(book, page_size=1)
        proc, payload = self.cli_show('--cursor', 'garbage-token', check=False)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(payload['reason'], 'invalid_cursor')

    # ------------------------------------------------------------------ #
    def test_cross_process_continuation_and_late_report_number(self):
        handles = build_world(self.db)
        a1, a2, b = handles['a1_seq'], handles['a2_seq'], handles['b_seq']

        # First page, one receipt per page; save the page and credential.
        proc, page1 = self.cli_show('--id', 'A', '--start', str(MINUTE), '--end', str(MINUTE),
                                    '--page-size', '1')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(page1['status'], 'ok')
        self.assertTrue(page1['has_more'])
        self.assertEqual(page1['page'], dict(page_size=1, returned=1))
        self.assertEqual([r['seq'] for r in page1['receipts']], [a1])
        self.assertEqual(page1['receipts'][0]['commands'], ['cmd-draw-A1'])
        cursor_path = self.dir / 'cursor-page1.txt'
        cursor_path.write_text(page1['cursor'], encoding='ascii')
        saved_cursor = cursor_path.read_text(encoding='ascii').strip()
        self.assertEqual(saved_cursor, page1['cursor'])

        # Another process adds a same-minute observation to B (unrelated to A).
        obs = request('cmd-obs-B-late', None, 'B', MINUTE, entity='reservoir_cell',
                      data={'note': 'same minute B observation'}, measured=0)
        obs_file = self.write_file('obs-b.json', obs)
        proc, obs_out = self.run_cli('reservoir', 'observe', '--file', str(obs_file))
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(obs_out['status'], 'success')
        self.assertEqual(obs_out['target'], 'B')

        # The saved credential, used from a brand-new process, reaches A2 and
        # reports a normal end (distinct from restart_required).
        proc, page2 = self.cli_show('--cursor', saved_cursor)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(page2['status'], 'complete')
        self.assertFalse(page2['has_more'])
        self.assertIsNone(page2['cursor'])
        self.assertEqual([r['seq'] for r in page2['receipts']], [a2])
        self.assertEqual(page2['receipts'][0]['commands'], ['cmd-draw-A2'])

        # The unrelated observation did not change the A match set.
        with store.Book(self.db) as book:
            self.assertEqual([r['seq'] for r in audit.history(book, identity='A',
                                                            start=MINUTE, end=MINUTE)],
                             [a1, a2])

        # Resend the earliest B draw verbatim, using the A cell id as a new
        # report number.  The original receipt/seq is returned and B is not
        # debited again.
        resend_b = dict(handles['b_request'], command='A')
        resend_file = self.write_file('resend-b-as-A.json', resend_b)
        proc, resent = self.run_cli('reservoir', 'draw', '--file', str(resend_file))
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(resent['status'], 'success')
        self.assertEqual(resent['seq'], b)
        self.assertEqual(resent['command'], 'cmd-draw-B1')  # original envelope receipt
        with store.Book(self.db) as book:
            self.assertEqual(book.get('water_inventory', 'B')['V'], 15)  # 20 - 5 once
            aliases = [row[0] for row in book.db.execute(
                'SELECT id FROM command WHERE seq=? ORDER BY id', (b,))]
            self.assertEqual(aliases, ['A', 'cmd-draw-B1'])
            self.assertTrue(audit.audit(book)['ok'])

        # Re-query A from the first page: the old B event now sorts first.
        seqs, first_page = self.cli_pages('--id', 'A', '--start', str(MINUTE),
                                         '--end', str(MINUTE), '--page-size', '1')
        self.assertEqual(seqs, [b, a1, a2])
        self.assertEqual(first_page['receipts'][0]['seq'], b)
        self.assertEqual(first_page['receipts'][0]['commands'], ['A', 'cmd-draw-B1'])
        statuses = []
        cursor = None
        for _ in range(10):
            args = ['--id', 'A', '--start', str(MINUTE), '--end', str(MINUTE), '--page-size', '1']
            if cursor:
                args = ['--cursor', cursor]
            proc, page = self.cli_show(*args)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            statuses.append(page['status'])
            cursor = page['cursor']
            if cursor is None:
                break
        self.assertEqual(statuses[:-1], ['ok', 'ok'])
        self.assertEqual(statuses[-1], 'complete')

    def cli_pages(self, *args):
        """Page through the CLI show fast path; return (all seqs, first page)."""
        seqs, first = [], None
        cursor = None
        for _ in range(1000):
            cli_args = list(args) if cursor is None else ['--cursor', cursor]
            proc, page = self.cli_show(*cli_args)
            self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
            if first is None:
                first = page
            self.assertNotEqual(page['status'], 'restart_required', page)
            seqs.extend(r['seq'] for r in page['receipts'])
            cursor = page['cursor']
            if cursor is None:
                return seqs, first
        raise AssertionError('cli pagination did not terminate')

    # ------------------------------------------------------------------ #
    def test_late_alias_on_page_one_forces_restart(self):
        handles = build_world(self.db)
        a1 = handles['a1_seq']

        proc, page1 = self.cli_show('--id', 'A', '--start', str(MINUTE), '--end', str(MINUTE),
                                    '--page-size', '1')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(page1['receipts'][0]['seq'], a1)
        cursor = page1['cursor']

        # Attach a different new report number to the A draw already on page 1.
        late = dict(handles['a1_request'], command='cmd-a1-late-alias')
        late_file = self.write_file('late-a1-alias.json', late)
        proc, out = self.run_cli('reservoir', 'draw', '--file', str(late_file))
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(out['seq'], a1)
        self.assertEqual(out['status'], 'success')

        # The unread continuation must refuse to certify one point-in-time list.
        proc, continued = self.cli_show('--cursor', cursor)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(continued['status'], 'restart_required')
        self.assertTrue(continued['restart_required'])
        self.assertEqual(continued['reason'], 'receipt_result_changed')
        self.assertEqual(continued['receipts'], [])
        self.assertIsNone(continued['cursor'])

        # Reopening from the first page audits the changed list fresh.
        seqs, first = self.cli_pages('--id', 'A', '--start', str(MINUTE),
                                     '--end', str(MINUTE), '--page-size', '1')
        self.assertEqual(seqs, [handles['a1_seq'], handles['a2_seq']])
        self.assertEqual(first['receipts'][0]['commands'],
                         ['cmd-a1-late-alias', 'cmd-draw-A1'])

    def test_snapshot_mode_keeps_first_page_account_view(self):
        handles = build_world(self.db)
        a1, a2 = handles['a1_seq'], handles['a2_seq']

        proc, page1 = self.cli_show('--id', 'A', '--start', str(MINUTE), '--end', str(MINUTE),
                                    '--page-size', '1', '--mode', 'snapshot')
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(page1['mode'], 'snapshot')
        self.assertEqual(page1['receipts'][0]['commands'], ['cmd-draw-A1'])
        cursor = page1['cursor']

        # Late alias lands on the page-one A receipt after the credential is saved.
        late = dict(handles['a1_request'], command='cmd-a1-snapshot-late')
        late_file = self.write_file('late-a1-snapshot.json', late)
        proc, out = self.run_cli('reservoir', 'draw', '--file', str(late_file))
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(out['seq'], a1)

        # Snapshot continuation still hands out the original second A draw with
        # the alias set captured at first-page time.
        proc, page2 = self.cli_show('--cursor', cursor)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual(page2['status'], 'complete')
        self.assertEqual([r['seq'] for r in page2['receipts']], [a2])
        self.assertEqual(page2['receipts'][0]['commands'], ['cmd-draw-A2'])

        # A brand-new query sees the later attached report number.
        with store.Book(self.db) as book:
            fresh = audit.receipt_page(book, identity='A', start=MINUTE, end=MINUTE, page_size=10)
            self.assertEqual(fresh['receipts'][0]['commands'],
                             ['cmd-a1-snapshot-late', 'cmd-draw-A1'])
            self.assertEqual([r['seq'] for r in fresh['receipts']], [a1, a2])

    # ------------------------------------------------------------------ #
    def test_small_and_large_books_return_same_page_and_use_index(self):
        small_db = self.dir / 'small.sqlite'
        large_db = self.dir / 'large.sqlite'
        small = build_world(small_db)
        large = build_world(large_db, extra_b_observations=80)
        self.assertEqual(len(large['observation_seqs']), 80)

        with store.Book(small_db) as bs, store.Book(large_db) as bl:
            ri.prepare_receipt_index(bs.db)
            ri.prepare_receipt_index(bl.db)

            # The same one-receipt page on both organized books.
            ps = audit.receipt_page(bs, identity='A', start=MINUTE, end=MINUTE, page_size=1)
            pl = audit.receipt_page(bl, identity='A', start=MINUTE, end=MINUTE, page_size=1)
            self.assertEqual([r['seq'] for r in ps['receipts']], [small['a1_seq']])
            self.assertEqual(ps['receipts'], pl['receipts'])
            # The deterministic credential covers only A matches, so it is equal too.
            self.assertEqual(ps['cursor'], pl['cursor'])

            pages_s, end_s = collect_all(bs, identity='A', start=MINUTE, end=MINUTE, page_size=1)
            pages_l, end_l = collect_all(bl, identity='A', start=MINUTE, end=MINUTE, page_size=1)
            self.assertEqual((end_s, end_l), ('complete', 'complete'))
            all_s = [r for p in pages_s for r in p['receipts']]
            all_l = [r for p in pages_l for r in p['receipts']]
            self.assertEqual(all_s, all_l)
            expected = audit.history(bl, identity='A', start=MINUTE, end=MINUTE)
            self.assertEqual(all_l, expected)
            # The large book really grew: 80 extra in-range B observation events.
            self.assertGreaterEqual(bl.db.execute('SELECT COUNT(*) FROM event').fetchone()[0],
                                    bs.db.execute('SELECT COUNT(*) FROM event').fetchone()[0] + 80)

            # Query plan: identity branches are index seeks; no full scan of the
            # unrelated observation/event tables happens for the match query.
            params = ('A', 'A', 'A', MINUTE, MINUTE, MINUTE, MINUTE, None, None)
            plan = '\n'.join(ri.explain(bl.db, ri.MATCH_SQL, params))
            self.assertIn('ri_target_seq', plan)
            self.assertIn('ri_action_seq', plan)
            self.assertIn('sqlite_autoindex_command_1', plan)
            self.assertNotIn('SCAN observation', plan)
            self.assertNotIn('SCAN event', plan)
            self.assertNotIn('SCAN receipt_index', plan)
            alias_plan = '\n'.join(ri.explain(
                bl.db, 'SELECT seq, id FROM command WHERE seq IN (?) ORDER BY seq, id',
                (large['a1_seq'],)))
            self.assertIn('idx_command_seq', alias_plan)
            fetch_plan = '\n'.join(ri.explain(
                bl.db, 'SELECT seq, receipt FROM event WHERE seq IN (?)',
                (large['a1_seq'],)))
            self.assertIn('USING INTEGER PRIMARY KEY', fetch_plan)

            # Repeatable decode count: serving one page decodes exactly that
            # page's receipt JSON -- never the 80 unrelated observation receipts.
            with mock.patch.object(audit, 'load', wraps=audit.load) as counted_load:
                page = audit.receipt_page(bl, identity='A', start=MINUTE, end=MINUTE, page_size=1)
                self.assertEqual(len(page['receipts']), 1)
                self.assertEqual(counted_load.call_count, 1)

    def test_frozen_baseline_book_can_use_fast_path(self):
        git = shutil.which('git')
        if git is None:
            self.skipTest('git not available to materialize the frozen baseline package')
        log = subprocess.run([git, 'log', '--format=%H%x09%s'], cwd=ROOT,
                             capture_output=True, text=True)
        baseline_commit = None
        for line in log.stdout.splitlines():
            commit, _, subject = line.partition('\t')
            if subject == BASELINE_SUBJECT:
                baseline_commit = commit
                break
        if baseline_commit is None:
            self.skipTest('baseline commit not found in git history')

        package_dir = self.dir / 'baseline-package'
        package_dir.mkdir()
        archive = subprocess.run([git, 'archive', baseline_commit, 'water'], cwd=ROOT,
                                 capture_output=True)
        self.assertEqual(archive.returncode, 0, archive.stderr.decode() if isinstance(archive.stderr, bytes) else archive.stderr)
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
            tar.extractall(package_dir)
        self.assertTrue((package_dir / 'water' / 'store.py').is_file())

        frozen_db = self.dir / 'frozen-baseline.sqlite'
        baseline_env = {k: v for k, v in os.environ.items() if k != 'PYTHONPATH'}
        init = subprocess.run([PYTHON, '-B', '-m', 'water', '--db', str(frozen_db), 'init'],
                              cwd=package_dir, env=baseline_env, capture_output=True, text=True)
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
        demo = subprocess.run(
            [PYTHON, '-B', '-m', 'water', '--db', str(frozen_db), 'demo', '--scenario',
             'reservoir-normal'],
            cwd=package_dir, env=baseline_env, capture_output=True, text=True)
        self.assertEqual(demo.returncode, 0, demo.stdout + demo.stderr)
        self.assertTrue(json.loads(demo.stdout)['ok'])

        with store.Book(frozen_db) as book:
            tables = {row[0] for row in book.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn('receipt_index', tables)  # written by the frozen version
            expected = audit.history(book, identity='reservoir-normal:A', start=0, end=0)
            expected_seqs = [r['seq'] for r in expected]
            self.assertGreaterEqual(len(expected_seqs), 2)

        # New CLI, fresh process per page: one-time preparation happens here.
        cli_seqs, first = self.cli_pages_on(frozen_db, '--id', 'reservoir-normal:A',
                                            '--start', '0', '--end', '0', '--page-size', '2')
        self.assertEqual(cli_seqs, expected_seqs)
        self.assertEqual(first['mode'], 'restart')

        with store.Book(frozen_db) as book:
            tables = {row[0] for row in book.db.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn('receipt_index', tables)
            self.assertIn('receipt_index_meta', tables)
            # Idempotent preparation and API paging agree with the old history.
            prep = ri.prepare_receipt_index(book.db)
            self.assertEqual(prep['backfilled'], 0)
            pages, terminal = collect_all(book, identity='reservoir-normal:A',
                                          start=0, end=0, page_size=2)
            self.assertEqual(terminal, 'complete')
            collected = [r for p in pages for r in p['receipts']]
            self.assertEqual(store.normalize(collected), expected)

        # A second CLI run on the prepared frozen book stays correct.
        proc, page = self.run_cli('show', '--id', 'reservoir-normal:A', '--start', '0',
                                  '--end', '0', '--page-size', '2', db=frozen_db)
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        self.assertEqual([r['seq'] for r in page['receipts']], expected_seqs[:2])

    def cli_pages_on(self, db, *args):
        """CLI pagination against an explicit db path (used by the frozen test)."""
        seqs, first = [], None
        cursor = None
        for _ in range(1000):
            cli_args = list(args) if cursor is None else ['--cursor', cursor]
            proc = subprocess.run([PYTHON, '-B', '-m', 'water', '--db', str(db), 'show',
                                   *cli_args], capture_output=True, text=True, cwd=ROOT, timeout=60)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            page = json.loads(proc.stdout)
            if first is None:
                first = page
            self.assertNotEqual(page['status'], 'restart_required', page)
            seqs.extend(r['seq'] for r in page['receipts'])
            cursor = page['cursor']
            if cursor is None:
                return seqs, first
        raise AssertionError('cli pagination did not terminate')

    # ------------------------------------------------------------------ #
    def test_conflicting_and_rolled_back_envelopes_do_not_change_results(self):
        handles = build_world(self.db)
        a1, b = handles['a1_seq'], handles['b_seq']
        with store.Book(self.db) as book:
            before = audit.receipt_page(book, identity='A', start=MINUTE, end=MINUTE, page_size=10)
            before_fp = before['fingerprint']

            # Same action, altered payload under a fresh command id -> conflict,
            # whole transaction rolls back; no new report number takes effect.
            conflicting = dict(handles['a1_request'], command='cmd-conflict', volume=99)
            with self.assertRaises(store.Reject) as ctx:
                operations.submit(book, 'reservoir', 'draw', conflicting)
            self.assertEqual(ctx.exception.reason, 'identity_conflict')
            self.assertIsNone(book.db.execute(
                'SELECT 1 FROM command WHERE id=?', ('cmd-conflict',)).fetchone())
            after = audit.receipt_page(book, identity='A', start=MINUTE, end=MINUTE, page_size=10)
            self.assertEqual(after['fingerprint'], before_fp)
            self.assertEqual([r['seq'] for r in after['receipts']], [handles['a1_seq'], handles['a2_seq']])

            # A storage-level failure inside a handler rolls back the event and
            # its command/index rows together.
            original_handler = operations.GROUPS['reservoir']['draw']

            def exploding_handler(book_, request_):
                raise RuntimeError('simulated storage failure')

            operations.GROUPS['reservoir']['draw'] = exploding_handler
            try:
                doomed = request('cmd-doomed', 'draw-doomed', 'A', MINUTE, volume=1, port='tap-A')
                with self.assertRaises(RuntimeError):
                    operations.submit(book, 'reservoir', 'draw', doomed)
            finally:
                operations.GROUPS['reservoir']['draw'] = original_handler
            self.assertIsNone(book.db.execute(
                'SELECT 1 FROM command WHERE id=?', ('cmd-doomed',)).fetchone())
            self.assertIsNone(book.db.execute(
                'SELECT 1 FROM event WHERE action=?', ('draw-doomed',)).fetchone())
            self.assertIsNone(book.db.execute(
                'SELECT 1 FROM receipt_index WHERE action=?', ('draw-doomed',)).fetchone())
            after_rollback = audit.receipt_page(book, identity='A', start=MINUTE, end=MINUTE,
                                               page_size=10)
            self.assertEqual(after_rollback['fingerprint'], before_fp)
            self.assertTrue(audit.audit(book)['ok'])

        # A conflicting replay through the CLI is a usage/identity rejection
        # (exit 2) and leaves the query result unchanged.
        conflict_file = self.write_file('conflict.json',
                                        dict(handles['b_request'], command='cmd-b-conflict',
                                             volume=7))
        proc, payload = self.run_cli('reservoir', 'draw', '--file', str(conflict_file), check=False)
        self.assertEqual(proc.returncode, 2)
        self.assertEqual(payload['reason'], 'identity_conflict')
        proc, page = self.cli_show('--id', 'B', '--start', str(MINUTE), '--end', str(MINUTE),
                                   '--page-size', '10')
        self.assertEqual([r['seq'] for r in page['receipts']], [b])

    def test_legacy_show_and_audit_formats_are_unchanged(self):
        build_world(self.db)
        proc, show = self.run_cli('show', '--kind', 'reservoir_cell', '--id', 'A')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(set(show.keys()), {'objects', 'receipts'})
        self.assertEqual([row['id'] for row in show['objects'] if row['kind'] == 'reservoir_cell'], ['A'])
        self.assertTrue(all('commands' in r for r in show['receipts']))

        proc, audited = self.run_cli('audit')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(audited['ok'])
        self.assertEqual(audited['discrepancies'], [])
        self.assertIn('receipts', audited)

        help_proc = subprocess.run([PYTHON, '-B', '-m', 'water', 'show', '--help'],
                                   capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn('--page-size', help_proc.stdout)
        self.assertIn('--cursor', help_proc.stdout)
        self.assertIn('--mode', help_proc.stdout)


if __name__ == '__main__':
    unittest.main(verbosity=2)
