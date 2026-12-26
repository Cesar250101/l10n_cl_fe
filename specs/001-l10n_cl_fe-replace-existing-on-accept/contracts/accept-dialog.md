# UI Contract: Accept dialog

The user-facing interface this feature exposes. UI text is in Spanish (FR-013). Wording may be refined during implementation, but the information shown and the behaviour are binding.

## Entry points

| Entry | Today | After |
|---|---|---|
| List button «Aceptar» (`views/mail_dte.xml:52-57`) | `accept_document` | `action_open_accept_wizard` → dialog |
| Form header «Aceptar» (`views/mail_dte.xml:122-127`) | `accept_document` | `action_open_accept_wizard` → dialog |
| Bulk action «Aceptar documentos» (`wizard/masive_dte_accept.xml`) | `accept_document` on all selected documents | same dialog with every selected document |
| Cron `ir_cron_auto_accept_documents` | `accept_document` | `_accept_without_dialog` (no UI) |

`accept_document()` stays as a public method that other modules and scripts call. Its behaviour without a context does not change.

## Dialog «Aceptar documentos»

1. **Replacement warning** (shown when at least one line is `replace` / `replace_paid`):
   > «Los siguientes documentos ya existen como factura de proveedor. La factura existente será reemplazada por el documento que está aceptando (se conservará el mismo registro, pero sus líneas, impuestos y totales se tomarán del XML), ya que puede corresponder a un documento importado desde el Registro de Compras (RCV) del SII, que no trae detalle de productos.»
2. **Forced post note** (shown when any line is `replace_paid`):
   > «Las facturas con pagos registrados quedarán validadas y se volverán a conciliar con los mismos pagos.»
3. **Lines table**: document (type and folio), supplier, existing bill, its state, its total, its number of lines, the action («Crear», «Solo vincular», «Reemplazar», «Reemplazar y reconciliar», «No se puede reemplazar») and the reason. Each line also shows its warnings (FR-003a):
   - «La factura pertenece al Libro de Compras <periodo> en estado <estado>.»
   - «La factura tiene líneas vinculadas a órdenes de compra que el XML no trae; esos vínculos se perderán.»
4. **«Estado del documento»** radio: «Borrador» (default) / «Validado».
5. Buttons: **«Confirmar»** (primary) / **«Cancelar»** (discard: no change, FR-006).

## Results

- Confirm returns the same `account.move` list action that `accept_document` returns today, filtered to the created or replaced bills.
- Documents that are blocked or skipped are left in `draft`, and the reason is posted on the document's chatter.
- An error on one document in an interactive batch rolls back only that document. The others are processed, and a summary notification lists the failures.
