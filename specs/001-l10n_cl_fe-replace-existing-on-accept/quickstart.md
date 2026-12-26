# Quickstart: validating the feature

Run only against a test or isolated database, never production (constitution IV and VI). Do not use a production config.

## Prerequisites

- A test database with `l10n_cl_fe` installed, a company with a Chilean chart of accounts, a supplier with a RUT, a purchase journal, and the document classes 33 and 61.
- The module updated: `-u l10n_cl_fe` against the test database. Remember that the VS Code debugger process applies and reverts `-u` by itself, so stop it before adding new files.

## Automated tests

```powershell
& ".venv\Scripts\python.exe" odoo-bin -c <test-config> -d <test-db> -u l10n_cl_fe `
  --test-tags /l10n_cl_fe:TestAcceptReplace --stop-after-init --log-level=test
```

Expected: every scenario below passes. The run must leave no data in the database, because the code under test never commits.

## Scenarios (map to spec acceptance scenarios)

| # | Setup | Action | Expected |
|---|---|---|---|
| 1 | RCV-like bill (lines without product) for folio X; received document for X | open dialog, choose Borrador, confirm | same bill id, XML product lines, state draft; document accepted and linked (US1-2, US2-1) |
| 2 | same as 1 | choose Validado | same bill, posted, total = XML `MntTotal` (US2-2) |
| 3 | same as 1 | Cancelar | nothing changes (US1-3) |
| 4 | bill with product lines | accept | no replacement, linked + accepted (US1-4) |
| 5 | no bill | accept with Borrador | new bill in draft (US1-5, FR-004) |
| 6 | posted RCV bill fully paid, XML total equal | accept with Borrador | lines replaced, posted, same payment reconciled, `payment_state` and residual unchanged (US3-1, US3-3) |
| 7 | posted RCV bill paid, XML total different | accept | blocked with reason, nothing changes (US3-2) |
| 8 | Validado on a bill that cannot be posted (lock date) | confirm | error shown, bill and document unchanged (US2-3) |
| 9 | two matching bills | accept | blocked, both listed (FR-011) |
| 10 | bill in another company with the same folio and RUT | accept | treated as no existing bill (edge case) |
| 11 | 3 documents selected (one replace, one create, one link) | bulk accept, one dialog | each handled according to its outcome (FR-012a) |
| 12 | cron: RCV bill without payments, and a paid one | run `auto_accept_documents` | first replaced and left in draft with a chatter note; second unchanged (FR-010) |

## Manual check in the UI

Open Contabilidad → Recepcionar XML Intercambio → Aceptar / Rechazar Documentos on the test database, accept a document whose folio exists as an RCV bill, and check that the dialog text matches [contracts/accept-dialog.md](contracts/accept-dialog.md).
