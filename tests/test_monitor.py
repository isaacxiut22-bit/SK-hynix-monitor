import datetime as dt
from email.utils import format_datetime
import importlib.util
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

PATH = Path(__file__).resolve().parents[1] / 'scripts' / 'monitor.py'
spec = importlib.util.spec_from_file_location('monitor', PATH)
monitor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(monitor)


def article(title, desc='', link='https://example.com/story', published='Thu, 19 Nov 2026 10:00:00 GMT'):
    return {'title': title, 'desc': desc, 'link': link, 'published': published, 'publisher': 'Example News'}


class MonitorTests(unittest.TestCase):
    def test_rss_preserves_unverified_status(self):
        feed = b'<rss><channel><item><title>SK hynix investors encouraged to contact Example Law Firm</title><link>https://example.com/notice</link><pubDate>Thu, 19 Nov 2026 10:00:00 GMT</pubDate><description>Example Law Firm investigating potential securities fraud class action involving SK hynix.</description><source>Example Press Wire</source></item></channel></rss>'
        r = monitor.solicitation_record(list(monitor.rss_articles(feed))[0])
        self.assertEqual(r['status'], 'Unverified solicitation lead')
        self.assertEqual(r['category'], 'Securities')
        self.assertEqual(r['date'], '2026-11-19')
        self.assertEqual(r['sources'][0]['url'], 'https://example.com/notice')

    def test_irrelevant_article_not_captured(self):
        a = article('SK hynix announces new DRAM product', 'chip launch')
        self.assertIsNone(monitor.solicitation_record(a))
        self.assertIsNone(monitor.case_news_record(a))

    def test_news_filing_is_not_confirmed_case(self):
        r = monitor.case_news_record(article('New lawsuit filed against SK hynix America', 'Complaint filed in California state court.'))
        self.assertEqual(r['tracker'], 'cases')
        self.assertEqual(r['status'], 'Unverified filing report')
        self.assertIn('state-court', r['forum'])
        self.assertIn('NOT identified from a court docket', r['scope'])

    def test_motion_not_new_filing_report(self):
        self.assertIsNone(monitor.case_news_record(article('SK hynix filed motion to dismiss', 'Judge denied motion yesterday')))

    def test_firm_link_extracted_and_kept_unverified(self):
        page = b'<table><tr><td>SK hynix Inc.</td><td><a href="/sk-hynix-investigation/">Learn More</a></td></tr></table>'
        r = monitor.direct_firm_records(page, 'Example Firm', 'https://www.ktmc.com/newcases/')
        self.assertEqual(len(r), 1)
        self.assertEqual(r[0]['status'], 'Unverified firm website lead')
        self.assertEqual(r[0]['sources'][0]['url'], 'https://www.ktmc.com/sk-hynix-investigation/')

    def test_no_external_firm_link_or_cross_domain(self):
        page = b'<a href="https://malicious.invalid/case">SK hynix investigation</a>'
        self.assertEqual(monitor.direct_firm_records(page, 'Example', 'https://www.ktmc.com/newcases/'), [])

    def test_courtlistener_paginates_and_deduplicates(self):
        obj = {'results': [{'docket_id': 2026, 'caseName': 'Example v. SK hynix America', 'dateFiled': '2026-11-19', 'court': 'N.D. California', 'docketNumber': '5:26-cv-99999', 'absolute_url': '/docket/2026/test/'}], 'next': None}
        with patch.object(monitor, 'get', return_value=json.dumps(obj).encode()) as getter:
            rows, errors = monitor.courtlistener('fake-token')
        self.assertEqual(len(rows), 1)
        self.assertEqual(errors, [])
        self.assertEqual(getter.call_count, len(monitor.COURT_QUERIES))
        self.assertEqual(rows[0]['status'], 'Docket match — review')
        self.assertTrue(rows[0]['sources'][0]['url'].startswith('https://www.courtlistener.com/docket/'))

    def test_courtlistener_token_is_required(self):
        with self.assertRaisesRegex(RuntimeError, 'not configured'):
            monitor.courtlistener('')

    def test_courtlistener_uses_case_id_when_source_link_is_unusable(self):
        for bad_url in (None, '', '/', 'https://www.courtlistener.com/',
                        '/docket/910/other-case/', 'https://bad.invalid/docket/905/test/',
                        'http://www.courtlistener.com/docket/905/test/',
                        'https://user@www.courtlistener.com/docket/905/test/', 'https://['):
            with self.subTest(url=bad_url), patch.object(monitor, 'get', return_value=json.dumps(
                    {'results': [{'docket_id': 905, 'absolute_url': bad_url}]}).encode()):
                rows, errors = monitor.courtlistener('fake-token')
                self.assertFalse(errors)
                self.assertEqual(rows[0]['sources'][0]['url'],
                                 'https://www.courtlistener.com/docket/905//')

    def test_courtlistener_preserves_case_specific_urls(self):
        expected = 'https://www.courtlistener.com/docket/905/example-v-hynix/'
        for value in (expected, '/docket/905/example-v-hynix/'):
            self.assertEqual(monitor.courtlistener_docket_url('905', value), expected)

    def test_backfill_repairs_only_legacy_automated_homepage_links(self):
        home = 'https://www.courtlistener.com/'
        label = 'CourtListener federal docket'
        filing = 'https://example.org/filing'
        keep = 'https://www.courtlistener.com/docket/906/another-case/'
        records = [
            {'id': 'cl-905', 'tracker': 'cases', 'firstSeen': '2026-11-22',
             'status': 'Confirmed filing', 'sources': [
                {'label': label, 'url': home}, {'label': 'Court order', 'url': filing}]},
            {'id': 'cl-906', 'tracker': 'cases', 'sources': [{'label': label, 'url': keep}]},
            {'id': 'manual-905', 'tracker': 'cases', 'sources': [{'label': label, 'url': home}]},
        ]
        self.assertEqual(monitor.repair_courtlistener_homepage_links(records), 1)
        self.assertEqual(monitor.repair_courtlistener_homepage_links(records), 0)
        self.assertEqual(records[0]['firstSeen'], '2026-11-22')
        self.assertEqual(records[0]['status'], 'Confirmed filing')
        self.assertEqual([s['url'] for s in records[0]['sources']],
                         ['https://www.courtlistener.com/docket/905//', filing])
        self.assertEqual(records[1]['sources'][0]['url'], keep)
        self.assertEqual(records[2]['sources'][0]['url'], home)

    def test_courtlistener_invalid_response_fails(self):
        with patch.object(monitor, 'get', return_value=b'{}'):
            with self.assertRaisesRegex(RuntimeError, 'All CourtListener searches failed'):
                monitor.courtlistener('fake-token')

    def test_retry_after_supports_delay_http_date_and_fallback(self):
        now = dt.datetime(2026, 12, 14, 19, 0, tzinfo=dt.timezone.utc)
        self.assertEqual(monitor.courtlistener_retry_not_before(' 90 ', now),
                         now + dt.timedelta(seconds=90))
        later = now + dt.timedelta(hours=6)
        self.assertEqual(monitor.courtlistener_retry_not_before(format_datetime(later, usegmt=True), now), later)
        for invalid in (None, '', 'unavailable', '-30'):
            with self.subTest(invalid=invalid):
                self.assertEqual(monitor.courtlistener_retry_not_before(invalid, now),
                                 now + monitor.COURTLISTENER_DEFAULT_BACKOFF)

    def test_courtlistener_stops_on_429_and_preserves_partial_matches(self):
        obj = {'results': [{'docket_id': 2026, 'caseName': 'Example v. SK hynix'}],
               'next': 'https://www.courtlistener.com/api/rest/v4/search/?cursor=example'}
        throttled = HTTPError('https://www.courtlistener.com', 429, 'Too Many Requests',
                              {'Retry-After': '90'}, None)
        previous = {'lastSuccessAt': '2026-12-13T22:29:17Z'}
        before = dt.datetime.now(dt.timezone.utc)
        with patch.object(monitor, 'get', side_effect=[json.dumps(obj).encode(), throttled]) as getter:
            matches, run = monitor.federal_docket_run(previous, 'fake-token')
        self.assertEqual(getter.call_count, 2)
        self.assertEqual([m['id'] for m in matches], ['cl-2026'])
        self.assertEqual(run['outcome'], 'rate_limited')
        self.assertEqual(run['lastSuccessAt'], previous['lastSuccessAt'])
        self.assertGreaterEqual(monitor.utc_timestamp(run['retryNotBefore']), before + dt.timedelta(seconds=90))
        self.assertNotIn('COURTLISTENER_TOKEN', run['summary'])

    def test_following_run_waits_and_then_resumes_after_retry_window(self):
        now = dt.datetime(2026, 12, 14, 19, 0, tzinfo=dt.timezone.utc)
        previous = {'lastSuccessAt': '2026-12-14T12:00:00Z',
                    'lastAttemptAt': '2026-12-14T18:00:00Z',
                    'retryNotBefore': '2026-12-14T19:01:00Z'}
        with patch.object(monitor, 'NOW', now), patch.object(monitor, 'get') as getter:
            matches, run = monitor.federal_docket_run(previous, 'fake-token')
        getter.assert_not_called()
        self.assertEqual(matches, [])
        self.assertEqual(run['outcome'], 'rate_limited')
        for field in previous:
            self.assertEqual(run[field], previous[field])
        with patch.object(monitor, 'NOW', now + dt.timedelta(minutes=1)), \
             patch.object(monitor, 'STAMP', '2026-12-14T19:01:00Z'), \
             patch.object(monitor, 'get', return_value=b'{"results": []}') as getter:
            _, recovered = monitor.federal_docket_run(run, 'fake-token')
        self.assertEqual(getter.call_count, len(monitor.COURT_QUERIES))
        self.assertEqual(recovered['outcome'], 'success')
        self.assertEqual(recovered['lastSuccessAt'], '2026-12-14T19:01:00Z')
        self.assertNotIn('retryNotBefore', recovered)

    def test_missing_token_is_separate_from_other_source_failures(self):
        with patch.object(monitor, 'get') as getter:
            _, missing = monitor.federal_docket_run({}, '')
        getter.assert_not_called()
        self.assertEqual(missing['outcome'], 'not_configured')
        self.assertIn('add the COURTLISTENER_TOKEN', missing['summary'])
        forbidden = HTTPError('https://www.courtlistener.com', 403, 'Forbidden', {}, None)
        with patch.object(monitor, 'get', side_effect=forbidden):
            _, failed = monitor.federal_docket_run({}, 'fake-token')
        self.assertEqual(failed['outcome'], 'failed')
        self.assertNotIn('add the COURTLISTENER_TOKEN', failed['summary'])
        self.assertNotIn('retryNotBefore', failed)

    def test_main_persists_federal_cooldown_but_still_checks_other_sources(self):
        throttled = HTTPError('https://www.courtlistener.com', 429, 'Too Many Requests',
                              {'Retry-After': '600'}, None)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'tracker-data.json'
            saved = {'id': 'saved', 'date': '2026-12-12', 'tracker': 'cases'}
            path.write_text(json.dumps({'records': [saved],
                                        'runs': {'cases': {'lastSuccessAt': '2026-12-14T12:00:00Z'}}}))
            with patch.object(monitor, 'DATA_FILE', path), \
                 patch.dict(os.environ, {'COURTLISTENER_TOKEN': 'fake-token',
                                         'GOOGLE_ALERTS_RSS_URLS': 'test-feed'}), \
                 patch.object(monitor, 'get', side_effect=throttled) as getter, \
                 patch.object(monitor, 'rss_feed', return_value=([], [])) as rss, \
                 patch.object(monitor, 'google_alerts_feed', return_value=([], [], {
                     'entries_examined': 0, 'feeds_checked': 1,
                     'entries_filtered': 0, 'feed_failures': 0})), \
                 patch.object(monitor, 'firm_websites', return_value=([], [], {
                     'pages_checked': 1, 'pages_attempted': 1,
                     'firms_checked': 1, 'firms_attempted': 1, 'pages_failed': 0})), \
                 patch.object(monitor, 'lieff_pages', return_value=([], [], {}, '')):
                self.assertEqual(monitor.main(), 0)
                self.assertEqual(monitor.main(), 0)
            payload = json.loads(path.read_text())
        getter.assert_called_once()
        self.assertEqual(rss.call_count, 4)
        self.assertEqual(payload['records'], [saved])
        self.assertEqual(payload['runs']['cases']['outcome'], 'rate_limited')
        self.assertEqual(payload['runs']['cases']['lastSuccessAt'], '2026-12-14T12:00:00Z')
        for other in ('case_news', 'solicitations', 'google_alerts', 'law_firms'):
            self.assertEqual(payload['runs'][other]['outcome'], 'success')
        self.assertIn('temporarily paused', payload['monitoring']['note'])
        self.assertNotIn('add COURTLISTENER_TOKEN', payload['monitoring']['note'])

    def test_rss_group_matches_and_partial_status(self):
        feed = b'<rss><channel><item><title>SK hynix sued in a new lawsuit</title><link>https://example.com/a</link><description>SK hynix sued in California state court</description></item></channel></rss>'
        with patch.object(monitor, 'get', return_value=feed):
            rows, errors = monitor.rss_feed('case_news')
        self.assertEqual(len(rows), 1)
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]['tracker'], 'cases')

    def test_robots_disallow_respected(self):
        with patch.object(monitor, 'get', return_value=b'User-agent: *\nDisallow: /cases\n'):
            self.assertFalse(monitor.robots_allowed('https://www.hbsslaw.com/cases'))


    def test_kessler_campaign_collapses_baseline_news_and_direct_firm_link(self):
        baseline = dict(id='ktmc-securities-2026-11', tracker='solicitations',
                        title='Kessler Topaz Meltzer & Check', firm='Kessler Topaz Meltzer & Check, LLP',
                        date='2026-11-18', firstSeen='2026-11-19', baseline=True,
                        category='Securities', status='Investigation',
                        summary='Firm investigation of potential SK hynix federal securities violations.',
                        scope='SK hynix securities; investors.',
                        sources=[{'label':'Original PR Newswire release',
                                  'url':'https://www.prnewswire.com/example'}])
        news = dict(id='news-kessler', tracker='solicitations',
                    title='NASDAQ: SKHY Investigation Alert: SK hynix Investors Encouraged to Contact Kessler Topaz',
                    firm='PR Newswire', date='2026-11-19', firstSeen='2026-11-20',
                    category='Securities', status='Unverified solicitation lead',
                    summary='SK hynix investors urged to contact Kessler Topaz.',
                    sources=[{'label':'Google News', 'url':'https://news.google.com/rss/articles/a'}])
        direct = dict(id='firm-kessler', tracker='solicitations',
                      title='SK hynix Inc. NASDAQ SKHY Learn More',
                      firm='Kessler Topaz (investigations)', date=None,
                      firstSeen='2026-11-20', category='Other Litigation',
                      status='Unverified firm website lead',
                      summary='Direct plaintiff-firm investigation listing.',
                      sources=[{'label':'Firm website',
                                'url':'https://www.ktmc.com/skhy-sk-hyix-inc-investigation/'}])
        merged = monitor.consolidate_solicitations([news, baseline, direct])
        self.assertEqual(len(merged), 1)
        result = merged[0]
        self.assertEqual(result['id'], baseline['id'])
        self.assertEqual(result['date'], '2026-11-18')
        self.assertEqual(result['firstSeen'], '2026-11-19')
        self.assertEqual(result['status'], 'Investigation')
        self.assertEqual(result['category'], 'Securities')
        self.assertIn('securities investigation', result['title'])
        self.assertEqual(len(result['sources']), 3)
        self.assertEqual(len(result['mergedRecordIds']), 3)
        # Simulate repeated scheduled RSS pulls: no duplicate or runaway scope.
        again = monitor.consolidate_solicitations([result, news, direct])
        self.assertEqual(len(again), 1)
        self.assertEqual(again[0]['id'], baseline['id'])
        self.assertEqual(len(again[0]['sources']), 3)
        self.assertEqual(again[0]['scope'], result['scope'])
        self.assertEqual(again[0]['relatedHeadlines'], result['relatedHeadlines'])

    def test_rosen_same_campaign_merges_but_different_firm_stays_separate(self):
        base = dict(id='rosen-baseline', tracker='solicitations',
                    title='Rosen Law Firm', firm='Rosen Law Firm',
                    date='2026-11-18', category='Securities', baseline=True,
                    summary='Rosen announces SK hynix securities class action investigation.',
                    sources=[{'label':'Firm press release', 'url':'https://example.com/rosen'}])
        syndication = dict(base, id='news-rosen', baseline=False,
                           title='Rosen Law Firm Encourages SK hynix Investors to Inquire About Securities Class Action Investigation',
                           firm='Business Wire', date='2026-11-17',
                           sources=[{'label':'Google News', 'url':'https://news.google.com/rosen'}])
        another_firm = dict(base, id='levi', title='Levi & Korsinsky SK hynix investor investigation',
                            firm='Levi & Korsinsky, LLP')
        results = monitor.consolidate_solicitations([base, syndication, another_firm])
        self.assertEqual(len(results), 2)
        self.assertEqual({r['firm'] for r in results}, {'Rosen Law Firm', 'Levi & Korsinsky, LLP'})

    def test_distinct_campaigns_are_not_grouped(self):
        base = dict(id='securities', tracker='solicitations',
                    title='Rosen Law Firm launches SK hynix securities investigation',
                    firm='Rosen Law Firm', date='2026-11-18',
                    category='Securities', sources=[{'url':'https://example.com/a','label':'A'}])
        antitrust = dict(base, id='antitrust', title='Rosen Law Firm launches SK hynix price-fixing antitrust litigation',
                         date='2026-11-18', category='Antitrust',
                         sources=[{'url':'https://example.com/b','label':'B'}])
        later = dict(base, id='later', date='2027-03-18',
                     sources=[{'url':'https://example.com/c','label':'C'}])
        no_firm = dict(base, id='no-firm', firm='Business Wire',
                       title='SK hynix securities investigation noted by media',
                       sources=[{'url':'https://example.com/d','label':'D'}])
        case = dict(base, id='case', tracker='cases')
        groups = monitor.consolidate_solicitations([base, antitrust, later, no_firm, case])
        self.assertEqual(len(groups), 5)
        self.assertEqual(len([r for r in groups if r['tracker']=='cases']), 1)


    def test_securities_investigation_does_not_become_antitrust_from_background(self):
        baseline = dict(id='levi-baseline', tracker='solicitations',
                        title='Levi & Korsinsky', firm='Levi & Korsinsky, LLP',
                        date=None, category='Securities', baseline=True,
                        forum='Prospective U.S. securities litigation',
                        summary='Investigation page concerning disclosures about DRAM price-fixing litigation.',
                        sources=[{'label':'Firm investigation page',
                                  'url':'https://zlk.com/investigations/sk-hynix-inc-investigation-skhy'}])
        news = dict(id='levi-news', tracker='solicitations',
                    title='SK hynix Inc. Investigation Notice: Levi & Korsinsky Notifies Investors of Pending Investigation (SKHY)',
                    firm='ACCESS Newswire', category='Securities', date='2026-11-18',
                    summary='Levi & Korsinsky notifies SK hynix investors of investigation.',
                    sources=[{'label':'Newswire', 'url':'https://news.google.com/levi'}])
        self.assertEqual(monitor.solicitation_topic(baseline), 'securities-investigation')
        self.assertEqual(monitor.solicitation_topic(news), 'securities-investigation')
        merged = monitor.consolidate_solicitations([baseline, news])
        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]['id'], 'levi-baseline')
        self.assertEqual(len(merged[0]['sources']), 2)

    def test_merging_sources_keeps_every_unique_url(self):
        base = dict(id='b', tracker='solicitations', firm='Kessler Topaz Meltzer & Check',
                    title='Kessler Topaz SKHY shareholder investigation',
                    date='2026-11-18', summary='',
                    sources=[{'url':'https://example.com/a','label':'Original'}])
        repeated = dict(base, id='n',
                        sources=[{'url':'https://example.com/a','label':'Duplicate'},
                                 {'url':'https://example.com/b','label':'Syndication'}])
        result = monitor.consolidate_solicitations([base, repeated])
        self.assertEqual(len(result), 1)
        self.assertEqual([s['url'] for s in result[0]['sources']],
                         ['https://example.com/a', 'https://example.com/b'])


    def test_google_alerts_atom_html_and_original_publisher_url(self):
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <title type="html">&lt;b&gt;NAND Flash Memory&lt;/b&gt; Antitrust Investigation</title>
        <link href="https://www.google.com/url?sa=t&amp;url=https%3A%2F%2Fwww.lieffcabraser.com%2Fantitrust%2Fnand-memory%2F&amp;ct=ga" />
        <published>2026-11-19T22:05:00Z</published>
        <content type="html">Lieff Cabraser investigates SK hynix and other NAND memory manufacturers.</content>
        </entry></feed>"""
        article = list(monitor.google_alerts_articles(atom))[0]
        self.assertEqual(article['title'], 'NAND Flash Memory Antitrust Investigation')
        self.assertEqual(article['link'], 'https://www.lieffcabraser.com/antitrust/nand-memory/')
        self.assertEqual(monitor.publication_date(article), '2026-11-19')
        rec = monitor.solicitation_record(article)
        self.assertEqual(rec['category'], 'Antitrust')
        self.assertEqual(monitor.solicitation_firm(rec), 'Lieff Cabraser')
        self.assertEqual(monitor.solicitation_topic(rec), 'nand-antitrust')

    def test_google_alerts_feed_filters_and_deduplicates_overlapping_alerts(self):
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <title>Lieff Cabraser NAND Flash Memory Antitrust Investigation</title>
        <link href="https://www.lieffcabraser.com/antitrust/nand-memory/"/>
        <published>2026-11-19T22:05:00Z</published>
        <content>SK hynix NAND antitrust investigation seeking purchasers.</content>
        </entry><entry><title>SK hynix product launch</title>
        <link href="https://example.com/product"/><published>2026-11-19T22:05:00Z</published>
        <content>A new memory product was launched.</content></entry></feed>"""
        urls = 'https://www.google.com/alerts/feeds/123/456\nhttps://www.google.com/alerts/feeds/123/789'
        with patch.dict('os.environ', {'GOOGLE_ALERTS_RSS_URLS': urls}):
            with patch.object(monitor, 'get', return_value=atom) as getter:
                records, errors, metrics = monitor.google_alerts_feed()
        self.assertEqual(getter.call_count, 2)
        self.assertEqual(metrics['feeds_checked'], 2)
        self.assertEqual(metrics['entries_examined'], 4)
        self.assertEqual(metrics['entries_filtered'], 2)
        self.assertEqual(errors, [])
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]['status'], 'Unverified solicitation lead')
        self.assertEqual(records[0]['id'][:9], 'webalert-')
        self.assertEqual(records[0]['sources'][0]['url'],
                         'https://www.lieffcabraser.com/antitrust/nand-memory/')
        self.assertEqual(records[0]['sources'][0]['label'], 'Google Alerts web result')

    def test_google_alerts_private_urls_validated(self):
        good = 'https://www.google.com/alerts/feeds/12345/67890'
        self.assertEqual(monitor.google_alerts_urls(good + '\n' + good), [good])
        with self.assertRaisesRegex(ValueError, 'Invalid Google Alerts'):
            monitor.google_alerts_urls('https://www.google.com.evil.invalid/alerts/feeds/123/456')
        with self.assertRaisesRegex(ValueError, 'Invalid Google Alerts'):
            monitor.google_alerts_urls('https://www.google.com/search?q=SK+hynix')

    def test_google_alerts_error_does_not_leak_private_feed_url(self):
        import urllib.error
        private = 'https://www.google.com/alerts/feeds/12345/67890'
        with patch.dict('os.environ', {'GOOGLE_ALERTS_RSS_URLS': private}):
            with patch.object(monitor, 'get', side_effect=urllib.error.HTTPError(private, 503, 'Fail', {}, None)):
                with self.assertRaises(RuntimeError) as caught:
                    monitor.google_alerts_feed()
        self.assertNotIn('12345', str(caught.exception))
        self.assertIn('HTTP 503', str(caught.exception))

    def test_nand_and_dram_antitrust_investigations_remain_separate(self):
        base = dict(tracker='solicitations', firm='Lieff Cabraser',
                    category='Antitrust', date='2026-11-19',
                    status='Unverified solicitation lead',
                    sources=[{'label':'Firm','url':'https://example.com/a'}])
        nand = dict(base, id='nand', title='Lieff Cabraser SK hynix NAND Flash Memory Antitrust Investigation')
        dram = dict(base, id='dram', title='Lieff Cabraser SK hynix DRAM Antitrust Investigation')
        self.assertEqual(monitor.solicitation_topic(nand), 'nand-antitrust')
        self.assertEqual(monitor.solicitation_topic(dram), 'dram-antitrust')
        self.assertEqual(len(monitor.consolidate_solicitations([nand, dram])), 2)


    def test_curated_direct_firm_sources_cover_antitrust_and_securities(self):
        firms = {firm for firm, _ in monitor.FIRM_PAGES}
        urls = [url for _, url in monitor.FIRM_PAGES]
        self.assertGreaterEqual(len(firms), 15)
        self.assertGreaterEqual(len(urls), 20)
        self.assertEqual(len(urls), len(set(urls)))
        for firm in ('Lieff Cabraser', 'Berger Montague', 'Hausfeld',
                     'Cohen Milstein', 'Joseph Saveri Law Firm',
                     'Levi & Korsinsky', 'Kessler Topaz'):
            self.assertIn(firm, firms)
        self.assertTrue(all(u.startswith('https://') for u in urls))

    def test_firm_listings_report_success_and_failure_counts(self):
        page = b'<a href="/investigation/sk-hynix/">SK hynix investigation</a>'
        bad_url = 'https://example.com/disallowed'
        sample_pages = [('Firm A', 'https://example.com/active'),
                        ('Firm B', bad_url)]
        with patch.object(monitor, 'FIRM_PAGES', sample_pages):
            with patch.object(monitor, 'robots_allowed', side_effect=lambda u: u != bad_url):
                with patch.object(monitor, 'get', return_value=page):
                    results, errors, metrics = monitor.firm_websites()
        self.assertEqual(len(results), 1)
        self.assertEqual(len(errors), 1)
        self.assertEqual(metrics, {
            'pages_attempted': 2, 'pages_checked': 1,
            'firms_attempted': 2, 'firms_checked': 1,
        })

class StandaloneTests(unittest.TestCase):
    def test_lieff(self):
        known = {'n': {'tracker':'solicitations','title':'Original','sources':[{'url':monitor.NAND}]}}
        url = monitor.LIEFF + '/antitrust/memory/'
        def fake(u, **kw):
            if 'wp-json' in u:
                return json.dumps([{'url':url,'title':'DRAM Antitrust Investigation'},
                                   {'url':'https://other.com/', 'title':'Ignore'}]).encode()
            self.assertIn(u, [monitor.NAND, url])
            return b'<main>Investigation of SK Hynix memory</main>'
        with patch.object(monitor, 'robots_allowed', return_value=True), patch.object(monitor, 'get', side_effect=fake):
            found, errors, state, _ = monitor.lieff_pages(known, {})
            self.assertFalse(errors)
            self.assertEqual([r['sources'][0]['url'] for r in found], [url])
            known['new'] = found[0]
            self.assertFalse(monitor.lieff_pages(known, state)[0])
        with patch.object(monitor, 'robots_allowed', side_effect=lambda u: u == monitor.NAND), patch.object(monitor, 'get', return_value=b'<main>Changed SK Hynix investigation</main>'):
            found, errors, state, _ = monitor.lieff_pages(known, state)
            self.assertTrue(errors)
            self.assertEqual(state[monitor.NAND]['lastChanged'], monitor.STAMP)
            self.assertFalse(found)

if __name__ == '__main__':
    unittest.main()