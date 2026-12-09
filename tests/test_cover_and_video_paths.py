import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import cover_library
import cover_transition
from gen_text_video import _output_paths


class SearchResponse:
    status_code = 200

    def __init__(self, data):
        self.text = json.dumps({'data': data}).replace('marker', '\x01')

    def raise_for_status(self):
        pass


class TextResponse:
    status_code = 200

    def __init__(self, text):
        self.text = text

    def raise_for_status(self):
        pass


class SearchTests(unittest.TestCase):
    def setUp(self):
        cover_library._candidates.clear()

    def test_search_accepts_control_characters_and_only_trusted_urls(self):
        data = [
            {'thumbURL': 'https://img0.baidu.com/cover.jpg', 'extra': 'marker'},
            {'thumbURL': 'http://img0.baidu.com/cover.jpg'},
            {'thumbURL': 'https://img0.baidu.com.evil.test/cover.jpg'},
            {'thumbURL': 'https://img0.baidu.com@localhost/cover.jpg'},
            {'thumbURL': 'https://img0.baidu.com:444/cover.jpg'},
            None,
        ]
        with patch.object(cover_library, '_session') as session:
            session.return_value.get.return_value = SearchResponse(data)
            result = cover_library.search('《瓦尔登湖》')
        self.assertEqual([x['url'] for x in result], ['https://img0.baidu.com/cover.jpg'])

    def test_bing_accepts_cn_thumbnail_hosts_and_rejects_lookalikes(self):
        good = 'https://tse2-mm.cn.bing.net/th/id/OIP-C.test?w=258&h=180'
        self.assertTrue(cover_library._safe_bing_url(good))
        self.assertTrue(cover_library._safe_bing_url(
            'https://ts2.mm.bing.net/th?id=OIP.test&pid=15.1'))
        for bad in ('https://tse2-mm.cn.bing.net.evil.test/a.jpg',
                    'https://tse2-mm.cn.bing.net@127.0.0.1/a.jpg',
                    'http://tse2-mm.cn.bing.net/a.jpg'):
            self.assertFalse(cover_library._safe_bing_url(bad))

    def test_bing_search_prefers_downloadable_thumbnail_urls(self):
        page = ('{"murl":"https://third-party.test/original.jpg"}'
                '<img src="https://tse2-mm.cn.bing.net/th/id/OIP-C.test?w=258&amp;h=180">')
        session = MagicMock()
        session.get.return_value = TextResponse(page)
        urls = cover_library._search_bing(session, '我的阿勒泰')
        self.assertEqual(urls, ['https://tse2-mm.cn.bing.net/th/id/OIP-C.test?w=258&h=180'])

    def test_baidu_anti_spider_response_is_treated_as_empty(self):
        session = MagicMock()
        session.get.return_value = TextResponse(
            json.dumps({'antiFlag': 1, 'message': 'Forbid spider access'}))
        self.assertEqual(cover_library._search_baidu(session, '活着'), [])

    def test_saved_token_cannot_fetch_untrusted_address(self):
        cover_library._candidates['bad'] = {'source': '瓦尔登湖',
            'url': 'http://127.0.0.1/private', 'time': cover_library.time.time()}
        with patch.object(cover_library, '_session') as session:
            with self.assertRaises(ValueError):
                cover_library.save_candidate('瓦尔登湖', 'bad')
            session.assert_not_called()

    def test_download_rejects_redirects_to_untrusted_address(self):
        cover_library._candidates['redirect'] = {'source': '瓦尔登湖',
            'url': 'https://img0.baidu.com/cover.jpg', 'time': cover_library.time.time()}
        response = MagicMock()
        response.status_code = 302
        response.headers = {'Location': 'http://127.0.0.1/private'}
        with patch.object(cover_library, '_session') as session:
            session.return_value.get.return_value = response
            with self.assertRaises(ValueError):
                cover_library.save_candidate('瓦尔登湖', 'redirect')
            self.assertFalse(session.return_value.get.call_args.kwargs['allow_redirects'])


class OutputPathTests(unittest.TestCase):
    def test_titles_remove_symbols_and_avoid_random_suffixes(self):
        first = _output_paths('output', '人只要走进足够大的旷野里，很多拧巴的事瞬间就想通了。')
        self.assertTrue(first[1].endswith('人只要走进足够大的旷野里很多拧巴的事瞬间就想通了.mp4'))
        self.assertNotRegex(first[1], r'_[0-9a-f]{12}\.mp4$')

    def test_long_titles_are_limited(self):
        path = _output_paths('output', '很长的标题😀' * 100)[1]
        self.assertLessEqual(len(path.split('output')[-1].encode('utf-16-le')) // 2, 115)

    def test_duplicate_titles_use_numbered_names(self):
        with tempfile.TemporaryDirectory() as directory:
            first = _output_paths(directory, '重复标题')[1]
            Path(first).touch()
            second = _output_paths(directory, '重复标题')[1]
        self.assertNotEqual(first, second)
        self.assertTrue(second.endswith('重复标题(2).mp4'))

    def test_reserved_or_empty_title_uses_fallback(self):
        for title in ('CON', '... ', '，/*'):
            self.assertIn('文字视频_', _output_paths('output', title)[0])


class CoverTransitionTests(unittest.TestCase):
    def test_selection_excludes_current_work_and_never_repeats(self):
        with tempfile.TemporaryDirectory() as directory:
            for name in ('12_甲.jpg', '13_乙.jpg', '14_丙.jpg'):
                (Path(directory) / name).touch()
            result = cover_transition.select_covers(directory, source='《乙》', count=12)
        self.assertEqual({p.name for p in result}, {'12_甲.jpg', '14_丙.jpg'})

    def test_empty_library_reports_problem(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ValueError, '素材不足'):
                cover_transition.select_covers(directory)

    def test_local_cover_fallback_preserves_explicit_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cache, library = root / 'cache', root / 'library'
            cache.mkdir(); library.mkdir()
            local = library / '13_文化苦旅.jpg'
            local.touch()
            with patch.object(cover_library, 'ROOT', cache), patch.object(cover_library, 'TRANSITION_ROOT', library):
                self.assertEqual(cover_library.resolve_cover('《文化苦旅》'), local)
                selected = cover_library.cover_path('文化苦旅')
                selected.touch()
                self.assertEqual(cover_library.resolve_cover('文化苦旅'), selected)


if __name__ == '__main__':
    unittest.main()
