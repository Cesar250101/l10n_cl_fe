import logging

from odoo import api, fields, models

from .dte_product_matcher import same_dte_article

_logger = logging.getLogger(__name__)

DTE_MATCH_METHODS = [
    ("learned", "Tarifa aprendida"),
    ("barcode", "Código de barras"),
    ("code", "Referencia interna"),
    ("name", "Nombre similar"),
    ("ai", "Inteligencia artificial"),
    ("manual", "Manual"),
]


class ProductSupplierInfo(models.Model):
    _inherit = "product.supplierinfo"

    dte_match_method = fields.Selection(DTE_MATCH_METHODS, string="Origen del calce", readonly=True, copy=False)
    dte_match_score = fields.Float(string="Puntaje del calce", digits=(3, 2), readonly=True, copy=False)
    dte_price_date = fields.Date(string="Fecha del precio (DTE)", readonly=True, copy=False)

    def _dte_takes_price(self, company, date):
        """Whether the price of a DTE of ``company`` issued on ``date`` may replace the price of this rate.

        Only the plain rate of that company: shared rates, quantity tiers, dated rates and other currencies
        are negotiated by hand, and an older document never wins over a newer one.
        """
        self.ensure_one()
        return bool(
            self.company_id == company
            and not self.min_qty
            and not self.date_start
            and not self.date_end
            and self.currency_id == company.currency_id
            and (not self.dte_price_date or (date and date >= self.dte_price_date))
        )

    @api.onchange("product_id")
    def _onchange_dte_product_id(self):
        if self.product_id:
            self.product_tmpl_id = self.product_id.product_tmpl_id

    def write(self, vals):
        """A product chosen by hand is remembered as such and copied to the received documents."""
        manual = not self.env.context.get("dte_auto_match") and ("product_id" in vals or "product_tmpl_id" in vals)
        before = {rate.id: (rate.product_tmpl_id.id, rate.product_id.id) for rate in self} if manual else {}
        result = super().write(vals)
        if manual:
            changed = self.filtered(lambda rate: before[rate.id] != (rate.product_tmpl_id.id, rate.product_id.id))
            if changed:
                changed.with_context(dte_auto_match=True).write(
                    {"dte_match_method": "manual", "dte_match_score": 1.0}
                )
                changed._propagate_to_dte_lines()
        return result

    def _dte_same_article(self, code, name):
        """Rates of this recordset for the supplier article ``code``/``name``, the ones with the code first."""
        same = self.filtered(
            lambda rate: same_dte_article(
                code, name, rate.product_code, rate.product_name or rate.product_tmpl_id.name
            )
        )
        return same.filtered(lambda rate: code and (rate.product_code or "").strip() == code) or same

    def _propagate_to_dte_lines(self):
        """Copy the product of these rates to the lines of the documents still to be accepted."""
        line_model = self.env["mail.message.dte.document.line"].sudo().with_context(dte_auto_match=True)
        for rate in self:
            domain = [
                ("document_id.state", "=", "draft"),
                ("document_id.partner_id", "child_of", rate.partner_id.commercial_partner_id.id),
            ]
            if rate.company_id:
                domain.append(("document_id.company_id", "=", rate.company_id.id))
            lines = line_model.search(domain).filtered(
                lambda line: same_dte_article(
                    rate.product_code, rate.product_name, line.dte_item_code, line.dte_item_name or line.name
                )
            )
            product = rate.product_id or rate.product_tmpl_id.product_variant_id
            lines.write(
                {"product_id": product.id, "dte_match_method": "manual", "dte_match_score": 1.0 if product else 0.0}
            )
