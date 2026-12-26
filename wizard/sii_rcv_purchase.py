import calendar
import logging
import re
from datetime import date, datetime

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..models.bigint import BigInt
from ..models.sii_rcv_client import SiiRcvClient

_logger = logging.getLogger(__name__)

MONTHS = [
    ("1", "Enero"), ("2", "Febrero"), ("3", "Marzo"), ("4", "Abril"), ("5", "Mayo"), ("6", "Junio"),
    ("7", "Julio"), ("8", "Agosto"), ("9", "Septiembre"), ("10", "Octubre"), ("11", "Noviembre"),
    ("12", "Diciembre"),
]
CREDIT_NOTE_CODES = (61,)


def _amount(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _rut_parts(rut, dv):
    body = re.sub(r"[^0-9]", "", str(rut or ""))
    return body.lstrip("0"), str(dv or "").strip().upper()


class SiiRcvPurchaseWizard(models.TransientModel):
    _name = "sii.rcv.purchase.wizard"
    _description = "Registro de Compras SII"

    def _default_journal(self):
        journal_id = self.env.context.get("default_journal_id")
        if journal_id:
            return self.env["account.journal"].browse(journal_id)
        return self.env["account.journal"].search(
            [("type", "=", "purchase"), ("company_id", "=", self.env.company.id)], limit=1)

    mode = fields.Selection([("import", "Importar"), ("summary", "Resumen")], default="import", required=True)
    company_id = fields.Many2one("res.company", string="Compañía", required=True, default=lambda s: s.env.company)
    journal_id = fields.Many2one(
        "account.journal", string="Diario", required=True, default=_default_journal,
        domain="[('type', '=', 'purchase'), ('company_id', '=', company_id)]",
    )
    month = fields.Selection(MONTHS, string="Mes", required=True, default=lambda s: str(date.today().month))
    year = fields.Integer(string="Año", required=True, default=lambda s: date.today().year)
    book_source = fields.Char(string="Fuente del libro", readonly=True)
    line_ids = fields.One2many("sii.rcv.purchase.wizard.line", "wizard_id", string="Resultado", readonly=True)
    summary_line_ids = fields.One2many(
        "sii.rcv.purchase.summary.line", "wizard_id", string="Resumen", readonly=True)
    created_count = fields.Integer(compute="_compute_counts", string="Creados")
    existing_count = fields.Integer(compute="_compute_counts", string="Ya existentes")
    error_count = fields.Integer(compute="_compute_counts", string="Con error")

    @api.depends("line_ids.state")
    def _compute_counts(self):
        for wizard in self:
            states = wizard.line_ids.mapped("state")
            wizard.created_count = states.count("created")
            wizard.existing_count = states.count("existing")
            wizard.error_count = states.count("error")

    # -- helpers -----------------------------------------------------------
    def _period(self):
        self.ensure_one()
        if not 2000 <= self.year <= 2100:
            raise UserError(_("Indique un año válido."))
        return "%04d%02d" % (self.year, int(self.month))

    def _get_firma(self):
        today = fields.Date.context_today(self)
        firmas = self.env["sii.firma"].sudo().search(
            [("company_ids", "=", self.company_id.id), ("state", "=", "valid"), ("active", "=", True)],
            order="priority DESC, id DESC",
        ).filtered(lambda f: not f.expire_date or f.expire_date >= today)
        if not firmas:
            raise UserError(_(
                "La compañía %s no tiene una firma electrónica vigente. "
                "Cargue el certificado digital antes de consultar el Registro de Compras."
            ) % self.company_id.name)
        return firmas[0]

    def _client(self):
        return SiiRcvClient(self._get_firma(), self.company_id)

    def _reopen(self):
        return {
            "type": "ir.actions.act_window",
            "name": _("Registro de Compras SII"),
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "new",
            "context": dict(self.env.context),
        }

    @staticmethod
    def _summary_codes(summary):
        return [int(r["rsmnTipoDocInteger"]) for r in summary if int(r.get("rsmnTotDoc") or 0) > 0]

    # -- import ------------------------------------------------------------
    def action_import(self):
        self.ensure_one()
        period = self._period()
        documents = []
        with self._client() as client:
            for code in self._summary_codes(client.get_summary(period)):
                documents += [(code, row) for row in client.get_purchase_detail(period, code)]
        results = [self._import_row(code, row) for code, row in documents]
        self.write({"line_ids": [(5, 0, 0)] + [(0, 0, vals) for vals in results], "mode": "import"})
        return self._reopen()

    def _import_row(self, code, row):
        body, dv = _rut_parts(row.get("detRutDoc"), row.get("detDvDoc"))
        vals = {
            "doc_type_code": code,
            "folio": int(row.get("detNroDoc") or 0),
            "partner_rut": "%s-%s" % (body, dv),
            "partner_name": row.get("detRznSoc"),
            "amount_total": _amount(row.get("detMntTotal")),
        }
        try:
            vals["date"] = datetime.strptime(row.get("detFchDoc") or "", "%d/%m/%Y").date()
        except ValueError:
            vals.update(state="error", message=_("Fecha inválida: %s") % row.get("detFchDoc"))
            return vals
        try:
            with self.env.cr.savepoint():
                move, created = self._get_or_create_move(code, row, vals)
            vals.update(state="created" if created else "existing", move_id=move.id)
        except UserError as error:
            vals.update(state="error", message=str(error.args[0] if error.args else error))
        except Exception as error:  # one bad row must not abort the others
            _logger.exception("RCV purchase import failed for document %s/%s", code, vals["folio"])
            vals.update(state="error", message=str(error))
        return vals

    @staticmethod
    def _vat_variants(body, dv):
        return list({"CL%s%s" % (body, dv), "CL%s%s" % (body.zfill(8), dv)})

    def _find_move(self, code, folio, vats):
        return self.env["account.move"].search([
            ("company_id", "=", self.company_id.id),
            ("move_type", "in", ("in_invoice", "in_refund")),
            ("document_class_id.sii_code", "=", code),
            ("sii_document_number", "=", folio),
            ("commercial_partner_id.vat", "in", vats),
        ], limit=1)

    def _get_or_create_move(self, code, row, vals):
        body, dv = _rut_parts(row.get("detRutDoc"), row.get("detDvDoc"))
        vats = self._vat_variants(body, dv)
        existing = self._find_move(code, vals["folio"], vats)
        if existing:
            return existing, False
        doc_class = self.env["sii.document_class"].search([("sii_code", "=", code)], limit=1)
        if not doc_class:
            raise UserError(_("No existe el tipo de documento SII %s.") % code)
        journal = self.journal_id
        if journal.document_class_ids and doc_class not in journal.document_class_ids:
            raise UserError(_("El diario %s no admite el tipo de documento %s.") % (journal.name, doc_class.name))
        account = journal.default_account_id
        if not account:
            raise UserError(_("El diario %s no tiene cuenta por defecto.") % journal.name)
        partner = self._get_or_create_partner(body, dv, vats, row.get("detRznSoc"))
        label = _("Registro de Compras SII %s N° %s") % (code, vals["folio"])
        net, exempt = _amount(row.get("detMntNeto")), _amount(row.get("detMntExe"))
        lines = []
        if net:
            iva = self._purchase_iva_tax() if _amount(row.get("detMntIVA")) else self.env["account.tax"]
            lines.append(self._line(label, net, account, iva))
        if exempt:
            lines.append(self._line(label, exempt, account, self._purchase_exempt_tax()))
        move = self.env["account.move"].with_company(self.company_id).create({
            "move_type": "in_refund" if code in CREDIT_NOTE_CODES else "in_invoice",
            "journal_id": journal.id,
            "company_id": self.company_id.id,
            "partner_id": partner.id,
            "invoice_date": vals["date"],
            "date": vals["date"],
            "document_class_id": doc_class.id,
            "sii_document_number": vals["folio"],
            "invoice_line_ids": lines,
        })
        difference = self.company_id.currency_id.round(vals["amount_total"] - move.amount_total)
        if difference:
            # IVA no recuperable / other taxes not broken down by the RCV: keep the SII total.
            move.write({"invoice_line_ids": [
                self._line(_("%s - otros impuestos / IVA no recuperable") % label, difference, account)]})
        return move, True

    @staticmethod
    def _line(name, amount, account, taxes=None):
        return (0, 0, {
            "name": name,
            "quantity": 1,
            "price_unit": amount,
            "account_id": account.id,
            "tax_ids": [(6, 0, taxes.ids if taxes else [])],
        })

    def _purchase_iva_tax(self):
        taxes = self.env["account.tax"].search([
            ("company_id", "=", self.company_id.id),
            ("type_tax_use", "=", "purchase"),
            ("amount_type", "=", "percent"),
            ("amount", "=", 19),
            ("sii_code", "=", 14),
            ("price_include", "=", False),
            ("activo_fijo", "=", False),
        ], order="sequence, id")
        tax = taxes.filtered(
            lambda t: not t.ind_exe and not any(t.invoice_repartition_line_ids.mapped("credec")))[:1]
        if not tax:
            raise UserError(_("La compañía %s no tiene el impuesto IVA 19%% de compras.") % self.company_id.name)
        return tax

    def _purchase_exempt_tax(self):
        return self.env["account.tax"].search([
            ("company_id", "=", self.company_id.id),
            ("type_tax_use", "=", "purchase"),
            ("amount", "=", 0),
            ("sii_code", "=", 0),
        ], order="sequence, id", limit=1)

    def _get_or_create_partner(self, body, dv, vats, name):
        Partner = self.env["res.partner"]
        base = [("active", "=", True), ("parent_id", "=", False), ("vat", "in", vats)]
        partner = Partner.search(base + [("company_id", "=", self.company_id.id)], limit=1)
        if not partner:
            partner = Partner.search(base + [("company_id", "=", False)], limit=1)
        if partner:
            return partner
        padded = (body + dv).zfill(9)
        rut_type = self.env.ref("l10n_cl_fe.dt_RUT", raise_if_not_found=False)
        responsibility = self.env.ref("l10n_cl_fe.res_IVARI", raise_if_not_found=False)
        country = self.env.ref("base.cl", raise_if_not_found=False)
        return Partner.with_company(self.company_id).create({
            "name": name or padded,
            "vat": "CL%s" % padded,
            "document_number": "%s.%s.%s-%s" % (padded[0:2], padded[2:5], padded[5:8], padded[-1]),
            "document_type_id": rut_type.id if rut_type else False,
            "responsability_id": responsibility.id if responsibility else False,
            "country_id": country.id if country else False,
            "company_type": "company",
            "company_id": self.company_id.id,
        })

    # -- summary -----------------------------------------------------------
    def action_summary(self):
        self.ensure_one()
        period = self._period()
        with self._client() as client:
            summary = client.get_summary(period)
        rcv = {}
        for row in summary:
            code = int(row.get("rsmnTipoDocInteger") or 0)
            rcv[code] = {
                "rcv_count": int(row.get("rsmnTotDoc") or 0),
                "rcv_exempt": _amount(row.get("rsmnMntExe")),
                "rcv_net": _amount(row.get("rsmnMntNeto")),
                "rcv_tax": _amount(row.get("rsmnMntIVA")),
                "rcv_total": _amount(row.get("rsmnMntTotal")),
            }
        book, source = self._book_summary(period)
        doc_classes = self.env["sii.document_class"].search([("sii_code", "in", list(set(rcv) | set(book)))])
        names = {dc.sii_code: dc.name for dc in doc_classes}
        lines = []
        for code in sorted(set(rcv) | set(book)):
            r = rcv.get(code, {})
            b = book.get(code, {})
            if not r.get("rcv_count") and not b.get("book_count"):
                continue
            rcv_total, book_total = r.get("rcv_total", 0.0), b.get("book_total", 0.0)
            if code in CREDIT_NOTE_CODES:
                diff_total = abs(rcv_total) - abs(book_total)
            else:
                diff_total = rcv_total - book_total
            values = {"doc_type_code": code, "doc_type_name": names.get(code) or str(code)}
            values.update(r)
            values.update(b)
            values.update({
                "diff_count": r.get("rcv_count", 0) - b.get("book_count", 0),
                "diff_total": diff_total,
            })
            lines.append((0, 0, values))
        self.write({"summary_line_ids": [(5, 0, 0)] + lines, "book_source": source, "mode": "summary"})
        return self._reopen()

    def _book_summary(self, period):
        rows = self._purchase_book_rows(period)
        if rows is not None:
            return self._group_book_rows(rows), _("Libro de Compras (l10n_cl_libros_contables), período %s") % period
        return self._group_moves(period), _("Facturas de proveedor publicadas con fecha de factura en %s") % period

    def _purchase_book_rows(self, period):
        """Rows of the purchase book report when that module and the book period exist, else None."""
        if "l10n_cl.purchase.book.wizard" not in self.env or "periodo_libro" not in self.env["account.move"]._fields:
            return None
        if "simple_api_base_service.periodolibro" not in self.env:
            return None
        periodo = self.env["simple_api_base_service.periodolibro"].search(
            [("name", "=", period), ("company_id", "=", self.company_id.id)], limit=1)
        if not periodo:
            return None
        return self.env["l10n_cl.purchase.book.wizard"].with_company(self.company_id).get_purchase_book_data(periodo.id)

    def _group_book_rows(self, rows):
        names = {dc.name: dc.sii_code for dc in self.env["sii.document_class"].search([])}
        result = {}
        for row in rows:
            code = names.get(row.get("document_type"), 0)
            self._add_book(result, code, row.get("amount_untaxed"), row.get("amount_tax"), row.get("amount_total"))
        return result

    def _group_moves(self, period):
        year, month = int(period[:4]), int(period[4:])
        moves = self.env["account.move"].search([
            ("company_id", "=", self.company_id.id),
            ("move_type", "in", ("in_invoice", "in_refund")),
            ("state", "=", "posted"),
            ("invoice_date", ">=", date(year, month, 1)),
            ("invoice_date", "<=", date(year, month, calendar.monthrange(year, month)[1])),
        ])
        result = {}
        for move in moves:
            sign = -1 if move.move_type == "in_refund" else 1
            self._add_book(result, move.document_class_id.sii_code or 0,
                           sign * move.amount_untaxed, sign * move.amount_tax, sign * move.amount_total)
        return result

    @staticmethod
    def _add_book(result, code, untaxed, tax, total):
        values = result.setdefault(code, {"book_count": 0, "book_untaxed": 0.0, "book_tax": 0.0, "book_total": 0.0})
        values["book_count"] += 1
        values["book_untaxed"] += _amount(untaxed)
        values["book_tax"] += _amount(tax)
        values["book_total"] += _amount(total)


class SiiRcvPurchaseWizardLine(models.TransientModel):
    _name = "sii.rcv.purchase.wizard.line"
    _description = "Resultado de importación del Registro de Compras SII"
    _order = "state, doc_type_code, folio"

    wizard_id = fields.Many2one("sii.rcv.purchase.wizard", required=True, ondelete="cascade")
    doc_type_code = fields.Integer(string="Tipo")
    folio = BigInt(string="Folio")
    partner_rut = fields.Char(string="RUT")
    partner_name = fields.Char(string="Razón social")
    date = fields.Date(string="Fecha")
    amount_total = fields.Float(string="Total")
    state = fields.Selection(
        [("created", "Creado"), ("existing", "Ya existe"), ("error", "Error")], string="Estado")
    message = fields.Char(string="Mensaje")
    move_id = fields.Many2one("account.move", string="Factura")

    def action_open_move(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "res_model": "account.move",
            "res_id": self.move_id.id,
            "view_mode": "form",
            "target": "current",
        }


class SiiRcvPurchaseSummaryLine(models.TransientModel):
    _name = "sii.rcv.purchase.summary.line"
    _description = "Resumen RCV vs Libro de Compras"
    _order = "doc_type_code"

    wizard_id = fields.Many2one("sii.rcv.purchase.wizard", required=True, ondelete="cascade")
    doc_type_code = fields.Integer(string="Tipo")
    doc_type_name = fields.Char(string="Documento")
    rcv_count = fields.Integer(string="RCV N°")
    rcv_exempt = fields.Float(string="RCV Exento")
    rcv_net = fields.Float(string="RCV Neto")
    rcv_tax = fields.Float(string="RCV IVA")
    rcv_total = fields.Float(string="RCV Total")
    book_count = fields.Integer(string="Libro N°")
    book_untaxed = fields.Float(string="Libro Neto")
    book_tax = fields.Float(string="Libro IVA")
    book_total = fields.Float(string="Libro Total")
    diff_count = fields.Integer(string="Dif. N°")
    diff_total = fields.Float(string="Dif. Total")
