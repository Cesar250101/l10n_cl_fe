# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What This Module Is

`l10n_cl_fe` is an Odoo 16.0 module implementing Chilean Electronic Invoicing (Facturación Electrónica / DTE - Documento Tributario Electrónico). It integrates with Chile's SII (Servicio de Impuestos Internos) for digital submission and validation of tax documents.

Key external dependencies:
- `facturacion_electronica` (PyPI) — core DTE XML generation and digital signature library
- `apicaf.cl` — folio authorization API
- `sre.cl` — company registry lookups
- MEPCO (diariooficial.cl) — diesel/gasoline tax rate sync

## Development Environment

This is a standard Odoo module. Install it via the Odoo Apps interface or with:

```bash
# Restart Odoo with module update
./odoo-bin -u l10n_cl_fe -d <database>

# Install Python requirements
pip install -r requirements.txt
```

### Code Quality (pre-commit)

```bash
# Install hooks
pre-commit install

# Run all checks manually
pre-commit run --all-files

# Run individual tools
black --line-length 120 <file>
flake8 <file>                  # max-line-length: 200, max-complexity: 25
isort <file>
pylint --load-plugins pylint_odoo <file>
```

Line length limits: **120** for black/pylint, **200** for flake8.

There are no automated tests in this repository.

## Architecture Overview

### Core Document Flow

1. **Folios (CAF)** — `models/caf.py` (`dte.caf`): Chilean tax authority pre-authorizes batches of document numbers (folios). The CAF XML file from SII is uploaded here. The module tracks available folios per document type.

2. **Digital Signature** — `models/sii_firma.py` (`sii.firma`): Stores the company's digital certificate (PEM format via `OpenSSL.crypto`). Used to sign all DTE documents. Monitors expiration and sends alerts.

3. **Account Move / Invoice** — `models/account_move.py` (2400+ lines, the central model): Extends Odoo's `account.move` with all DTE-specific fields and logic — XML generation, folio assignment, PDF417 barcode, SII submission, and status tracking.

4. **XML Envelope** — `models/sii_xml_envio.py` (`sii.xml.envio`): Wraps one or more signed DTE documents into a submission envelope sent to SII. Tracks submission state: `draft → NoEnviado → Enviado → EnProceso → Aceptado/Rechazado`.

5. **Queue Processing** — Uses `queue_job` for async SII communication (sending envelopes, polling status).

### Document Types Supported

Invoices (33), Exempt Invoices (34), Credit Notes (61), Debit Notes (56), Receipts/Boletas (39, 41), Dispatch Guides (52), Purchase Invoices (46), Export Invoices (110, 111, 112), Professional Fees (71, partial).

### Key Models

| Model | File | Purpose |
|---|---|---|
| `account.move` | `models/account_move.py` | Core invoicing + DTE integration |
| `dte.caf` | `models/caf.py` | Folio authorization management |
| `sii.firma` | `models/sii_firma.py` | Digital certificate storage |
| `sii.xml.envio` | `models/sii_xml_envio.py` | SII submission envelopes |
| `sii.dte.claim` | `models/sii_dte_claim.py` | Document claim/rejection responses |
| `mail.message.dte` | `models/mail_message_dte.py` | Inbound DTE email processing |
| `account.move.consumo_folios` | `models/consumo_folios.py` | Boleta folio consumption report |
| `account.libro` | `models/libro.py` | Purchase/Sales books (Libros CV) |

### Controllers

- `controllers/main.py` — primary HTTP endpoints
- `controllers/dte.py` — DTE-specific endpoints (inbound XML reception)
- `controllers/boleta.py` — Boleta/receipt endpoints
- `controllers/downloader.py` — document download
- `controllers/firma_alerts.py` — signature expiration alert bus

### Important Wizards

- `wizard/upload_xml.py` — imports incoming DTE XML from suppliers (~50KB, most complex wizard)
- `wizard/masive_send_dte.py` / `masive_dte_process.py` / `masive_dte_accept.py` — bulk DTE operations
- `wizard/apicaf.py` — requests folios from apicaf.cl API
- `wizard/notas.py` — creates credit/debit notes from existing DTE

### Migrations

Migration scripts live in `migrations/` using Odoo's standard `pre-migrate.py` / `post-migrate.py` convention. The module has been migrated from 12.0 through multiple 16.0 versions (current: 0.40.3).

### Folio, secuencia y `name` al publicar una venta

`account.move._post` arma `name = <ir.sequence.name><folio>` (p. ej. `FEXP_Arsante72`) y el índice único `account_move_unique_name (name, journal_id)` rechaza un nombre ya publicado con «Ya existe otro asiento con el mismo nombre». La secuencia (`number_next`) puede quedar atrasada respecto de los folios ya usados, así que antes de armar el `name`, `_post` llama a `_sincronizar_folio_antes_de_publicar()` → `ir.sequence._sincronizar_numero_siguiente()`: toma `max(number_next, último folio usado + 1)` (publicados y anulados de la misma compañía, diario y clase de documento, dentro del rango de los CAF de la secuencia), avanza si el nombre candidato ya existe en el diario y solo escribe `number_next` si cambió; nunca retrocede. Solo actúa en `out_invoice`/`out_refund` en borrador, con `use_documents`, sin `sii_document_number` y fuera de `restore_mode`. Cubre también 110/111/112 de `l10n_cl_dte_exportacion`. No recalcula `dte.caf.folio_actual`. Pruebas: `tests/test_folio_name_duplicado.py` (fixtures en `tests/common_folio.py`).

### Accepting a supplier DTE over an existing bill (RCV)

The Accept buttons and the bulk action open `mail.message.dte.accept.wizard` (`wizard/dte_accept_wizard.py`) through `mail.message.dte.document.action_open_accept_wizard()`. `accept_document()` stays public and unchanged for other callers.

- **Detection** (`_find_existing_bill`): same company, `in_invoice`/`in_refund`, not cancelled, same `document_class_id` and folio (`sii_document_number`), `commercial_partner_id.vat` among the issuer RUT variants (plain and zero padded, as `sii.rcv.purchase.wizard._vat_variants`). Unlike `upload_xml._inv_exist`, it filters by company and state.
- **Outcomes** (`_classify_acceptance`): `create` (no bill, today's path), `link_only` (the bill has a line with `product_id`: link and accept, bill untouched), `replace` (no product lines, no payments), `replace_paid` (no product lines, payments, same total as `MntTotal`), `blocked_totals` (payments, different total), `blocked_multiple` (more than one bill), `skip` (document not in draft). Blocked/skipped documents get the reason on their chatter. Line warnings: bill in an `account.move.book` not in `draft`/`NoEnviado`/`Anulado`, and PO links the XML does not reproduce.
- **Replacement** (`_replace_bill_from_xml`): reuses `upload_xml._get_data` and writes it on the same record without `move_type`, `partner_id`, `journal_id`, `company_id`, `amount_*` and `purchase_to_done`; then `_ajustar_redondeo_total` (the IVA rounding step extracted from `do_create_inv`). It runs in a savepoint and never commits. «Validado» posts the bill. A bill with payments is always posted again and reconciled with the same counterpart lines (`_get_reconciled_amls()`), then `_compute_payment_state()` is called explicitly; a different `payment_state` or `amount_residual` raises and rolls back. Because `_post` renumbers moves, a bill that was posted gets its previous `name` written back. The bill chatter records the previous total, line count, origin (manual/automatic), user and date.
- **Batch order** (`action_confirm`): pass 1 processes `replace`/`replace_paid`/`link_only`, each in its own savepoint; pass 2 processes `create` with `accept_document()` (context `dte_accept_post_choice`; `draft` skips the post in `do_create_inv`). Pass 2 runs last because `do_create_inv` calls `cr.commit()`, which would release the open savepoints.
- **Cron** (`auto_accept_documents` → `_accept_without_dialog`): only `replace` is handled here (left in draft, origin automatic, inside a savepoint); every other outcome goes through `accept_document()`. A failing document gets the error on its chatter and the batch continues.
- **Tests**: `tests/test_accept_replace.py` (`TestAcceptReplace`). They patch `odoo.sql_db.Cursor.commit` for the whole class (the create path commits and `in_test_mode()` is False in `TransactionCase`) and mock the SII calls and `requests`. Run only this tag: `odoo-bin -c odoo.conf -d clicksale -u l10n_cl_fe --test-enable --test-tags=/l10n_cl_fe:TestAcceptReplace --stop-after-init --no-http` (from PowerShell; Git Bash mangles `/l10n_cl_fe`), and compare row counts / max ids of `account_move`, `mail_message_dte_document`, `account_payment` before and after.

## Chilean Tax / SII Concepts

- **DTE**: Documento Tributario Electrónico — any tax document (invoice, receipt, etc.)
- **CAF**: Certificado de Autorización de Folios — SII-issued authorization to use a range of document numbers
- **Folio**: Sequential document number within a CAF range
- **Boleta**: Consumer receipt (does not require buyer RUT)
- **Guía de Despacho**: Shipping/dispatch guide (document type 52)
- **Libro CV**: Monthly purchase/sales register submitted to SII
- **MEPCO**: Monthly diesel/gasoline tax rate published in Diario Oficial
- **Timbre Electrónico**: Digital stamp (PDF417 barcode) embedded in each DTE
- **RUT**: Chilean tax ID number

## Odoo Conventions in This Module

- Models use `_name` and extend existing Odoo models via `_inherit`
- The `BigInt` field (`models/bigint.py`) is a custom field type used for folio numbers exceeding standard integer limits
- Timezone is always `America/Santiago` for date handling in DTE documents
- The `facturacion_electronica` library handles low-level XML generation and cryptographic signing — avoid reimplementing its functionality
- `sii_cola_envio` (queue) manages async SII communication; direct synchronous calls are avoided for reliability
