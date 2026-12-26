# Research: Replace Existing Supplier Document When Accepting a Supplier DTE

All findings come from reading the current code (read-only). Paths are relative to `addons/l10n_cl_fe/` unless stated otherwise.

## Current behaviour (baseline)

- `mail.message.dte.document.accept_document` (`models/mail_message_dte_document.py:370-406`) reuses `move_id` when it is already set, otherwise it runs `sii.dte.upload_xml.wizard.confirm(ret=True)` with `option="accept"`.
- `move_id` is often set at upload time: `upload_xml.do_create_pre` writes `move_id = _inv_exist(...)` (`wizard/upload_xml.py:933-936`). An RCV bill that already exists is therefore linked before acceptance, and accepting never reads the XML lines.
- `_create_inv` (`wizard/upload_xml.py:863-871`) returns any matching move unchanged. `_inv_exist` (`:846-861`) does not filter by company or state, and matches `partner_id.vat` only.
- `do_create_inv` (`wizard/upload_xml.py:942-1020`) posts on accept, runs `cr.commit()` inside the loop (`:971`), fixes an IVA rounding difference (`:974-1000`) and finally runs `sii.dte.validar.wizard` with claim `ACD` (`:1010-1019`).
- Bulk acceptance: `wizard/masive_dte_accept.py:13-15` calls `accept_document()` on the active ids; it has no fields.
- Scheduled acceptance: `auto_accept_documents` (`models/mail_message_dte_document.py:350-367`), cron `ir_cron_auto_accept_documents` in `data/cron.xml:37-49`.
- Accept buttons: `views/mail_dte.xml:52-57` (list) and `:122-127` (form), `type="object"`, no `confirm`.

## Decisions

### D1 — How to detect the existing bill

- **Decision**: New helper `_find_existing_bill()` on `mail.message.dte.document`. It searches `account.move` with `company_id = document.company_id`, `move_type in (in_invoice, in_refund)`, `state != cancel`, `document_class_id = document.document_class_id`, `sii_document_number = document.number`, and `commercial_partner_id.vat` among the RUT variants of the issuer. The RUT variants are built the same way as `wizard/sii_rcv_purchase.py:286`.
- **Rationale**: FR-001 requires the company filter, which `_inv_exist` lacks. Using the same matching as the RCV import guarantees that the bills created by RCV are found.
- **Alternatives considered**: Reusing `_inv_exist` was rejected because it does not filter company or state, and changing it would alter the upload and pre-process flows (constitution VII).

### D2 — How to recognise a bill "without product detail"

- **Decision**: A bill is *replaceable* when no invoice line (`display_type == 'product'`) has a `product_id`.
- **Rationale**: There is no RCV-origin flag. RCV lines have no product (`wizard/sii_rcv_purchase.py:385-392`). This matches the spec (FR-002/FR-002a) without adding a stored field or a migration.
- **Alternatives considered**: A new boolean `rcv_origin` was rejected because it needs a migration and would not mark bills that already exist. Matching on the line name prefix "Registro de Compras SII" was rejected as fragile.

### D3 — How to rewrite the existing bill (clarification Q1: reuse the same record)

- **Decision**: Build the move values with the existing `sii.dte.upload_xml.wizard._get_data(documento, company_id)`, which already returns `(5,)` clear commands for `invoice_line_ids`, `referencias` and `global_descuentos_recargos`. Before writing, drop the keys that must not change on an existing bill: `move_type`, `partner_id`, `journal_id`, `company_id`, `amount_untaxed`, `amount_total` and `purchase_to_done`. Then `write()` the result on the bill while it is in draft. After the write, apply the same IVA rounding adjustment as `do_create_inv` (`:974-1000`), extracted into a shared helper with no change in behaviour.
- **Rationale**: This reuses the module's own XML-to-lines mapping, including product matching, `purchase_line_id`, taxes, `ImptoReten` and the `simple_api_rcv` override of `_prepare_line`. There is no duplicated parsing.
- **Alternatives considered**: Running `do_create_inv` on a deleted and recreated move was rejected: it goes against Q1, its `cr.commit()` breaks atomicity (FR-007), and deleting the move loses its links.

### D4 — Atomicity (FR-007)

- **Decision**: The replacement path never calls `do_create_inv` and never commits. Each document runs inside `self.env.cr.savepoint()`. In the interactive flow, any error rolls back that document and is reported. In the scheduled flow (FR-010), an error is logged to the document's chatter and the batch continues.
- **Batch order**: Within a batch, the lines are processed in two passes. First the `replace`, `replace_paid` and `link_only` lines, each in its own `savepoint()`. Then the `create` lines, outside any savepoint, because `do_create_inv` calls `cr.commit()`, which releases the open savepoints. A failure in pass 2 cannot roll back pass 1, which is already committed by that commit. This is accepted and documented in spec FR-007.
- **Rationale**: Odoo runs the whole button call in one transaction. A savepoint per document isolates failures inside a batch.
- **Alternatives considered**: Keeping `cr.commit()` was rejected because a failed post or re-reconciliation would leave a half-replaced bill. It also leaks test data, as recorded in a previous incident (in_test_mode is False in TransactionCase).

### D5 — Re-reconciling payments (clarification Q2)

- **Decision**:
  1. Before the change, read the bill's payment counterpart lines with `move._get_reconciled_amls()` (core `account/models/account_move.py:3326`).
  2. If there are any and `amount_total` differs from `MntTotal` in the XML (currency-rounded), block the replacement with reason `totals_differ`.
  3. Otherwise call `button_draft()`, which removes the reconciliation (core `:3953`), write the new content, and `_post()`. Posting is forced, even if the user chose Draft (FR-008).
  4. Reconcile the bill's payable or receivable line again with the same counterpart lines (`(payable_line | counterpart_lines).reconcile()`).
  5. Verify that `payment_state` and `amount_residual` equal the values captured before the change, and raise if they do not, which rolls back the savepoint.
  6. Call `_compute_payment_state()` explicitly, as required by the known `partial` / residual 0 issue in this module.
- **Rationale**: This restores exactly the same partials, because the total is unchanged.
- **Alternatives considered**: Using `js_assign_outstanding_line` per payment was rejected: it is equivalent, but has more calls and is UI-oriented.

### D6 — The dialog (interactive and bulk, clarification Q5)

- **Decision**: A new transient wizard `mail.message.dte.accept.wizard` with one line per selected document. Each line holds the document, the existing bill, an `outcome` (computed classification), the reason and the previous total. The wizard also has one `post_choice` field (Selection `draft` / `posted`, default `draft`). The Accept button (list and form) and the bulk action open this wizard. On confirm, documents classified `create` or `link_only` keep today's path, with the post choice applied to `create` (FR-004), and replaceable ones run the replacement.
- **Rationale**: One dialog for one document or many (FR-012a). Spanish UI text (FR-013). Cancel is the standard wizard discard, which changes nothing (FR-006).
- **Alternatives considered**: A JS confirm dialog was rejected because it cannot carry the draft/posted choice or the per-document list.

### D7 — Draft/posted for newly created bills (FR-004, no existing bill)

- **Decision**: Pass the choice through context (`dte_accept_post_choice`). `do_create_inv` keeps posting by default (`to_post = option == "accept"`), but when the context says `draft` it skips the post and the rounding re-post.
- **Rationale**: This is the minimal change to the existing path. When the context is absent, as with the cron or other callers, behaviour stays unchanged.

### D8 — Scheduled acceptance (clarification Q4)

- **Decision**: `auto_accept_documents` calls a non-interactive method `_accept_without_dialog()`. A replaceable bill without payments is replaced and left in Draft, with a chatter note "replaced by automatic acceptance". Every other case uses today's path. Errors are logged per document and the batch continues.

### D9 — SII claim step (FR-012)

- **Decision**: After a replacement, run the same claim step that `do_create_inv` runs: `sii.dte.validar.wizard` with `claim ACD` and `action ambas`, honouring `create_only` in context. Then set the document state with the existing rule (`accept_document:392-397`).

### D10 — Version

- **Decision**: Bump `__manifest__.py` from `0.40.14` to `0.40.15`. No migration is needed: there are only new transient models and views, with access rules in `security/ir.model.access.csv`.
- **Rationale**: The version must stay below `0.41.0` because of the legacy migrations (folders up to `16.0.0.46.8` exist).
