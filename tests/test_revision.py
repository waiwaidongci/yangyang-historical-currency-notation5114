"""Regression tests for the revision-source advice added to the review entry.

These tests exercise the same public action surface as operators and the HTTP
API: stage transcriptions as source packets, activate the current release,
record open verification findings with ``flag-evidence`` and ask for the
one-call revision ruling.
"""
import math
import time
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from service.application import Application
from service.domain import revision, workflow
from service.errors import ServiceError

REGION = 'hedong'


def page(record_id, region=REGION, ratio='12'):
    """A valid ledger-table entry: one transcribed folio page."""
    return {
        'id': record_id,
        'region': region,
        'ledger': 'East Quay',
        'base_unit': 'minim',
        'start_year': 1860,
        'end_year': 1885,
        'denominations': {'c': ratio, 'm': '1'},
        'authority': f'East Quay folio {record_id}',
    }


def wilson_by_hand(errors, samples, z=1.959963984540054):
    p = errors / samples
    z2 = z * z
    denominator = 1 + z2 / samples
    center = (p + z2 / (2 * samples)) / denominator
    half = z * math.sqrt(p * (1 - p) / samples + z2 / (4 * samples * samples)) / denominator
    return max(0.0, center - half), min(1.0, center + half)


class RevisionAdviceTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'revision.sqlite3'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS)
        self.release_version = 0
        self.incident_head = 0

    def dispatch(self, action, data):
        return self.app.dispatch(action, data)[0]

    def publish(self, source, records, packet):
        entries = [item if isinstance(item, dict) else page(item) for item in records]
        self.dispatch('stage-ledger-table', {'packet': packet, 'source': source,
                                             'entries': entries})
        self.release_version += 1
        self.dispatch('activate-ledger-table',
                      {'packet': packet, 'expected_version': self.release_version - 1})
        return packet

    def check(self, record, incident=None, effect='block', cause='verification finding'):
        self.incident_head += 1
        sequence = self.incident_head
        self.dispatch('flag-evidence', {
            'incident': incident or f'check-{record}-{sequence}',
            'record': record,
            'effect': effect,
            'cause': cause,
            'expected_incident_sequence': sequence - 1,
        })
        return sequence

    def advice(self, data=None, action='revision-source-advice'):
        return self.dispatch(action, data or {})

    # --- the headline inversion the feature exists to fix -----------------

    def test_two_page_one_error_source_cannot_outrank_many_error_source(self):
        self.publish('tiny-transcriber', ['tiny-1', 'tiny-2'], 'packet-tiny')
        self.publish('heavy-transcriber', [f'heavy-{i}' for i in range(10)], 'packet-heavy')
        self.check('tiny-1', incident='check-tiny')
        for index in range(1, 7):
            self.check(f'heavy-{index}', incident=f'check-heavy-{index}')

        result = self.advice({'region': 'Hedong'})  # request region is normalized
        self.assertEqual(result['status'], 'ruled')
        self.assertEqual(result['region'], REGION)
        self.assertEqual(result['primary_source'], 'heavy-transcriber')
        self.assertEqual(result['alternative_source'], 'tiny-transcriber')

        primary = result['primary']
        alternative = result['alternative']
        self.assertEqual(primary['source'], 'heavy-transcriber')
        self.assertEqual((primary['sample_count'], primary['error_count']), (10, 6))
        self.assertEqual(primary['error_fraction'], '6/10')
        self.assertTrue(primary['sample_sufficient'])
        self.assertEqual((alternative['sample_count'], alternative['error_count']), (2, 1))
        self.assertEqual(alternative['error_fraction'], '1/2')
        self.assertFalse(alternative['sample_sufficient'])
        self.assertEqual([c['source'] for c in result['sources']],
                         ['heavy-transcriber', 'tiny-transcriber'])
        self.assertEqual([c['rank'] for c in result['sources']], [1, 2])

        # The error range is self-describing and independently recomputable.
        band = primary['error_range']
        self.assertEqual(band['method'], 'wilson_score')
        self.assertEqual(band['confidence_level'], 0.95)
        self.assertEqual(band['counts'], {'errors': 6, 'samples': 10})
        expected_low, expected_high = wilson_by_hand(6, 10)
        self.assertAlmostEqual(band['lower'], expected_low, places=12)
        self.assertAlmostEqual(band['upper'], expected_high, places=12)
        self.assertLess(band['lower'], primary['error_rate'] < band['upper'])
        self.assertTrue(0.0 <= band['lower'] <= band['upper'] <= 1.0)
        tiny_band = alternative['error_range']
        self.assertLess(tiny_band['lower'], band['lower'])

        # The envelope aliases expose the same ruling to review callers.
        self.assertEqual(result['recommendation']['primary_source'], 'heavy-transcriber')
        self.assertEqual(result['revision_advice']['alternative_source'], 'tiny-transcriber')

    def test_sample_gate_is_configurable_and_evidence_order_survives_admission(self):
        self.publish('tiny-transcriber', ['tiny-1', 'tiny-2'], 'packet-tiny')
        self.publish('heavy-transcriber', [f'heavy-{i}' for i in range(10)], 'packet-heavy')
        self.check('tiny-1', incident='check-tiny')
        for index in range(1, 7):
            self.check(f'heavy-{index}', incident=f'check-heavy-{index}')

        gated = self.advice({'min_samples': 5})
        self.assertIsNotNone(gated['primary'])
        self.assertEqual(gated['primary_source'], 'heavy-transcriber')
        self.assertFalse(gated['alternative']['sample_sufficient'])

        admitted = self.advice({'min_samples': 2})
        self.assertEqual(admitted['min_sample_size'], 2)
        self.assertTrue(all(c['sample_sufficient'] for c in admitted['sources']))
        # Even with the small source admitted, conservative interval evidence
        # keeps the well-sampled high-error source at the unique primary seat.
        self.assertEqual(admitted['primary_source'], 'heavy-transcriber')
        self.assertEqual(admitted['alternative_source'], 'tiny-transcriber')

    def test_only_insufficient_source_is_blocked_from_primary_but_stays_alternative(self):
        self.publish('solo-small', ['solo-1', 'solo-2'], 'packet-solo')
        self.check('solo-1', incident='check-solo')

        result = self.advice()
        self.assertEqual(result['status'], 'primary_blocked_by_sample_gate')
        self.assertIsNone(result['primary'])
        self.assertIsNone(result['primary_source'])
        self.assertEqual(result['alternative_source'], 'solo-small')
        self.assertEqual(result['alternative']['sample_count'], 2)
        self.assertFalse(result['alternative']['sample_sufficient'])

    def test_freshness_breaks_even_evidence_toward_the_source_that_just_erred(self):
        # Two adequately sampled sources with identical rates and intervals;
        # the source whose check records arrived latest must win the primary.
        self.publish('older-source', [f'old-{i}' for i in range(10)], 'packet-old')
        self.publish('fresh-source', [f'new-{i}' for i in range(10)], 'packet-new')
        for index in range(3):
            self.check(f'old-{index}', incident=f'check-old-{index}')
        for index in range(3):
            self.check(f'new-{index}', incident=f'check-new-{index}')

        result = self.advice({'min_samples': 5})
        self.assertEqual(result['primary_source'], 'fresh-source')
        self.assertEqual(result['alternative_source'], 'older-source')
        self.assertEqual(result['primary']['latest_check_sequence'], 6)
        self.assertEqual(result['alternative']['latest_check_sequence'], 3)

    # --- counting and evidence freshness ----------------------------------

    def test_same_record_resubmitted_by_another_source_follows_current_source_once(self):
        self.publish('source-one', ['shared-page', 'one-only'], 'packet-one')
        self.publish('source-two', [page('shared-page', ratio='9'), page('two-only')],
                      'packet-two')
        self.check('shared-page', incident='check-shared')

        result = self.advice({'min_samples': 1})
        by_source = {c['source']: c for c in result['sources']}
        self.assertEqual(set(by_source), {'source-one', 'source-two'})
        self.assertEqual(by_source['source-one']['sample_count'], 1)
        self.assertEqual(by_source['source-one']['error_count'], 0)
        self.assertEqual(by_source['source-two']['sample_count'], 2)
        self.assertEqual(by_source['source-two']['error_count'], 1)
        self.assertEqual(sum(c['sample_count'] for c in result['sources']), 3)
        self.assertEqual(sum(c['error_count'] for c in result['sources']), 1)
        self.assertEqual(result['primary_source'], 'source-two')
        # The open finding is attached to the record's current owner only.
        self.assertEqual(result['primary']['error_range']['counts'],
                         {'errors': 1, 'samples': 2})

    def test_late_check_records_enter_a_later_advice(self):
        self.publish('late-source', [f'page-{i}' for i in range(6)], 'packet-late')
        first = self.advice()
        self.assertEqual(first['status'], 'no_open_errors')
        self.assertIsNone(first['primary'])

        self.check('page-0', incident='check-late-1')
        second = self.advice()
        self.assertEqual(second['status'], 'ruled')
        self.assertEqual(second['primary_source'], 'late-source')
        self.assertEqual((second['primary']['sample_count'], second['primary']['error_count']),
                         (6, 1))
        self.assertEqual(second['primary']['latest_check_sequence'], 1)

        self.check('page-1', incident='check-late-2')
        third = self.advice()
        primary = third['primary']
        self.assertEqual(primary['error_count'], 2)
        self.assertEqual(primary['latest_check_sequence'], 2)
        self.assertNotEqual(second['primary']['error_range']['lower'],
                            primary['error_range']['lower'])

    def test_cleared_findings_no_longer_drive_revision(self):
        self.publish('clearing-source', ['clear-1', 'clear-2', 'clear-3', 'clear-4', 'clear-5'],
                      'packet-clear')
        sequence = self.check('clear-1', incident='resolve-me')
        self.dispatch('clear-evidence', {'incident': 'resolve-me', 'cause': 'corrected',
                                         'expected_incident_sequence': sequence})
        result = self.advice({'min_samples': 1})
        self.assertEqual(result['status'], 'no_open_errors')
        self.assertIsNone(result['primary'])
        source = result['sources'][0]
        self.assertEqual(source['error_count'], 0)
        self.assertEqual(source['open_finding_count'], 0)

    def test_warning_findings_are_counted_and_split_from_blocks(self):
        self.publish('warn-source', [f'w-{i}' for i in range(6)], 'packet-warn')
        self.check('w-0', incident='check-warn', effect='warn')
        result = self.advice({'min_samples': 1})
        source = result['primary']
        self.assertEqual(source['error_count'], 1)
        self.assertEqual(source['warned_record_count'], 1)
        self.assertEqual(source['blocked_record_count'], 0)

    # --- retry stability, entry points and transport ---------------------

    def test_retry_identical_query_is_deterministic_and_adds_no_business_records(self):
        self.publish('tiny-transcriber', ['tiny-1', 'tiny-2'], 'packet-tiny')
        self.publish('heavy-transcriber', [f'heavy-{i}' for i in range(10)], 'packet-heavy')
        self.check('tiny-1', incident='check-tiny')
        for index in range(1, 7):
            self.check(f'heavy-{index}', incident=f'check-heavy-{index}')

        first = self.advice({'region': 'hedong'})
        second = self.advice({'region': 'hedong'})
        third = self.advice({'region': 'hedong'})
        self.assertEqual(first, second)
        self.assertEqual(second, third)
        # The domain entry computes the same ruling directly on a connection;
        # the action envelope's revision_advice alias is that clean body.
        with self.app.storage.connection() as db:
            direct = revision.build_advice(db, {'region': 'hedong'})
        self.assertEqual(direct, first['revision_advice'])
        self.assertEqual(first['recommendation'], first['revision_advice'])
        self.assertEqual(first['revision_sources'], first['source_revision'])
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM intake').fetchone()[0], 2)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM incident_event').fetchone()[0], 7)
            self.assertEqual(
                db.execute('SELECT COUNT(*) FROM published_record WHERE version=2').fetchone()[0],
                12,
            )
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM service_audit WHERE action='revision-source-advice'")
                .fetchone()[0], 3,
            )

    def test_review_queue_entry_carries_the_same_advice(self):
        self.publish('queue-source', ['q-1', 'q-2'], 'packet-queue')
        self.check('q-1', incident='check-queue')

        queue = self.dispatch('observation-review-queue', {})
        self.assertIn('revision_advice', queue)
        self.assertEqual(queue['revision_advice']['alternative_source'], 'queue-source')
        self.assertIsNone(queue['revision_advice']['primary_source'])
        for alias in ('recommendation', 'revision_sources', 'source_revision'):
            self.assertEqual(queue[alias], queue['revision_advice'])
        self.assertEqual(queue['recommendation']['status'],
                         queue['revision_advice']['status'])

        scoped = self.dispatch('observation-review-queue', {'min_samples': 1})
        self.assertEqual(scoped['revision_advice']['primary_source'], 'queue-source')

    def test_domain_module_aliases_expose_the_same_engine(self):
        from service.domain import revision_sources, source_revision

        self.publish('alias-source', ['a-1', 'a-2', 'a-3', 'a-4', 'a-5', 'a-6'],
                     'packet-alias')
        self.check('a-1', incident='check-alias')
        with self.app.storage.connection() as db:
            expected = revision.build_advice(db, {'min_samples': 1})
            via_plural = revision_sources.build_advice(db, {'min_samples': 1})
            via_source = source_revision.revision_advice(db, {'min_samples': 1})
        self.assertEqual(via_plural, expected)
        self.assertEqual(via_source, expected)

    def test_all_review_entry_action_names_adjudicate_the_same_way(self):
        self.publish('tiny-transcriber', ['tiny-1', 'tiny-2'], 'packet-tiny')
        self.publish('heavy-transcriber', [f'heavy-{i}' for i in range(10)], 'packet-heavy')
        self.check('tiny-1', incident='check-tiny')
        for index in range(1, 7):
            self.check(f'heavy-{index}', incident=f'check-heavy-{index}')

        for name in ('revision-source-advice', 'revision-source-recommendation',
                     'source-revision-advice', 'revision-advice',
                     'recommend-revision-sources', 'review-revision-sources'):
            result = self.advice({'region': 'hedong'}, action=name)
            self.assertEqual(result['primary_source'], 'heavy-transcriber', name)
            self.assertEqual(result['alternative_source'], 'tiny-transcriber', name)

    def test_empty_database_returns_structured_empty_ruling(self):
        result = self.advice()
        self.assertEqual(result['version'], 0)
        self.assertEqual(result['incident_sequence'], 0)
        self.assertEqual(result['status'], 'no_publication')
        self.assertEqual(result['sources'], [])
        self.assertIsNone(result['primary'])
        self.assertIsNone(result['alternative'])

    def test_invalid_scope_is_rejected_as_business_input(self):
        for payload in ({'region': 123}, {'min_samples': 0}, {'min_samples': True},
                        {'confidence_level': 1.5}, {'confidence_level': '0.9'}):
            with self.subTest(payload=payload):
                with self.assertRaises(ServiceError) as caught:
                    self.advice(payload)
                self.assertEqual(caught.exception.status, 422)
                self.assertEqual(caught.exception.code, 'invalid_action_input')

    # --- scale requirement ------------------------------------------------

    def test_twelve_sources_in_one_region_return_within_900_ms(self):
        source_names = [f'transcriber-{index:02d}' for index in range(12)]
        for index, source in enumerate(source_names):
            records = [f'{source}-page-{page_index}' for page_index in range(30)]
            self.publish(source, records, f'packet-{index:02d}')
            for page_index in range(8):
                self.check(f'{source}-page-{page_index}',
                           incident=f'check-{index:02d}-{page_index}')

        started = time.perf_counter()
        result = self.advice({'region': REGION})
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 0.9, f'revision advice took {elapsed:.3f}s for 12 sources')

        self.assertEqual(result['source_count'], 12)
        self.assertEqual(result['actionable_source_count'], 12)
        self.assertIsNotNone(result['primary'])
        self.assertIsNotNone(result['alternative'])
        self.assertNotEqual(result['primary_source'], result['alternative_source'])
        for candidate in result['sources']:
            self.assertEqual((candidate['sample_count'], candidate['error_count']), (30, 8))
            band = candidate['error_range']
            self.assertLess(band['lower'], candidate['error_rate'] < band['upper'])


class WilsonIntervalTests(unittest.TestCase):
    def test_known_small_sample_band_is_reproducible_and_bounded(self):
        band = revision.wilson_interval(1, 2)
        # Wilson 95% band for one error in two samples, cross-checked with
        # scipy.stats.norm.ppf(0.975); the formula is fully reproducible.
        self.assertAlmostEqual(band['lower'], 0.0945312057, places=8)
        self.assertAlmostEqual(band['upper'], 0.9054687943, places=8)
        self.assertAlmostEqual(band['z'], 1.959963984540054, places=12)

    def test_interval_shrinks_with_more_samples(self):
        small = revision.wilson_interval(10, 20)
        large = revision.wilson_interval(100, 200)
        small_width = small['upper'] - small['lower']
        large_width = large['upper'] - large['lower']
        self.assertLess(large_width, small_width)

    def test_zero_samples_has_no_band(self):
        band = revision.wilson_interval(0, 0)
        self.assertIsNone(band['lower'])
        self.assertIsNone(band['upper'])


if __name__ == '__main__':
    unittest.main()
