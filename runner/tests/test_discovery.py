import unittest
from unittest.mock import Mock, patch
from daily_signal.sources import collect


class DiscoveryTests(unittest.TestCase):
    def test_null_hn_url_and_duplicate_rss_link_preserve_reporting_and_discussion(self):
        url = 'https://example.org/article'
        valid = {'title':'Story','url':url,'created_at':'2026-12-02T18:00:00Z','objectID':'11','points':20}
        hits = {'hits':[{'url':None},valid],'nbPages':1}
        feed = b'<rss version="2.0"><channel><item><title>Story</title><link>https://example.org/article</link><pubDate>Wed, 02 Dec 2026 18:00:00 GMT</pubDate></item></channel></rss>'
        reply = Mock()
        reply.raise_for_status.return_value.json.return_value = hits
        with patch('daily_signal.sources.httpx.get',return_value=reply), \
             patch('daily_signal.sources.FEEDS',{'Tech publication':'https://example.org/feed'}), \
             patch('daily_signal.sources.fetch',return_value=(feed,url)), \
             patch('daily_signal.sources.article',side_effect=lambda c:{**c,'text':'Article text'}):
            result = collect('2026-12-02')
        self.assertEqual(result['failures'], [])
        self.assertEqual(len(result['articles']),1)
        story = result['articles'][0]
        self.assertEqual((story['publisher'],story['hnId'],story['points']),('Tech publication','11',20))
        self.assertEqual(story['publishedAt'],'2026-12-02T18:00:00+00:00')
