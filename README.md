# SortedLate

The static voucher website is published at `https://sortedlate.com`. Its existing £0.99 PayPal hosted voucher link and Gemini message generator are separate from Special Gems and remain unchanged. The existing Cloud Run app serves the Special Gems page and API at `https://sortedlate-git-325552691252.europe-west1.run.app`.

## Special Gems

The photo-based card flow accepts 1–4 reference photos, subject labels, one of four Christmas themes or a custom art direction, and editable greeting text. It stores the original photos and generated compositions as private Cloud Storage objects, sends the actual normalized photos with each multimodal image request, and returns two compositions with a server-rendered preview watermark. Firestore persists sessions, generation quotas, PayPal orders and payment status. Editing the greeting reuses the generated image. PayPal order creation and capture use the server-side API; only a verified GBP capture enables a 15-minute, payment-gated download link served by Flask.

The image model defaults to `gemini-3-pro-image-preview` to prioritize quality; `GEMINI_IMAGE_MODEL=gemini-3.1-flash-image` selects the current Flash implementation for controlled comparison. Both generation calls log the model and returned usage metadata. Set `GEMINI_IMAGE_ESTIMATED_COST_GBP` to the measured per-image cost so order logs can estimate generation cost. No paid model comparison or production-quality evaluation has been performed in this change.

Pricing starts at £4.99. Optional surcharge amounts are configured in pence and currently default to zero pending approval:

| Environment variable | Charge basis |
| --- | --- |
| Fixed base price | Two previews and one finished artwork (`499` pence) |
| `GEMS_PRICE_EXTRA_PERSON_PENCE` | Each person beyond two |
| `GEMS_PRICE_EXTRA_PHOTO_PENCE` | Each reference beyond one |
| `GEMS_PRICE_PETS_PENCE` | Each pet subject |
| `GEMS_PRICE_DETAILED_SCENE_PENCE` | Detailed art direction |
| `GEMS_PRICE_BESPOKE_SCENE_PENCE` | Bespoke art direction |

The final itemized server quote is locked to the order and shown before PayPal approval. A Firestore-backed, per-browser daily generation limit defaults to three attempts and can be changed with `GEMS_DAILY_GENERATION_LIMIT_PER_CUSTOMER`; clearing the browser cookie creates a new quota identity.

## Storage prerequisites

Before launch, provision/configure these resources in project `gen-lang-client-0637156537` (no resources or IAM were changed by this code update):

- Special Gems explicitly uses the existing Firestore database `sorted-late` in location `eur3`. Configure TTL on `expires_at` for `special_gems_sessions` and `special_gems_customers`; order/payment documents are retained for audit.
- The application defaults `SPECIAL_GEMS_BUCKET` to `gen-lang-client-0637156537-card-assets`; set the same value explicitly on the existing Cloud Run service. The bucket must remain private with uniform bucket-level access and public access prevention enforced. Add a lifecycle rule to delete objects under `special-gems/` after 2 days.
- The existing Cloud Run service account needs Firestore read/write, Cloud Storage bucket metadata read plus object read/write, and existing Vertex AI access. Verify permissions; do not grant or change IAM without authorization.

## Launch checklist

1. Approve the surcharge values, run a real-world Pro-versus-Flash quality/cost-per-usable-result comparison, and set `GEMINI_IMAGE_MODEL` and the measured per-image `GEMINI_IMAGE_ESTIMATED_COST_GBP`. Additional post-preview revision purchases are not implemented; the product includes two initial compositions and one selected finished image.
2. Configure the existing Cloud Run service with `SPECIAL_GEMS_ENABLED=1`, `SPECIAL_GEMS_PUBLIC_URL=https://sortedlate-git-325552691252.europe-west1.run.app`, `GOOGLE_CLOUD_PROJECT=gen-lang-client-0637156537`, `GOOGLE_CLOUD_LOCATION=global`, `SPECIAL_GEMS_BUCKET=gen-lang-client-0637156537-card-assets`, and approved `GEMS_PRICE_*_PENCE` values (currently zero by default). Configure sandbox PayPal credentials as Secret Manager environment variables. Preserve the existing £0.99 voucher settings.
3. Configure `PAYPAL_CLIENT_ID`, `PAYPAL_CLIENT_SECRET`, and `PAYPAL_ENVIRONMENT=sandbox`. Complete sandbox generation, purchase, cancellation, wrong-amount, duplicate-capture, expiry, and download checks. After approval, configure live credentials and `PAYPAL_ENVIRONMENT=live`.
4. Deploy through the existing application release process only when authorized. Verify the Special Gems link from `sortedlate.com`, the 15-minute download expiration, and a full purchase/delivery. Do not deploy, change IAM, or alter production traffic as part of this change.

## Staged Cloud Run deployment

From the repository root, the following stages the existing service's new revision without sending it production traffic. `--update-env-vars` preserves unrelated existing settings, including the voucher integration; omitting `--service-account` retains the service's configured identity. Ensure the service's `PAYPAL_CLIENT_ID` and `PAYPAL_CLIENT_SECRET` references resolve to sandbox credentials before testing this revision.

This source-based command uses Cloud Build and Artifact Registry. Confirm the existing source-deploy build path and image repository are available before running it; do not allow it to provision a new repository if the rollout must be limited to already-provisioned infrastructure.

```sh
gcloud run deploy sortedlate-git \
  --source . \
  --project gen-lang-client-0637156537 \
  --region europe-west1 \
  --timeout 900 \
  --no-traffic \
  --update-env-vars SPECIAL_GEMS_ENABLED=1,GOOGLE_CLOUD_PROJECT=gen-lang-client-0637156537,GOOGLE_CLOUD_LOCATION=global,SPECIAL_GEMS_BUCKET=gen-lang-client-0637156537-card-assets,SPECIAL_GEMS_PUBLIC_URL=https://sortedlate-git-325552691252.europe-west1.run.app,GEMINI_IMAGE_MODEL=gemini-3-pro-image-preview,PAYPAL_ENVIRONMENT=sandbox
```

After staging, validate the revision's URL and sandbox workflow. Do not promote this sandbox-configured revision to production. After the live PayPal Secret Manager references are configured, create a production-configured revision (using `PAYPAL_ENVIRONMENT=live`), validate it, and wait for explicit authorization before promoting traffic:

```sh
gcloud run services update-traffic sortedlate-git \
  --to-latest \
  --project gen-lang-client-0637156537 \
  --region europe-west1
```

Run mocked tests with `python -m unittest discover -s tests`. No deployment, IAM changes, live PayPal calls, or paid image-model calls were made.
