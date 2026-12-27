import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

OUTCOMES = (
    ("create", "Crear"),
    ("link_only", "Solo vincular"),
    ("replace", "Reemplazar"),
    ("replace_paid", "Reemplazar y reconciliar"),
    ("blocked_totals", "No se puede reemplazar (totales distintos)"),
    ("blocked_multiple", "No se puede reemplazar (varias facturas)"),
    ("skip", "Omitir"),
)
NOT_ACCEPTABLE = ("blocked_totals", "blocked_multiple", "skip")
EXISTING_BILL = ("replace", "replace_paid", "link_only")


class DteAcceptWizard(models.TransientModel):
    """Accept dialog: warns about the bills that will be replaced and asks for the resulting state."""

    _name = "mail.message.dte.accept.wizard"
    _description = "Aceptar documentos recibidos"

    line_ids = fields.One2many("mail.message.dte.accept.wizard.line", "wizard_id", string="Documentos")
    post_choice = fields.Selection(
        [("draft", "Borrador"), ("posted", "Validado")],
        string="Estado del documento",
        default="draft",
        required=True,
    )
    has_replacements = fields.Boolean(compute="_compute_flags")
    has_forced_post = fields.Boolean(compute="_compute_flags")
    has_book_warnings = fields.Boolean(compute="_compute_flags")
    has_po_warnings = fields.Boolean(compute="_compute_flags")

    @api.depends("line_ids.outcome", "line_ids.book_warning", "line_ids.po_warning")
    def _compute_flags(self):
        for wizard in self:
            outcomes = set(wizard.line_ids.mapped("outcome"))
            wizard.has_replacements = bool(outcomes & {"replace", "replace_paid"})
            wizard.has_forced_post = "replace_paid" in outcomes
            wizard.has_book_warnings = any(wizard.line_ids.mapped("book_warning"))
            wizard.has_po_warnings = any(wizard.line_ids.mapped("po_warning"))

    @staticmethod
    def _document_label(document):
        return ("%s %s" % (document.document_class_id.name or "", document.number or "")).strip()

    def action_confirm(self):
        """Process the lines in two passes (no commit inside the first one).

        Pass 1 handles the documents whose bill already exists, each in its own savepoint, so a failure rolls
        back only that document. Pass 2 creates the missing bills with accept_document(), whose do_create_inv
        commits as it goes; it therefore runs after every savepoint is closed.
        """
        self.ensure_one()
        acceptable = self.line_ids.filtered(lambda line: line.outcome not in NOT_ACCEPTABLE)
        if not acceptable:
            raise UserError(
                _("Ninguno de los documentos seleccionados se puede aceptar. Revise el motivo indicado en cada línea.")
            )
        for line in self.line_ids - acceptable:
            line.document_id.message_post(body=_("No se aceptó el documento: %s") % (line.reason or ""))

        touched = self.env["account.move"]
        failures = []
        for line in acceptable.filtered(lambda line: line.outcome in EXISTING_BILL):
            document, bill, outcome = line.document_id, line.bill_id, line.outcome
            try:
                with self.env.cr.savepoint():
                    document._accept_existing_bill(outcome, bill, self.post_choice, "manual")
            except Exception as error:
                _logger.warning("Error accepting received document %s", document.id, exc_info=True)
                failures.append((document, str(error)))
                document.message_post(body=_("Error al aceptar el documento: %s") % error)
            else:
                touched |= bill

        for line in acceptable.filtered(lambda line: line.outcome == "create"):
            document = line.document_id
            try:
                document.with_context(dte_accept_post_choice=self.post_choice).accept_document()
            except Exception as error:
                _logger.warning("Error accepting received document %s", document.id, exc_info=True)
                failures.append((document, str(error)))
                continue
            if document.move_id:
                touched |= document.move_id
            else:
                failures.append((document, _("No se pudo crear la factura; revise el historial del documento.")))

        action = {
            "name": _("Facturas aceptadas"),
            "type": "ir.actions.act_window",
            "res_model": "account.move",
            "view_mode": "tree,form",
            "domain": [("id", "in", touched.ids)],
        }
        if not failures:
            return action
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Algunos documentos no se aceptaron"),
                "message": "\n".join("%s: %s" % (self._document_label(doc), error) for doc, error in failures),
                "type": "warning",
                "sticky": True,
                "next": action,
            },
        }


class DteAcceptWizardLine(models.TransientModel):
    _name = "mail.message.dte.accept.wizard.line"
    _description = "Línea de aceptación de documento recibido"

    wizard_id = fields.Many2one("mail.message.dte.accept.wizard", required=True, ondelete="cascade")
    document_id = fields.Many2one("mail.message.dte.document", string="Documento", required=True, ondelete="cascade")
    document_class_id = fields.Many2one(related="document_id.document_class_id", string="Tipo")
    number = fields.Char(related="document_id.number", string="Folio")
    supplier = fields.Char(compute="_compute_supplier", string="Proveedor")
    bill_id = fields.Many2one("account.move", string="Factura existente")
    bill_state = fields.Selection(related="bill_id.state", string="Estado factura")
    currency_id = fields.Many2one(related="bill_id.currency_id")
    bill_amount_total = fields.Monetary(related="bill_id.amount_total", string="Total factura")
    bill_line_count = fields.Integer(compute="_compute_bill_line_count", string="N° líneas")
    outcome = fields.Selection(list(OUTCOMES), string="Acción", required=True)
    reason = fields.Char(string="Motivo")
    book_warning = fields.Char(string="Libro de Compras")
    po_warning = fields.Char(string="Órdenes de compra")

    @api.depends("document_id.partner_id", "document_id.new_partner")
    def _compute_supplier(self):
        for line in self:
            line.supplier = line.document_id.partner_id.name or line.document_id.new_partner

    @api.depends("bill_id.invoice_line_ids")
    def _compute_bill_line_count(self):
        for line in self:
            line.bill_line_count = len(
                line.bill_id.invoice_line_ids.filtered(lambda move_line: move_line.display_type == "product")
            )
