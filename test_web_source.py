import unittest
from datetime import datetime, timezone
from importlib.util import find_spec
from unittest.mock import Mock, patch

from web_source import WebClient, WebFetchError, parse_profile, render


def article(post_id='2111492673890824348', author='thsottiaux', body='Day 13/ Le limit reset', stamp=True):
    return f'''<article><a href="/{author}">{author}</a>
    <a href="/{author}/status/{post_id}">22h</a>
    {'<script>formatRelativePastTimestamp({"timestamp":1792254057000})</script>' if stamp else ''}
    <div class="whitespace-pre-wrap" dir="auto">{body}</div></article>'''


class WebTests(unittest.TestCase):
    def test_server_rendered_page(self):
        posts = parse_profile(article(), 'thsottiaux')
        self.assertEqual(posts[0]['text'], 'Day 13/ Le limit reset')
        self.assertEqual(datetime.fromisoformat(posts[0]['created_at']).timestamp(), 1792254057)

    def test_time_element_and_emoji(self):
        html = article(body='reset <img alt="🎉"> in 3 hours').replace('<a href="/thsottiaux/status/2111492673890824348">22h</a>', '<a href="/thsottiaux/status/2111492673890824348"><time datetime="2026-10-18T01:00:00Z">date</time></a>')
        post = parse_profile(html, 'thsottiaux')[0]
        self.assertEqual(post['text'], 'reset 🎉 in 3 hours')
        self.assertEqual(datetime.fromisoformat(post['created_at']).hour, 1)

    def test_snowflake_timestamp_fallback(self):
        post = parse_profile(article(stamp=False), 'thsottiaux')[0]
        expected = ((int(post['id']) >> 22) + 1288834974657) / 1000
        self.assertEqual(datetime.fromisoformat(post['created_at']).timestamp(), expected)

    def test_foreign_author_quoting_target_is_ignored(self):
        foreign = article(author='someone', body='<a href="/thsottiaux/status/2111492673890824348">reset</a>')
        self.assertEqual(len(parse_profile(foreign + article(), 'thsottiaux')), 1)

    def test_duplicates_and_order(self):
        posts = parse_profile(article('2111492673890824349') + article() + article(), 'thsottiaux')
        self.assertEqual([p['id'] for p in posts], ['2111492673890824348', '2111492673890824349'])

    def test_login_challenge_and_changed_layout_fail(self):
        for html in ['<h1>Log in to X</h1>', '<div>Just a moment</div>', article().replace('whitespace-pre-wrap', 'new-layout'), article(author='other')]:
            with self.subTest(html=html):
                with self.assertRaises(WebFetchError):
                    parse_profile(html, 'thsottiaux')

    def test_repost_is_excluded(self):
        repost = article('2111492673890824349').replace('<article>', '<article><span data-testid="socialContext">Reposted</span>')
        posts = parse_profile(repost + article(), 'thsottiaux')
        self.assertEqual(len(posts), 1)

    @patch('web_source.HTTP.get')
    def test_fetch_filters_cutoff_and_calls_only_public_profile(self, get):
        get.return_value = Mock(ok=True, url='https://x.com/thsottiaux', text=article())
        client = WebClient('thsottiaux')
        self.assertEqual(client.fetch(datetime(2026, 10, 19, tzinfo=timezone.utc)), [])
        self.assertEqual(client.last_visible_count, 1)
        self.assertEqual(get.call_args.args[0], 'https://x.com/thsottiaux')
        self.assertNotIn('Authorization', get.call_args.kwargs['headers'])

    @patch('web_source.HTTP.get')
    def test_redirect_and_rate_limit(self, get):
        get.return_value = Mock(ok=True, url='https://x.com/i/flow/login', text=article())
        with self.assertRaises(WebFetchError):
            WebClient('thsottiaux').fetch(datetime.now(timezone.utc))
        get.return_value = Mock(ok=False, status_code=429, headers={'Retry-After': '900'})
        with self.assertRaises(WebFetchError) as caught:
            WebClient('thsottiaux').fetch(datetime.now(timezone.utc))
        self.assertEqual(caught.exception.retry_after, 900)

    @patch('web_source.HTTP.get')
    def test_thread_returns_full_text_and_own_replies_only(self, get):
        main = article(body='long text and the rest after show more')
        own = article('2111492673890824400', body='Lands tomorrow before 10am PST.').replace('<article>', '<article data-in-reply-to-status-id="2111492673890824348">')
        other = article('2111492673890824500', author='someone', body='banked reset?')
        get.return_value = Mock(ok=True, url='https://x.com/thsottiaux/status/2111492673890824348', text=main + own + other)
        full, replies = WebClient('thsottiaux').thread('2111492673890824348')
        self.assertEqual(full['text'], 'long text and the rest after show more')
        self.assertEqual([(r['text'], r['in_reply_to_id']) for r in replies], [('Lands tomorrow before 10am PST.', '2111492673890824348')])
        self.assertEqual(get.call_args.args[0], 'https://x.com/thsottiaux/status/2111492673890824348')

    @patch('web_source.HTTP.get')
    def test_thread_reads_reply_chains_from_conversation_list(self, get):
        # Logged-out status page: no reply metadata, only the 'urt:conversation:<id>' list structure.
        focal = '2111492673890824348'
        li = lambda *posts: '<li><div>' + ''.join(posts) + '</div></li>'
        page = (f'<div id="urt:conversation:{focal}:none:default:default"><ul>'
                + li(article('2111492673890824000', body='earlier post this one answers'))
                + li(article(body='Rest and reset'))
                + li(article('2111492673890824400', body='By midnight PST'), article('2111492673890824401', body='Maybe sooner'))
                + li(article('2111492673890824500', author='someone', body='when?'), article('2111492673890824501', body='soon'))
                + '</ul></div>')
        get.return_value = Mock(ok=True, url=f'https://x.com/thsottiaux/status/{focal}', text=page)
        full, replies = WebClient('thsottiaux').thread(focal)
        self.assertEqual(full['text'], 'Rest and reset')
        self.assertEqual([(r['text'], r['in_reply_to_id']) for r in replies],
                         [('By midnight PST', focal), ('Maybe sooner', '2111492673890824400')])

    @patch('web_source.render')
    @patch('web_source.HTTP.get')
    def test_browser_drawn_post_page(self, get, render):
        # The drawn page has a plain list, and a self-quote's unlabelled card link precedes the dated permalink.
        focal, old = '2111492673890824348', '2111000000000000000'
        li = lambda *posts: '<li><div>' + ''.join(posts) + '</div></li>'
        main = article(body='Reset landed').replace('<a href="/thsottiaux/status', f'<a href="/thsottiaux/status/{old}"></a><a href="/thsottiaux/status')
        get.return_value = Mock(ok=True, url=f'https://x.com/thsottiaux/status/{focal}', text='<noscript></noscript>')
        render.return_value = ('<section><ul>' + li(article('2111492673890824000', body='earlier')) + li(main)
                               + li(article('2111492673890824400', body='By midnight PST'))
                               + li(article('2111492673890824500', author='someone', body='when?'), article('2111492673890824501', body='soon')) + '</ul></section>')
        full, replies = WebClient('thsottiaux').thread(focal)
        self.assertEqual(full['text'], 'Reset landed')
        self.assertEqual([(r['text'], r['in_reply_to_id']) for r in replies], [('By midnight PST', focal)])

    @patch('web_source.render')
    @patch('web_source.HTTP.get')
    def test_browser_is_used_only_for_the_empty_shell(self, get, render):
        render.return_value = article()
        shell = '<noscript>JavaScript is not available.</noscript>'
        get.return_value = Mock(ok=True, url='https://x.com/thsottiaux', text=shell)
        client = WebClient('thsottiaux')
        client.fetch(datetime(2026, 1, 1, tzinfo=timezone.utc))
        render.assert_called_once_with('/thsottiaux')
        self.assertEqual(client.last_posts[0]['text'], 'Day 13/ Le limit reset')
        # A still-empty rendered page stays an error, never 'no new posts'.
        render.return_value = shell
        with self.assertRaises(WebFetchError):
            client.fetch(datetime(2026, 1, 1, tzinfo=timezone.utc))
        # Normal pages, refusals and login redirects must not open a browser.
        render.reset_mock()
        get.return_value = Mock(ok=True, url='https://x.com/thsottiaux', text=article())
        client.fetch(datetime(2026, 1, 1, tzinfo=timezone.utc))
        for response in (Mock(ok=False, status_code=403, headers={}), Mock(ok=True, url='https://x.com/i/flow/login', text=shell)):
            get.return_value = response
            with self.assertRaises(WebFetchError):
                client.fetch(datetime(2026, 1, 1, tzinfo=timezone.utc))
        render.assert_not_called()

    @unittest.skipUnless(find_spec('playwright'), 'browser reading is Windows only')
    def test_stalled_page_is_reloaded_once(self):
        from playwright.sync_api import TimeoutError as Stalled
        with patch('playwright.sync_api.sync_playwright') as start:
            browser = start.return_value.__enter__.return_value.chromium.launch.return_value
            page = browser.new_context.return_value.expect_page.return_value.__enter__.return_value.value
            page.url = 'https://x.com/thsottiaux'
            page.content.return_value = article()
            page.wait_for_selector.side_effect = [None]
            self.assertEqual(render('/thsottiaux'), article())
            page.reload.assert_not_called()
            page.wait_for_selector.side_effect = [Stalled('x'), None]
            self.assertEqual(render('/thsottiaux'), article())
            page.reload.assert_called_once()
            # Still the bare logo: a loading fault, not an access limit.
            page.wait_for_selector.side_effect = [Stalled('x'), Stalled('x')]
            page.inner_text.return_value = ' '
            with self.assertRaises(WebFetchError) as caught:
                render('/thsottiaux')
            self.assertEqual(caught.exception.side, 'x')
            self.assertEqual(browser.close.call_count, 3)
            # A page that does say something is left for parse_profile to judge.
            page.wait_for_selector.side_effect = [Stalled('x'), Stalled('x')]
            page.inner_text.return_value = 'Log in'
            self.assertEqual(render('/thsottiaux'), article())

    def test_x_scripts_are_kept_and_reused(self):
        import tempfile, time, web_source
        from pathlib import Path
        from unittest.mock import MagicMock
        url = 'https://abs.twimg.com/x-web/x-web/assets/startup-vendor-cdd3e24fcdfde.js'
        self.assertTrue(web_source.ASSET.match(url))
        self.assertFalse(web_source.ASSET.match('https://abs.twimg.com/responsive-web/client-web/main.js'))
        with tempfile.TemporaryDirectory() as folder, patch('web_source.ASSETS', Path(folder)):
            route = MagicMock()
            route.request.url = url
            route.fetch.return_value.ok = True
            route.fetch.return_value.body.return_value = b'code'
            web_source.serve_asset(route)  # first read downloads and keeps it
            route.fulfill.assert_called_once_with(response=route.fetch.return_value)
            route.reset_mock()
            web_source.serve_asset(route)  # next read never touches the network
            route.fetch.assert_not_called()
            self.assertEqual(route.fulfill.call_args.kwargs['headers']['content-type'], 'application/javascript')
            self.assertEqual((Path(folder) / 'startup-vendor-cdd3e24fcdfde.js').read_bytes(), b'code')
            web_source.prune_assets(now=time.time() + 15 * 86400)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_quote_post_keeps_outer_link_text_and_time(self):
        quoted = article('2111000000000000000', author='OpenAIDevs', body='quoted text').replace('1792254057000', '1792000000000')
        outer = article(body='my comment').replace('<a href="/thsottiaux">thsottiaux</a>', '<a href="/thsottiaux">thsottiaux</a>' + quoted, 1)
        # Mimic the status page: the quote (with its own permalink, text and time) precedes the outer permalink.
        posts = parse_profile(outer, 'thsottiaux')
        self.assertEqual([(p['id'], p['text']) for p in posts], [('2111492673890824348', 'my comment')])
        self.assertEqual(datetime.fromisoformat(posts[0]['created_at']).timestamp(), 1792254057)
        # Quoting one's own older post; the quote card link sits outside the nested article.
        mine = article('2111000000000000000', body='old post')
        outer = article(body='new post').replace('<a href="/thsottiaux">thsottiaux</a>', '<a href="/thsottiaux">thsottiaux</a><a href="/thsottiaux/status/2111000000000000000">card</a>' + mine, 1)
        self.assertEqual([(p['id'], p['text']) for p in parse_profile(outer, 'thsottiaux')], [('2111492673890824348', 'new post')])

    @patch('web_source.HTTP.get')
    def test_errors_explain_cause_and_side(self, get):
        cases = [(500, 'X 서버 내부 오류', 'x'), (404, '페이지 없음', 'bot'), (403, '접근 거부', 'access'), (520, 'X 서버 오류', 'x')]
        for status, meaning, side in cases:
            get.return_value = Mock(ok=False, status_code=status, headers={})
            with self.assertRaises(WebFetchError) as caught:
                WebClient('thsottiaux').fetch(datetime.now(timezone.utc))
            self.assertIn(meaning, str(caught.exception))
            self.assertIn('추정 원인', str(caught.exception))
            self.assertEqual(caught.exception.side, side)
        import requests
        for exc, side_text in [(requests.ConnectTimeout('x'), '응답 시간 초과'), (requests.ConnectionError('NameResolutionError'), 'DNS'), (requests.exceptions.SSLError('x'), 'SSL')]:
            get.side_effect = exc
            with self.assertRaises(WebFetchError) as caught:
                WebClient('thsottiaux').fetch(datetime.now(timezone.utc))
            self.assertIn(side_text, str(caught.exception))
            self.assertEqual(caught.exception.side, 'network')


if __name__ == '__main__':
    unittest.main()
