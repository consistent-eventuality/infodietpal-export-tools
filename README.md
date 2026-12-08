# InfoDietPal export tools

Local scripts that read your own platform data exports. Nothing here uploads an export.

- `inspect_export.py`: prints the structure of an export (Meta JSON, X `.js`) with no content values. Skips sensitive files such as messages, contacts, IPs and devices.
- `instagram_report.py`: private HTML report from an Instagram export.
- `diet_report.py`: classifies Instagram and YouTube items with OpenAI's Decisions API, sending only caption and title text with @handles and links removed. Caches labels in `private/` keyed by hash, never the text.
- `diet_product.py`: the one-page information nutrition label, built from that cache.

Run with `python -I`. Outputs contain your account names. Keep them private. This repo's `.gitignore` is an allow-list so exports, caches and reports can't be committed.
