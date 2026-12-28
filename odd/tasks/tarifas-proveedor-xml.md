# Supplier pricelist from incoming DTE XML

**Objective:** every incoming supplier XML fills `product.supplierinfo` with a matched product, so the
received document lines carry `product_id` before acceptance.
**Why:** acceptance matches by exact code/name only, so lines arrive without product.
**Scope:** `addons/l10n_cl_fe` only. Out: sales, UoM conversion, push, VPS deploy.
**Route:** delegated direct (one writer; 2+ non-trivial files). Branch: `feat/dte-supplier-pricelist`.
**Plan:** approved 2026-12-28 (match order: learned rate, barcode/code, name similarity, AI for doubts).

## Tasks
- [x] T1 Product matcher (`models/dte_product_matcher.py`) with tests.
- [x] T2 XML arrival: create supplier, match lines, upsert supplierinfo.
- [x] T3 Partner tab, supplierinfo match fields, manual learning.
- [x] T4 Acceptance uses the matcher; fix multiple/empty supplierinfo errors.
- [x] T5 "Match products" action on received documents; version 0.40.16.

## Acceptance checks
- `--test-tags=/l10n_cl_fe:TestDteSupplierMatch` on local `clicksale`, plus `TestUploadXmlPreDocument`
  and `TestAcceptReplace`; row counts unchanged before/after.
- Browser check on document 3744 (parent session, after the debugger is restarted).

## Evidence
- T1: RED `KeyError: dte.product.matcher` (0 failed, 1 error); GREEN `TestDteSupplierMatch` 0 failed, 0 errors of 15;
  row counts and max ids unchanged.
- T2: RED 7 failed, 1 error of 23; GREEN 0 failed, 0 errors of 23; row counts unchanged.
  Credit/debit notes (56, 61) create the supplier but never touch rates.
- T3: RED 5 failed of 29; GREEN 0 failed, 0 errors of 29; row counts unchanged.
- T4: RED 3 failed, 1 error of 35; GREEN `TestDteSupplierMatch`, `TestUploadXmlPreDocumentNewProduct` and
  `TestAcceptReplace` 0 failed, 0 errors of 74; row counts unchanged. `_buscar_producto` keeps its signature
  (`simple_api_rcv` and `account_vendor_bill_fetchmail` override it).
- T5: RED 3 errors of 38; final run of `TestDteSupplierMatch`, `TestUploadXmlPreDocumentNewProduct`,
  `TestDoCreatePreXmlFormatting` and `TestAcceptReplace`: 0 failed, 0 errors of 78; row counts and max ids unchanged.
- Pending: browser check on document 3744 after restarting the debugger (schema already upgraded on `clicksale`).

## Review fixes (7 findings)
1. Names differing in size, model, measure or dimension order are never accepted by similarity.
2. A supplier code identifies an article only with a compatible name.
3. A line correction touches only the exact plain company rate; clearing a line keeps the rates.
4. Prices update only on the plain company rate, same currency, from documents not older (`dte_price_date`).
5. One supplier lookup for staging and acceptance; other companies' contacts are shared or not used.
6. No AI on acceptance or replacement; "Calzar productos" uses it on at most 10 documents / 60 s.
7. The partner tab is read-only except for purchase managers and system administrators.

Final: `TestDteSupplierMatch`, `TestUploadXmlPreDocumentNewProduct`, `TestDoCreatePreXmlFormatting` and
`TestAcceptReplace`: 0 failed, 0 errors of 95; row counts and max ids unchanged.


## Browser test fix (document 3744)

Bare "GL"/fractions of a gallon, split words and 5+ digit codes in parentheses blocked the match (commit aee3214).
`TestDteSupplierMatch` and related classes: 0 failed, 0 errors of 97. Document 3744 now matches product 11450.

## AI configuration under Accounting (0.40.17)

User request: provider, model and API key under Contabilidad > Configuracion. Own models `dte.ai.config` and
`dte.ai.model`; the matcher no longer reads the asistente_sac_rag settings. 0 failed, 0 errors of 105.

## Packs are not matched automatically

A line with a count of units (6X4L, 24 UN, PACK 12) is only matched by name, code or AI to a product stating the
same count. Learned rates and barcodes are not affected. 0 failed, 0 errors of 108.
