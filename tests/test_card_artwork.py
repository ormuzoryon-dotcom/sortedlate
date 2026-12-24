import io
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from app import app


class CardArtworkTests(unittest.TestCase):
    def test_generates_artwork_using_card_context(self):
        source = io.BytesIO()
        Image.new('RGB', (12, 12), 'red').save(source, 'PNG')
        part = SimpleNamespace(inline_data=SimpleNamespace(data=source.getvalue()))
        result = SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])
        calls = []

        def generate_content(**kwargs):
            calls.append(kwargs)
            return result

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        payload = {
            'recipient': 'Alex',
            'sender': 'Sam',
            'gift': 'A book',
            'message': 'A little Christmas surprise is on its way.',
        }

        with patch.dict(os.environ, {'GOOGLE_CLOUD_PROJECT': 'test-project'}):
            with patch('special_gems.genai.Client', return_value=client):
                response = app.test_client().post(
                    '/api/card-artwork',
                    json=payload,
                    headers={'Origin': 'https://sortedlate.com'},
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'image/jpeg')
        self.assertEqual(response.headers['Access-Control-Allow-Origin'], 'https://sortedlate.com')
        self.assertEqual(Image.open(io.BytesIO(response.data)).size, (12, 12))
        for value in payload.values():
            self.assertIn(value, calls[0]['contents'])

    def test_rejects_missing_card_fields_before_calling_gemini(self):
        with patch('special_gems.genai.Client') as client:
            response = app.test_client().post('/api/card-artwork', json={'recipient': 'Alex'})

        self.assertEqual(response.status_code, 400)
        client.assert_not_called()


if __name__ == '__main__':
    unittest.main()
