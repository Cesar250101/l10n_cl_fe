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
