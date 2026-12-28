from odoo import fields, models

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
