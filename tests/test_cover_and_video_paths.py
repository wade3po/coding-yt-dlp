import json
import unittest
from unittest.mock import patch

import cover_library
from gen_text_video import _output_paths


class SearchResponse:
    status_code = 200

    def __init__(self, data):
        self.text = json.dumps({'data': data}).replace('marker', '\x01')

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

    def test_saved_token_cannot_fetch_untrusted_address(self):
        cover_library._candidates['bad'] = {'source': '瓦尔登湖',
            'url': 'http://127.0.0.1/private', 'time': cover_library.time.time()}
        with patch.object(cover_library, '_session') as session:
            with self.assertRaises(ValueError):
                cover_library.save_candidate('瓦尔登湖', 'bad')
            session.assert_not_called()

    def test_download_rejects_redirects(self):
        cover_library._candidates['redirect'] = {'source': '瓦尔登湖',
            'url': 'https://img0.baidu.com/cover.jpg', 'time': cover_library.time.time()}
        with patch.object(cover_library, '_session') as session:
            response = session.return_value.get.return_value.__enter__.return_value
            response.status_code = 302
            with self.assertRaises(ValueError):
                cover_library.save_candidate('瓦尔登湖', 'redirect')
            self.assertFalse(session.return_value.get.call_args.kwargs['allow_redirects'])


class OutputPathTests(unittest.TestCase):
    def test_long_and_duplicate_titles_produce_safe_unique_names(self):
        first = _output_paths('output', '很长的标题😀' * 100)
        second = _output_paths('output', '很长的标题😀' * 100)
        self.assertNotEqual(first, second)
        for path in first + second:
            self.assertLessEqual(len(path.split('output')[-1].encode('utf-16-le')) // 2, 80)

    def test_reserved_or_empty_title_uses_fallback(self):
        for title in ('CON', '... ', '，/*'):
            self.assertIn('文字视频_', _output_paths('output', title)[0])


if __name__ == '__main__':
    unittest.main()
