import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class AccountJournal(models.Model):
    _inherit = "account.journal"

    sucursal_id = fields.Many2one("sii.sucursal", string="Sucursal",)
    sii_code = fields.Char(related="sucursal_id.sii_code", string="Código SII Sucursal", readonly=True,)
    journal_document_class_ids = fields.One2many("account.journal.sii_document_class", "journal_id", "Documents Class",)
    document_class_ids = fields.Many2many("sii.document_class", string="Document Class IDs")
    use_documents = fields.Boolean(string="Use Documents?", default="_get_default_doc",)
    company_activity_ids = fields.Many2many("partner.activities", related="company_id.company_activities_ids")
    journal_activities_ids = fields.Many2many(
        "partner.activities",
        id1="journal_id",
        id2="activities_id",
        string="Journal Turns",
        help="""Select the turns you want to \
            invoice in this Journal""",
    )
    restore_mode = fields.Boolean(string="Restore Mode", default=False,)
    default_gd_account_id = fields.Many2one('account.account', string='Default GD Account',
        company_dependent=True, domain="[('deprecated', '=', False), ('company_id', '=', current_company_id)]"
    )
    default_gr_account_id = fields.Many2one('account.account', string='Default GR Account',
        company_dependent=True, domain="[('deprecated', '=', False), ('company_id', '=', current_company_id)]"
    )
    default_comision_account_id = fields.Many2one('account.account', string='Default Comision Account',
        company_dependent=True, domain="[('deprecated', '=', False), ('company_id', '=', current_company_id)]"
    )
    use_variant_description = fields.Boolean(
        string="Usar descripción de variante",
        help="Usa el nombre del producto y sus atributos de variante como descripción por defecto de las líneas de facturas de cliente. Las descripciones editadas a mano se conservan.",
    )

    def write(self, vals):
        res = super().write(vals)
        if vals.get('use_variant_description'):
            draft_customer_moves = self.env['account.move'].search([
                ('journal_id', 'in', self.ids),
                ('state', '=', 'draft'),
                ('move_type', 'in', ('out_invoice', 'out_refund')),
            ])
            draft_customer_moves._sync_variant_descriptions()
        return res

    @api.onchange("journal_document_class_ids")
    def set_documents(self):
        self.document_class_ids = []
        for r in self.journal_document_class_ids:
            self.document_class_ids += r.sii_document_class_id

    @api.onchange("journal_activities_ids")
    def max_actecos(self):
        if len(self.journal_activities_ids) > 4:
            raise UserError("Deben Ser máximo 4 actecos por Diario, seleccione los más significativos para este diario")

    def _get_default_doc(self):
        self.ensure_one()
        if self.type == "sale" or self.type == "purchase":
            self.use_documents = True

    def name_get(self):
        res = []
        for journal in self:
            currency = journal.currency_id or journal.company_id.currency_id
            name = "{} ({})".format(journal.name, currency.name)
            if journal.sucursal_id and self.env.context.get("show_full_name", False):
                name = "{} ({})".format(name, journal.sucursal_id.name)
            res.append((journal.id, name))
        return res

    def _open_sii_rcv_wizard(self, mode):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Registro de Compras SII") if mode == "import" else _("Resumen RCV vs Libro"),
            "res_model": "sii.rcv.purchase.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_journal_id": self.id,
                "default_company_id": self.company_id.id,
                "default_mode": mode,
            },
        }

    def action_open_sii_rcv_import(self):
        return self._open_sii_rcv_wizard("import")

    def action_open_sii_rcv_summary(self):
        return self._open_sii_rcv_wizard("summary")
