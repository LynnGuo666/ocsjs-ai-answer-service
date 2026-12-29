"""OCS 图片题离线回归测试。运行 python -m unittest test_image_questions。"""
import base64
from io import BytesIO
import json
from PIL import Image
import unittest
from types import SimpleNamespace
from unittest.mock import patch

with patch('dotenv.load_dotenv'):
    from config import Config
from utils import SimpleCache

with patch.object(Config, 'OPENAI_API_KEY', 'offline-test'), patch('openai.OpenAI'):
    import app as service


# 两张不同的 16 × 16 纯色 PNG。所有用例均通过 Flask 测试客户端运行。
RED = ('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2'
       'AAAAF0lEQVR4nGP4z8BAEiJN9aiGUQ1DSgMAkPn/Afnh+ngAAAAASUVORK5CYII=')
BLUE = ('data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAABAAAAAQCAIAAACQkWg2'
        'AAAAFUlEQVR4nGNgYPhPIhrVMKph2GoAAJLb/wFh5Z4RAAAAAElFTkSuQmCC')
QUESTION = {
    'title': '图中是什么颜色？https://example.invalid/question.png',
    'suggestion_title': '图中是什么颜色？[图片1]',
    'type': 'single',
    'options': '红色\n蓝色',
    'suggestion_options': '红色\n蓝色',
}


def decoded(url):
    with Image.open(BytesIO(base64.b64decode(url.split(',', 1)[1]))) as img:
        return img.convert('RGBA')


def result(text, finish='stop', refusal=None):
    message = SimpleNamespace(content=text, refusal=refusal)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)])


class ImageQuestionsTest(unittest.TestCase):
    def setUp(self):
        for context in (
            patch.dict(service.app.config, TESTING=True),
            patch.object(Config, 'ACCESS_TOKEN', None),
            patch.object(Config, 'OPENAI_API_BASE', 'https://api.openai.com/v1'),
            patch.object(Config, 'OPENAI_MODEL', 'arbitrary-vision-model'),
            patch.object(Config, 'MAX_TOKENS', 500),
            patch.object(Config, 'IMAGE_MAX_TOKENS', 4096),
            patch.object(Config, 'RETRY_MAX_TOKENS', 8192),
            patch.object(Config, 'TOKEN_PARAMETER', 'auto'),
            patch.object(Config, 'ENABLE_CACHE', True),
            patch.object(Config, 'ENABLE_IMAGE_CACHE', False),
            patch.object(service, 'cache', SimpleCache()),
            patch.object(service, 'qa_records', []),
        ):
            context.start()
            self.addCleanup(context.stop)
        client = patch.object(service, 'client')
        self.create = client.start().chat.completions.create
        self.addCleanup(client.stop)
        self.create.return_value = result('红色')
        self.http = service.app.test_client()

    def ask(self, **fields):
        return self.http.post('/api/search', json={**QUESTION, **fields}).get_json()

    def content(self):
        return self.create.call_args.kwargs['messages'][-1]['content']

    def assert_images(self, expected):
        urls = [p['image_url']['url'] for p in self.content() if p['type'] == 'image_url']
        def center(url):
            img = decoded(url)
            return img.getpixel((img.width // 2, img.height // 2))
        self.assertEqual(list(map(center, urls)), list(map(center, expected)))

    def test_transparent_formula(self):
        img = Image.new('RGBA', (64, 20), (0, 0, 0, 0))
        img.paste((0, 0, 0, 255), (10, 8, 54, 12))
        buf = BytesIO()
        img.save(buf, 'PNG')
        data = 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode()
        self.create.return_value = result('2')
        reply = self.ask(images=[data])
        self.assertEqual(reply['answer'], '蓝色')
        parts = [p['image_url'] for p in self.content() if p['type'] == 'image_url']
        self.assertEqual(len(parts), 1)
        output = decoded(parts[0]['url'])
        self.assertEqual(parts[0]['detail'], 'high')
        self.assertEqual(output.size, (64 * 6 + 48, 20 * 6 + 48))
        self.assertEqual(output.getpixel((0, 0)), (255, 255, 255, 255))
        self.assertLess(max(output.getpixel((output.width // 2, output.height // 2))[:3]), 32)

    def test_out_of_order_and_repeated_markers(self):
        self.create.return_value = result('B')
        reply = self.ask(images=[RED, BLUE], suggestion_title='先看[图片2]，再看[图片1]，复核[图片2]')
        self.assertEqual(reply['answer'], '蓝色')
        self.assert_images([BLUE, RED])
        parts = self.content()
        preceding = [parts[i - 1]['text'] for i, p in enumerate(parts) if p['type'] == 'image_url']
        self.assertTrue(preceding[0].endswith('[图片2]'))
        self.assertTrue(preceding[1].endswith('[图片1]'))

    @patch.object(Config, 'ENABLE_IMAGE_CACHE', True)
    def test_image_prompt_and_cache(self):
        self.create.side_effect = [result('1'), result('2')]
        self.assertEqual(self.ask(images=[RED])['answer'], '红色')
        parts = self.content()
        self.assertIsInstance(parts, list)
        prompt = ''.join(p['text'] for p in parts if p['type'] == 'text')
        self.assertIn('图中是什么颜色？', prompt)
        self.assertNotIn('example.invalid', prompt)
        self.assert_images([RED])
        self.assertEqual(self.ask(images=[BLUE])['answer'], '蓝色')
        self.assertEqual(self.create.call_count, 2)
        self.assertEqual(self.ask(images=[RED])['answer'], '红色')
        self.assertEqual(self.create.call_count, 2)
        self.assertNotIn('base64', repr(service.cache.cache))
        self.assertFalse(service.qa_records)

    @patch.object(Config, 'ENABLE_IMAGE_CACHE', True)
    def test_original_image_answers_are_never_cached(self):
        self.create.return_value = result('B')
        for raw in ('https://example.invalid/choice.png', BLUE):
            with self.subTest(scheme=raw.split(':')[0]):
                self.create.reset_mock()
                for _ in range(2):
                    reply = self.ask(images=[RED, BLUE], options='其他\n' + raw,
                                     suggestion_options='其他\n[图片2]')
                    self.assertEqual(reply['answer'], raw)
                    self.assertFalse(service.cache.cache)
                self.assertEqual(self.create.call_count, 2)

    def test_image_options_in_order(self):
        options = ['https://example.invalid/a.png', 'https://example.invalid/b.png']
        self.create.return_value = result('[图片2]')
        reply = self.ask(title='哪张图是蓝色？', suggestion_title='哪张图是蓝色？',
                         options='\n'.join(options), suggestion_options='[图片1]\n[图片2]',
                         images=json.dumps([RED, BLUE]))
        self.assertEqual(reply['answer'], options[1])
        self.assert_images([RED, BLUE])

    def test_browser_stringified_images(self):
        # OCS 模板插值可能按 JavaScript Array.toString() 将 data URL 用逗号拼接。
        for images in ([RED], [RED, BLUE]):
            with self.subTest(count=len(images)):
                self.create.return_value = result('1')
                reply = self.ask(images=','.join(images))
                self.assertEqual(reply['answer'], '红色')
                self.assert_images(images)

    def test_nine_images_and_multiline_choices(self):
        # 一张题图，每个选项两张图，字母和说明独占一行。
        images = [RED, BLUE] * 4 + [RED]
        raw, labels = [], []
        for number, letter in enumerate('ABCD'):
            first = number * 2 + 2
            raw.extend([letter, f'https://example.invalid/{first}.png', '与',
                        f'https://example.invalid/{first+1}.png'])
            labels.extend([letter, f'[图片{first}]', '与', f'[图片{first+1}]'])
        for kind, model, expected in [('single', '2', 'B'), ('multiple', 'A#D', 'A#D')]:
            with self.subTest(kind=kind):
                self.create.return_value = result(model)
                reply = self.ask(type=kind, options='\n'.join(raw),
                                 suggestion_options='\n'.join(labels), images=','.join(images))
                self.assertEqual(reply['answer'], expected)
                parts = self.content()
                self.assert_images(images)
                stream = ''.join(p['text'] if p['type'] == 'text' else '◉' for p in parts)
                self.assertNotIn('example.invalid', stream)
                chunks = stream.split('◉')
                self.assertEqual(len(chunks), 10)
                for i, letter in enumerate('ABCD'):
                    self.assertIn(letter, chunks[1 + 2*i])
                    self.assertIn('与', chunks[2 + 2*i])

    def test_malformed_joined_images_are_rejected_whole(self):
        for value in (RED + ',', RED + ',,' + BLUE, RED + ',https://example.invalid/q.png',
                      RED + ',data:image/png;base64,!!!', ','.join([RED] * 17)):
            with self.subTest(length=len(value)):
                self.assertEqual(self.ask(images=value)['code'], 0)
        self.create.assert_not_called()

    def test_invalid_images_do_not_call_model(self):
        for image in ('https://example.invalid/q.png', 'data:image/png;base64,!!!',
                      'data:text/plain;base64,SGVsbG8='):
            with self.subTest(image=image):
                self.assertEqual(self.ask(images=[image])['code'], 0)
        self.create.assert_not_called()

    def test_image_aliases_and_default_no_cache(self):
        self.create.return_value = result('A')
        for field in ('image', 'img', 'image_url', 'image_base64'):
            value = RED.split(',', 1)[1] if field == 'image_base64' else RED
            with self.subTest(field=field):
                self.assertEqual(self.ask(**{field: value})['answer'], '红色')
                self.assert_images([RED])
        self.assertEqual(self.create.call_count, 4)
        self.assertFalse(service.cache.cache)

    def test_reject_invalid_choice_mapping(self):
        for answer in ('Z', '3', 'A#B', '0'):
            with self.subTest(answer=answer):
                self.create.return_value = result(answer)
                self.assertEqual(self.ask(images=[RED])['code'], 0)

    def test_compatible_provider_and_parameter_override(self):
        with patch.object(Config, 'OPENAI_API_BASE', 'https://example.invalid/v1'):
            for mode, expected in [('auto', 'max_tokens'),
                                   ('max_completion_tokens', 'max_completion_tokens')]:
                with self.subTest(mode=mode), patch.object(Config, 'TOKEN_PARAMETER', mode):
                    self.create.return_value = result('A')
                    self.assertEqual(self.ask(images=[RED])['code'], 1)
                    kwargs = self.create.call_args.kwargs
                    self.assertEqual(kwargs[expected], 4096)
                    self.assertFalse('max_tokens' in kwargs and 'max_completion_tokens' in kwargs)

    def test_retry_budget(self):
        self.create.side_effect = [result('A', 'length'), result('B')]
        self.assertEqual(self.ask(images=[RED])['answer'], '蓝色')
        calls = [call.kwargs for call in self.create.call_args_list]
        self.assertEqual([c['max_completion_tokens'] for c in calls], [4096, 8192])
        for call in calls:
            self.assertNotIn('max_tokens', call)
            self.assertEqual(call['model'], 'arbitrary-vision-model')

    def test_empty_retry_is_bounded_and_not_cached(self):
        self.create.return_value = result('  ')
        self.assertEqual(self.ask(images=[RED])['code'], 0)
        self.assertEqual(self.create.call_count, 2)
        self.create.return_value = result('A')
        self.assertEqual(self.ask(images=[RED])['answer'], '红色')
        self.assertEqual(self.create.call_count, 3)

    def test_no_retry_on_filtered_or_disabled(self):
        for response in (result(None, 'content_filter'), result(None, refusal='blocked')):
            self.create.return_value = response
            self.assertEqual(self.ask(images=[RED])['code'], 0)
            self.create.assert_called_once()
            self.create.reset_mock()
        with patch.object(Config, 'RETRY_MAX_TOKENS', 0):
            self.create.return_value = result(None, 'length')
            self.assertEqual(self.ask(images=[BLUE])['code'], 0)
            self.create.assert_called_once()

    def test_image_fingerprint(self):
        from image_questions import image_cache_key
        fields = dict(title='题图', options='甲', question_type='single',
                      images=[RED, BLUE], original_options='甲', model='vision')
        key = image_cache_key(**fields)
        self.assertEqual(key, image_cache_key(**fields))
        for name, value in [('title', '另题'), ('options', '乙'), ('model', 'other'),
                            ('question_type', 'multiple'), ('original_options', '丙'),
                            ('images', [BLUE, RED]), ('images', [BLUE])]:
            with self.subTest(field=name):
                self.assertNotEqual(key, image_cache_key(**{**fields, name: value}))

    def test_legacy_get_and_plain_post(self):
        for method in ('get', 'post'):
            with self.subTest(method=method):
                query = {'title': '苹果成熟后通常是什么颜色？' + method,
                         'type': 'single', 'options': '红色\n蓝色'}
                if method == 'get':
                    response = self.http.get('/api/search', query_string=query)
                else:
                    response = self.http.post('/api/search', json={**query, 'images': []})
                self.assertEqual(response.get_json(), {
                    'code': 1, 'question': query['title'], 'answer': '红色'})
                self.assertIsInstance(self.content(), str)
                self.assertEqual(self.create.call_args.kwargs['max_tokens'], 500)
                self.assertNotIn('max_completion_tokens', self.create.call_args.kwargs)


if __name__ == '__main__':
    unittest.main()
