# Implementation Plan: Replace Existing Supplier Document When Accepting a Supplier DTE

**Branch**: `001-l10n_cl_fe-replace-existing-on-accept` | **Date**: 2026-12-26 | **Spec**: [spec.md](spec.md)

**Input**: Feature specification from `addons/l10n_cl_fe/specs/001-l10n_cl_fe-replace-existing-on-accept/spec.md`

## Summary

Accepting a received supplier DTE currently reuses any bill that already exists for the same folio, untouched. Bills imported from the SII RCV therefore never get the XML product lines. The feature replaces the Accept action (single, bulk) with one dialog. The dialog classifies each document as create, link only, replace, replace and reconcile again, or blocked; it warns about replacements and asks Draft or Validated once. Confirming rewrites the existing bill record from the XML with the module's own `_get_data` mapping, inside a savepoint and without commits. Paid bills are reconciled again with the same payments when the totals match. The scheduled acceptance replaces only unpaid RCV bills, leaves them in Draft and adds a chatter note. Details are in [research.md](research.md).

## Technical Context

**Language/Version**: Python 3 (workspace `.venv`), Odoo 16.0

**Primary Dependencies**: Odoo `account`, `l10n_cl_fe` itself (`sii.dte.upload_xml.wizard`, `sii.dte.validar.wizard`), `lxml`; `simple_api_rcv` overrides `_prepare_line` (it must keep working, and it does because `_get_data` is reused)

**Storage**: PostgreSQL; no new stored fields, only transient models

**Testing**: Odoo `TransactionCase` / `AccountTestInvoicingCommon` (`tests/common_folio.py`), tagged `post_install`, `-at_install`; run with `--test-tags /l10n_cl_fe:TestAcceptReplace` on an isolated test database

**Target Platform**: Odoo 16 server (local dev; production VPS only after explicit authorization)

**Project Type**: Odoo addon (shared module)

**Performance Goals**: Dialog opens in under 2 s for 80 selected documents; the replacement of one bill takes under 3 s (SC-005: under 30 s end to end)

**Constraints**: Atomic per document (no `cr.commit()` on the new path); version stays below `0.41.0`; UI text in Spanish

**Scale/Scope**: Around 430 received documents in the list per company; the cron runs in batches of 50

## Constitution Check

*GATE: Must pass before Phase 0 research. Re-check after Phase 1 design.*

| Principle | Status | Notes |
|---|---|---|
| I. Odoo 16 conventions | PASS | ORM API, `attrs` in views, `TransientModel` wizards, `savepoint()` |
| II. Module isolation | PASS | Only `l10n_cl_fe`; no new dependency. Shared module: every company that installs it is affected, as the spec header states |
| III. Safe upgrades | PASS | New files registered in the manifest; access rules for the transient models; version `0.40.14 → 0.40.15` (below `0.41.0`); no migration needed |
| IV. Production safety | PASS | All verification on an isolated test database; no VPS access in this plan |
| V. Test-first | PASS | `tests/test_accept_replace.py` written first (RED) for the quickstart scenarios 1–12 |
| VI. Chilean localization care | PASS | Claim step (ACD) kept; payments reconciled again and checked (`payment_state`, residual, explicit `_compute_payment_state()`); test data only |
| VII. Minimal, reversible | PASS | `_inv_exist` / `do_create_pre` untouched; `do_create_inv` gets only an opt-in context flag and the extraction of the rounding helper |
| VIII. Language/commits | PASS | Code and docs in English, UI text in Spanish (existing module language); Conventional Commits, no AI attribution |
| IX. Odoo core read-only | PASS | Core only read (`button_draft`, `_get_reconciled_amls`) |

Post-design re-check: PASS. Phase 1 adds no violation.

## Project Structure

### Documentation (this feature)

```text
addons/l10n_cl_fe/specs/001-l10n_cl_fe-replace-existing-on-accept/
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/accept-dialog.md
├── checklists/requirements.md
└── tasks.md              # /speckit-tasks
```

### Source Code

```text
addons/l10n_cl_fe/
├── __manifest__.py                        # version bump + new XML files
├── models/mail_message_dte_document.py    # _find_existing_bill, _classify_acceptance,
│                                          # _replace_bill_from_xml, _accept_without_dialog,
│                                          # action_open_accept_wizard; auto_accept_documents → new path
├── wizard/
│   ├── __init__.py
│   ├── dte_accept_wizard.py               # NEW: mail.message.dte.accept.wizard (+ .line)
│   ├── dte_accept_wizard.xml              # NEW: dialog view + action
│   ├── masive_dte_accept.py               # confirm() opens the new dialog
│   └── upload_xml.py                      # rounding helper extracted; honour dte_accept_post_choice
├── views/mail_dte.xml                     # Accept buttons → action_open_accept_wizard
├── security/ir.model.access.csv           # access for the 2 transient models
└── tests/
    ├── __init__.py
    └── test_accept_replace.py             # NEW
```

**Structure Decision**: Single Odoo addon. The logic lives on `mail.message.dte.document` (the domain owner of acceptance), the UI lives in a new wizard, and the XML-to-move mapping is reused from `upload_xml.py`.

## Risks

- `do_create_inv` keeps its `cr.commit()` for the `create` outcome (today's behaviour). Tests for that outcome must mock or avoid the commit, or the test database is polluted. The plan does not remove it (out of scope, VII), so it is noted here.
- `_get_data` may create a partner or product when the XML issuer or the items are unknown. For `replace`, the partner key is dropped. Product creation is the same as in today's acceptance.
- The manifest version (`0.40.14`) is below the newest migration folder (`16.0.0.46.8`), as known and previously documented. This is not changed here.

## Complexity Tracking

No constitution violations to justify.
