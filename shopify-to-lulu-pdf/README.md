Carla - personalized colouring book automation demo (Shopify -> print-ready PDFs -> Lulu Print API sandbox)

Files
- pipeline.py            Shopify orders/paid webhook -> validation -> duplicate guard (SQLite ledger) -> interior.pdf + cover.pdf -> preflight -> Lulu print-job payload -> dry-run/sandbox submit; structured error alerts; Lulu status -> Shopify fulfillment stub
- test_pipeline.py       9 automated tests (python -m unittest -v test_pipeline)
- samples/               sample Shopify orders/paid payloads (Option A, Option B, missing name) and a Lulu SHIPPED status webhook
- interior.pdf           32 pages, 8.75 x 11.25 in (8.5 x 11 trim + 0.125 in bleed), TrimBox set, personalized for "Mia"
- cover.pdf              single wraparound spread: back + spine + front, 17.3821 x 11.25 in (spine 0.1321 in for 32 pages)
- lulu_print_job_request.json   Lulu POST /print-jobs/ payload for the sample order (external_id = Shopify order id)
- cover-preview.png, interior-page1-preview.png   150 DPI renders
- preview_pages/         all 32 interior pages rendered
- output/                ledger (ledger.sqlite), per-order folders, alerts
- output_lulu_failure_demo/   simulated Lulu 503 failure and its alert

Run
  python3 -m venv .venv && .venv/bin/pip install reportlab
  .venv/bin/python pipeline.py samples/shopify_orders_paid_option_a.json --webhook-id demo-1 --out output
  .venv/bin/python pipeline.py samples/shopify_orders_paid_option_a.json --webhook-id demo-1 --out output   # skipped_duplicate
  .venv/bin/python -m unittest -v test_pipeline

Honest limits of this proof of concept
- Lulu submission runs in dry-run mode: the payload is built and checked against Lulu's published API schema, but nothing was sent to api.sandbox.lulu.com (no Lulu sandbox credentials were used). --mode sandbox does a real POST if LULU_CLIENT_KEY / LULU_CLIENT_SECRET are set.
- PDF URLs in the payload point to placeholder https://files.example.test/... ; production stores the PDFs in private storage behind expiring signed URLs that Lulu can download.
- The avatar on the pages is a placeholder line drawing. In production, Option A places the customer's Customily avatar export in those slots.
- Option B (customer photo -> AI line art) is not implemented: the demo reads the photo reference and rejects Option B orders that have no photo, but does not convert photos.
- Spine width uses Lulu's published paperback formula (pages / 444 + 0.06 in); production confirms it with POST /cover-dimensions/.
- Shopify fulfillment write-back is a stub that builds the fulfillment payload; it does not call Shopify.
- Artwork is simple vector line art drawn for the demo, not Carla's illustrations.
