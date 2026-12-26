# Feature Specification: Replace Existing Supplier Document When Accepting a Supplier DTE

**Feature Branch**: `001-l10n_cl_fe-replace-existing-on-accept`

**Created**: 2026-12-26

**Status**: Draft

**Target module**: `l10n_cl_fe` (Odoo 16) — shared Chilean e-invoicing module; this change affects every company that has it installed.

**Input**: User description: "When a supplier XML is accepted from the received-documents list (mail.message.dte.document, 'Aceptar / Rechazar Documentos'), and the document already exists as a supplier bill (account.move), warn the user that the document already exists and that the existing one will be replaced by the one being accepted, since it may come from the SII RCV import and therefore has no product detail. Also ask the user whether the new document should stay in draft or be validated (posted)."

## Context

Today, when the user presses **Accept** on a received supplier document and a supplier bill with the same issuer, document type and folio already exists, the system silently reuses the existing bill. When that bill was imported from the SII purchase register (RCV), it only carries totals (no product lines), so the user ends up with a bill without product detail even though the full XML is available. The user has no notice that this happened and no way to choose the outcome.

## Clarifications

### Session 2026-12-26

- Q: When the replacement is confirmed, what happens to the existing bill (e.g., imported from the RCV)? → A: The same bill record is reused: its lines, taxes and totals are replaced with those from the XML, and it ends in the state the user chose (Draft or Validated).
- Q: If the existing bill has payments or reconciliations, what should happen on acceptance? → A: Replace the content and automatically re-reconcile the same payments, only when the XML total equals the existing bill's total; if the totals differ, block the replacement and change nothing.
- Q: If the existing bill already has product lines (not from the RCV), what should happen on acceptance? → A: No replacement: the received document is linked to the existing bill and marked accepted, as today.
- Q: What should the scheduled automatic acceptance (after 8 days) do when it finds an RCV bill without product lines? → A: Replace it only if the bill has no payments or reconciliations, leave the result in Draft and record it in the bill's history; bills with payments keep today's behaviour.
- Q: When several received documents are accepted at once, how should the system ask? → A: A single dialog for the whole batch: it lists the documents whose bill will be replaced and asks Draft/Validated once for all.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Warn and replace an existing bill when accepting (Priority: P1)

An accounting user opens "Aceptar / Rechazar Documentos" and presses **Accept** on a received supplier document. A supplier bill with the same issuer RUT, document type and folio already exists in the same company (for example, created by the RCV import). Before anything changes, the system shows a confirmation dialog stating that the document already exists, identifying it (folio, supplier, date, amount, current state, and whether it has product lines), and explaining that it will be replaced by the document being accepted because the existing one may come from the SII RCV and lack product detail. On confirmation, the existing bill record is kept and its content (lines, taxes, totals) is replaced with the accepted XML, including its full product lines.

**Why this priority**: This is the core problem: bills imported from the RCV stay without product detail, which blocks inventory valuation, purchase matching and cost analysis.

**Independent Test**: Create a supplier bill with only a total line for folio X of supplier S; create a received document for the same folio/supplier/type; press Accept; confirm. The result is a single supplier bill for folio X with the XML product lines, and the received document is marked accepted and linked to it.

**Acceptance Scenarios**:

1. **Given** a supplier bill without product lines exists for the same company, issuer RUT, document type and folio, **When** the user presses Accept on the received document, **Then** a confirmation dialog appears before any record is created, modified or deleted, and it explains that the existing document will be replaced and why (possible RCV import without product detail).
2. **Given** the confirmation dialog is shown, **When** the user confirms, **Then** the same bill record (same internal identifier) remains as the only supplier bill for that issuer/type/folio in that company, its previous lines are gone and its lines come from the accepted XML, and the received document is linked to it and marked accepted.
3. **Given** the confirmation dialog is shown, **When** the user cancels, **Then** nothing changes: the existing bill, the received document and its state stay exactly as they were.
4. **Given** the existing bill already has at least one line with a product, **When** the user presses Accept, **Then** no dialog is shown, the bill is not changed, and the received document is linked to it and marked accepted.
5. **Given** no supplier bill exists for that issuer/type/folio in the company, **When** the user presses Accept, **Then** the current behaviour is kept (the bill is created from the XML) and no replacement warning is shown; only the draft/posted choice of User Story 2 applies.

---

### User Story 2 - Choose draft or posted for the resulting bill (Priority: P1)

In the same dialog, the user chooses whether the resulting supplier bill stays in **Draft** or is **Validated (posted)**. The system applies that choice to the bill built from the accepted XML.

**Why this priority**: The user explicitly needs control over posting, because some bills must be reviewed (accounts, analytic, taxes) before they hit the ledger, while others can be posted directly.

**Independent Test**: Accept a received document choosing "Draft" and check the resulting bill is in draft; repeat with another document choosing "Validated" and check it is posted.

**Acceptance Scenarios**:

1. **Given** the dialog is shown, **When** the user selects "Draft" and confirms, **Then** the resulting bill is in draft state.
2. **Given** the dialog is shown, **When** the user selects "Validated" and confirms, **Then** the resulting bill is posted.
3. **Given** the user selects "Validated" but the bill cannot be posted (e.g., missing account, closed period, lock date), **When** the user confirms, **Then** the user sees a clear error explaining why, and no partial change remains (the existing bill is not lost and the received document is not marked accepted).
4. **Given** the dialog is shown, **When** it opens, **Then** "Draft" is preselected as the safe default.

---

### User Story 3 - Keep payments of paid bills when replacing (Priority: P2)

If the existing bill has registered payments or reconciliations and the XML total equals the existing bill's total, the system replaces the content and re-reconciles the same payments automatically, so the bill keeps its payment status. If the totals differ, the system does not replace it, tells the user why (the totals differ and the bill has payments), and stops without changing anything.

**Why this priority**: Replacing a paid or reconciled bill without restoring its reconciliation would silently break payment and bank reconciliation, which is a fiscal and accounting risk.

**Independent Test**: Register a full payment on an RCV-imported bill, then accept the matching received document with the same total; the bill ends with the XML lines and still paid by the same payment. Repeat with an XML whose total differs; the system explains why it cannot replace and nothing changes.

**Acceptance Scenarios**:

1. **Given** the existing bill has payments or reconciled lines and the XML total equals its total, **When** the user confirms, **Then** the content is replaced, the same payments are reconciled again, and its payment status (paid / partially paid) and residual amount are the same as before.
2. **Given** the existing bill has payments or reconciled lines and the XML total differs from its total, **When** the user presses Accept, **Then** the system explains that it cannot be replaced because the totals differ and the bill has payments, and makes no change.
3. **Given** the existing bill has payments and the user chose "Draft", **When** the user confirms, **Then** the system warns in the dialog that the payments can only be reconciled again on a validated bill and the bill is validated to keep its payments; the dialog states this before confirmation.
4. **Given** re-reconciling the payments fails for any reason, **When** the user confirms, **Then** the whole operation is undone and the bill, its payments and the received document remain as before.
5. **Given** the existing bill is posted but has no payments or reconciliations, **When** the user confirms the replacement, **Then** the bill is returned to draft, its content is replaced with the XML, and it is posted again only if the user chose "Validated"; the ledger reflects only the new content.

---

### Edge Cases

- **Several selected documents**: when Accept is applied to several received documents at once, a single dialog lists the documents whose existing bill will be replaced (and those that cannot be replaced, with the reason) and asks Draft/Validated once for the whole batch; cancelling changes nothing for any document in the batch.
- **Automatic acceptance (scheduled, after 8 days)**: no user is present to answer, so no dialog is shown. An existing bill without product lines and without payments or reconciliations is replaced and left in Draft (even if it was posted), with a history entry stating it was done by the automatic acceptance. Bills with payments or reconciliations, or that already have product lines, keep today's behaviour (linked and accepted, not changed).
- **Received document already linked to the existing bill**: the received document may already point to the existing bill (linked at reception time); the replacement still applies and the link is updated to the resulting bill.
- **Existing bill in another company**: only bills of the same company as the received document count as "existing".
- **Existing bill already has product lines** (not from RCV): no replacement and no replacement dialog; the received document is linked to the existing bill and marked accepted, as today.
- **More than one matching bill**: the system does not guess; it lists them and stops, asking the user to resolve the duplicate manually.
- **Existing bill linked to a purchase order**: after the replacement, each XML line keeps the purchase-order line link that the received document's line already had; when the existing bill has lines linked to purchase-order lines that the XML does not reproduce, the dialog warns that those links will be lost.
- **Claim/acceptance with SII**: the SII acknowledgment/claim step of acceptance runs as it does today; the replacement does not send anything additional to SII.
- **Existing bill included in a submitted purchase book (Libro de Compras)**: the dialog warns, for that line, that the bill belongs to an already submitted book (period and state); the replacement is still allowed (FR-003a).

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: When the user accepts a received supplier document, the system MUST check whether a supplier bill or supplier credit note already exists in the same company with the same issuer RUT, document type and folio.
- **FR-002**: When such a bill exists and has no product lines (no line with a product), the system MUST show a confirmation dialog before creating, modifying or deleting any record.
- **FR-002a**: When such a bill exists and already has at least one line with a product, the system MUST NOT replace it nor show the replacement dialog; it MUST link the received document to the existing bill and mark it accepted, as today.
- **FR-003**: The dialog MUST state that the document already exists, identify it (folio, supplier, date, total, state) and explain that it will be replaced by the accepted document because it may come from the SII RCV import without product detail.
- **FR-003a**: When the existing bill belongs to a purchase book whose state is not draft, not sent ("No Enviado") or cancelled ("Anulado"), the dialog MUST show a warning for that line with the book period and state; the replacement is still allowed. When the existing bill has lines linked to purchase-order lines that the accepted XML does not reproduce, the dialog MUST warn that those links will be lost.
- **FR-004**: The dialog MUST ask whether the resulting bill stays in Draft or is Validated (posted), with Draft preselected. This choice MUST also be offered when no existing bill is found.
- **FR-005**: On confirmation, the system MUST reuse the existing bill record (no new bill is created and the existing one is neither cancelled nor deleted), replacing all its lines, taxes and totals with those from the accepted XML, and leave it in the state the user chose.
- **FR-006**: On cancel, the system MUST make no change to the existing bill, the received document or its state.
- **FR-007**: The received document MUST be linked to the bill and marked accepted only when its own operation succeeds. For replacement and link-only, any failure MUST leave that document and its bill as before. Creating a new bill keeps today's behaviour, which commits as it goes (see Assumptions).
- **FR-008**: When the existing bill has payments or reconciled lines, the system MUST replace it only if the XML total equals the existing bill's total, and MUST then reconcile the same payments again so that payment status and residual amount match those before the replacement; such a bill MUST end validated regardless of the Draft/Validated choice, and the dialog MUST say so before confirmation. If the totals differ, the system MUST explain why and stop without changes.
- **FR-009**: The system MUST leave a trace on the resulting bill (chatter message) recording that its content was replaced from the accepted XML, including a summary of the previous content (previous total and number of lines), and who confirmed it and when.
- **FR-010**: Scheduled automatic acceptance MUST NOT show any dialog. It MUST replace an existing bill only when that bill has no product lines and no payments or reconciliations, leaving the result in Draft and recording in the bill's history that the automatic acceptance did it. In every other case it MUST keep today's behaviour (link and accept without changing the bill). A failure on one document MUST NOT stop the rest of the batch.
- **FR-011**: When more than one matching bill exists, the system MUST list them and stop without replacing any.
- **FR-012**: The SII acceptance/claim step MUST behave as it does today.
- **FR-012a**: When several received documents are accepted at once, the system MUST show a single dialog for the whole batch, listing the documents whose bill will be replaced and those that cannot be replaced (with the reason), and MUST ask Draft/Validated once, applying that choice to every resulting bill (subject to FR-008). Cancelling MUST leave every document in the batch unchanged.
- **FR-013**: User-facing messages MUST be in Spanish, consistent with the rest of the module's UI.

### Key Entities

- **Received supplier document**: a supplier DTE received by email or upload, pending acceptance or rejection; has issuer, document type, folio, date, amount, XML, state and an optional link to a supplier bill.
- **Supplier bill**: the accounting document for a supplier invoice or credit note; identified by company, issuer RUT, document type and folio; may come from the RCV import (totals only) or from the XML (with product lines); has a state (draft/posted/cancelled) and may have payments.
- **Replacement confirmation**: the user's decision for one acceptance: confirm or cancel the replacement, and draft or posted for the resulting bill.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 100% of accepted documents whose existing bill lacked product lines end up with a bill that carries the XML product lines (after confirmation).
- **SC-002**: 0 duplicated supplier bills (same company/issuer/type/folio) are produced by the acceptance flow.
- **SC-003**: 0 silent replacements: every manual replacement is preceded by a confirmation, and every replacement (manual or automatic) is recorded in the bill's history.
- **SC-004**: 100% of paid or reconciled bills replaced by the acceptance flow keep the same payments, payment status and residual amount; 0 are replaced when the totals differ.
- **SC-005**: A user accepts a document that already exists, from pressing Accept to seeing the resulting bill, in under 30 seconds.
- **SC-006**: Cancelling the dialog leaves 100% of records unchanged.

## Assumptions

- "Existing document" matches by company, issuer RUT, document type and folio, among supplier bills and supplier credit notes; cancelled bills are not considered existing.
- "Replace" means the existing bill record is reused and its content is rewritten from the accepted XML (see Clarifications).
- Draft is the safe default for the draft/posted choice.
- Bulk acceptance follows FR-012a; the scheduled auto-acceptance follows FR-010.
- The RCV import itself is out of scope; this spec only changes the acceptance flow.
- Any user who can accept received documents today can confirm the replacement; no new access group is introduced.
- Verification runs on a test database, never production (constitution IV and VI).
- Creating a new bill (no existing bill) keeps today's acceptance path, including its intermediate commit; making that path atomic is out of scope.
