# Tasks: Replace Existing Supplier Document When Accepting a Supplier DTE

**Input**: Design documents from `addons/l10n_cl_fe/specs/001-l10n_cl_fe-replace-existing-on-accept/`

**Prerequisites**: [plan.md](plan.md), [spec.md](spec.md), [research.md](research.md), [data-model.md](data-model.md), [contracts/accept-dialog.md](contracts/accept-dialog.md), [quickstart.md](quickstart.md)

**Tests**: Included. Constitution principle V (test-first where runnable) applies: every test task must be observed failing (RED) before its implementation task.

**Organization**: Tasks are grouped by user story. All paths are relative to `addons/l10n_cl_fe/`.

**Test command** (isolated test database only, never production):
`.venv\Scripts\python.exe odoo-bin -c <test-config> -d <test-db> -u l10n_cl_fe --test-tags /l10n_cl_fe:TestAcceptReplace --stop-after-init`

## Format: `[ID] [P?] [Story] Description`

- **[P]**: Can run in parallel (different files, no dependencies)
- **[Story]**: User story from spec.md (US1, US2, US3)

---

## Phase 1: Setup

**Purpose**: Version, manifest wiring and the empty test module.

- [X] T001 Bump `version` from `0.40.14` to `0.40.15` in `__manifest__.py` (research D10; must stay below `0.41.0`)
- [X] T002 Create `tests/test_accept_replace.py` with class `TestAcceptReplace(FolioCommon)` tagged `@tagged('-at_install', 'post_install')`, and import it in `tests/__init__.py`
- [X] T003 Add test fixtures in `tests/test_accept_replace.py`: a supplier with a RUT, document class 33, a purchase journal, a helper `_make_rcv_bill(folio, total)` that builds an `in_invoice` like `wizard/sii_rcv_purchase.py:385-392` (lines without `product_id`, name "Registro de Compras SII 33 N° <folio>"), a helper `_make_received_document(folio, total, lines)` that builds a `mail.message.dte.document` with an inline DTE XML (Encabezado + Detalle with product lines, `MntTotal`), and a context that disables `sii.dte.validar.wizard` / SII calls (mock `fe.ingreso_reclamo_documento` and `get_dte_claim`)

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: Detection, classification and the rewrite helpers that every story uses.

**⚠️ CRITICAL**: No user story work can begin until this phase is complete.

- [X] T004 Write RED tests in `tests/test_accept_replace.py` for `_find_existing_bill()`: it matches company + `commercial_partner_id.vat` RUT variants + document class + folio; it ignores other companies, cancelled bills and `out_*` moves (spec FR-001; quickstart #10)
- [X] T005 Write RED tests in `tests/test_accept_replace.py` for `_classify_acceptance()` covering every value of data-model.md `Outcome` (`create`, `link_only`, `replace`, `replace_paid`, `blocked_totals`, `blocked_multiple`, `skip`), plus warnings: a bill in an `account.move.book` with state `Enviado` sets `book_warning`; a bill with a `purchase_line_id` absent from the document lines sets `po_warning` (spec FR-002, FR-002a, FR-003a, FR-008, FR-011)
- [X] T006 Implement `_find_existing_bill()` in `models/mail_message_dte_document.py`, with RUT variants built as in `wizard/sii_rcv_purchase.py:286` (research D1)
- [X] T007 Implement `_classify_acceptance()` in `models/mail_message_dte_document.py`, returning `(outcome, bill, reason)` with Spanish reasons. Use "has product detail" and "has payments" exactly as data-model.md `account.move` defines them, and compare totals against the XML `MntTotal` with currency rounding (research D2, D5). Also compute data-model.md `mail.message.dte.accept.wizard.line.book_warning` (search `account.move.book` whose `move_ids` contains the bill and `state` not in `draft`/`NoEnviado`/`Anulado`, `models/libro.py:79-105`) and `mail.message.dte.accept.wizard.line.po_warning` (spec FR-003a)
- [X] T008 Extract the IVA rounding adjustment from `do_create_inv` (`wizard/upload_xml.py:974-1000`) into a helper `_ajustar_redondeo_total(inv, documento)` in `wizard/upload_xml.py`, and call it from `do_create_inv` with no behaviour change (research D3)
- [X] T009 Write RED tests in `tests/test_accept_replace.py` for `_replace_bill_from_xml(bill, 'draft', 'manual')` on an unpaid draft RCV bill: the bill keeps the same id, `partner_id`, `journal_id` and `name`; its lines are replaced by the XML lines (with products) and its total equals `MntTotal`; each new line carries the `purchase_line_id` of the matching received-document line. A forced error inside the call leaves the bill unchanged (spec FR-005, FR-007)
- [X] T010 Implement `_replace_bill_from_xml(bill, post_choice, origin)` in `models/mail_message_dte_document.py`. Build an upload wizard like `accept_document` does, take `documento` from `_get_dtes()`, call `_get_data`, drop `move_type`, `partner_id`, `journal_id`, `company_id`, `amount_untaxed`, `amount_total` and `purchase_to_done`, `button_draft()` if posted, `write()`, then `_ajustar_redondeo_total`. Run inside `self.env.cr.savepoint()`; never `cr.commit()` (research D3, D4). Fields written follow data-model.md `account.move` "Written on replacement"
- [X] T011 Add the chatter note on the bill in `_replace_bill_from_xml` in `models/mail_message_dte_document.py`: previous total, previous line count, origin (`manual`/`automatic`), user and date (spec FR-009). Assert it in the T009 test

**Checkpoint**: The helpers pass their tests. The UI is unchanged.

---

## Phase 3: User Story 1 - Warn and replace an existing bill when accepting (Priority: P1) 🎯 MVP

**Goal**: Accept (list, form, bulk) opens one dialog that warns about replacements; confirming replaces RCV bills and links and accepts every document.

**Independent Test**: quickstart #1, #3, #4, #9, #11. An RCV bill for folio X plus a received document X; confirming leaves the same bill with XML product lines and the document accepted and linked.

### Tests for User Story 1 ⚠️ (write first, observe RED)

- [X] T012 [US1] Write RED tests in `tests/test_accept_replace.py` for the wizard: `action_open_accept_wizard()` returns an action of `mail.message.dte.accept.wizard` with one line per document. Confirming with a `replace` line rewrites the same bill, links `document.move_id` and sets the document state to `accepted`. A `link_only` line leaves the bill untouched. `blocked_multiple` is skipped and its reason is posted on the document chatter. Discarding the wizard changes nothing. A mixed batch (`replace` + `create`) completes without a savepoint error and processes both lines (with `cr.commit` patched to a no-op) (quickstart #1, #3, #4, #9, #11)

### Implementation for User Story 1

- [X] T013 [US1] Create `wizard/dte_accept_wizard.py` with models `mail.message.dte.accept.wizard` and `mail.message.dte.accept.wizard.line`. Fields follow data-model.md: `mail.message.dte.accept.wizard.line_ids`, `.post_choice`, `.has_replacements`, `.has_forced_post`; and `mail.message.dte.accept.wizard.line.wizard_id`, `.document_id`, `.bill_id`, `.outcome`, `.reason`, `.bill_amount_total`, `.bill_state`, `.bill_line_count`, `.book_warning`, `.po_warning`. Register it in `wizard/__init__.py`
- [X] T014 [US1] Implement `action_open_accept_wizard()` in `models/mail_message_dte_document.py`: create the wizard with one line per record in `self`, using `_classify_acceptance()`. Records that are not in draft become `skip`
- [X] T015 [US1] Implement `action_confirm()` in `wizard/dte_accept_wizard.py`. Refuse if every line is `blocked_*`/`skip` (data-model.md "Validation rules"). Process in two passes (research D4). Pass 1 runs `replace` / `replace_paid` / `link_only` lines, each inside `self.env.cr.savepoint()`: `replace` → `_replace_bill_from_xml`, then the claim step (research D9) and the state update; `link_only` → link and accept without changes. Pass 2 runs `create` lines via `document.accept_document()`, outside any savepoint. Collect failures, then return the `account.move` list action filtered to the touched bills, with a notification for failures (contracts/accept-dialog.md "Results")
- [X] T016 [US1] Create `wizard/dte_accept_wizard.xml` with the form view and action following contracts/accept-dialog.md: the warning block (visible if `has_replacements`), the forced-post note (visible if `has_forced_post`), the lines table (including the `book_warning` and `po_warning` columns), the `post_choice` radio and the Confirmar/Cancelar buttons, all UI text in Spanish. Register the file in `__manifest__.py`
- [X] T017 [P] [US1] Add access rules for `mail.message.dte.accept.wizard` and `mail.message.dte.accept.wizard.line` (group `account.group_account_invoice`) in `security/ir.model.access.csv`
- [X] T018 [US1] Point the Accept buttons to `action_open_accept_wizard` in `views/mail_dte.xml` (list `:52-57`, form header `:122-127`), keeping their current `attrs`
- [X] T019 [US1] Make `confirm()` in `wizard/masive_dte_accept.py` return `self.env['mail.message.dte.document'].browse(active_ids).action_open_accept_wizard()` (spec FR-012a)
- [X] T020 [US1] Run the US1 tests and record the GREEN result in this file — GREEN 2026-12-26 on `clicksale` (user-authorized): `0 failed, 0 error(s) of 23 tests` (RED before implementation: `1 failed, 22 error(s) of 23 tests`). Data snapshot of res_company/res_users/account_move/mail_message_dte_document identical before and after.

**Checkpoint**: US1 works on its own with the default `post_choice` = draft.

---

## Phase 4: User Story 2 - Choose draft or posted for the resulting bill (Priority: P1)

**Goal**: The `post_choice` from the dialog decides the final state, both for replaced bills and for newly created ones.

**Independent Test**: quickstart #2, #5, #8.

### Tests for User Story 2 ⚠️

- [X] T021 [US2] Write RED tests in `tests/test_accept_replace.py`:
  - `replace` + `posted` → the bill is posted with total `MntTotal`.
  - `create` + `draft` → the new bill stays in draft.
  - `replace` + `posted` with a lock date that blocks posting → an error is reported, the bill content and the document state are unchanged.
  - The wizard defaults to `draft`.

  The `create` path must not commit in tests: patch `cr.commit` to a no-op inside the test (plan "Risks").

### Implementation for User Story 2

- [X] T022 [US2] Apply `post_choice` in `_replace_bill_from_xml` in `models/mail_message_dte_document.py`: post (`_post()`) when `posted`, leave in draft otherwise (data-model.md `mail.message.dte.accept.wizard.post_choice`; state table in data-model.md)
- [X] T023 [US2] In `wizard/upload_xml.py`, make `do_create_inv` skip the post and the rounding re-post when `self.env.context.get('dte_accept_post_choice') == 'draft'`. Pass that context from `action_confirm()` in `wizard/dte_accept_wizard.py` for `create` lines (research D7)
- [X] T024 [US2] Run the US1 + US2 tests and record the GREEN result in this file — GREEN 2026-12-26 on `clicksale`: `0 failed, 0 error(s) of 32 tests` (RED before W2 code: `5 failed, 0 error(s) of 32 tests`); data snapshot identical before and after.

**Checkpoint**: US1 and US2 both pass.

---

## Phase 5: User Story 3 - Keep payments of paid bills when replacing (Priority: P2)

**Goal**: Paid RCV bills with an equal total are replaced and reconciled again with the same payments; a different total blocks the replacement.

**Independent Test**: quickstart #6, #7.

### Tests for User Story 3 ⚠️

- [X] T025 [US3] Write RED tests in `tests/test_accept_replace.py`:
  - A posted RCV bill fully paid by a registered payment, accepted with `draft` → the bill ends posted with the XML lines, the same payment is reconciled, and `payment_state` and `amount_residual` are unchanged.
  - The same case with a partial payment.
  - A different total → `blocked_totals`, nothing changes.
  - The wizard shows `has_forced_post`.

### Implementation for User Story 3

- [X] T026 [US3] In `_replace_bill_from_xml` in `models/mail_message_dte_document.py`:
  - Before `button_draft()`, capture `_get_reconciled_amls()`, `payment_state` and `amount_residual`.
  - When there are payments, force `_post()`, reconcile the payable/receivable line with the captured lines, call `_compute_payment_state()` explicitly, and raise if the state or residual differ, so the savepoint rolls back (research D5; spec FR-008).
- [X] T027 [US3] Compute `has_forced_post` (data-model.md `mail.message.dte.accept.wizard.has_forced_post`) in `wizard/dte_accept_wizard.py`, and ignore `post_choice` for `replace_paid` lines in `action_confirm()`
- [X] T028 [US3] Run all tests and record the GREEN result in this file — GREEN 2026-12-26 on `clicksale`: `0 failed, 0 error(s) of 32 tests` (RED before W2 code: `5 failed, 0 error(s) of 32 tests`); data snapshot identical before and after.

**Checkpoint**: All user stories pass.

---

## Phase 6: Scheduled acceptance (FR-010)

**Purpose**: The cron replaces only unpaid RCV bills, leaves them in draft, and keeps going after errors.

- [X] T029 Write RED tests in `tests/test_accept_replace.py` for `auto_accept_documents()` (quickstart #12):
  - An old draft document whose bill is an unpaid RCV bill → replaced, left in draft, with a chatter note saying `automatic`.
  - A paid RCV bill → linked and accepted, unchanged.
  - A document whose replacement raises → the other documents are still processed, and the error is posted on the failing document's chatter.
- [X] T030 Implement `_accept_without_dialog()` in `models/mail_message_dte_document.py` and call it from `auto_accept_documents()` instead of `accept_document()`. Use outcome `replace` → `_replace_bill_from_xml(bill, 'draft', 'automatic')` plus the claim step; every other outcome follows today's `accept_document()` path. Each document runs in its own savepoint (research D8) — RED `0 failed, 4 error(s) of 36 tests` → GREEN `0 failed, 0 error(s) of 36 tests` (2026-12-27, `clicksale`).

---

## Phase 7: Polish & Cross-Cutting Concerns

- [X] T031 [P] Run `black --line-length 120`, `isort` and `flake8` on the touched Python files: `models/mail_message_dte_document.py`, `wizard/dte_accept_wizard.py`, `wizard/upload_xml.py`, `wizard/masive_dte_accept.py`, `tests/test_accept_replace.py` — black/isort/flake8 (bugbear) clean on `wizard/dte_accept_wizard.py` and `tests/test_accept_replace.py`; legacy files: flake8 fixed only on lines added/changed by this feature, files not reformatted.
- [X] T032 Run the full test command on the isolated test database and confirm that no test data remains afterwards (no commit leak) — `0 failed, 0 error(s) of 36 tests`; row counts / max ids of res_company, res_users, account_move, mail_message_dte_document, account_payment identical before and after.
- [X] T033 Do the manual UI check from quickstart.md on the test database (dialog text matches contracts/accept-dialog.md) — 2026-12-27, checked on local `clicksale` after the debugger restart. Accept on folio 4013 (LFC CHILE SPA) opened «Aceptar documentos». The dialog showed the replacement warning text from the contract and the columns Tipo, Folio, Proveedor, Factura existente, Estado factura, Total factura, N° líneas, Acción, Motivo, Libro de Compras and Órdenes de compra. The line was existing draft bill 341911, $ 71.364, 1 line, action «Reemplazar», reason «La factura no tiene detalle de productos (posible registro del RCV); se reemplazará con el XML.» The «Estado del documento» radio defaulted to Borrador. Closed with Cancelar: no change, no console errors. Not visible with the available data: the forced-post note and the book and purchase-order warnings (covered by tests). UX follow-up: the table needs horizontal scroll at the default dialog width.
- [X] T034 [P] Document the acceptance and replacement flow in `CLAUDE.md`, in a new section next to "Folio, secuencia y `name`": detection rule, outcomes, no-commit path, cron behaviour
- [ ] T035 Measure on the test database: open the dialog with 80 selected documents (target < 2 s), and time one replacement from Accept to the result list (target < 30 s, SC-005); record both values in this file — pending: user (needs debugger restart).

---

## Dependencies & Execution Order

- Setup (T001–T003) → Foundational (T004–T011) → US1 (T012–T020) → US2 (T021–T024) → US3 (T025–T028) → Scheduled (T029–T030) → Polish (T031–T035).
- US2 and US3 build on the US1 wizard and on `_replace_bill_from_xml`. They are separate increments, but not parallel ones, because they edit the same files.
- Inside each phase, the RED test task comes before its implementation task.
- T017 (CSV) and T034 (docs) touch files no other task touches, so they can run in parallel with their phase.

## Parallel Opportunities

- T017 runs in parallel with T013–T016 (different file).
- T031 and T034 run in parallel in Polish.
- Almost everything else touches `models/mail_message_dte_document.py`, `wizard/dte_accept_wizard.py` or `tests/test_accept_replace.py`, so it runs in sequence (one writer).

## Implementation Strategy

1. **MVP = Phases 1–3 (US1)**: replacing RCV bills through the dialog, with Draft as the result. This already fixes the missing product detail.
2. Add US2 (choice of posted), then US3 (paid bills), then the cron (Phase 6).
3. Each phase ends with a Conventional Commit on the feature branch, for example `feat(l10n_cl_fe): replace RCV bill content on DTE accept`, with no AI attribution.
4. Deploying to production (VPS) needs explicit authorization and a backup first (constitution IV). It is not part of these tasks.
