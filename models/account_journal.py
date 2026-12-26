import logging

from dateutil.relativedelta import relativedelta

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools.misc import format_datetime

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

    # Last scheduled comparison between the SII Registro de Compras and the purchase book (current month).
    sii_rcv_period = fields.Char(string="Período RCV comparado", readonly=True, copy=False)
    sii_rcv_diff_types = fields.Integer(string="Tipos con diferencia RCV", readonly=True, copy=False)
    sii_rcv_diff_amount = fields.Float(string="Diferencia RCV vs Libro", readonly=True, copy=False)
    sii_rcv_checked_at = fields.Datetime(string="Última consulta RCV", readonly=True, copy=False)
    sii_rcv_error = fields.Char(string="Error consulta RCV", readonly=True, copy=False)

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
        return self.env["sii.rcv.purchase.wizard"]._window_action(mode, context={
            "default_journal_id": self.id,
            "default_company_id": self.company_id.id,
        })

    def action_open_sii_rcv_import(self):
        return self._open_sii_rcv_wizard("import")

    def action_open_sii_rcv_summary(self):
        return self._open_sii_rcv_wizard("summary")

    # -- scheduled RCV sync ---------------------------------------------------
    @api.model
    def _cron_sii_rcv_sync(self):
        """Import the SII Registro de Compras (previous and current month) and store the book difference.

        One purchase journal per active company: the first one that uses documents.
        """
        # Every company is synced, whatever companies the cron user is allowed to switch to.
        journals = self.sudo().search(
            [("type", "=", "purchase"), ("use_documents", "=", True), ("company_id.active", "=", True)],
            order="company_id, sequence, id")
        companies = set()
        for journal in journals:
            if journal.company_id.id in companies:
                continue
            companies.add(journal.company_id.id)
            # No commit here: ir.cron commits at the end and each period runs in its own savepoint.
            journal._sii_rcv_sync()

    def _sii_rcv_sync(self):
        self.ensure_one()
        wizard_model = self.env["sii.rcv.purchase.wizard"].with_company(self.company_id)
        today = fields.Date.context_today(self)
        snapshot = {}
        for day in (today - relativedelta(months=1), today):
            wizard = wizard_model.create({
                "mode": "import",
                "company_id": self.company_id.id,
                "journal_id": self.id,
                "month": str(day.month),
                "year": str(day.year),
            })
            if not wizard._valid_firmas():
                return False
            values = {
                "sii_rcv_period": wizard._period_label(),
                "sii_rcv_checked_at": fields.Datetime.now(),
                "sii_rcv_error": False,
            }
            try:
                with self.env.cr.savepoint():
                    values["sii_rcv_diff_types"], values["sii_rcv_diff_amount"] = wizard._sync_period()
            except Exception as error:  # noqa: BLE001 - a failing company must not stop the others
                _logger.exception("RCV sync failed for journal %s, period %s", self.id, wizard._period())
                values["sii_rcv_error"] = str(error.args[0] if error.args else error)[:250]
            if day == today:
                snapshot = values
        self.write(snapshot)
        return True

    def _fill_sale_purchase_dashboard_data(self, dashboard_data):
        super()._fill_sale_purchase_dashboard_data(dashboard_data)
        for journal in self.filtered(lambda j: j.type == "purchase" and j.sii_rcv_checked_at):
            currency = journal.currency_id or journal.company_id.currency_id
            dashboard_data[journal.id].update({
                "sii_rcv_period": journal.sii_rcv_period,
                "sii_rcv_diff_types": journal.sii_rcv_diff_types,
                "sii_rcv_diff_amount": currency.format(journal.sii_rcv_diff_amount),
                "sii_rcv_error": journal.sii_rcv_error or False,
                "sii_rcv_checked_at": format_datetime(self.env, journal.sii_rcv_checked_at),
            })
