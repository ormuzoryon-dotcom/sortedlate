import io
import os
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from app import app
import special_gems


def image_bytes(color="red"):
    source = io.BytesIO()
    Image.new("RGB", (24, 24), color).save(source, "PNG")
    return source.getvalue()


def normalized_image_bytes(raw):
    image = Image.open(io.BytesIO(raw)).convert("RGB")
    image.thumbnail((1536, 1536))
    output = io.BytesIO()
    image.save(output, "JPEG", quality=88)
    return output.getvalue()


def model_result(color):
    part = SimpleNamespace(inline_data=SimpleNamespace(data=image_bytes(color)))
    return SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])


class FakeSnapshot:
    def __init__(self, data):
        self._data = deepcopy(data) if data is not None else None
        self.exists = data is not None

    def to_dict(self):
        return deepcopy(self._data)


class FakeTransaction:
    def __init__(self):
        self.writes = []

    def set(self, reference, data, merge=False):
        self.writes.append(("set", reference, deepcopy(data), merge))

    def update(self, reference, data):
        self.writes.append(("update", reference, deepcopy(data), True))

    def commit(self):
        for method, reference, data, merge in self.writes:
            if method == "set":
                reference.set(data, merge=merge)
            else:
                reference.update(data)

    def rollback(self):
        self.writes.clear()


class FakeDocument:
    def __init__(self, collection, name):
        self.collection = collection
        self.name = name

    def get(self, transaction=None):
        return FakeSnapshot(self.collection.documents.get(self.name))

    def set(self, data, merge=False):
        if merge and self.name in self.collection.documents:
            self.collection.documents[self.name].update(deepcopy(data))
        else:
            self.collection.documents[self.name] = deepcopy(data)

    def update(self, data):
        if self.name not in self.collection.documents:
            raise KeyError(self.name)
        self.collection.documents[self.name].update(deepcopy(data))


class FakeCollection:
    def __init__(self):
        self.documents = {}

    def document(self, name):
        return FakeDocument(self, name)


class FakeFirestore:
    def __init__(self):
        self.collections = {}

    def collection(self, name):
        return self.collections.setdefault(name, FakeCollection())

    def transaction(self):
        return FakeTransaction()


class FakeBlob:
    def __init__(self, bucket, name):
        self.bucket = bucket
        self.name = name

    def upload_from_string(self, data, content_type=None):
        self.bucket.objects[self.name] = (bytes(data), content_type)

    def download_as_bytes(self):
        return self.bucket.objects[self.name][0]


class FakeBucket:
    def __init__(self):
        self.objects = {}
        self.iam_configuration = SimpleNamespace(
            uniform_bucket_level_access_enabled=True,
            public_access_prevention="enforced",
        )

    def reload(self):
        return None

    def blob(self, name):
        return FakeBlob(self, name)


class CardArtworkTests(unittest.TestCase):
    def setUp(self):
        self.db = FakeFirestore()
        self.bucket = FakeBucket()
        self.client = app.test_client()
        self.environment = patch.dict(
            os.environ,
            {
                "SPECIAL_GEMS_ENABLED": "1",
                "GOOGLE_CLOUD_PROJECT": "test-project",
                "SPECIAL_GEMS_BUCKET": "private-artwork",
                "GEMINI_IMAGE_MODEL": "gemini-3-pro-image-preview",
            },
        )
        self.environment.start()
        self.addCleanup(self.environment.stop)
        self.firestore_patch = patch("special_gems.firestore_client", return_value=self.db)
        self.bucket_patch = patch("special_gems.private_bucket", return_value=self.bucket)
        self.firestore_patch.start()
        self.bucket_patch.start()
        self.addCleanup(self.firestore_patch.stop)
        self.addCleanup(self.bucket_patch.stop)

    def make_previews(self, photos=None, theme="victorian_christmas", instruction=""):
        photos = photos or [("family.png", image_bytes(), "Mum and the family dog")]
        data = {
            "theme": theme,
            "people_count": "1",
            "pet_count": "1",
            "complexity": "standard",
            "instruction": instruction,
        }
        data["photos"] = [
            (io.BytesIO(raw), filename) for filename, raw, _label in photos
        ]
        data["labels"] = [label for _filename, _raw, label in photos]
        return self.client.post(
            "/api/gems/previews",
            data=data,
            content_type="multipart/form-data",
        )

    def test_uses_photo_references_for_two_compositions_and_updates_text_without_regeneration(self):
        calls = []

        def generate_content(**kwargs):
            calls.append(kwargs)
            return model_result("red" if len(calls) == 1 else "blue")

        client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        with patch("special_gems.genai.Client", return_value=client), patch.dict(
            os.environ, {"GEMINI_IMAGE_ESTIMATED_COST_GBP": "0.07"}
        ):
            response = self.make_previews()

            self.assertEqual(response.status_code, 200)
            result = response.get_json()
            self.assertEqual(result["model"], "gemini-3-pro-image-preview")
            self.assertEqual(result["price"]["total_pence"], 499)
            self.assertEqual(result["estimated_cost_gbp"], "0.14")
            self.assertEqual(len(self.bucket.objects), 3)
            session_record = self.db.collection("special_gems_sessions").documents[result["session_id"]]
            self.assertEqual(session_record["status"], "previews")
            self.assertEqual(len(session_record["original_objects"]), 1)
            self.assertEqual(len(session_record["generated_objects"]), 2)
            self.assertEqual(
                self.bucket.objects[session_record["original_objects"][0]][0],
                image_bytes(),
            )
            self.assertEqual(len(calls), 2)
            for call in calls:
                self.assertEqual(call["model"], "gemini-3-pro-image-preview")
                self.assertEqual(len(call["contents"]), 2)
                self.assertIn("preserve", call["contents"][0].lower())
                self.assertTrue(call["contents"][1].inline_data.data)
            session_id = result["session_id"]
            update = self.client.post(
                "/api/gems/update",
                json={
                    "session_id": session_id,
                    "selected_variant": "v2",
                    "headline": "Merry Christmas, Mum",
                    "subtext": "Love, Alex",
                },
            )
            self.assertEqual(update.status_code, 200)
            self.assertEqual(len(calls), 2)
            preview = self.client.get(f"/api/gems/preview/{session_id}/v2")
            self.assertEqual(preview.status_code, 200)
            self.assertNotEqual(preview.data, image_bytes("blue"))
            unpaid_download = self.client.get(f"/api/gems/download/{session_id}/not-a-token")
            self.assertEqual(unpaid_download.status_code, 404)
            restored = app.test_client().get(f"/api/gems/session/{session_id}")
            self.assertEqual(restored.status_code, 200)
            self.assertEqual(restored.get_json()["selected_variant"], "v2")

    def test_paypal_server_verification_releases_only_selected_clean_artwork(self):
        calls = []
        client = SimpleNamespace(
            models=SimpleNamespace(
                generate_content=lambda **kwargs: (
                    calls.append(kwargs) or model_result("green" if len(calls) == 1 else "blue")
                )
            )
        )
        with patch("special_gems.genai.Client", return_value=client):
            response = self.make_previews()
        session_id = response.get_json()["session_id"]
        self.client.post(
            "/api/gems/update",
            json={
                "session_id": session_id,
                "selected_variant": "v2",
                "headline": "A Christmas greeting",
                "subtext": "Love, Sam",
            },
        )
        with patch(
            "special_gems.paypal_api",
            return_value={
                "id": "ORDER-123",
                "links": [{"rel": "approve", "href": "https://paypal.test/approve"}],
            },
        ) as paypal:
            order_response = self.client.post("/api/gems/paypal/create-order", json={"session_id": session_id})
        self.assertEqual(order_response.status_code, 200)
        amount = paypal.call_args.args[1]["purchase_units"][0]["amount"]
        self.assertEqual(amount, {"currency_code": "GBP", "value": "4.99"})

        before_payment = self.client.get(f"/api/gems/download/{session_id}/missing")
        self.assertEqual(before_payment.status_code, 404)
        capture = {
            "id": "ORDER-123",
            "status": "COMPLETED",
            "purchase_units": [{
                "custom_id": session_id,
                "payments": {"captures": [{
                    "id": "CAPTURE-123",
                    "status": "COMPLETED",
                    "amount": {"currency_code": "GBP", "value": "4.99"},
                }]},
            }],
        }
        with patch("special_gems.paypal_api", return_value=capture):
            response = self.client.post(
                "/api/gems/paypal/capture",
                json={"session_id": session_id, "order_id": "ORDER-123"},
            )
        self.assertEqual(response.status_code, 200)
        download_url = response.get_json()["download_url"]
        clean_download = self.client.get(download_url)
        self.assertEqual(clean_download.status_code, 200)
        self.assertEqual(clean_download.mimetype, "image/jpeg")
        self.assertEqual(clean_download.headers["Content-Disposition"].split(";")[0], "attachment")
        selected_pixel = Image.open(io.BytesIO(clean_download.data)).getpixel((0, 0))
        self.assertGreater(selected_pixel[2], selected_pixel[0] + 100)
        self.assertEqual(len(calls), 2)
        session_record = self.db.collection("special_gems_sessions").documents[session_id]
        session_record["download_expires_at"] = datetime.now(timezone.utc) - timedelta(seconds=1)
        expired_download = self.client.get(download_url)
        self.assertEqual(expired_download.status_code, 404)
        refreshed = self.client.get(f"/api/gems/session/{session_id}")
        refreshed_url = refreshed.get_json()["download_url"]
        self.assertEqual(self.client.get(refreshed_url).status_code, 200)
        duplicate_capture = self.client.post(
            "/api/gems/paypal/capture",
            json={"session_id": session_id, "order_id": "ORDER-123"},
        )
        self.assertEqual(duplicate_capture.status_code, 200)
        self.assertEqual(duplicate_capture.get_json()["download_url"], refreshed_url)
        stored_order = self.db.collection("special_gems_orders").documents["ORDER-123"]
        self.assertEqual(stored_order["status"], "paid")
        self.assertEqual(stored_order["payment_status"], "paid")
        self.assertEqual(stored_order["estimated_cost_gbp"], None)

    def test_rejects_wrong_payment_amount_and_unapproved_surcharge_configuration_is_zero(self):
        self.assertEqual(
            special_gems.price_quote(8, 4, 3, "bespoke")["total_pence"],
            499,
        )
        with patch("special_gems.genai.Client", return_value=SimpleNamespace(
            models=SimpleNamespace(generate_content=lambda **kwargs: model_result("green"))
        )):
            response = self.make_previews()
        session_id = response.get_json()["session_id"]
        with patch("special_gems.paypal_api", return_value={
            "id": "ORDER-WRONG",
            "links": [{"rel": "approve", "href": "https://paypal.test/approve"}],
        }):
            self.client.post("/api/gems/paypal/create-order", json={"session_id": session_id})
        wrong_amount = {
            "id": "ORDER-WRONG",
            "status": "COMPLETED",
            "purchase_units": [{
                "custom_id": session_id,
                "payments": {"captures": [{
                    "status": "COMPLETED",
                    "amount": {"currency_code": "GBP", "value": "0.99"},
                }]},
            }],
        }
        with patch("special_gems.paypal_api", return_value=wrong_amount):
            response = self.client.post(
                "/api/gems/paypal/capture",
                json={"session_id": session_id, "order_id": "ORDER-WRONG"},
            )
        self.assertEqual(response.status_code, 402)

    def test_preserves_existing_voucher_generation_and_input_validation(self):
        source = io.BytesIO(image_bytes())
        part = SimpleNamespace(inline_data=SimpleNamespace(data=source.getvalue()))
        result = SimpleNamespace(candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]))])
        client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **kwargs: result))
        payload = {
            "recipient": "Alex",
            "sender": "Sam",
            "gift": "A book",
            "message": "A little Christmas surprise is on its way.",
        }
        with patch("special_gems.genai.Client", return_value=client):
            response = self.client.post(
                "/api/card-artwork",
                json=payload,
                headers={"Origin": "https://sortedlate.com"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/jpeg")
        self.assertEqual(response.headers["Access-Control-Allow-Origin"], "https://sortedlate.com")
        with patch("special_gems.genai.Client") as gemini:
            response = self.client.post("/api/card-artwork", json={"recipient": "Alex"})
        self.assertEqual(response.status_code, 400)
        gemini.assert_not_called()

    def test_limits_public_generation_attempts(self):
        with patch.dict(os.environ, {"GEMS_DAILY_GENERATION_LIMIT_PER_CUSTOMER": "0"}):
            with patch("special_gems.genai.Client") as gemini:
                response = self.make_previews()
        self.assertEqual(response.status_code, 429)
        gemini.assert_not_called()

    def test_four_uploaded_photos_are_sent_to_both_pro_composition_requests(self):
        photos = [
            (f"photo-{index}.png", image_bytes(color), f"Subject {index}")
            for index, color in enumerate(("red", "blue", "green", "yellow"), start=1)
        ]
        calls = []

        def generate_content(**kwargs):
            calls.append(kwargs)
            return model_result("red" if len(calls) == 1 else "blue")

        model = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
        with patch("special_gems.genai.Client", return_value=model):
            response = self.make_previews(
                photos=photos,
                theme="custom",
                instruction="A candlelit winter garden with a storybook moon.",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["model"], "gemini-3-pro-image-preview")
        self.assertEqual(len(calls), 2)
        expected_references = [normalized_image_bytes(raw) for _name, raw, _label in photos]
        for call in calls:
            self.assertEqual(call["model"], "gemini-3-pro-image-preview")
            self.assertEqual(len(call["contents"]), 5)
            self.assertIn("A candlelit winter garden with a storybook moon.", call["contents"][0])
            self.assertEqual(
                [part.inline_data.data for part in call["contents"][1:]],
                expected_references,
            )
        self.assertNotEqual(calls[0]["contents"][0], calls[1]["contents"][0])

    def test_rejects_more_than_four_uploaded_photos_before_model_call(self):
        photos = [
            (f"photo-{index}.png", image_bytes(), f"Subject {index}")
            for index in range(5)
        ]
        with patch("special_gems.genai.Client") as gemini:
            response = self.make_previews(photos=photos)
        self.assertEqual(response.status_code, 400)
        gemini.assert_not_called()

    def test_upload_interface_has_progressive_customer_copy_and_four_slots(self):
        page = Path(__file__).resolve().parents[1].joinpath("special-gems.html").read_text()
        for copy in (
            "Upload your photo",
            "Add your beloved one",
            "More? Everyone dear to you, even your dog!",
        ):
            self.assertIn(copy, page)
        for index in range(1, 5):
            self.assertIn(f'id="photo-{index}"', page)

    def test_itemizes_configured_surcharges_before_checkout(self):
        with patch.dict(os.environ, {
            "GEMS_PRICE_EXTRA_PERSON_PENCE": "125",
            "GEMS_PRICE_EXTRA_PHOTO_PENCE": "75",
            "GEMS_PRICE_PETS_PENCE": "50",
            "GEMS_PRICE_DETAILED_SCENE_PENCE": "100",
        }):
            response = self.client.post(
                "/api/gems/quote",
                json={
                    "people_count": 4,
                    "photo_count": 3,
                    "pet_count": 2,
                    "complexity": "detailed",
                },
            )
        quote = response.get_json()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(quote["total_pence"], 499 + 2 * 125 + 2 * 75 + 2 * 50 + 100)
        self.assertEqual(len(quote["line_items"]), 5)

    def test_special_gems_page_sets_limited_lifetime_customer_cookie(self):
        response = self.client.get("/special-gems")
        self.assertEqual(response.status_code, 200)
        cookie = response.headers["Set-Cookie"].lower()
        response.close()
        self.assertIn("httponly", cookie)
        self.assertIn("secure", cookie)
        self.assertIn("samesite=lax", cookie)
        self.assertIn("max-age=86400", cookie)

    def test_firestore_client_selects_existing_named_database(self):
        self.firestore_patch.stop()
        with patch("special_gems.firestore.Client", return_value=self.db) as client:
            self.assertIs(special_gems.firestore_client(), self.db)
        client.assert_called_once_with(project="test-project", database="sorted-late")

    def test_private_bucket_defaults_to_configured_project_bucket(self):
        self.bucket_patch.stop()
        special_gems.private_bucket.cache_clear()
        storage_client = SimpleNamespace(bucket=Mock(return_value=self.bucket))
        with patch.dict(os.environ, {"GOOGLE_CLOUD_PROJECT": "test-project"}, clear=True):
            with patch("special_gems.storage.Client", return_value=storage_client) as client:
                self.assertIs(special_gems.private_bucket(), self.bucket)
        client.assert_called_once_with(project="test-project")
        storage_client.bucket.assert_called_once_with("gen-lang-client-0637156537-card-assets")

    def test_refuses_bucket_without_private_access_controls(self):
        self.bucket_patch.stop()
        special_gems.private_bucket.cache_clear()
        for setting, value in (
            ("public_access_prevention", "inherited"),
            ("uniform_bucket_level_access_enabled", False),
        ):
            with self.subTest(setting=setting):
                unsafe_bucket = FakeBucket()
                setattr(unsafe_bucket.iam_configuration, setting, value)
                storage_client = SimpleNamespace(bucket=lambda name: unsafe_bucket)
                with patch("special_gems.storage.Client", return_value=storage_client):
                    with self.assertRaisesRegex(RuntimeError, "uniform access and public access prevention"):
                        special_gems.private_bucket()


if __name__ == "__main__":
    unittest.main()
