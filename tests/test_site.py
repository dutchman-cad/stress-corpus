"""The public page reports SolidCraft only: other routes' results stay out of its data."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import site
from tools.common import load_items


class Site(unittest.TestCase):
    def test_other_routes_results_stay_off_the_page(self):
        items = list(load_items().values())[:8]
        records = [dict(id=item['id'], pipeline='freecad-dutchman', outcome=outcome,
                        signature='failure @ convert', history=dict(mapped=2, total=3))
                   for item, outcome in zip(items, site.OUTCOMES)]
        rerun = dict(records[2], outcome='correct', rerun_of='old')
        native = dict(records[3], pipeline='solidcraft')
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'results').mkdir()
            (root / 'items.jsonl').write_text(''.join(json.dumps(i)+'\n' for i in items))
            (root / 'results/batch-01.jsonl').write_text(
                ''.join(json.dumps(r)+'\n' for r in records+[native, rerun]))
            with patch.object(site, 'ROOT', tmp), patch.object(site, 'snapshot_results', return_value=None):
                data = site.build()
        # only SolidCraft's own line is on the page: the other route's eight lines and its re-run
        # are in no table, history total, cause group or fixed count
        self.assertEqual(list(data['results']), ['solidcraft'])
        self.assertEqual(len(data['results']['solidcraft']), 1)
        self.assertEqual(data['history'], {'solidcraft': dict(mapped=2, total=3)})
        self.assertEqual({g['pipeline'] for g in data['causes']}, {'solidcraft'})
        self.assertEqual(sum(len(g['items']) for g in data['causes']), 1)
        self.assertEqual(data['fixed']['per_pipeline'], {})

    def test_causes_do_not_merge_pipelines(self):
        rec = dict(id='S0001', outcome='wrong-refusal', signature='no @ extrude')
        groups = site.current_causes([dict(rec, pipeline=p) for p in
                                     ('solidcraft', 'another-route')], {})
        self.assertEqual(len(groups), 2)
        self.assertEqual({g['pipeline'] for g in groups}, {'solidcraft', 'another-route'})

    def test_render_preserves_anchors_and_no_script_results(self):
        from contextlib import redirect_stdout
        from html.parser import HTMLParser
        from io import StringIO

        class Elements(HTMLParser):
            def __init__(self):
                super().__init__()
                self.ids = []
                self.panels = []

            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if 'id' in attrs:
                    self.ids.append(attrs['id'])
                if tag == 'article':
                    self.panels.append(attrs['id'])

        items = list(load_items().values())[:3]
        records = [dict(id=it['id'], pipeline='solidcraft', outcome=outcome,
                        signature='<bad> @ build') for it, outcome in
                   zip(items, ['correct', 'wrong-result', 'hang'])]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'results').mkdir()
            (root / 'tools').mkdir()
            (root / 'tools/og.png').write_bytes(b'card')
            (root / 'items.jsonl').write_text(''.join(json.dumps(i)+'\n' for i in items))
            (root / 'results/batch-01.jsonl').write_text(''.join(json.dumps(r)+'\n' for r in records))
            with patch.object(site, 'ROOT', tmp), patch.object(site, 'snapshot_results', return_value=None):
                data = site.build()
                with patch.object(site, 'build', return_value=data), redirect_stdout(StringIO()):
                    self.assertEqual(site.main(), 0)
            page = (root / 'site/index.html').read_text()
            self.assertEqual((root / 'site/og.png').read_bytes(), b'card')
            self.assertEqual(json.loads((root / 'site/data.json').read_text()), data)
            import csv
            with open(root / 'site/releases.csv', newline='', encoding='utf-8') as f:
                releases = list(csv.reader(f))
            with open(root / 'site/results-by-release.csv', newline='', encoding='utf-8') as f:
                rows = list(csv.reader(f))
            with open(root / 'site/solidworks.csv', newline='', encoding='utf-8') as f:
                solidworks = list(csv.reader(f))
        # the three lines carry no version, so no release is on the trend: the tables hold their headers only
        self.assertEqual(releases, [site.RELEASE_COLUMNS])
        self.assertEqual(rows, [site.ITEM_COLUMNS])
        self.assertNotIn('releases.csv', page)
        parser = Elements()
        parser.feed(page)
        self.assertEqual(len(parser.ids), len(set(parser.ids)), 'Duplicate IDs break hash navigation')
        self.assertEqual(parser.panels, ['overview', 'grid', 'progress', 'failures', 'issues', 'solidworks'])
        for anchor in ['totals', 'failure-rate-by-release', 'run-time-by-release', 'before-stress-test-vs-now',
                       'the-grid', 'where-the-fails-are', 'current-failures-by-cause',
                       'one-axis-at-a-time', 'fixed-since', 'issues-from-the-corpus', 'solidworks-vs-solidcraft',
                       'solidworks-by-axis', 'solidworks-run-time', 'how-solidworks-was-run']:
            self.assertIn(anchor, parser.ids)
        self.assertNotIn('@@', page)
        self.assertIn('https://dutchmancad.xyz/stress-corpus/og.png', page)
        self.assertNotIn('take-part', page)
        # no SolidWorks results in this repository: the tab says so, and the table has its header only
        self.assertIn('No SolidWorks results to compare with yet.', page)
        self.assertEqual(solidworks, [site.SOLIDWORKS_COLUMNS])
        content = site.static_content(data)
        self.assertEqual(content['stats'].count('class="stat"'), 6)
        self.assertIn('<b>3</b><span>Items</span>', content['stats'])
        self.assertIn('<b>1</b><span>Correct</span>', content['stats'])
        self.assertIn('<b>1</b><span>Wrong</span>', content['stats'])
        self.assertIn('<b>1</b><span>Hangs</span>', content['stats'])
        self.assertIn('&lt;bad&gt;', content['current-failures-by-cause'])
        self.assertIn(items[1]['id'], content['current-failures-by-cause'])
        self.assertIn('<svg', content['the-grid'])
        for other in ('freecad', 'fusion'):
            self.assertNotIn(other, page.lower())
        self.assertNotIn('<h2>Totals</h2>', page)
        self.assertIn('wrong results + wrong refusals', content['stats'])
        data['progress'] = {'solidcraft': {'fixed': 7, 'reg': 2}}
        content = site.static_content(data)
        self.assertIn('<b>7</b><span>Fixed</span>', content['stats'])
        self.assertIn('Failed before stress test; now passing', content['stats'])
        # regressions are no longer highlighted: no tab badge, even with some
        self.assertEqual('', content['regressions'])

    def test_trend_judges_every_release_by_todays_expectations(self):
        ids = ['T%d' % n for n in range(10)]
        items = [dict(id=i, expected=dict(bodies=1, refusal_ok=False)) for i in ids]
        items[0]['expected']['refusal_ok'] = True      # a refusal the corpus has come to accept
        items[1]['expected']['volume_mm3'] = 100.0     # a volume the corpus has since added
        line = lambda i, outcome, version, **more: dict(id=i, pipeline='solidcraft', outcome=outcome,
                                                        version=version, **more)
        old = [line(ids[0], 'wrong-refusal', 'solidcraft 0.1.0', signature='no @ shell'),
               line(ids[1], 'correct', 'solidcraft 0.1.0', measured=dict(bodies=1, volume_mm3=90.0)),
               line(ids[2], 'hang', 'solidcraft 0.1.0', signature='no result @ fillet'),
               line(ids[3], 'wrong-refusal', 'solidcraft 0.1.0', signature='no @ draft'),
               line(ids[4], 'skipped', 'solidcraft 0.1.0')]
        old += [line(i, 'correct', 'solidcraft 0.1.0', measured=dict(bodies=1)) for i in ids[5:]]
        # the hang, run again alone on the same release, has its result: the later line is the release's
        old.append(line(ids[2], 'correct', 'solidcraft 0.1.0', rerun_of='solidcraft 0.1.0', measured=dict(bodies=1)))
        new = [line(ids[0], 'correct-refusal', 'solidcraft-cli 0.2.0', rerun_of='solidcraft 0.1.0', seconds=0.5, jobs=4),
               line(ids[1], 'wrong-result', 'solidcraft-cli 0.2.0', rerun_of='solidcraft 0.1.0', seconds=3.0, jobs=4,
                    measured=dict(bodies=1, volume_mm3=90.0), signature='90 where 100 @ result'),
               line(ids[2], 'correct', 'solidcraft-cli 0.2.0', rerun_of='solidcraft 0.1.0', seconds=1.0, jobs=4),
               line(ids[3], 'correct', 'solidcraft-cli 0.2.0', rerun_of='solidcraft 0.1.0', seconds=2.0, jobs=4),
               line(ids[4], 'skipped', 'solidcraft-cli 0.2.0', rerun_of='solidcraft 0.1.0'),
               line(ids[5], 'hang', 'solidcraft-cli 0.2.0', rerun_of='solidcraft 0.1.0', seconds=120.0, jobs=4,
                    signature='no result @ shell')]
        new += [line(i, 'correct', 'solidcraft-cli 0.2.0', rerun_of='solidcraft 0.1.0', seconds=12.0, jobs=4)
                for i in ids[6:]]
        some = [line(ids[3], 'correct', 'solidcraft main abc1234', rerun_of='solidcraft 0.1.0')]
        tr = site.trend(items, old + some + new)
        self.assertEqual([r['release'] for r in tr['releases']], ['0.1.0', '0.2.0'])
        self.assertEqual(tr['partial'], [dict(release='main abc1234', items=1)])
        first, second = tr['releases']
        # 0.1.0 as recorded: two wrong refusals of nine run (the hang was run again and built). By today's
        # expectations: the accepted refusal passes, and the volume that is 10% off fails
        self.assertEqual((first['recorded_failed'], first['recorded_run']), (2, 9))
        self.assertEqual((first['failed'], first['run']), (2, 9))
        self.assertEqual(first['counts']['correct-refusal'], 1)
        self.assertEqual(first['counts']['wrong-result'], 1)
        self.assertEqual((first['fixed'], first['broke'], first['times']), (None, None, None))
        # 0.2.0: the draft now builds (fixed); one item hangs (broke); the two the corpus corrected do not count
        self.assertEqual((second['failed'], second['run']), (2, 9))
        self.assertEqual((second['fixed'], second['broke']), (1, 1))
        t = second['times']
        self.assertEqual((t['timed'], t['hangs'], t['jobs'], t['over10']), (8, 1, [4], 4))
        self.assertEqual((t['median'], t['p90'], t['slowest']), (7.5, 12.0, 12.0))
        self.assertEqual(t['total'], 0.5 + 3.0 + 1.0 + 2.0 + 4 * 12.0)
        # the same numbers as tables: a row per release, and a row per item and release
        releases, rows = site.csv_tables([dict(i, operation='shell') for i in items], old + some + new)
        self.assertEqual(releases[0], site.RELEASE_COLUMNS)
        self.assertEqual([dict(zip(releases[0], r)) for r in releases[1:]][1], dict(
            release='0.2.0', items_run=9, failed=2, failure_rate_pct='22.22', correct=6, correct_refusal=1,
            wrong_refusal=0, wrong_result=1, hang=1, crash=0, skipped=1, failed_as_recorded=2,
            items_run_as_recorded=9, failure_rate_as_recorded_pct='22.22', newly_passing=1, newly_failing=1,
            items_timed=8, median_s=7.5, p90_s=12.0, p99_s=12.0, slowest_s=12.0, over_10_s=4, total_s=54.5, jobs='4'))
        self.assertEqual(dict(zip(releases[0], releases[1]))['median_s'], '')
        self.assertEqual(len(rows), 1 + 2 * len(ids))
        by = {(r[0], r[1]): dict(zip(rows[0], r)) for r in rows[1:]}
        self.assertEqual(by[(ids[0], '0.1.0')], dict(
            id=ids[0], release='0.1.0', outcome='correct-refusal', outcome_as_recorded='wrong-refusal', seconds='',
            jobs='', signature='no @ shell', operation='shell', surface='', topology='', gap='', placement='',
            scale='', order=''))
        self.assertEqual((by[(ids[1], '0.2.0')]['seconds'], by[(ids[1], '0.2.0')]['jobs']), (3.0, 4))
        # a release with only some of its items timed (failures run again with the newer checker) has no times
        for r in new[2:]:
            r.pop('seconds', None)
        self.assertIsNone(site.trend(items, old + new)['releases'][1]['times'])

    def test_trend_sections_render_without_script(self):
        releases = [dict(release='0.1.0', run=200, failed=40, recorded_failed=50, recorded_run=200, fixed=None, broke=None,
                         times=None, counts=dict({o: 0 for o in site.OUTCOMES}, **{'wrong-refusal': 30, 'hang': 10})),
                    dict(release='0.2.0-nightly.20261126', run=200, failed=20, recorded_failed=20, recorded_run=200, fixed=25,
                         broke=5, counts=dict({o: 0 for o in site.OUTCOMES}, **{'wrong-refusal': 18, 'hang': 2}),
                         times=dict(timed=198, median=0.8, p90=4.25, p99=61.0, slowest=118.0, total=7200.0, over10=9,
                                    hangs=2, jobs=[8]))]
        data = dict(results={}, items=[], issues=dict(issues=[], updated=''), progress={}, compare=None, causes=[],
                    fixed=dict(groups=[], per_pipeline={}), values={},
                    trend=dict(releases=releases, partial=[dict(release='0.1.5', items=12)]))
        content = site.static_content(data)
        for needle in ('On 0.2.0 nightly 11-26, 20 of 200 items run failed (10.00%).', 'On 0.1.0 it was 20.00%.',
                       '25 failing items pass and 5 passing items fail', '<svg class="trend-chart"',
                       '<td style="white-space:normal"><b>20.00%</b></td>', '25.00%', '0.1.5 (12 items)'):
            self.assertIn(needle, content['trend'])
        for needle in ('<b>0.80 s</b>', '4.25 s', '61.0 s', '118 s', '2.0 h', 'Not recorded for 0.1.0'):
            self.assertIn(needle, content['times'])
        for part in ('trend', 'times'):
            for name in ('releases.csv', 'results-by-release.csv'):
                self.assertIn('<a href="%s">' % name, content[part])
        data['trend'] = dict(releases=releases[:1], partial=[])
        content = site.static_content(data)
        self.assertNotIn('<svg', content['trend'])
        self.assertIn('No run so far recorded how long each item took', content['times'])

    def test_solidworks_is_compared_with_solidcrafts_newest_full_run(self):
        ids = ['T%d' % n for n in range(6)]
        items = [dict(id=i, operation='shell' if n < 3 else 'draft', surface='plane', topology='clean', gap='none',
                      placement='origin', scale='normal', order='none', expected=dict(bodies=1, refusal_ok=False))
                 for n, i in enumerate(ids)]
        items[4]['expected']['refusal_ok'] = True   # a refusal the corpus accepts
        sc = lambda i, outcome, version, **more: dict(id=i, pipeline='solidcraft', outcome=outcome, version=version, **more)
        old = [sc(i, 'wrong-refusal', 'solidcraft 0.1.0', signature='no @ shell') for i in ids]
        new = [sc(ids[0], 'correct', 'solidcraft 0.2.0', seconds=1.0, jobs=4),
               sc(ids[1], 'wrong-refusal', 'solidcraft 0.2.0', seconds=2.0, jobs=4, signature='no @ shell'),
               sc(ids[2], 'hang', 'solidcraft 0.2.0', seconds=120.0, jobs=4),
               sc(ids[3], 'correct', 'solidcraft 0.2.0', seconds=4.0, jobs=4),
               sc(ids[4], 'wrong-refusal', 'solidcraft 0.2.0', seconds=5.0, jobs=4),
               sc(ids[5], 'skipped', 'solidcraft 0.2.0')]
        sw = lambda i, outcome, build, **more: dict(id=i, pipeline='solidworks', outcome=outcome, version='SW 2027',
                                                    seconds=build + 0.5, phases=dict(build=build), **more)
        lines = {r['id']: r for r in [
            sw(ids[0], 'wrong-refusal', 3.0, signature='no feature @ solid.shell'), sw(ids[1], 'correct', 2.0),
            sw(ids[2], 'wrong-refusal', 1.0), sw(ids[3], 'correct', 6.0), sw(ids[4], 'wrong-refusal', 8.0),
            sw(ids[5], 'correct', 1.0)]}
        cmp = site.solidworks_comparison(items, old + new, lines)
        # against 0.2.0, the newest full run; T5 is left out (SolidCraft skipped it); T4's refusal is accepted now
        self.assertEqual((cmp['solidworks'], cmp['solidcraft'], cmp['items']), ('SW 2027', '0.2.0', 5))
        self.assertEqual(cmp['left_out'], dict(solidworks=0, solidcraft=1))
        self.assertEqual(cmp['counts']['solidworks']['correct-refusal'], 1)
        self.assertEqual(cmp['counts']['solidcraft']['hang'], 1)
        self.assertEqual(cmp['agree'], dict(both_pass=2, solidworks_fails=['T0'], solidcraft_fails=['T1'],
                                            both_fail=['T2']))
        self.assertEqual(cmp['axes']['operation'], [['draft', 2, 0, 0], ['shell', 3, 2, 2]])
        # SolidCraft's hang is counted, not timed
        self.assertEqual(cmp['op_times'], [['draft', 2, 7.0, 4.5], ['shell', 3, 2.0, 1.5]])
        t = cmp['times']
        self.assertEqual((t['solidworks_steps']['median'], t['solidworks']['median']), (3.0, 3.5))
        self.assertEqual((t['solidcraft']['timed'], t['solidcraft']['hangs'], t['solidcraft']['median']), (4, 1, 3.0))
        table = site.solidworks_table(items, old + new, lines)
        self.assertEqual(table[0], site.SOLIDWORKS_COLUMNS)
        self.assertEqual(dict(zip(table[0], table[1]))['solidworks_signature'], 'no feature @ solid.shell')
        self.assertEqual([r[:9] for r in table[5:]], [
            ['T4', 'correct-refusal', 8.5, 8.0, '', '0.2.0', 'correct-refusal', 5.0, ''],
            ['T5', 'correct', 1.5, 1.0, '', '0.2.0', 'skipped', '', '']])
        content = site.static_content(dict(results={}, items=[], issues=dict(issues=[], updated=''), progress={},
                                           compare=None, causes=[], fixed=dict(groups=[], per_pipeline={}), values={},
                                           trend=dict(releases=[], partial=[]), solidworks=cmp))
        for needle in ('On the 5 items both ran, SW 2027 failed 2 (40.00%) and SolidCraft 0.2.0 failed 2 (40.00%).',
                       'SolidWorks fails and SolidCraft 0.2.0 passes: 1 item<', '<p>T0</p>', '1 more that SolidCraft did not',
                       'solidworks.csv'):
            self.assertIn(needle, content['solidworks-summary'])
        self.assertIn('<td style="white-space:normal">shell</td><td style="white-space:normal">3</td>',
                      content['solidworks-axes'])
        self.assertIn('<b>3.00 s</b>', content['solidworks-times'])
        self.assertIn('1.6×', content['solidworks-times'])   # draft: 7.0 s against 4.5 s
        self.assertIsNone(site.solidworks_comparison(items, old + new, {}))
        self.assertIsNone(site.solidworks_comparison(items, [], lines))

    def test_progress_counts_snapshot_failures_and_regressions_per_route(self):
        comparison = dict(then={
            'solidcraft': {'0': [2], '1': [3], '2': [4], '3': [0], '4': [6]},
            'another-route': {'0': [2]}},
            builds={'solidcraft': {'0': 'new', '2': 'new', '3': 'new'}})
        results = {'solidcraft': {'0': [0], '1': [1], '2': [4], '3': [3], '4': [0]},
                   'another-route': {'0': [2]}}
        progress = site.progress_totals(comparison, results)
        st = progress['solidcraft']
        self.assertEqual((st['fixed'], st['reg'], st['still']), (2, 1, 1))
        self.assertEqual((st['rerun'], st['thenFail'], st['notyet']), (3, 3, 1))
        self.assertEqual(st['fixedIds'], [0, 1])
        self.assertEqual(st['regIds'], [3])
        self.assertEqual(progress['another-route']['fixed'], 0)
        self.assertEqual(site.progress_totals(None, results), {})
