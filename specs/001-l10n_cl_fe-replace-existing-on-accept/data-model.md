# Data Model: Replace Existing Supplier Document When Accepting a Supplier DTE

No stored fields are added to existing models. The feature adds two transient models and uses fields that already exist.

## Existing models used

### `mail.message.dte.document` (received supplier document)

- Fields used: `company_id`, `document_class_id`, `number` (folio), `new_partner` / `partner_id` (issuer), `xml`, `dte_id`, `move_id`, `state` (`draft` → `accepted` / `rejected`), `claim`.
- New methods (not stored):
  - `_find_existing_bill()` returns a recordset of `account.move`. It matches on company, `in_invoice`/`in_refund`, state other than cancel, document class, folio and the issuer's RUT variants on `commercial_partner_id.vat`.
  - `_classify_acceptance()` returns `(outcome, bill, reason)` (see *Outcome* below).
  - `_replace_bill_from_xml(bill, post_choice, origin)` does the replacement inside a savepoint.
  - `_accept_without_dialog()` is the scheduled path.
  - `action_open_accept_wizard()` is the button entry point.

### `account.move` (supplier bill)

- Identity: `company_id` + issuer (`commercial_partner_id.vat`) + `document_class_id` + `sii_document_number`, with `move_type in (in_invoice, in_refund)`.
- *Has product detail* means at least one line with `display_type = 'product'` and `product_id` set.
- *Has payments* means `_get_reconciled_amls()` is not empty.
- Written on replacement: `invoice_line_ids` (cleared and recreated), `referencias`, `global_descuentos_recargos`, `sii_xml_dte`, `sii_barcode`, `invoice_origin`, `date`, `invoice_date`. Never written: `move_type`, `partner_id`, `journal_id`, `company_id`, `name`.

### State transitions of the bill on replacement

| Before | Has payments | Choice | After |
|---|---|---|---|
| draft | no | draft | draft (content replaced) |
| draft | no | posted | posted |
| posted | no | draft | draft (via `button_draft`) |
| posted | no | posted | draft → posted |
| posted | yes, totals equal | any | draft → posted, same payments reconciled again |
| posted | yes, totals differ | any | unchanged (blocked) |

## New transient models

### `mail.message.dte.accept.wizard`

| Field | Type | Notes |
|---|---|---|
| `line_ids` | One2many → `mail.message.dte.accept.wizard.line` | one per selected document |
| `post_choice` | Selection `draft` / `posted` | default `draft`, label «Estado del documento» |
| `has_replacements` | Boolean (computed) | shows the replacement warning block |
| `has_forced_post` | Boolean (computed) | shows the «quedará validado por tener pagos» note |

### `mail.message.dte.accept.wizard.line`

| Field | Type | Notes |
|---|---|---|
| `wizard_id` | Many2one | required, `ondelete=cascade` |
| `document_id` | Many2one → `mail.message.dte.document` | required |
| `bill_id` | Many2one → `account.move` | existing bill, if any |
| `outcome` | Selection | see below |
| `reason` | Char | Spanish explanation shown to the user |
| `bill_amount_total`, `bill_state`, `bill_line_count` | related / computed | shown so the user can identify the bill (FR-003) |
| `book_warning` | Char | set when the bill is in an `account.move.book` whose `state` is not `draft`, `NoEnviado` or `Anulado`; text includes the period and state (FR-003a) |
| `po_warning` | Char | set when the bill has `invoice_line_ids.purchase_line_id` not present in `document_id.line_ids.purchase_line_id` (FR-003a) |

### Outcome (classification)

| Value | When | Action on confirm |
|---|---|---|
| `create` | no existing bill | today's path; `post_choice` applies (FR-004) |
| `link_only` | existing bill has product lines | link + accept, bill unchanged (FR-002a) |
| `replace` | no product lines, no payments | replace content; `post_choice` applies |
| `replace_paid` | no product lines, payments, totals equal | replace + always post + reconcile again (FR-008) |
| `blocked_totals` | no product lines, payments, totals differ | skipped, reason shown (FR-008) |
| `blocked_multiple` | more than one matching bill | skipped, the bills are listed (FR-011) |
| `skip` | document not in draft | skipped (today's behaviour) |

## Validation rules

- Confirm is refused if every line is `blocked_*` or `skip`.
- On replacement, the posted total must equal the XML `MntTotal` after the rounding adjustment. For `replace_paid`, `payment_state` and `amount_residual` must match the captured values, otherwise the savepoint is rolled back.
- The chatter on the bill records: previous total, previous line count, origin (`manual`/`automatic`), user and date (FR-009).
