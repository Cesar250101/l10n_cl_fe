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
# Import order: invoices first, then debit notes, then credit notes, so a note can find the
# document it references when both are imported in the same run.
IMPORT_PRIORITY = {56: 1, 61: 2}
# Result list order: errors first, then what changed, then what was already there.
STATE_PRIORITY = {"error": 0, "updated": 1, "created": 2, "existing": 3}
FIRST_RCV_YEAR = 2017
VIEW_XMLIDS = {
    "import": "l10n_cl_fe.view_sii_rcv_purchase_wizard_form",
    "summary": "l10n_cl_fe.view_sii_rcv_purchase_summary_form",
}


def _amount(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _rut_parts(rut, dv):
    body = re.sub(r"[^0-9]", "", str(rut or ""))
    return body.lstrip("0"), str(dv or "").strip().upper()


def _year_selection(model=None):
    return [(str(year), str(year)) for year in range(FIRST_RCV_YEAR, date.today().year + 2)]


def format_clp(amount, symbol="$"):
    """CLP without decimals and with a dot as thousands separator: 53885168 -> '$ 53.885.168'."""
    value = int(round(_amount(amount)))
    text = "{:,}".format(abs(value)).replace(",", ".")
    return "%s%s %s" % ("-" if value < 0 else "", symbol, text)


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
    # Selection, not Integer: the integer widget always groups thousands ("2.026").
    year = fields.Selection(_year_selection, string="Año", required=True, default=lambda s: str(date.today().year))
    book_source = fields.Char(string="Fuente del libro", readonly=True)
    line_ids = fields.One2many("sii.rcv.purchase.wizard.line", "wizard_id", string="Resultado", readonly=True)
    summary_line_ids = fields.One2many(
        "sii.rcv.purchase.summary.line", "wizard_id", string="Resumen", readonly=True)
    summary_html = fields.Html(string="Resumen visual", readonly=True, sanitize=False)
    import_html = fields.Html(string="Resultado visual", compute="_compute_import_html", sanitize=False)
    draft_count = fields.Integer(string="Borradores del período", readonly=True)
    draft_total = fields.Float(string="Total en borrador", readonly=True)
    created_count = fields.Integer(compute="_compute_counts", string="Creados")
    existing_count = fields.Integer(compute="_compute_counts", string="Ya existentes")
    updated_count = fields.Integer(compute="_compute_counts", string="Referencias agregadas")
    error_count = fields.Integer(compute="_compute_counts", string="Con error")

    @api.depends("line_ids.state")
    def _compute_counts(self):
        for wizard in self:
            states = wizard.line_ids.mapped("state")
            wizard.created_count = states.count("created")
            wizard.existing_count = states.count("existing")
            wizard.updated_count = states.count("updated")
            wizard.error_count = states.count("error")

    @api.depends("line_ids.state", "line_ids.amount_total")
    def _compute_import_html(self):
        for wizard in self:
            if not wizard.line_ids:
                wizard.import_html = False
                continue
            created = wizard.line_ids.filtered(lambda l: l.state == "created")
            amount = sum(
                -l.amount_total if l.doc_type_code in CREDIT_NOTE_CODES else l.amount_total for l in created)
            wizard.import_html = self.env["ir.qweb"]._render("l10n_cl_fe.sii_rcv_purchase_import_kpis", {
                "created_count": wizard.created_count,
                "existing_count": wizard.existing_count,
                "updated_count": wizard.updated_count,
                "error_count": wizard.error_count,
                "created_amount": wizard._fmt(amount),
                "period_label": wizard._period_label(),
            })

    # -- helpers -----------------------------------------------------------
    def _period(self):
        self.ensure_one()
        year = int(self.year or 0)
        if not 2000 <= year <= 2100:
            raise UserError(_("Indica un año válido."))
        return "%04d%02d" % (year, int(self.month))

    def _period_label(self):
        return "%s %s" % (dict(MONTHS).get(self.month, ""), self.year)

    def _period_bounds(self):
        year, month = int(self.year), int(self.month)
        return date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1])

    def _fmt(self, amount):
        return format_clp(amount, self.company_id.currency_id.symbol or "$")

    def _valid_firmas(self):
        today = fields.Date.context_today(self)
        return self.env["sii.firma"].sudo().search(
            [("company_ids", "=", self.company_id.id), ("state", "=", "valid"), ("active", "=", True)],
            order="priority DESC, id DESC",
        ).filtered(lambda f: not f.expire_date or f.expire_date >= today)

    def _get_firma(self):
        firmas = self._valid_firmas()
        if not firmas:
            raise UserError(_(
                "La compañía %s no tiene una firma electrónica vigente. "
                "Carga el certificado digital antes de consultar el Registro de Compras."
            ) % self.company_id.name)
        return firmas[0]

    def _client(self):
        return SiiRcvClient(self._get_firma(), self.company_id)

    @api.model
    def _window_action(self, mode, res_id=False, context=None):
        """Dialog action for the import or the summary view of this wizard."""
        context = dict(context or {}, dialog_size="extra-large", default_mode=mode)
        action = {
            "type": "ir.actions.act_window",
            "name": _("Importar Registro de Compras SII") if mode == "import" else _("Resumen RCV vs Libro de Compras"),
            "res_model": self._name,
            "view_mode": "form",
            "views": [(self.env.ref(VIEW_XMLIDS[mode]).id, "form")],
            "target": "new",
            "context": context,
        }
        if res_id:
            action["res_id"] = res_id
        return action

    def _reopen(self):
        return self._window_action(self.mode, self.id, self.env.context)

    @staticmethod
    def _summary_codes(summary):
        return [int(r["rsmnTipoDocInteger"]) for r in summary if int(r.get("rsmnTotDoc") or 0) > 0]

    def _moves_action(self, name, domain):
        return {
            "type": "ir.actions.act_window",
            "name": name,
            "res_model": "account.move",
            "view_mode": "tree,form",
            "views": [(self.env.ref("account.view_in_invoice_bill_tree").id, "tree"), (False, "form")],
            "domain": domain,
            "context": {"default_move_type": "in_invoice", "create": False},
            "target": "current",
        }

    def _draft_domain(self):
        start, end = self._period_bounds()
        return [
            ("company_id", "=", self.company_id.id),
            ("journal_id", "=", self.journal_id.id),
            ("move_type", "in", ("in_invoice", "in_refund")),
            ("state", "=", "draft"),
            ("invoice_date", ">=", start),
            ("invoice_date", "<=", end),
        ]

    def action_open_drafts(self):
        self.ensure_one()
        return self._moves_action(_("Borradores %s") % self._period_label(), self._draft_domain())

    def action_open_created_moves(self):
        self.ensure_one()
        moves = self.line_ids.filtered(lambda l: l.state == "created").mapped("move_id")
        return self._moves_action(_("Documentos creados desde el SII"), [("id", "in", moves.ids)])

    # -- import ------------------------------------------------------------
    def action_import(self):
        self.ensure_one()
        period = self._period()
        with self._client() as client:
            self._import_documents(client, period, client.get_summary(period))
        return self._reopen()

    def _import_documents(self, client, period, summary):
        """Create the missing bills of the period and keep one result line per SII document."""
        documents = []
        for code in self._summary_codes(summary):
            documents += [(code, row) for row in client.get_purchase_detail(period, code)]
        documents.sort(key=lambda doc: IMPORT_PRIORITY.get(doc[0], 0))
        # The SII files a document in the period it was received, which may not be the month of its
        # date: the book must use that same period, so every imported bill gets it.
        book_period = self._book_period(period, create=bool(documents))
        results = [self._import_row(code, row, book_period) for code, row in documents]
        self.write({"line_ids": [(5, 0, 0)] + [(0, 0, vals) for vals in results], "mode": "import"})

    def _sync_period(self):
        """Scheduled sync: import the period and compare it with the book in a single SII session.

        Returns ``(mismatched_types, diff_amount)``: document types whose count or total differs, and the
        sum of the absolute total differences of those types.
        """
        self.ensure_one()
        period = self._period()
        with self._client() as client:
            summary = client.get_summary(period)
            self._import_documents(client, period, summary)
        self._write_summary(summary, period)
        mismatched, amount = 0, 0.0
        currency = self.company_id.currency_id
        for line in self.summary_line_ids:
            diff = currency.round(line.diff_total)
            if diff or line.diff_count:
                mismatched += 1
                amount += abs(diff)
        return mismatched, amount

    def _doc_type_label(self, code):
        doc_class = self.env["sii.document_class"].search([("sii_code", "=", code)], limit=1)
        return "%s · %s" % (code, doc_class.name) if doc_class else str(code)

    def _import_row(self, code, row, book_period=None):
        body, dv = _rut_parts(row.get("detRutDoc"), row.get("detDvDoc"))
        vals = {
            "doc_type_code": code,
            "doc_type_label": self._doc_type_label(code),
            "folio": int(row.get("detNroDoc") or 0),
            "partner_rut": "%s-%s" % (body, dv),
            "partner_name": row.get("detRznSoc"),
            "amount_total": _amount(row.get("detMntTotal")),
        }
        try:
            vals["date"] = datetime.strptime(row.get("detFchDoc") or "", "%d/%m/%Y").date()
        except ValueError:
            vals.update(state="error", message=_("Fecha inválida: %s") % row.get("detFchDoc"))
        else:
            try:
                with self.env.cr.savepoint():
                    move, state = self._get_or_create_move(code, row, vals)
                    if book_period and not move.periodo_libro:
                        # Never overwrite a period the user already assigned.
                        move.periodo_libro = book_period
                vals.update(state=state, move_id=move.id)
                if state == "updated":
                    vals["message"] = _("Se agregó la referencia al documento original.")
            except UserError as error:
                vals.update(state="error", message=str(error.args[0] if error.args else error))
            except Exception as error:  # one bad row must not abort the others
                _logger.exception("RCV purchase import failed for document %s/%s", code, vals["folio"])
                vals.update(state="error", message=str(error))
        vals["state_priority"] = STATE_PRIORITY[vals["state"]]
        return vals

    @staticmethod
    def _vat_variants(body, dv):
        return list({"CL%s%s" % (body, dv), "CL%s%s" % (body.zfill(8), dv)})

    def _find_move(self, code, folio, vats, move_types=("in_invoice", "in_refund"), exclude_cancel=False):
        domain = [
            ("company_id", "=", self.company_id.id),
            ("move_type", "in", move_types),
            ("document_class_id.sii_code", "=", code),
            ("sii_document_number", "=", folio),
            ("commercial_partner_id.vat", "in", vats),
        ]
        if exclude_cancel:
            domain.append(("state", "!=", "cancel"))
        return self.env["account.move"].search(domain, limit=1)

    @staticmethod
    def _reference_of(row):
        """(document type code, folio) referenced by an RCV row, or None (RCV sends 0 / null)."""
        ref_code = int(row.get("detTipoDocRef") or 0)
        ref_folio = re.sub(r"[^0-9]", "", str(row.get("detFolioDocRef") or ""))
        if not ref_code or not ref_folio:
            return None
        return ref_code, int(ref_folio)

    def _reference_values(self, row, vats, move_type, move_date):
        """Values for `referencias` and `reversed_entry_id` from the RCV reference of a note."""
        reference = self._reference_of(row)
        if not reference:
            return {}
        ref_code, ref_folio = reference
        ref_class = self.env["sii.document_class"].search([("sii_code", "=", ref_code)], limit=1)
        original = self._find_move(ref_code, ref_folio, vats, ("in_invoice",), exclude_cancel=True)
        values = {"referencias": [(0, 0, {
            "origen": str(ref_folio),
            "sii_referencia_TpoDocRef": ref_class.id or False,
            "fecha_documento": original.invoice_date or move_date,
        })]}
        if original and move_type == "in_refund":
            values["reversed_entry_id"] = original.id
        return values

    def _backfill_reference(self, move, row, vats):
        """Add the missing RCV reference to an existing document. True when something was written."""
        if move.referencias:
            return False
        values = self._reference_values(row, vats, move.move_type, move.invoice_date or move.date)
        if not values:
            return False
        if move.reversed_entry_id:
            values.pop("reversed_entry_id", None)
        move.write(values)
        return True

    def _get_or_create_move(self, code, row, vals):
        body, dv = _rut_parts(row.get("detRutDoc"), row.get("detDvDoc"))
        vats = self._vat_variants(body, dv)
        existing = self._find_move(code, vals["folio"], vats)
        if existing:
            return existing, "updated" if self._backfill_reference(existing, row, vats) else "existing"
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
        move_type = "in_refund" if code in CREDIT_NOTE_CODES else "in_invoice"
        move_vals = {
            "move_type": move_type,
            "journal_id": journal.id,
            "company_id": self.company_id.id,
            "partner_id": partner.id,
            "invoice_date": vals["date"],
            "date": vals["date"],
            "document_class_id": doc_class.id,
            "sii_document_number": vals["folio"],
            "invoice_line_ids": lines,
        }
        move_vals.update(self._reference_values(row, vats, move_type, vals["date"]))
        move = self.env["account.move"].with_company(self.company_id).create(move_vals)
        difference = self.company_id.currency_id.round(vals["amount_total"] - move.amount_total)
        if difference:
            # IVA no recuperable / other taxes not broken down by the RCV: keep the SII total.
            move.write({"invoice_line_ids": [
                self._line(_("%s - otros impuestos / IVA no recuperable") % label, difference, account)]})
        return move, "created"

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
        self._write_summary(summary, period)
        self.summary_html = self._render_summary()
        return self._reopen()

    def _write_summary(self, summary, period):
        """Per document type comparison between the SII summary and the purchase book."""
        rcv = {}
        for row in summary:
            code = int(row.get("rsmnTipoDocInteger") or 0)
            rcv[code] = {
                "rcv_count": int(row.get("rsmnTotDoc") or 0),
                "rcv_exempt": _amount(row.get("rsmnMntExe")),
                "rcv_net": _amount(row.get("rsmnMntNeto")),
                "rcv_tax": _amount(row.get("rsmnMntIVA")),
                "rcv_tax_no_rec": _amount(row.get("rsmnMntIVANoRec")),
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
        drafts = self.env["account.move"].search(self._draft_domain())
        self.write({
            "summary_line_ids": [(5, 0, 0)] + lines,
            "book_source": source,
            "mode": "summary",
            "draft_count": len(drafts),
            "draft_total": sum(-m.amount_total if m.move_type == "in_refund" else m.amount_total for m in drafts),
        })

    def _render_summary(self):
        """Summary HTML: status banner, KPI cards and the two comparison tables."""
        rows, totals = [], dict.fromkeys(
            ("rcv_count", "book_count", "rcv_total", "book_total", "diff", "exempt", "net", "tax", "tax_no_rec"), 0)
        diff_count = 0
        for line in self.summary_line_ids:
            # Credit notes subtract: the SII reports them positive, the book negative.
            sign = -1 if line.doc_type_code in CREDIT_NOTE_CODES else 1
            rcv_total = sign * abs(line.rcv_total)
            diff = self.company_id.currency_id.round(rcv_total - line.book_total)
            row = {
                "label": "%s · %s" % (line.doc_type_code, line.doc_type_name),
                "rcv_count": line.rcv_count,
                "book_count": line.book_count,
                "rcv_total": rcv_total,
                "book_total": line.book_total,
                "diff": diff,
                "ok": not diff and not line.diff_count,
                "exempt": sign * abs(line.rcv_exempt),
                "net": sign * abs(line.rcv_net),
                "tax": sign * abs(line.rcv_tax),
                "tax_no_rec": sign * abs(line.rcv_tax_no_rec),
            }
            rows.append(row)
            for key in totals:
                totals[key] += row[key]
            diff_count += abs(line.diff_count)
        mismatched = len([r for r in rows if not r["ok"]])
        return self.env["ir.qweb"]._render("l10n_cl_fe.sii_rcv_purchase_summary", {
            "fmt": self._fmt,
            "rows": rows,
            "totals": totals,
            "status_ok": not mismatched,
            "mismatched": mismatched,
            "diff_count": diff_count,
            "diff_amount": totals["diff"],
            "period_label": self._period_label(),
            "book_source": self.book_source,
            "draft_count": self.draft_count,
            "draft_total": self.draft_total,
        })

    def _book_summary(self, period):
        rows = self._purchase_book_rows(period)
        if rows is not None:
            return self._group_book_rows(rows), _("Libro de Compras (l10n_cl_libros_contables), período %s") % period
        return self._group_moves(period), _("Facturas de proveedor publicadas con fecha de factura en %s") % period

    def _purchase_book_rows(self, period):
        """Rows of the purchase book report when that module and the book period exist, else None."""
        if "l10n_cl.purchase.book.wizard" not in self.env:
            return None
        periodo = self._book_period(period)
        if not periodo:
            return None
        return self.env["l10n_cl.purchase.book.wizard"].with_company(self.company_id).get_purchase_book_data(periodo.id)

    def _book_period(self, period, create=False):
        """Book period record (``simple_api_base_service.periodolibro``) named ``period``.

        Book periods are usually created once and shared by every company, so the lookup prefers the
        wizard's company, then a period without company, then any company. With ``create``, a missing
        period is created without company. Empty when the book period modules are not installed.
        """
        if "simple_api_base_service.periodolibro" not in self.env:
            return None
        if "periodo_libro" not in self.env["account.move"]._fields:
            return None
        Period = self.env["simple_api_base_service.periodolibro"].sudo()
        periods = Period.search([("name", "=", period)], order="id")
        for candidate in (
                periods.filtered(lambda p: p.company_id == self.company_id),
                periods.filtered(lambda p: not p.company_id),
                periods):
            if candidate:
                return candidate[:1]
        if create:
            return Period.create({"name": period, "company_id": False})
        return Period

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
    _order = "state_priority, doc_type_code, folio"

    wizard_id = fields.Many2one("sii.rcv.purchase.wizard", required=True, ondelete="cascade")
    doc_type_code = fields.Integer(string="Código")
    doc_type_label = fields.Char(string="Tipo")
    folio = BigInt(string="Folio")
    folio_label = fields.Char(string="N° Folio", compute="_compute_folio_label")
    partner_rut = fields.Char(string="RUT")
    partner_name = fields.Char(string="Proveedor")
    date = fields.Date(string="Fecha")
    currency_id = fields.Many2one(related="wizard_id.company_id.currency_id")
    amount_total = fields.Monetary(string="Total", currency_field="currency_id")
    state = fields.Selection(
        [("created", "Creado"), ("existing", "Ya existe"), ("updated", "Referencia agregada"), ("error", "Error")],
        string="Estado")
    state_priority = fields.Integer()
    message = fields.Char(string="Mensaje")
    move_id = fields.Many2one("account.move", string="Factura")

    @api.depends("folio")
    def _compute_folio_label(self):
        # Folios are identifiers: show them without thousands separators.
        for line in self:
            line.folio_label = str(line.folio or "")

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
    rcv_tax_no_rec = fields.Float(string="RCV IVA no recuperable")
    rcv_total = fields.Float(string="RCV Total")
    book_count = fields.Integer(string="Libro N°")
    book_untaxed = fields.Float(string="Libro Neto")
    book_tax = fields.Float(string="Libro IVA")
    book_total = fields.Float(string="Libro Total")
    diff_count = fields.Integer(string="Dif. N°")
    diff_total = fields.Float(string="Dif. Total")
