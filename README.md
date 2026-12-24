# sortedlate
Seasonal opportunistic sales

The static site is published at `https://sortedlate.com`; Gemini API requests are sent to the Cloud Run service at `https://sortedlate-git-325552691252.europe-west1.run.app`.

Deploy the Flask app in this repository to Cloud Run when its code changes. Set `GOOGLE_CLOUD_PROJECT` to the Vertex AI project and grant the service account the Vertex AI User role. `GOOGLE_CLOUD_LOCATION` defaults to `global`. Set `SPECIAL_GEMS_ENABLED=1` only if the Special Gems prototype should be available.
