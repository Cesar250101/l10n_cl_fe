import decimal
import logging
from datetime import date, datetime, timedelta
import pytz
from six import string_types
from collections import defaultdict
from odoo import api, fields, models, tools, Command
from odoo.exceptions import UserError
from odoo.tools.translate import _


class CafNotFoundError(Exception):
    pass
from odoo.tools.misc import formatLang, format_date, get_lang
from odoo.tools import frozendict
from markupsafe import Markup, escape
from contextlib import ExitStack, contextmanager
from .bigint import BigInt
from ..tools.sii_text import sii_sanitize_record_payload
import re

_logger = logging.getLogger(__name__)


try:
    from facturacion_electronica import facturacion_electronica as fe
    from facturacion_electronica import clase_util as util
except Exception as e:
    _logger.warning("Problema al cargar Facturación electrónica: %s" % str(e))
try:
    from io import BytesIO
except ImportError:
    _logger.warning("no se ha cargado io")
try:
    import pdf417gen
except ImportError:
    _logger.warning("Cannot import pdf417gen library")
try:
    import base64
except ImportError:
    _logger.warning("Cannot import base64 library")
try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError:
    _logger.warning("no se ha cargado PIL")


tz_stgo = pytz.timezone("America/Santiago")


class Referencias(models.Model):
    _name = "account.move.referencias"
    _description = "Línea de referencia de Documentos DTE"

    origen = fields.Char(string="Origin",)
    sii_referencia_TpoDocRef = fields.Many2one("sii.document_class", string="SII Reference Document Type",)
    sii_referencia_CodRef = fields.Selection(
        [("1", "Anula Documento de Referencia"), ("2", "Corrige texto Documento Referencia"), ("3", "Corrige montos")],
        string="SII Reference Code",
    )
    motivo = fields.Char(string="Motivo",)
    move_id = fields.Many2one("account.move", ondelete="cascade", index=True, copy=False, string="Documento",)
    fecha_documento = fields.Date(string="Fecha Documento", required=True,)
    sequence = fields.Integer(string="Secuencia", default=1,)

    _order = "sequence ASC"


class AccountMove(models.Model):
    _inherit = "account.move"

    def get_barcode_img(self, columns=13, ratio=3, xml=False):
        barcodefile = BytesIO()
        if not xml:
            xml = self.sii_barcode
        image = self.pdf417bc(xml, columns, ratio)
        image.save(barcodefile, "PNG")
        data = barcodefile.getvalue()
        return base64.b64encode(data)

    def _get_barcode_img(self):
        for r in self:
            sii_barcode_img = False
            if r.sii_barcode:
                sii_barcode_img = r.get_barcode_img()
            r.sii_barcode_img = sii_barcode_img

    @api.onchange("use_documents")
    def get_dc_ids(self):
        for r in self:
            r.document_class_ids = self.env['sii.document_class']
            if not self.is_invoice():
                r.journal_document_class_id = False
                r.document_class_id = False
                continue
            dc_type = ["invoice", "invoice_in"]
            if r.use_documents and r.move_type == "in_invoice":
                dc_type = ["invoice_in"]
            elif r.move_type in ['in_refund', 'out_refund']:
                dc_type = ["credit_note", "debit_note"]
            if r.use_documents and not r.journal_document_class_id:
                r.journal_document_class_id = self.env["account.journal.sii_document_class"].search(
                    [("journal_id", "=", r.journal_id.id), ("sii_document_class_id.document_type", "in", dc_type),], limit=1
                )
                r.document_class_id = r.journal_document_class_id.sii_document_class_id
            if not r.use_documents and r.move_type in ["in_invoice", "in_refund"]:
                for dc in r.journal_id.document_class_ids:
                    if dc.document_type in dc_type:
                        r.document_class_ids += dc
            else:
                jdc_ids = self.env["account.journal.sii_document_class"].search(
                    [("journal_id", "=", r.journal_id.id),
                     ("sii_document_class_id.document_type", "in", dc_type),]
                )
                for dc in jdc_ids:
                    r.document_class_ids += dc.sii_document_class_id

    document_class_ids = fields.Many2many(
        "sii.document_class", compute="get_dc_ids", string="Available Document Classes",
        check_company=True,
    )
    journal_document_class_id = fields.Many2one(
        "account.journal.sii_document_class",
        string="Documents Type",
        readonly=True,
        states={"draft": [("readonly", False)]},
        check_company=True,
    )
    document_class_id = fields.Many2one(
        "sii.document_class", string="Document Type", readonly=True, states={"draft": [("readonly", False)]},
        index=True,
    )
    sii_code = fields.Integer(
        related="document_class_id.sii_code", string="Document Code", copy=False, readonly=True, store=True,
    )
    sii_document_number = BigInt(
        string="Document Number", copy=False, readonly=True, states={"draft": [("readonly", False)]},
        index=True,
    )
    sii_batch_number = fields.Integer(
        copy=False, string="Batch Number", readonly=True, help="Batch number for processing multiple invoices together",
    )
    sii_barcode = fields.Char(
        copy=False,
        string=_("SII Barcode"),
        help="SII Barcode Name",
        readonly=True,
        states={"draft": [("readonly", False)]},
    )
    sii_barcode_img = fields.Binary(
        string=_("SII Barcode Image"), help="SII Barcode Image in PDF417 format",
        compute="_get_barcode_img"
    )
    sii_message = fields.Text(string="SII Message", copy=False,)
    sii_xml_dte = fields.Text(string="SII XML DTE", copy=False, readonly=True, states={"draft": [("readonly", False)]},)
    sii_xml_request = fields.Many2one("sii.xml.envio", string="SII XML Request", copy=False,)
    sii_result = fields.Selection(
        [
            ("draft", "Borrador"),
            ("NoEnviado", "No Enviado"),
            ("EnCola", "En cola de envío"),
            ("Enviado", "Enviado"),
            ("EnProceso", "En Proceso"),
            ("Aceptado", "Aceptado"),
            ("Rechazado", "Rechazado"),
            ("Reparo", "Reparo"),
            ("Proceso", "Procesado"),
            ("Anulado", "Anulado"),
        ],
        string="Estado SII",
        help="Resultado del envío y Proceso del documento nn el SII",
        copy=False,
    )
    canceled = fields.Boolean(string="Canceled?", readonly=True, states={"draft": [("readonly", False)]},)
    iva_uso_comun = fields.Boolean(string="Iva Uso Común", readonly=True, states={"draft": [("readonly", False)]},)
    no_rec_code = fields.Selection(
        [
            ("1", "Compras destinadas a IVA a generar operaciones no gravados o exentas."),
            ("2", "Facturas de proveedores registrados fuera de plazo."),
            ("3", "Gastos rechazados."),
            ("4", "Entregas gratuitas (premios, bonificaciones, etc.) recibidos."),
            ("9", "Otros."),
        ],
        string="Código No recuperable",
        readonly=True,
        states={"draft": [("readonly", False)]},
    )  # @TODO select 1 automático si es emisor 2Categoría
    use_documents = fields.Boolean(string="Use Documents?",
                                   readonly=True,
                                   states={"draft": [("readonly", False)]},)
    referencias = fields.One2many(
        "account.move.referencias", "move_id", readonly=True, states={"draft": [("readonly", False)]},
    )
    use_codigos_adicionales = fields.Boolean(
        string='Definir Códigos Adicionales por Línea',
        default=False,
    )
    invoice_cdg_item_ids = fields.One2many(
        'account.move.line.cdg.item',
        'move_id',
        string='Códigos Adicionales',
    )
    forma_pago = fields.Selection(
        [("1", "Contado"), ("2", "Crédito"), ("3", "Gratuito")],
        string="Forma de pago",
        readonly=True,
        states={"draft": [("readonly", False)]},
        default="1",
    )
    contact_id = fields.Many2one("res.partner", string="Contacto",)
    estado_recep_dte = fields.Selection(
        [("recibido", "Recibido en DTE"), ("mercaderias", "Recibido mercaderias"), ("validate", "Validada Comercial")],
        string="Estado de Recepcion del Envio",
        default="recibido",
        copy=False,
    )
    estado_recep_glosa = fields.Char(string="Información Adicional del Estado de Recepción", copy=False,)
    ticket = fields.Boolean(
        string="Formato Ticket", default=False
    )
    claim = fields.Selection(
        [
            ("ACD", "Acepta Contenido del Documento"),
            ("RCD", "Reclamo al  Contenido del Documento "),
            ("ERM", " Otorga  Recibo  de  Mercaderías  o Servicios"),
            ("RFP", "Reclamo por Falta Parcial de Mercaderías"),
            ("RFT", "Reclamo por Falta Total de Mercaderías"),
            ("PAG", "DTE Pagado al Contado"),
            ("ENC", "Recepción de NC, distinta de anulación, que referencia al documento."),
            ("NCA", "Recepción de NC de anulación que referencia al documento."),
        ],
        string="Reclamo",
        copy=False,
    )
    claim_description = fields.Char(string="Detalle Reclamo", readonly=True,)
    activity_description = fields.Many2one(
        "sii.activity.description", string="Giro", related="commercial_partner_id.activity_description", readonly=True,
    )
    amount_untaxed_global_discount = fields.Float(
        string="Global Discount Amount", default=0.00,
        readonly=True,
        states={"draft": [("readonly", False)]},
    )
    amount_untaxed_global_recargo = fields.Float(
        string="Global Recargo Amount", default=0.00,
        readonly=True,
        states={"draft": [("readonly", False)]},
    )
    global_descuentos_recargos = fields.One2many(
        "account.move.gdr",
        "move_id",
        string="Descuentos / Recargos globales",
        readonly=True,
        states={"draft": [("readonly", False)]},
    )
    acteco_ids = fields.Many2many(
        "partner.activities", related="commercial_partner_id.acteco_ids", string="Partner Activities"
    )
    acteco_id = fields.Many2one(
        "partner.activities", string="Partner Activity", readonly=True, states={"draft": [("readonly", False)]},
    )
    respuesta_ids = fields.Many2many("sii.respuesta.cliente", string="Recepción del Cliente", readonly=True,)
    ind_servicio = fields.Selection(
        [
            ('1', "1.- Factura de servicios periódicos domiciliarios 2"),
            ('2', "2.- Factura de otros servicios periódicos"),
            (
                '3',
                "3.- Factura de Servicios. (en caso de Factura de Exportación: Servicios calificados como tal por Aduana)",
            ),
            ('4', "4.- Servicios de Hotelería"),
            ('5', "5.- Servicio de Transporte Terrestre Internacional"),
        ]
    )
    claim_ids = fields.One2many("sii.dte.claim", "move_id", strign="Historial de Reclamos")
    amount_tax_retencion = fields.Monetary(string='Monto Retención', store=True, readonly=True,
        compute='_compute_amount',
        inverse='_inverse_amount_total',
    )
    amount_tax_retencion_signed = fields.Monetary(string='Monto Retención con signo', store=True, readonly=True,
        compute='_compute_amount',
        inverse='_inverse_amount_total',
    )
    sequence_number_next = fields.Integer(
        compute='_get_sequence_number_next'
    )
    sequence_number_next_prefix = fields.Integer(
        compute='_get_sequence_prefix'
    )
    comision_ids = fields.One2many(
        'account.move.comision',
        'move_id',
        string='Comisiones'
    )
    repair_order_count = fields.Integer(
        string='Reparaciones',
        compute='_compute_repair_order_count',
    )

    # ─────────────────────────────────────────────────────────────
    # Navegación a las órdenes de reparación (RMA) que originaron
    # la factura. El módulo 'repair' no es dependencia de l10n_cl_fe,
    # así que se consulta el modelo solo si está instalado; si no lo
    # está el contador queda en 0 y el botón no se muestra.
    # ─────────────────────────────────────────────────────────────

    def _compute_repair_order_count(self):
        counts = {}
        Repair = self._get_repair_order_model()
        if Repair is not None and self.ids:
            data = Repair.read_group(
                [('invoice_id', 'in', self.ids)], ['invoice_id'], ['invoice_id']
            )
            counts = {d['invoice_id'][0]: d['invoice_id_count'] for d in data}
        for move in self:
            move.repair_order_count = counts.get(move.id, 0)

    def _get_repair_order_model(self):
        """repair.order si el módulo está instalado y el usuario puede leerlo.

        El acceso a repair.order exige stock.group_stock_user; sin él el
        contador queda en 0 y el botón no aparece, en vez de fallar al pulsarlo.
        No se usa groups= en la vista porque 'stock' tampoco es dependencia.
        """
        if 'repair.order' not in self.env:
            return None
        Repair = self.env['repair.order']
        if not Repair.check_access_rights('read', raise_exception=False):
            return None
        return Repair

    def action_view_repair_orders(self):
        self.ensure_one()
        Repair = self._get_repair_order_model()
        if Repair is None:
            return False
        repairs = Repair.search([('invoice_id', '=', self.id)])
        action = {
            'type': 'ir.actions.act_window',
            'res_model': 'repair.order',
        }
        if len(repairs) == 1:
            action.update({
                'view_mode': 'form',
                'res_id': repairs.id,
            })
        else:
            action.update({
                'name': _("Reparaciones de %s") % (self.name or ''),
                'domain': [('id', 'in', repairs.ids)],
                'view_mode': 'tree,form',
            })
        return action

    @api.onchange('use_codigos_adicionales')
    def _onchange_use_codigos_adicionales(self):
        if not self.use_codigos_adicionales:
            return
        lines = self.invoice_line_ids.filtered(lambda l: l.display_type == 'product')
        if not lines:
            self.use_codigos_adicionales = False
            return {
                'warning': {
                    'title': _('Sin líneas de detalle'),
                    'message': _(
                        'Debe agregar líneas de detalle (productos) antes de '
                        'definir códigos adicionales por línea.'
                    ),
                }
            }
        # Copia inmediata para que el usuario vea las líneas al activar el
        # toggle. En una factura nueva los line_id apuntan a líneas todavía
        # sin guardar; si el cliente web no logra enlazarlos, create()/write()
        # los reconstruye del lado servidor (ver _strip_unlinked_cdg_items y
        # _sync_codigos_adicionales).
        existing_line_ids = self.invoice_cdg_item_ids.line_id.ids
        new_lines = [
            (0, 0, {'line_id': line.id})
            for line in lines
            if line.id not in existing_line_ids
        ]
        if new_lines:
            self.invoice_cdg_item_ids = new_lines

    @api.model
    def _strip_unlinked_cdg_items(self, vals):
        """Quita los comandos de creación de códigos adicionales sin line_id.

        En una factura nueva el cliente web no siempre logra enlazar el
        line_id (apunta a una línea aún sin guardar) y lo envía vacío, lo que
        violaría la restricción NOT NULL. Esos los descartamos:
        _sync_codigos_adicionales los vuelve a crear correctamente una vez
        que las líneas tienen id real.
        """
        cmds = vals.get('invoice_cdg_item_ids')
        if not cmds:
            return vals
        cleaned = [
            cmd for cmd in cmds
            if not (isinstance(cmd, (list, tuple)) and cmd[0] == 0
                    and not (cmd[2] or {}).get('line_id'))
        ]
        if len(cleaned) != len(cmds):
            vals = dict(vals, invoice_cdg_item_ids=cleaned)
        return vals

    def _sync_codigos_adicionales(self):
        for move in self:
            if not move.use_codigos_adicionales:
                continue
            existing_line_ids = move.invoice_cdg_item_ids.line_id.ids
            missing_lines = move.invoice_line_ids.filtered(
                lambda l: l.display_type == 'product' and l.id not in existing_line_ids
            )
            for line in missing_lines:
                self.env['account.move.line.cdg.item'].create({'line_id': line.id})

    def _sync_variant_descriptions(self):
        draft_customer_moves = self.filtered(
            lambda move: move.state == 'draft'
            and move.move_type in ('out_invoice', 'out_refund')
            and move.journal_id.use_variant_description
        )
        draft_customer_moves.invoice_line_ids._sync_variant_descriptions()

    @api.model_create_multi
    def create(self, vals_list):
        vals_list = [self._strip_unlinked_cdg_items(vals) for vals in vals_list]
        moves = super().create(vals_list)
        moves._sync_codigos_adicionales()
        moves._sync_variant_descriptions()
        return moves

    def write(self, vals):
        vals = self._strip_unlinked_cdg_items(vals)
        res = super().write(vals)
        self._sync_codigos_adicionales()
        if {'invoice_line_ids', 'journal_id', 'state'} & set(vals):
            self._sync_variant_descriptions()
        return res

    @api.depends(
        'line_ids.matched_debit_ids.debit_move_id.move_id.payment_id.is_matched',
        'line_ids.matched_debit_ids.debit_move_id.move_id.line_ids.amount_residual',
        'line_ids.matched_debit_ids.debit_move_id.move_id.line_ids.amount_residual_currency',
        'line_ids.matched_credit_ids.credit_move_id.move_id.payment_id.is_matched',
        'line_ids.matched_credit_ids.credit_move_id.move_id.line_ids.amount_residual',
        'line_ids.matched_credit_ids.credit_move_id.move_id.line_ids.amount_residual_currency',
        'line_ids.balance',
        'line_ids.currency_id',
        'line_ids.amount_currency',
        'line_ids.amount_residual',
        'line_ids.amount_residual_currency',
        'line_ids.payment_id.state',
        'line_ids.full_reconcile_id',
        'global_descuentos_recargos.amount_untaxed')
    def _compute_amount(self):
        for move in self:
            # NOTE: do NOT read ``move.payment_state`` in here. It is a stored field
            # computed from ``amount_residual``; reading it while ``amount_residual``
            # is being computed (protected, value 0.0) forces its recompute with a
            # stale residual, so after un-reconciling a payment the invoice stays
            # 'paid'. The 'invoicing_legacy' state is already preserved by core
            # ``_compute_payment_state``.
            total_untaxed = 0.0
            total_untaxed_currency = 0.0
            total_tax = 0.0
            total_tax_currency = 0.0
            total_to_pay = 0.0
            total_residual = 0.0
            total_residual_currency = 0.0
            total = 0.0
            total_currency = 0.0
            total_retencion = 0
            total_retencion_currency = 0
            sign = move.direction_sign
            for line in move.line_ids:
                if move.is_invoice(True):
                    # === Invoices ===
                    if line.display_type == 'tax' or (line.display_type == 'rounding' and line.tax_repartition_line_id):
                        # Tax amount.
                        total_tax += line.balance
                        total_tax_currency += line.amount_currency
                        total += line.balance
                        total_currency += line.amount_currency
                        if line.tax_repartition_line_id.sii_type in ['R', 'A']:
                            total_retencion += line.balance
                            total_retencion_currency += line.amount_currency
                            if line.tax_repartition_line_id.credec:
                                total_tax -= line.balance
                                total_tax_currency -= line.amount_currency
                            total -= (sign * line.balance)
                            total_currency -= (sign * line.amount_currency)
                    elif line.display_type in ('product', 'rounding', 'R', 'D', 'C'):
                        # Untaxed amount.
                        total_untaxed += line.balance
                        total_untaxed_currency += line.amount_currency
                        total += line.balance
                        total_currency += line.amount_currency
                    elif line.display_type == 'payment_term':
                        # Residual amount.
                        total_residual += line.amount_residual
                        total_residual_currency += line.amount_residual_currency
                else:
                    # === Miscellaneous journal entry ===
                    if line.debit:
                        total += line.balance
                        total_currency += line.amount_currency
            move.amount_untaxed = sign * total_untaxed_currency
            move.amount_tax = sign * total_tax_currency
            move.amount_total = sign * total_currency
            move.amount_residual = -sign * total_residual_currency
            move.amount_untaxed_signed = -total_untaxed
            move.amount_tax_signed = -total_tax
            move.amount_total_signed = abs(total) if move.move_type == 'entry' else -total
            move.amount_residual_signed = total_residual
            move.amount_total_in_currency_signed = abs(move.amount_total) if move.move_type == 'entry' else -(sign * move.amount_total)
            move.amount_tax_retencion = sign * total_retencion_currency
            move.amount_tax_retencion_signed = -total_retencion

    @api.depends(
        'invoice_line_ids.currency_rate',
        'invoice_line_ids.tax_base_amount',
        'invoice_line_ids.tax_line_id',
        'invoice_line_ids.price_total',
        'invoice_line_ids.price_subtotal',
        'invoice_payment_term_id',
        'partner_id',
        'currency_id',
        'global_descuentos_recargos.amount_untaxed'
    )
    def _compute_tax_totals(self):
        """ Computed field used for custom widget's rendering.
            Only set on invoices.
        """
        for move in self:
            if move.is_invoice(include_receipts=True):
                base_lines = move.invoice_line_ids.filtered(lambda line: line.display_type == 'product')
                base_line_values_list = [line._convert_to_tax_base_line_dict() for line in base_lines]

                if move.id:
                    # The invoice is stored so we can add the early payment discount lines directly to reduce the
                    # tax amount without touching the untaxed amount.
                    sign = -1 if move.is_inbound(include_receipts=True) else 1
                    base_line_values_list += [
                        {
                            **line._convert_to_tax_base_line_dict(),
                            'handle_price_include': False,
                            'quantity': 1.0,
                            'price_unit': sign * line.amount_currency,
                        }
                        for line in move.line_ids.filtered(lambda line: line.display_type == 'epd')
                    ]
                    base_line_values_list += [
                        {
                            **line._convert_to_tax_base_line_dict(),
                            'handle_price_include': True,
                            'quantity': 1.0,
                            'price_unit': sign * line.amount_currency ,
                            'price_subtotal': sign * line.amount_currency,
                            'taxes': line.tax_ids,
                        }
                        for line in move.line_ids.filtered(lambda line: line.display_type in ['D', 'R', 'C'])
                    ]

                kwargs = {
                    'base_lines': base_line_values_list,
                    'currency': move.currency_id,
                }

                if move.id:
                    kwargs['tax_lines'] = [
                        line._convert_to_tax_line_dict()
                        for line in move.line_ids.filtered(lambda line: line.display_type == 'tax')
                    ]
                else:
                    # In case the invoice isn't yet stored, the early payment discount lines are not there. Then,
                    # we need to simulate them.
                    epd_aggregated_values = {}
                    for base_line in base_lines:
                        if not base_line.epd_needed:
                            continue
                        for grouping_dict, values in base_line.epd_needed.items():
                            epd_values = epd_aggregated_values.setdefault(grouping_dict, {'price_subtotal': 0.0})
                            epd_values['price_subtotal'] += values['price_subtotal']

                    for grouping_dict, values in epd_aggregated_values.items():
                        taxes = None
                        if grouping_dict.get('tax_ids'):
                            taxes = self.env['account.tax'].browse(grouping_dict['tax_ids'][0][2])

                        kwargs['base_lines'].append(self.env['account.tax']._convert_to_tax_base_line_dict(
                            None,
                            partner=move.partner_id,
                            currency=move.currency_id,
                            taxes=taxes,
                            price_unit=values['price_subtotal'],
                            quantity=1.0,
                            account=self.env['account.account'].browse(grouping_dict['account_id']),
                            analytic_distribution=values.get('analytic_distribution'),
                            price_subtotal=values['price_subtotal'],
                            is_refund=move.move_type in ('out_refund', 'in_refund'),
                            handle_price_include=False,
                            #uom_id
                        ))
                    for r in move.global_descuentos_recargos:
                        sign = -1 if r.type == 'D' else 1
                        kwargs['base_lines'].append(self.env['account.tax']._convert_to_tax_base_line_dict(
                            None,
                            partner=move.partner_id,
                            currency=move.currency_id,
                            taxes=r.taxes,
                            price_unit=sign*r.amount_untaxed,
                            quantity=1.0,
                            account=r.account_id,
                            is_refund=move.move_type in ('out_refund', 'in_refund'),
                            handle_price_include=True,
                            #uom_id
                        ))
                    for r in move.comision_ids:
                        sign = -1
                        kwargs['base_lines'].append(self.env['account.tax']._convert_to_tax_base_line_dict(
                            None,
                            partner=move.partner_id,
                            currency=move.currency_id,
                            taxes=r.iva,
                            price_unit=sign*r.valor_neto_comision,
                            quantity=1.0,
                            account=r.account_id,
                            is_refund=move.move_type in ('out_refund', 'in_refund'),
                            handle_price_include=True,
                            #uom_id
                        ))
                        if r.valor_exento_comision:
                            exento = self.env['account.tax'].search([('amount', '=', 0), ('sii_code','=', 0), ('type_tax_use', '=', 'sale'), ('activo_fijo', '=', False) ], limit=1).id
                            kwargs['base_lines'].append(self.env['account.tax']._convert_to_tax_base_line_dict(
                                None,
                                partner=move.partner_id,
                                currency=move.currency_id,
                                taxes=exento,
                                price_unit=sign*r.valor_exento_comision,
                                quantity=1.0,
                                account=r.account_id,
                                price_subtotal=sign*r.valor_exento_comision,
                                is_refund=move.move_type in ('out_refund', 'in_refund'),
                                handle_price_include=True,
                                #uom_id
                            ))
                tax_totals = self.env['account.tax']._prepare_tax_totals(**kwargs)
                move.tax_totals = tax_totals
            else:
                # Non-invoice moves don't support that field (because of multicurrency: all lines of the invoice share the same currency)
                move.tax_totals = None

    def _inverse_tax_totals(self):
        if self.env.context.get('skip_invoice_sync'):
            return
        with self._sync_dynamic_line(
            existing_key_fname='term_key',
            needed_vals_fname='needed_terms',
            needed_dirty_fname='needed_terms_dirty',
            line_type='payment_term',
            container={'records': self},
        ):

            for move in self:
                if not move.is_invoice(include_receipts=True):
                    continue
                invoice_totals = move.tax_totals

                for amount_by_group_list in invoice_totals['groups_by_subtotal'].values():
                    for amount_by_group in amount_by_group_list:
                        tax_lines = move.line_ids.filtered(lambda line: line.tax_group_id.id == amount_by_group['tax_group_id'])

                        if tax_lines:
                            first_tax_line = tax_lines[0]
                            tax_group_old_amount = sum(tax_lines.mapped('amount_currency'))
                            sign = -1 if move.is_inbound() else 1
                            delta_amount = tax_group_old_amount * sign - amount_by_group['tax_group_amount']

                            if not move.currency_id.is_zero(delta_amount):
                                first_tax_line.amount_currency -= delta_amount * sign
            self._compute_amount()

    @api.depends('invoice_payment_term_id', 'invoice_date', 'currency_id', 'amount_total_in_currency_signed', 'invoice_date_due')
    def _compute_needed_terms(self):
        for invoice in self:
            invoice.needed_terms = {}
            invoice.needed_terms_dirty = True
            sign = 1 if invoice.is_inbound(include_receipts=True) else -1
            if invoice.is_invoice(True):

                if invoice.invoice_payment_term_id:
                    invoice_payment_terms = invoice.invoice_payment_term_id._compute_terms(
                        date_ref=invoice.invoice_date or invoice.date or fields.Date.today(),
                        currency=invoice.currency_id,
                        tax_amount_currency=(invoice.amount_tax- invoice.amount_tax_retencion) * sign,
                        tax_amount=(invoice.amount_tax_signed - invoice.amount_tax_retencion_signed),
                        untaxed_amount_currency=invoice.amount_untaxed * sign,
                        untaxed_amount=invoice.amount_untaxed_signed,
                        company=invoice.company_id,
                        sign=sign
                    )
                    for term in invoice_payment_terms:
                        key = frozendict({
                            'move_id': invoice.id,
                            'date_maturity': fields.Date.to_date(term.get('date')),
                            'discount_date': term.get('discount_date'),
                            'discount_percentage': term.get('discount_percentage'),
                        })
                        values = {
                            'balance': term['company_amount'],
                            'amount_currency': term['foreign_amount'],
                            'name': invoice.payment_reference or '',
                            'discount_amount_currency': term['discount_amount_currency'] or 0.0,
                            'discount_balance': term['discount_balance'] or 0.0,
                            'discount_date': term['discount_date'],
                            'discount_percentage': term['discount_percentage'],
                        }
                        if key not in invoice.needed_terms:
                            invoice.needed_terms[key] = values
                        else:
                            invoice.needed_terms[key]['balance'] += values['balance']
                            invoice.needed_terms[key]['amount_currency'] += values['amount_currency']
                else:
                    invoice.needed_terms[frozendict({
                        'move_id': invoice.id,
                        'date_maturity': fields.Date.to_date(invoice.invoice_date_due),
                        'discount_date': False,
                        'discount_percentage': 0
                    })] = {
                        'balance': invoice.amount_total_signed - invoice.amount_tax_retencion_signed,
                        'amount_currency': invoice.amount_total_in_currency_signed - invoice.amount_tax_retencion,
                        'name': invoice.payment_reference or '',
                    }

    def _get_last_sequence_domain(self, relaxed=False):
        # EXTENDS account sequence.mixin
        self.ensure_one()
        if not self.date or not self.journal_id:
            return "WHERE FALSE", {}
        where_string = "WHERE journal_id = %(journal_id)s AND name != '/'"
        param = {'journal_id': self.journal_id.id}
        is_payment = self.payment_id or self._context.get('is_payment')

        if not relaxed:
            domain = [('journal_id', '=', self.journal_id.id), ('id', '!=', self.id or self._origin.id), ('name', 'not in', ('/', '', False)), ('use_documents', '=', self.use_documents)]
            if self.journal_id.refund_sequence:
                refund_types = ('out_refund', 'in_refund')
                domain += [('move_type', 'in' if self.move_type in refund_types else 'not in', refund_types)]
            if self.journal_id.payment_sequence:
                domain += [('payment_id', '!=' if is_payment else '=', False)]
            reference_move_name = self.search(domain + [('date', '<=', self.date)], order='date desc', limit=1).name
            if not reference_move_name:
                reference_move_name = self.search(domain, order='date asc', limit=1).name
            sequence_number_reset = self._deduce_sequence_number_reset(reference_move_name)
            if sequence_number_reset == 'year':
                where_string += " AND date_trunc('year', date::timestamp without time zone) = date_trunc('year', %(date)s) "
                param['date'] = self.date
                param['anti_regex'] = re.sub(r"\?P<\w+>", "?:", self._sequence_monthly_regex.split('(?P<seq>')[0]) + '$'
            elif sequence_number_reset == 'month':
                where_string += " AND date_trunc('month', date::timestamp without time zone) = date_trunc('month', %(date)s) "
                param['date'] = self.date
            else:
                param['anti_regex'] = re.sub(r"\?P<\w+>", "?:", self._sequence_yearly_regex.split('(?P<seq>')[0]) + '$'

            if param.get('anti_regex') and not self.journal_id.sequence_override_regex:
                where_string += " AND sequence_prefix !~ %(anti_regex)s "

        if self.journal_id.refund_sequence:
            if self.move_type in ('out_refund', 'in_refund'):
                where_string += " AND move_type IN ('out_refund', 'in_refund') "
            else:
                where_string += " AND move_type NOT IN ('out_refund', 'in_refund') "
        elif self.journal_id.payment_sequence:
            if is_payment:
                where_string += " AND payment_id IS NOT NULL "
            else:
                where_string += " AND payment_id IS NULL "

        if self.use_documents and self.document_class_id:
            where_string += " AND use_documents AND document_class_id = %(document_class_id)s "
            param['document_class_id'] = self.document_class_id.id
        else:
            where_string += " AND (use_documents = FALSE OR use_documents is NULL) "

        return where_string, param

    # def _set_next_sequence(self):
    #     self.ensure_one()
    #     if self.use_documents:
    #         if not (self.journal_id.restore_mode or self._context.get("restore_mode", False)):
    #             self.sii_document_number = self.journal_document_class_id.sequence_id.next_by_id()
    #         self[self._sequence_field] = '%s%s' % (self.document_class_id.doc_code_prefix, self.sii_document_number)
    #     else:
    #         super(AccountMove, self)._set_next_sequence()

    def _complete_dte_receiver_data_before_post(self):
        """Best-effort refresh for customer invoice receivers before posting."""
        for move in self.filtered(
            lambda m: m.move_type == "out_invoice" and m.state == "draft" and m.use_documents
        ):
            move.partner_id.commercial_partner_id.complete_missing_dte_data_from_remote()

    def action_post(self):
        try:
            with self.env.cr.savepoint():
                self._complete_dte_receiver_data_before_post()
                return super().action_post()
        except CafNotFoundError as e:
            doc_name = str(e)
            url = "https://www.youtube.com/watch?v=L3cVE5r3RfE"
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': _('CAF no encontrado'),
                    'message': _(
                        'No se encontró un CAF para el documento %s. '
                        'Por favor solicite uno al SII o revise la configuración del mismo.',
                        doc_name,
                    ),
                    'links': [{'label': _('👉 Cómo revisar la configuración del CAF'), 'url': url}],
                    'type': 'warning',
                    'sticky': True,
                },
            }

    def _sincronizar_folio_antes_de_publicar(self):
        """Evita el nombre duplicado: adelanta la secuencia al primer folio libre antes de armar el `name`.

        Solo aplica a ventas (out_invoice/out_refund) en borrador, con documentos DTE, sin folio asignado y
        fuera de restore_mode. Las compras llevan el número del proveedor y no usan la secuencia.
        """
        self.ensure_one()
        if (
            self.state != "draft"
            or self.move_type not in ("out_invoice", "out_refund")
            or not self.use_documents
            or not self.journal_document_class_id
            or self.sii_document_number
            or self.journal_id.restore_mode
            or self._context.get("restore_mode", False)
        ):
            return False
        numero = self.journal_document_class_id.sequence_id._sincronizar_numero_siguiente(self)
        # sequence_number_next es un computado sin dependencia de la secuencia: si no se invalida, la
        # asignación posterior de sii_document_number usaría el valor atrasado.
        self.invalidate_recordset(["sequence_number_next"])
        return numero

    def _post(self, soft=True):
        for s in self:
            s._sincronizar_folio_antes_de_publicar()
            s.name=False
            if s.journal_document_class_id and s.use_documents:
                s.name=s.journal_document_class_id.sequence_id.name+str(self.sii_document_number if self.sii_document_number else s.journal_document_class_id.sequence_id.number_next_actual)
            elif not s.use_documents and s.move_type not in["entry",'out_invoice','out_refund']:
                if not s.ref and not s.sii_document_number:
                    raise UserError(_("No ha ingresado el numero de documento!"))
                # s.name = s.journal_id.code+str(s.sii_document_number if s.sii_document_number else s.ref)+str(s.partner_id.document_number if s.partner_id.document_number else s.partner_id.name)
                s._compute_name()
                s._set_next_sequence()
        to_post = super(AccountMove, self)._post(soft=soft)
        for inv in to_post:
            if len(self)==1:
                if self.move_type in['out_invoice','out_refund'] or (
                        self.move_type == 'in_invoice'
                        and self.document_class_id.es_factura_compra()
                        and self.use_documents
                        and self.journal_document_class_id):
                    #Actualizar el proximo número en la secuencia su corresponde
                    domain=[
                        ('document_class_id','=',self.document_class_id.id),
                        ('sii_document_number','!=',0),
                        ('move_type','=',self.move_type),
                        ('state','=','posted'),
                        ('id','!=',self.id)
                        ]

                    # last_invoice=self.search(domain,order="sii_document_number desc",limit=1)
                    # if last_invoice.sii_document_number<=self.journal_document_class_id.sequence_id.number_next_actual and last_invoice.sii_document_number!=0:
                    #     self.sii_document_number=last_invoice.sii_document_number+1
                    #     self.journal_document_class_id.sequence_id.number_next_actual=last_invoice.sii_document_number+2
                    # else:
                    #     self.sii_document_number=self.journal_document_class_id.sequence_id.number_next_actual

                    if len(self)==1:
                        if self.sii_document_number==0:
                            self.sii_document_number=self.sequence_number_next
                            if self.sii_document_number==self.journal_document_class_id.sequence_id.number_next_actual:
                                self.journal_document_class_id.sequence_id.number_next_actual=self.sii_document_number+1
                        # self.name='FACT'+str(self.sii_document_number)   
                        if self.journal_document_class_id:                     
                            self.name=self.journal_document_class_id.sequence_id.name+str(self.sii_document_number)
                        else:
                            self.compute_name()

                if not inv.is_invoice() or not inv.journal_document_class_id or not inv.use_documents:
                    continue
                inv.sii_result = "NoEnviado"
                if inv.journal_id.restore_mode or self._context.get("restore_mode", False):
                    inv.sii_result = "Proceso"
                else:
                    inv._validaciones_uso_dte()
                    inv._timbrar()
                    ISCP = self.env["ir.config_parameter"].sudo()
                    metodo = ISCP.get_param("account.send_dte_method", default='diferido')
                    if metodo == 'manual':
                        continue
                    tiempo_pasivo = datetime.now()
                    if metodo == 'diferido':
                        tipo_trabajo = 'pasivo'
                        tiempo_pasivo += timedelta(
                            hours=int(ISCP.get_param("account.auto_send_dte", default=1))
                        )
                    elif metodo == 'imediato':
                        tipo_trabajo = 'envio'
                    self.env["sii.cola_envio"].create(
                        {
                            "company_id": inv.company_id.id,
                            "doc_ids": [inv.id],
                            "model": "account.move",
                            "user_id": self.env.uid,
                            "tipo_trabajo": tipo_trabajo,
                            "date_time": tiempo_pasivo,
                            "send_email": False
                            if inv.company_id.dte_service_provider == "SIICERT"
                            or not ISCP.get_param("account.auto_send_email", default=True)
                            else True,
                        }
                    )
                po = self.env['purchase.order'].browse(
                    inv._context.get('purchase_to_done', False))
                if po:
                    po.write({"state": "done"})
        model_sii_cola_envio = self.env["sii.cola_envio"]
        model_sii_cola_envio.lanzar_trabajo()
        return to_post


    @api.onchange('state')
    def _onchange_state(self):
        if self.state=='posted':
            caf = self.env['dte.caf'].search([
                ('sequence_id', '=', self.id),
                ('folio_actual', '>=', self.number_next),
            ],
            order='folio_actual ASC',
            limit=1)
            if not caf:
                if not self.dte_caf_ids:
                    return 0
                caf = self.dte_caf_ids[0]
                if int(self.number_next) == caf.final_nm:
                    return 0
            caf.compute_folio_actual()
            folio_actual = caf.folio_actual
            print(folio_actual)
            print()

    @contextmanager
    def _sync_gdr_lines(self, container):
        yield
        for invoice in container['records']:
            invoice._recompute_global_gdr_lines()

    @contextmanager
    def _sync_comisiones_lines(self, container):
        yield
        for invoice in container['records']:
            invoice._recompute_comisiones_lines()

    @api.onchange('journal_id')
    def _onchange_journal_id(self):
        super(AccountMove, self)._onchange_journal_id()
        self.use_documents = self.journal_id.type == 'sale' and bool(self.journal_id.document_class_ids)
        if self.is_invoice():
            self.get_dc_ids()

    def _get_move_imps(self):
        imps = {}
        for l in self.line_ids:
            if l.tax_line_id:
                if l.tax_line_id:
                    if l.tax_line_id.id not in imps:
                        imps[l.tax_line_id.id] = {
                            "tax_id": l.tax_line_id.id,
                            "credit": 0,
                            "debit": 0,
                            "code": l.tax_line_id.sii_code,
                        }
                    imps[l.tax_line_id.id]["credit"] += l.credit
                    imps[l.tax_line_id.id]["debit"] += l.debit
            elif l.tax_ids and l.tax_ids[0].amount == 0:  # caso monto exento
                if not l.tax_ids[0].id in imps:
                    imps[l.tax_ids[0].id] = {
                        "tax_id": l.tax_ids[0].id,
                        "credit": 0,
                        "debit": 0,
                        "code": l.tax_ids[0].sii_code,
                    }
                imps[l.tax_ids[0].id]["credit"] += l.credit
                imps[l.tax_ids[0].id]["debit"] += l.debit
        return imps

    def totales_por_movimiento(self):
        move_imps = self._get_move_imps()
        imps = {
            "iva": 0,
            "exento": 0,
            "otros_imps": 0,
        }
        for _key, i in move_imps.items():
            if i["code"] in [14]:
                imps["iva"] += i["credit"] or i["debit"]
            elif i["code"] == 0:
                imps["exento"] += i["credit"] or i["debit"]
            else:
                imps["otros_imps"] += i["credit"] or i["debit"]
        imps["neto"] = self.amount_total - imps["otros_imps"] - imps["exento"] - imps["iva"]
        return imps

    @api.onchange("invoice_line_ids", "journal_document_class_id")
    def _onchange_invoice_line_ids(self):
        i = 0
        for l in self.invoice_line_ids:
            i += 1
            if l.sequence == -1 or l.sequence == 0:
                l.sequence = i

    @api.depends("state", "journal_id", "invoice_date", "journal_document_class_id", "use_documents")
    def _get_sequence_prefix(self):
        for invoice in self:
            invoice.sequence_number_next_prefix = ''
            if invoice.journal_document_class_id:
                invoice.sequence_number_next_prefix = invoice.document_class_id.doc_code_prefix or ""

    @api.depends("state", "journal_id", "journal_document_class_id")
    def _get_sequence_number_next(self):
        for invoice in self:
            invoice.sequence_number_next = 0
            if invoice.journal_document_class_id:
                invoice.sequence_number_next = invoice.journal_document_class_id.sequence_id.number_next_actual

    @contextmanager
    def _sync_dynamic_lines(self, container):
        with self._disable_recursion(container, 'skip_invoice_sync') as disabled:
            if disabled:
                yield
                return
            # Only invoice-like and journal entries in "auto tax mode" are synced
            tax_filter = lambda m: (m.is_invoice(True) or m.line_ids.tax_ids and not m.tax_cash_basis_origin_move_id)
            invoice_filter = lambda m: (m.is_invoice(True))
            misc_filter = lambda m: (m.move_type == 'entry' and not m.tax_cash_basis_origin_move_id)
            tax_container = {'records': container['records'].filtered(tax_filter)}
            invoice_container = {'records': container['records'].filtered(invoice_filter)}
            misc_container = {'records': container['records'].filtered(misc_filter)}

            with ExitStack() as stack:
                stack.enter_context(self._sync_dynamic_line(
                    existing_key_fname='term_key',
                    needed_vals_fname='needed_terms',
                    needed_dirty_fname='needed_terms_dirty',
                    line_type='payment_term',
                    container=invoice_container,
                ))
                stack.enter_context(self._sync_unbalanced_lines(misc_container))
                stack.enter_context(self._sync_rounding_lines(invoice_container))
                stack.enter_context(self._sync_dynamic_line(
                    existing_key_fname='tax_key',
                    needed_vals_fname='line_ids.compute_all_tax',
                    needed_dirty_fname='line_ids.compute_all_tax_dirty',
                    line_type='tax',
                    container=tax_container,
                ))
                stack.enter_context(self._sync_gdr_lines(invoice_container))
                stack.enter_context(self._sync_comisiones_lines(invoice_container))
                stack.enter_context(self._sync_dynamic_line(
                    existing_key_fname='epd_key',
                    needed_vals_fname='line_ids.epd_needed',
                    needed_dirty_fname='line_ids.epd_dirty',
                    line_type='epd',
                    container=invoice_container,
                ))
                stack.enter_context(self._sync_invoice(invoice_container))
                line_container = {'records': self.line_ids}
                with self.line_ids._sync_invoice(line_container):
                    yield
                    line_container['records'] = self.line_ids
                tax_container['records'] = container['records'].filtered(tax_filter)
                invoice_container['records'] = container['records'].filtered(invoice_filter)
                misc_container['records'] = container['records'].filtered(misc_filter)

            # Delete the tax lines if the journal entry is not in "auto tax mode" anymore
            for move in container['records']:
                if move.move_type == 'entry' and not move.line_ids.tax_ids:
                    move.line_ids.filtered(
                        lambda l: l.display_type == 'tax'
                    ).with_context(dynamic_unlink=True).unlink()

    def _get_producto_no_product(self):
        """Devuelve el producto marcador "Modifica Documento" (``NO_PRODUCT``).

        Se busca con ``sudo`` y ``active_test=False`` a propósito: el producto es un
        dato de la localización (``l10n_cl_fe.no_product``) que puede quedar archivado
        o asignado a otra compañía, y en ese caso la búsqueda normal no lo encuentra
        (regla multi-compañía / ``active_test``). Sin el producto, la línea de la nota
        de crédito "Corrige texto" se creaba sin producto ni descripción, el detalle
        del DTE quedaba vacío y el SII rechazaba el XML con
        "Element '{...}Referencia': This element is not expected. Expected is
        ( {...}Detalle )".
        """
        plantilla = self.env.ref("l10n_cl_fe.no_product", raise_if_not_found=False)
        prod = self.env["product.product"]
        if plantilla:
            prod = self.env["product.product"].sudo().with_context(active_test=False).search(
                [("product_tmpl_id", "=", plantilla.id)], limit=1
            )
        if not prod:
            raise UserError(
                _(
                    "No se encontró el producto marcador %s (código NO_PRODUCT) de la "
                    "localización chilena, necesario para la nota de crédito "
                    "\"Corrige texto Documento Referencia\".\n"
                    "Restaure ese producto (o reinstale el módulo de facturación "
                    "electrónica) antes de continuar."
                )
                % "l10n_cl_fe.no_product"
            )
        if self and plantilla.company_id and plantilla.company_id != self.company_id:
            _logger.warning(
                "El producto marcador l10n_cl_fe.no_product (%s) pertenece a la compañía %s "
                "y se usará en el documento %s de la compañía %s: conviene dejarlo compartido.",
                prod.id,
                plantilla.company_id.display_name,
                self.display_name,
                self.company_id.display_name,
            )
        return prod

    @api.returns('self', lambda value: value.id)
    def copy(self, default=None):
        copied_am = super().copy(default)
        if default!=None:
            if default.get('referencias'):

                if default["referencias"][0][2].get('sii_referencia_CodRef') == '2':
                    copied_am.invoice_line_ids.unlink()
                    prod = self._get_producto_no_product()
                    copied_am.write({'invoice_line_ids': [
                        Command.create({
                            'product_id': prod.id,
                            'name': prod.name,
                            'quantity': 1,
                            'price_unit': 0,
                            'sequence': 1,
                        })
                    ]})
            return copied_am
        else:
            return self

    def _reverse_moves(self, default_values_list=None, cancel=False):
        ''' Reverse a recordset of account.move.
        If cancel parameter is true, the reconcilable or liquidity lines
        of each original move will be reconciled with its reverse's.

        :param default_values_list: A list of default values to consider per move.
                                    ('type' & 'reversed_entry_id' are computed in the method).
        :return:                    An account.move recordset, reverse of the current self.
        '''
        if not default_values_list:
            default_values_list = [{} for move in self]

        if cancel:
            lines = self.mapped('line_ids')
            # Avoid maximum recursion depth.
            if lines:
                lines.remove_move_reconcile()

        TYPE_REVERSE_MAP = {
            'entry': 'entry',
            'out_invoice': 'out_refund',
            'out_refund': 'entry',
            'in_invoice': 'in_refund',
            'in_refund': 'entry',
            'out_receipt': 'entry',
            'in_receipt': 'entry',
        }
        reverse_moves = self.env['account.move']
        for move, default_values in zip(self, default_values_list):
            move_type = move.move_type
            refund_type = TYPE_REVERSE_MAP[move_type]
            if move.document_class_id:
                dc = self.env['sii.document_class'].sudo().browse(default_values['document_class_id'])
                if move_type == 'out_invoice' and dc.document_type == "credit_note":
                    refund_type = 'out_refund'
                elif move_type in ['out_invoice', 'out_refund']:
                    refund_type = 'out_invoice'
                elif move_type == 'in_invoice' and dc.document_type == "credit_note":
                    refund_type = 'in_refund'
                else:
                    refund_type = 'in_invoice'
            default_values.update({
                'move_type': refund_type,
                'reversed_entry_id': move.id,
            })
            reverse_moves += move.with_context(
                move_reverse_cancel=cancel,
                include_business_fields=True,
                skip_invoice_sync=bool(move.tax_cash_basis_origin_move_id),
            ).copy(default_values)
        reverse_moves.with_context(skip_invoice_sync=cancel).write({'line_ids': [
            Command.update(line.id, {
                'balance': -line.balance,
                'amount_currency': -line.amount_currency,
            })
            for line in reverse_moves.line_ids
            if line.move_id.move_type == 'entry' or line.display_type == 'cogs'
        ]})

        # Reconcile moves together to cancel the previous one.
        if cancel:
            reverse_moves.with_context(move_reverse_cancel=cancel)._post(soft=False)
            for move, reverse_move in zip(self, reverse_moves):
                group = defaultdict(list)
                for line in (move.line_ids + reverse_move.line_ids).filtered(lambda l: not l.reconciled):
                    group[(line.account_id, line.currency_id)].append(line.id)
                for (account, dummy), line_ids in group.items():
                    if account.reconcile or account.account_type in ('asset_cash', 'liability_credit_card'):
                        self.env['account.move.line'].browse(line_ids).with_context(move_reverse_cancel=cancel).reconcile()

        return reverse_moves

    @api.onchange("invoice_payment_term_id")
    def _onchange_payment_term(self):
        if self.invoice_payment_term_id and self.invoice_payment_term_id.dte_sii_code:
            self.forma_pago = self.invoice_payment_term_id.dte_sii_code

    @api.model
    def name_search(self, name, args=None, operator="ilike", limit=100):
        args = args or []
        recs = self.browse()
        if not recs:
            recs = self.search([("name", operator, name)] + args, limit=limit)
        return recs.name_get()

    def action_invoice_cancel(self):
        for r in self:
            if r.sii_xml_request and r.sii_result not in [False, "draft", "NoEnviado", "Anulado"]:
                raise UserError(_("You can not cancel a valid document on SII"))
        return super(AccountMove, self).action_invoice_cancel()


    def unlink(self):
        to_unlink = self.env['account.move']
        for r in self:
            if r.sii_xml_request and r.sii_result in ["Aceptado", "Reparo", "Rechazado"]:
                raise UserError(_("You can not delete a valid document on SII"))
            to_unlink += r
        return super(AccountMove, to_unlink).unlink()

    @api.constrains("ref", "partner_id", "company_id", "move_type", "journal_document_class_id")
    def _check_reference_in_invoice(self):
        moves = self.filtered(lambda move: move.is_purchase_document() and move.ref)
        for r in moves:
            if r.move_type in ["in_invoice", "in_refund"] and r.sii_document_number:
                domain = [
                    ("move_type", "=", r.move_type),
                    ("sii_document_number", "=", r.sii_document_number),
                    ("partner_id", "=", r.partner_id.id),
                    ("journal_document_class_id.sii_document_class_id", "=", r.document_class_id.id),
                    ("company_id", "=", r.company_id.id),
                    ("id", "!=", r.id),
                    ("state", "!=", "cancel"),
                ]
                move_ids = r.search(domain)
                if move_ids:
                    raise UserError(
                        u"El numero de factura debe ser unico por Proveedor.\n"
                        u"Ya existe otro documento con el numero: %s para el proveedor: %s"
                        % (r.sii_document_number, r.partner_id.display_name)
                    )

    @api.onchange("journal_document_class_id")
    def set_document_class_id(self):
        for r in self:
            r.document_class_id = r.journal_document_class_id.sii_document_class_id

    def _validaciones_uso_dte(self):
        if not self.document_class_id:
            raise UserError("NO tiene seleccionado tipo de documento")
        if (self.es_nc() or self.es_nd()) and not self.referencias:
            raise UserError("Las Notas deben llevar por obligación una referencia al documento que están afectando")
        if not self.env.user.get_digital_signature(self.company_id):
            raise UserError(
                _(
                    "Usuario no autorizado a usar firma electrónica para esta compañia. Por favor solicitar autorización en la ficha de compañia del documento por alguien con los permisos suficientes de administrador"
                )
            )
        if not self.env.ref("base.lang_es_CL").active:
            raise UserError(_("Lang es_CL must be enabled"))
        if not self.env.ref("base.CLP").active:
            raise UserError(_("Currency CLP must be enabled"))
        if self.move_type in ["out_refund", "in_refund"] and not self.es_nc():
            raise UserError(_("El tipo de documento %s, no es de tipo Rectificativo" % self.document_class_id.name))
        if self.move_type in ["out_invoice", "in_invoice"] and self.es_nc():
            raise UserError(_("El tipo de documento %s, no es de tipo Documento" % self.document_class_id.name))
        for gd in self.global_descuentos_recargos:
            if gd.valor <= 0:
                raise UserError(
                    _("No puede ir una línea igual o menor que 0, elimine la línea o verifique el valor ingresado")
                )
        if self.company_id.tax_calculation_rounding_method != "round_globally":
            raise UserError("El método de redondeo debe ser Estríctamente Global")

    def _recompute_global_gdr_lines(self):
        self.ensure_one()
        if self.state != 'draft':
            return
        def _apply_global_gdr(self, amount, amount_currency, global_gdr_line, gdr, taxes):
            if gdr.type == 'D':
                amount_currency *= -1
            gdr_line_vals = {
                'quantity': 1,
                'balance': amount_currency,
                'amount_currency': amount_currency,
                'partner_id': self.partner_id.id,
                'move_id': self.id,
                'currency_id': self.currency_id.id,
                'company_id': self.company_id.id,
                'company_currency_id': self.company_id.currency_id.id,
                'display_type': gdr.type,
                'name': gdr.name,
                'account_id': gdr.account_id.id,
                'tax_ids': [Command.set(taxes.ids)],
            }
            # Create or update the global gdr line.
            if global_gdr_line:
                global_gdr_line.write(gdr_line_vals)
            else:
                global_gdr_line = self.env['account.move.line'].create(
                    gdr_line_vals)
        total_gd = 0
        total_gr = 0
        total_gd_taxed = 0
        total_gr_taxed = 0
        gds = self.line_ids.filtered(lambda l: l.display_type=='D')
        grs = self.line_ids.filtered(lambda l: l.display_type=='R')

        for gdr in self.global_descuentos_recargos:
            if not gdr.account_id:
                continue
            gd = False
            taxes = self.env['account.tax']
            for line in self.invoice_line_ids:
                for t in line.tax_ids:
                    if gdr.impuesto == "afectos" and t.amount > 0 and t not in taxes:
                        taxes += t
                    elif gdr.impuesto != "afectos" and t not in taxes:
                        taxes += t
            for line in gds:
                if line.name == gdr.name:
                    gd = line
                    gds -= gd
            gdr_amount, gdr_amount_currency = gdr.amount_untaxed, gdr.amount_currency
            if self.currency_id.is_zero(gdr_amount):
                    continue
            if gdr.type=="D":
                total_gd += gdr_amount
                total_gd_taxed += gdr.amount
                _apply_global_gdr(self, gdr_amount, gdr_amount_currency, gd, gdr, taxes)
            gr = False
            for line in grs:
                if line.name == gdr.name:
                    gr = line
                    grs -= gr
            if gdr.type=="R":
                total_gr += gdr_amount
                total_gr_taxed += gdr.amount
                _apply_global_gdr(self, gdr_amount, gdr_amount_currency, gr, gdr, taxes)
        gds.unlink()
        grs.unlink()

    def _recompute_comisiones_lines(self):
        self.ensure_one()
        if self.state != 'draft':
            return
        def _apply_comision(self, name, amount, amount_currency, comision_line, comision, taxes):
            comision_line_vals = {
                'quantity': 1,
                'balance': amount,
                'partner_id': self.partner_id.id,
                'move_id': self.id,
                'currency_id': self.currency_id.id,
                'company_id': self.company_id.id,
                'company_currency_id': self.company_id.currency_id.id,
                'display_type': 'C',
                'name': name,
                'account_id': comision.account_id.id,
                'tax_ids': [Command.set(taxes.ids)],
            }
            # Create or update the comision line.
            if comision_line:
                comision_line.write(comision_line_vals)
            else:
                comision_line = self.env['account.move.line'].create(
                    comision_line_vals)
        comisiones = self.line_ids.filtered(lambda l: l.display_type=='C')
        exento = self.env['account.tax'].search([('amount', '=', 0), ('sii_code','=', 0), ('type_tax_use', '=', 'sale'), ('activo_fijo', '=', False) ], limit=1)
        for c in self.comision_ids:
            #if not c.account_id:
            #    continue
            comision_line = False
            name = c.name + '- Afecto'
            for line in comisiones:
                if line.name == name:
                    comision_line = line
                    comisiones -= comision_line

            _apply_comision(self, name, c.valor_neto_comision, c.valor_neto_comision_currency, comision_line, c, c.iva)
            if c.valor_exento_comision:
                comision_line = False
                name = c.name + '- Exento'
                for line in comisiones:
                    if line.name == name:
                        comision_line = line
                        comisiones -= comision_line
                _apply_comision(self, name, c.valor_exento_comision, c.valor_exento_comision_currency, comision_line, c, exento)
        comisiones.unlink()

    def time_stamp(self, formato="%Y-%m-%dT%H:%M:%S"):
        tz = pytz.timezone("America/Santiago")
        return datetime.now(tz_stgo).strftime(formato)

    def crear_intercambio(self):
        rut = self.partner_id.commercial_partner_id.rut()
        envio = self._crear_envio(RUTRecep=rut)
        result = fe.xml_envio(envio)
        return result["sii_xml_request"].encode("ISO-8859-1")

    def _create_attachment(self,):
        url_path = "/download/xml/invoice/%s" % (self.id)
        filename = ("%s.xml" % self.name).replace(" ", "_")
        att = self.env["ir.attachment"].search(
            [("name", "=", filename), ("res_id", "=", self.id), ("res_model", "=", "account.move")], limit=1,
        )
        self.env["sii.respuesta.cliente"].create(
            {"exchange_id": att.id, "type": "RecepcionEnvio", "recep_envio": "no_revisado",}
        )
        if att:
            return att
        xml_intercambio = self.crear_intercambio()
        data = base64.b64encode(xml_intercambio)
        values = dict(
            name=filename,
            url=url_path,
            res_model="account.move",
            res_id=self.id,
            type="binary",
            datas=data,
        )
        att = self.env["ir.attachment"].sudo().create(values)
        return att


    def action_invoice_sent(self):
        result = super(AccountMove, self).action_invoice_sent()
        if self.sii_xml_dte:
            att = self._create_attachment()
            result["context"].update(
                {"default_attachment_ids": att.ids,}
            )
        return result


    def get_xml_file(self):
        url_path = "/download/xml/invoice/%s" % (self.id)
        return {
            "type": "ir.actions.act_url",
            "url": url_path,
            "target": "self",
        }


    def get_xml_exchange_file(self):
        url_path = "/download/xml/invoice_exchange/%s" % (self.id)
        return {
            "type": "ir.actions.act_url",
            "url": url_path,
            "target": "self",
        }

    def get_folio(self):
        # saca el folio directamente de la secuencia
        return self.sii_document_number

    def format_vat(self, value, con_cero=False):
        ''' Se Elimina el 0 para prevenir problemas con el sii, ya que las muestras no las toma si va con
        el 0 , y tambien internamente se generan problemas, se mantiene el 0 delante, para cosultas, o sino retorna "error de datos"'''
        if not value or value == "" or value == 0:
            value = "CL666666666"
            # @TODO opción de crear código de cliente en vez de rut genérico
        rut = value[:10] + "-" + value[10:]
        if not con_cero:
            rut = rut.replace("CL0", "")
        rut = rut.replace("CL", "")
        return rut

    def pdf417bc(self, ted, columns=13, ratio=3):
        bc = pdf417gen.encode(ted, security_level=5, columns=columns, encoding="ISO-8859-1",)
        image = pdf417gen.render_image(bc, padding=15, scale=1, ratio=ratio,)
        return image


    def get_related_invoices_data(self):
        """
        List related invoice information to fill CbtesAsoc.
        """
        self.ensure_one()
        rel_invoices = self.search(
            [("number", "=", self.origin), ("state", "not in", ["draft", "proforma", "proforma2", "cancel"])]
        )
        return rel_invoices

    def _acortar_str(self, texto, size=1):
        c = 0
        cadena = ""
        while c < size and c < len(texto):
            cadena += texto[c]
            c += 1
        return cadena


    def do_dte_send_invoice(self, n_atencion=None):
        ids = []
        envio_boleta = False
        for inv in self.with_context(lang="es_CL"):
            if inv.sii_result in ["", "NoEnviado", "Rechazado"]:
                if inv.sii_result in ["Rechazado"]:
                    inv._timbrar()
                    if len(inv.sii_xml_request.move_ids) == 1:
                        inv.sii_xml_request.unlink()
                    else:
                        inv.sii_xml_request = False
                inv.sii_result = "EnCola"
                inv.sii_message = ""
                ids.append(inv.id)
        if not isinstance(n_atencion, string_types):
            n_atencion = ""
        if ids:
            self.env["sii.cola_envio"].create(
                {
                    "company_id": self[0].company_id.id,
                    "doc_ids": ids,
                    "model": "account.move",
                    "user_id": self.env.user.id,
                    "tipo_trabajo": "envio",
                    "n_atencion": n_atencion,
                    "set_pruebas": self._context.get("set_pruebas", False),
                    "send_email": False
                    if self[0].company_id.dte_service_provider == "SIICERT"
                    or not self.env["ir.config_parameter"].sudo().get_param("account.auto_send_email", default=True)
                    else True,
                }
            )

    def es_nc(self):
        if not self.referencias or self.move_type not in ["out_refund", "in_refund"]:
            return False
        return self.document_class_id.es_nc()

    def es_nd(self):
        if not self.referencias or self.move_type not in ["out_invoice", "in_invoice"]:
            return False
        return self.document_class_id.es_nd()

    def es_boleta(self):
        return self.document_class_id.es_boleta()

    def es_nc_boleta(self):
        if not self.es_nc() and not self.es_nd():
            return False
        return any(r.sii_referencia_TpoDocRef.es_boleta() for r in self.referencias)

    def es_factura_compra(self):
        return self.document_class_id.es_factura_compra()

    def es_nc_factura_compra(self):
        if not self.es_nc() and not self.es_nd():
            return False
        return any(r.sii_referencia_TpoDocRef.es_factura_compra() for r in self.referencias)

    def _actecos_emisor(self):
        actecos = []
        if not self.journal_id.journal_activities_ids:
            raise UserError("El Diario no tiene ACTECOS asignados")
        for acteco in self.journal_id.journal_activities_ids:
            actecos.append(acteco.code)
        return actecos

    def _id_doc(self, resumen):
        IdDoc = {}
        IdDoc["TipoDTE"] = self.document_class_id.sii_code
        IdDoc["Folio"] = self.get_folio()
        IdDoc["FchEmis"] = self.invoice_date.strftime("%Y-%m-%d")
        if self.es_boleta():
            IdDoc["IndServicio"] = 3  # @TODO agregar las otras opciones a la fichade producto servicio
        if self.ticket and not self.es_boleta():
            IdDoc["TpoImpresion"] = "T"
        if self.ind_servicio:
            IdDoc["IndServicio"] = self.ind_servicio
        # todo: forma de pago y fecha de vencimiento - opcional
        if resumen['tax_include'] and resumen['MntExe'] == 0 and \
                not self.es_boleta():
            IdDoc["MntBruto"] = 1
        if not self.es_boleta():
            IdDoc["FmaPago"] = self.forma_pago or 1
        if not resumen['tax_include'] and self.es_boleta():
            IdDoc["IndMntNeto"] = 2
        # if self.es_boleta():
        # Servicios periódicos
        #    IdDoc['PeriodoDesde'] =
        #    IdDoc['PeriodoHasta'] =
        if not self.es_boleta() and self.invoice_date_due:
            IdDoc["FchVenc"] = self.invoice_date_due.strftime("%Y-%m-%d") or \
                datetime.strftime(datetime.now(), "%Y-%m-%d")
        return IdDoc

    def _emisor(self):
        Emisor = {}
        Emisor["RUTEmisor"] = self.company_id.partner_id.rut()
        if self.es_boleta():
            Emisor["RznSocEmisor"] = self._acortar_str(self.company_id.partner_id.name, 100)
            Emisor["GiroEmisor"] = self._acortar_str(self.company_id.activity_description.name, 80)
        else:
            Emisor["RznSoc"] = self._acortar_str(self.company_id.partner_id.name, 100)
            Emisor["GiroEmis"] = self._acortar_str(self.company_id.activity_description.name, 80)
            if self.company_id.phone:
                Emisor["Telefono"] = self._acortar_str(self.company_id.phone, 20)
            Emisor["CorreoEmisor"] = self.company_id.dte_email_id.name_get()[0][1]
            Emisor["Actecos"] = self._actecos_emisor()
        dir_origen = self.company_id
        if self.journal_id.sucursal_id:
            Emisor['Sucursal'] = self._acortar_str(self.journal_id.sucursal_id.partner_id.name, 20)
            Emisor["CdgSIISucur"] = self._acortar_str(self.journal_id.sucursal_id.sii_code, 9)
            dir_origen = self.journal_id.sucursal_id.partner_id
        Emisor['DirOrigen'] = self._acortar_str(dir_origen.street + ' ' + (dir_origen.street2 or ''), 70)
        if not dir_origen.city_id:
            raise UserError("Debe ingresar la Comuna de compañía emisora")
        Emisor['CmnaOrigen'] = dir_origen.city_id.name
        if not dir_origen.city:
            raise UserError("Debe ingresar la Ciudad de compañía emisora")
        Emisor["CiudadOrigen"] = self.company_id.city
        Emisor["Modo"] = "produccion" if self.company_id.dte_service_provider == "SII" else "certificacion"
        Emisor["NroResol"] = self.company_id.dte_resolution_number
        Emisor["FchResol"] = self.company_id.dte_resolution_date.strftime("%Y-%m-%d")
        Emisor["ValorIva"] = 19
        return Emisor

    def _receptor(self):
        Receptor = {}
        commercial_partner_id = self.commercial_partner_id or self.partner_id.commercial_partner_id
        if not commercial_partner_id.vat and not self.es_boleta() and not self.es_nc_boleta():
            raise UserError("Debe Ingresar RUT Receptor")
        # if self.es_boleta():
        #    Receptor['CdgIntRecep']
        Receptor["RUTRecep"] = commercial_partner_id.rut()
        Receptor["RznSocRecep"] = self._acortar_str(commercial_partner_id.name, 100)
        if not self.partner_id or Receptor["RUTRecep"] == "66666666-6":
            return Receptor
        if not self.es_boleta() and not self.es_nc_boleta():
            GiroRecep = self.acteco_id.name or commercial_partner_id.activity_description.name
            if not GiroRecep:
                raise UserError(_("Seleccione giro del partner"))
            Receptor["GiroRecep"] = self._acortar_str(GiroRecep, 40)
        if self.partner_id.phone or commercial_partner_id.phone:
            Receptor["Contacto"] = self._acortar_str(
                self.partner_id.phone or commercial_partner_id.phone or self.partner_id.email, 80
            )
        if (
            commercial_partner_id.email
            or commercial_partner_id.dte_email
            or self.partner_id.email
            or self.partner_id.dte_email
        ) and not self.es_boleta():
            Receptor["CorreoRecep"] = (
                commercial_partner_id.dte_email
                or self.partner_id.dte_email
                or commercial_partner_id.email
                or self.partner_id.email
            )
        street_recep = self.partner_id.street or commercial_partner_id.street or False
        if (
            not street_recep
            and not self.es_boleta()
            and not self.es_nc_boleta()
            and self.move_type not in ["in_invoice", "in_refund"]
        ):
            # or self.indicador_servicio in [1, 2]:
            raise UserError("Debe Ingresar dirección del cliente")
        street2_recep = self.partner_id.street2 or commercial_partner_id.street2 or False
        if street_recep or street2_recep:
            Receptor["DirRecep"] = self._acortar_str(street_recep + (" " + street2_recep if street2_recep else ""), 70)
        cmna_recep = self.partner_id.city_id.name or commercial_partner_id.city_id.name or self.partner_id.state_id.name
        if (
            not cmna_recep
            and not self.es_boleta()
            and not self.es_nc_boleta()
            and self.move_type not in ["in_invoice", "in_refund"]
        ):
            raise UserError("Debe Ingresar Comuna del cliente")
        else:
            Receptor["CmnaRecep"] = cmna_recep
        ciudad_recep = self.partner_id.city or commercial_partner_id.city
        if ciudad_recep:
            Receptor["CiudadRecep"] = ciudad_recep
        return Receptor

    def _comisiones(self):
        Comisiones = []
        sequence = 0
        for c in self.comision_ids:
            sequence = (c.sequence or sequence ) +1
            Comisiones.append({
                'NroLinCom': sequence,
                'TipoMovim': c.tipo_movimiento,
                'Glosa': c.name,
                'TasaComision': c.tasa_comision,
                'ValComNeto': self.currency_id.round(c.valor_neto_comision),
                'ValComExe': self.currency_id.round(c.valor_exento_comision),
                'ValComIVA': self.currency_id.round(c.valor_iva_comision),
            })
        return Comisiones

    def _totales_otra_moneda(self, currency_id, totales):
        Totales = {}
        Totales["TpoMoneda"] = self._acortar_str(currency_id.abreviatura, 15)
        Totales["TpoCambio"] = round(currency_id.rate, 10)
        if totales['MntNeto']:
            MntNeto = totales['MntNeto']
            if currency_id != self.currency_id:
                MntNeto = currency_id._convert(totales['MntNeto'],
                                               self.currency_id,
                                               self.company_id,
                                               self.invoice_date)
            Totales["MntNetoOtrMnda"] = MntNeto
        if totales['MntExe']:
            MntExe = totales['MntExe']
            if currency_id != self.currency_id:
                MntExe = currency_id._convert(totales['MntExe'],
                                                         self.currency_id,
                                                         self.company_id,
                                                         self.invoice_date)
            Totales["MntExeOtrMnda"] = MntExe
        if totales.get('MntBase', 0):
            MntBase = totales['MntBase']
            if currency_id != self.currency_id:
                MntBase = currency_id._convert(totales['MntBase'],
                                                         self.currency_id,
                                                         self.company_id,
                                                         self.invoice_date)
            Totales["MntFaeCarneOtrMnda"] = MntBase
        if totales['TasaIVA']:
            IVA = totales['MntIVA']
            if currency_id != self.currency_id:
                IVA = currency_id._convert(totales['MntIVA'],
                                                         self.currency_id,
                                                         self.company_id,
                                                         self.invoice_date)
            Totales["IVAOtrMnda"] = IVA
        MntTotal = totales['MntTotal']
        if currency_id != self.currency_id:
            MntTotal = currency_id._convert(totales['MntTotal'],
                                            self.currency_id,
                                            self.company_id,
                                            self.invoice_date)
        Totales["MntTotOtrMnda"] = MntTotal
        # Totales['TotalPeriodo']
        # Totales['SaldoAnterior']
        return Totales

    def _totales_normal(self, currency_id, totales):
        Totales = {}
        if totales['MntNeto']:
            MntNeto = totales['MntNeto']
            if currency_id != self.currency_id:
                MntNeto = currency_id._convert(totales['MntNeto'],
                                               self.currency_id,
                                               self.company_id,
                                               self.invoice_date)
            Totales["MntNeto"] = currency_id.round(MntNeto)
        if totales['MntExe']:
            MntExe = totales['MntExe']
            if currency_id != self.currency_id:
                MntExe = currency_id._convert(totales['MntExe'],
                                              self.currency_id,
                                              self.company_id,
                                              self.invoice_date)
            Totales["MntExe"] = currency_id.round(MntExe)
        if totales['MntBase']:
            MntBase = totales['MntBase']
            if currency_id != self.currency_id:
                MntBase = currency_id._convert(totales['MntBase'],
                                           self.currency_id,
                                           self.company_id,
                                           self.invoice_date)
            Totales["MntBase"] = currency_id.round(totales['MntBase'])
        if totales['TasaIVA']:
            Totales["TasaIVA"] = totales['TasaIVA']
            IVA = totales['MntIVA']
            if currency_id != self.currency_id:
                IVA = currency_id._convert(totales['MntIVA'],
                                           self.currency_id,
                                           self.company_id,
                                           self.invoice_date)
            Totales["IVA"] = currency_id.round(IVA)
        if totales['CredEC']:
            Totales["CredEC"] = currency_id.round(totales['CredEC'])
        if totales['MntRet']:
            Totales["MntRet"] = currency_id.round(totales['MntRet'])
        if totales.get('ValComNeto'):
            ValComNeto = totales['ValComNeto']
            if currency_id != self.currency_id:
                ValComNeto = currency_id._convert(
                    totales['ValComNeto'],
                    self.currency_id,
                    self.company_id,
                    self.invoice_date)
            Totales['ValComNeto'] = currency_id.round(ValComNeto)
        if totales.get('ValComExe'):
            ValComExe = totales['ValComExe']
            if currency_id != self.currency_id:
                ValComExe = currency_id._convert(
                    totales['ValComExe'],
                    self.currency_id,
                    self.company_id,
                    self.invoice_date)
            Totales['ValComExe'] = currency_id.round(ValComExe)
        if totales.get('ValComIVA'):
            ValComIVA = totales['ValComIVA']
            if currency_id != self.currency_id:
                ValComIVA = currency_id._convert(
                    totales['ValComIVA'],
                    self.currency_id,
                    self.company_id,
                    self.invoice_date)
            Totales['ValComIVA'] = currency_id.round(ValComIVA)
        MntTotal = totales['MntTotal']
        if currency_id != self.currency_id:
            MntTotal = currency_id._convert(
                totales['MntTotal'],
                self.currency_id,
                self.company_id,
                self.invoice_date)
        Totales["MntTotal"] = currency_id.round(MntTotal)
        if totales['MontoNF']:
            Totales['MontoNF'] = totales['MontoNF']
            Totales['TotalPeriodo'] = MntTotal + totales['MontoNF']
        # Totales['SaldoAnterior']
        VlrPagar = totales.get('VlrPagar', 0)
        if currency_id != self.currency_id:
            VlrPagar = currency_id._convert(
                totales['VlrPagar'],
                self.currency_id,
                self.company_id,
                self.invoice_date)
        Totales["VlrPagar"] = currency_id.round(VlrPagar)
        return Totales

    def _es_exento(self):
        return self.document_class_id.sii_code in [32, 34, 41, 110, 111, 112] or (
            self.referencias and self.referencias[0].sii_referencia_TpoDocRef.sii_code in [32, 34, 41]
        )

    def _totales(self, resumen):
        totales = dict(MntExe=0, MntNeto=0, MntIVA=0, TasaIVA=0,
                       MntTotal=0, MntBase=0, MntRet=0, MontoNF=0, OtrosImp=0,
                       CredEC=0)
        if not resumen['product']:
            return totales
        totales['MntExe'] = resumen['MntExe']
        if self.move_type == 'entry' or self.is_outbound():
            sign = 1
        else:
            sign = -1
        if self._es_exento():
            totales['MntExe'] = self.amount_total
            if self.amount_tax > 0:
                raise UserError("NO pueden ir productos afectos en documentos exentos")
        elif self.amount_untaxed and self.amount_untaxed != 0:
            for t in self.line_ids:
                balance = sign * t.balance
                sii_code = t.tax_line_id.sii_code
                es_retencion = t.tax_repartition_line_id.sii_type in ['R', 'A']
                if sii_code in [14, 15]:
                    if totales['TasaIVA'] == 0:
                        totales['TasaIVA'] = round(t.tax_line_id.amount, 2)
                    totales['MntIVA'] += balance
                    if t.tax_repartition_line_id.credec:
                        totales['CredEC'] += balance
                    elif es_retencion:
                        totales['MntRet'] += balance
                elif not t.tax_line_id.ind_exe and sii_code != 0:
                    totales['OtrosImp'] += balance
                for tl in t.tax_ids:
                    if tl.sii_code in [14, 15]:
                        totales['MntNeto'] += balance
                    if tl.sii_code in [17]:
                        totales['MntBase'] += balance  # @TODO Buscar forma de calcular la base para faenamiento
        if totales['MntIVA'] == 0 and totales['MntExe'] > 0 and not \
                self._es_exento() and self.document_class_id.sii_code not in [
                                                                60, 61, 55, 56]:
            raise UserError("Debe ir almenos un producto afecto")
        val_com_neto = 0
        val_com_exe = 0
        val_com_iva = 0
        iva = False
        if self.comision_ids:
            for c in self.comision_ids:
                val_com_neto += c.valor_neto_comision
                val_com_exe += c.valor_exento_comision
                val_com_iva += c.valor_iva_comision
            if val_com_neto:
                totales['ValComNeto'] = val_com_neto
                totales['MntNeto'] += val_com_neto
                iva = c.iva
            if val_com_exe:
                totales['ValComExe'] = val_com_exe
                totales['MntExe'] += val_com_exe
        if val_com_neto:
            taxes = iva.compute_all(
                val_com_neto,
                quantity=1,
                currency=self.currency_id,
                is_refund=self.move_type in ('out_refund', 'in_refund'),
                handle_price_include=True,
            )
            val_com_iva = taxes['taxes'][0]['amount']
            totales['ValComIVA'] = val_com_iva
            totales['MntIVA'] += val_com_iva
        totales['MntTotal'] = totales['MntNeto'] + totales['MntExe'] + \
            totales['MntIVA'] + totales['OtrosImp'] + totales['MontoNF'] - \
            totales['CredEC'] - totales['MntRet'] - val_com_neto - val_com_exe \
            - val_com_iva
        if not self.document_class_id.es_exportacion():
            totales['VlrPagar'] = totales['MntTotal']
        return totales

    def currency_base(self):
        return self.env.ref("base.CLP")

    def currency_target(self):
        if self.currency_id != self.currency_base():
            return self.currency_id
        return False

    def _encabezado(self, resumen):
        Encabezado = {}
        Encabezado["IdDoc"] = self._id_doc(resumen)
        Encabezado["Emisor"] = self._emisor()
        Encabezado["Receptor"] = self._receptor()
        currency_base = self.currency_base()
        another_currency_id = self.currency_target()
        totales = self._totales(resumen)

        Encabezado["Totales"] = self._totales_normal(currency_base, totales)
        if another_currency_id:
            Encabezado["OtraMoneda"] = self._totales_otra_moneda(
                another_currency_id, totales
            )
        return Encabezado

    def _validaciones_caf(self, caf):
        fecha_timbre = fields.Date.context_today(self.with_context(tz=tz_stgo))
        if (self.document_class_id.es_factura_afecta() or \
            self.document_class_id.es_nc() or self.document_class_id.es_nd()) \
             and fecha_timbre >= caf.expiration_date:
            raise UserError(
                """CAF para %s a utilizar ya vencido, por favor anular este folio  %s  y anular en el SII, luego retimbrar con un nuevo folio no vencido."""
                % (caf.document_class_id.name, self.sii_document_number)
            )
        if fecha_timbre < caf.issued_date:
            raise UserError("La fecha del timbraje no puede ser menor a la fecha de emisión del CAF")

    def is_price_included(self):
        if not self.invoice_line_ids or not self.invoice_line_ids[0].tax_ids:
            return False
        tax = self.invoice_line_ids[0].tax_ids[0]
        if tax.price_include or (not tax.sii_detailed and (self.es_boleta() or self.es_nc_boleta())):
            return True
        return False
    
    def _special_characters_replace(self, text):
        if not text:
            return text
        replacements = {
            '&': 'Y',
            '<': '',
            '>': '',
            '"': '',
            "'": '',
            "–": '-'
        }
        for old, new in replacements.items():
            text = text.replace(old, new)
        return text

    def _get_dte_line_description(self, line):
        if not line.name and line._uses_variant_description():
            return line._get_variant_description()
        return line.name

    def _get_nro_lin_det(self, line, posicion, usados):
        """Devuelve un ``NroLinDet`` válido (entero 1..99) y no repetido para la línea.

        ``DTE_v10.xsd`` exige ``NroLinDet`` como ``xs:positiveInteger`` con
        ``maxInclusive 99``. Este módulo redefine ``account.move.line.sequence`` con
        ``default=-1``, así que las líneas creadas por código (``copy()``,
        ``_reverse_moves()``, importaciones) no cumplen ese rango y se usa la posición
        de la línea dentro del detalle. Si esa posición ya está tomada se busca el
        siguiente número libre mayor, para no alterar el orden del detalle.
        """
        secuencia = line.sequence or 0
        if 0 < secuencia <= 99 and secuencia not in usados:
            return secuencia
        nro = max(max(usados) + 1, posicion) if usados else posicion
        if nro > 99 or nro in usados:
            nro = next((i for i in range(1, 100) if i not in usados), nro)
        return nro

    def _invoice_lines(self):
        invoice_lines = []
        product = True
        MntExe = 0
        MontoNF = 0
        currency_base = self.currency_base()
        currency_id = self.currency_target()
        taxInclude = self.document_class_id.es_boleta()
        nro_lin_det = 0
        nro_lin_det_usados = []
        #if (
        #    self.env["account.move.line"]
        #    .with_context(lang="es_CL")
        #    .search(["|", ("sequence", "=", -1), ("sequence", "=", 0), ("move_id", "=", self.id)])
        #):
        #    self._onchange_invoice_line_ids()
        for line in self.with_context(lang="es_CL").invoice_line_ids:
            if not line.tpo_doc_liq and (not line.account_id or not line.product_id):
                continue
            if not line.name and not line.product_id:
                raise UserError(
                    _("Debe ingresar un producto o una descripción/etiqueta en la línea %s del documento %s")
                    % (line.id, self.display_name)
                )
            product = line.product_id.default_code != "NO_PRODUCT"
            lines = {}
            nro_lin_det += 1
            lines["NroLinDet"] = self._get_nro_lin_det(line, nro_lin_det, nro_lin_det_usados)
            nro_lin_det_usados.append(lines["NroLinDet"])
            cdg_items = []
            if product and line.product_id.default_code:
                cdg_items.append({
                    "TpoCodigo": "INT1",
                    "VlrCodigo": line.product_id.default_code
                })
            if line.product_id.barcode:
                cdg_items.append({
                    "TpoCodigo": "EAN13",
                    "VlrCodigo": line.product_id.barcode
                })
            if self.use_codigos_adicionales:
                for cdg in line.cdg_item_ids:
                    if not cdg.vlr_codigo:
                        raise UserError(_(
                            'Falta el Valor Código en la línea de "%s" '
                            '(pestaña Códigos Adicionales).'
                        ) % line.product_id.display_name)
                    cdg_items.append({
                        "TpoCodigo": cdg.tpo_codigo,
                        "VlrCodigo": cdg.vlr_codigo,
                    })
            if cdg_items:
                lines["CdgItem"] = cdg_items
            details = line.get_tax_detail()
            lines["Impuesto"] = details['impuestos']
            taxInclude = details['taxInclude']
            if details.get('cod_imp_adic'):
                lines['CodImpAdic'] = details['cod_imp_adic']
                if taxInclude and not details['desglose']:
                    raise UserError("Con impuestos adicionales, la configuración impuesto incluído debe llevar marcado desglose de impuesto en la ficha del impuesto por obligación")
            if line.tpo_doc_liq:
                lines['TpoDocLiq'] = line.tpo_doc_liq.sii_code
            if details.get('IndExe'):
                lines['IndExe'] = details['IndExe']
                if details['IndExe'] not in [2, 6]:
                    MntExe += details['MntExe']
                elif details['IndExe'] in [2, 6]:
                    if details['IndExe'] == 2:
                        MontoNF += details['MntExe']
                    else:
                        MontoNF -= details['MntExe']
            # if line.product_id.move_type == 'events':
            #   lines['ItemEspectaculo'] =
            #            if self.es_boleta():
            #                lines['RUTMandante']
            if line.product_id:
                NmbItem=self._special_characters_replace(line.product_id.with_context(display_default_code=False).name)
                lines["NmbItem"] = NmbItem
                description = self._get_dte_line_description(line)
                if description and line.product_id.name != description:
                    lines["DscItem"] = self._special_characters_replace(description)

            else:
                lines['NmbItem'] = line.name
            # lines['InfoTicket']
            MontoItem = 0
            qty = 0
            if product:
                qty = round(line.quantity, 4)
                if qty == 0:
                    qty = 1
                elif qty < 0:
                    raise UserError("Cantidad no puede ser menor que 0")
                uom_name = line.product_uom_id.with_context(
                        exportacion=self.document_class_id.es_exportacion()
                    ).name_get()
                if uom_name:
                    lines["UnmdItem"] = uom_name[0][1][:4]
                if line.product_id:
                    price_unit = details['price_unit']
                    lines["PrcItem"] = round(price_unit, 6)
                    if currency_id:
                        lines["OtrMnda"] = {}
                        lines["OtrMnda"]["PrcOtrMon"] = round(
                            currency_base._convert(
                                price_unit, currency_id, self.company_id, self.invoice_date, round=False
                            ),
                            6,
                        )
                        lines["OtrMnda"]["Moneda"] = self._acortar_str(currency_id.name, 3)
                        lines["OtrMnda"]["FctConv"] = round(currency_id.rate, 4)
                MontoItem = line.price_subtotal
                if taxInclude:
                    MontoItem = line.price_total
                if line.discount > 0:
                    lines["DescuentoPct"] = line.discount
                    DescMonto = line.discount_amount
                    if details['desglose']:
                        taxes_res = line._get_price_total_and_subtotal_model(
                            DescMonto,
                            1,
                            0,
                            currency_base,
                            line.product_id,
                            self.partner_id,
                            line.tax_ids,
                            self.move_type)
                        DescMonto = taxes_res.get('price_subtotal', 0.0)
                    lines["DescuentoMonto"] = DescMonto
                    if currency_id:
                        lines["DescuentoMonto"] = currency_base._convert(
                            DescMonto, currency_id, self.company_id, self.invoice_date
                        )
                        lines["OtrMnda"]["DctoOtrMnda"] = DescMonto
                if line.discount < 0:
                    lines["RecargoPct"] = line.discount * -1
                    RecargoMonto = line.discount_amount * -1
                    if details['desglose']:
                        taxes_res = line._get_price_total_and_subtotal_model(
                            RecargoMonto,
                            1,
                            0,
                            currency_base,
                            line.product_id,
                            self.partner_id,
                            line.tax_ids,
                            self.move_type)
                        DescMonto = taxes_res.get('price_subtotal', 0.0)
                    lines["RecargoMonto"] = RecargoMonto
                    if currency_id:
                        lines["OtrMnda"]["RecargoOtrMnda"] = currency_base._convert(
                            RecargoMonto, currency_id, self.company_id, self.invoice_date
                        )
                if currency_id:
                    lines["OtrMnda"]["MontoItemOtrMnda"] = currency_base._convert(
                        MontoItem, currency_id, self.company_id, self.invoice_date
                    )
                if taxInclude and details['desglose']:
                    taxInclude = False
            lines["QtyItem"] = qty
            lines["MontoItem"] = MontoItem
            if MontoItem < 0 and not self.document_class_id.es_liquidacion():
                raise UserError(_("No pueden ir valores negativos en las líneas de detalle"))
            if lines.get("PrcItem", 1) == 0:
                del lines["PrcItem"]
            invoice_lines.append(lines)
        if self.invoice_cash_rounding_id:
            cash_rounding = self.line_ids.filtered(lambda l: l.display_type=='rounding')
            if cash_rounding:
                sign = self.direction_sign
                MontoItem = cash_rounding.balance * sign
                MontoNF += MontoItem
                invoice_lines.append({
                    'NroLinDet': (max(nro_lin_det_usados) if nro_lin_det_usados else 0) + 1,
                    'NmbItem': cash_rounding.name,
                    'QtyItem': 1,
                    'MontoItem': MontoItem if MontoItem > 0 else MontoItem * -1,
                    'IndExe': 2 if MontoItem > 0 else 6
                })
        return {
            "Detalle": invoice_lines,
            "MntExe": MntExe,
            "product": product,
            "tax_include": taxInclude,
            "MontoNF": MontoNF,
        }

    def _gdr(self):
        result = []
        lin_dr = 1
        currency_base = self.currency_base()
        for dr in self.global_descuentos_recargos:
            dr_line = {}
            dr_line["NroLinDR"] = lin_dr
            dr_line["TpoMov"] = dr.type
            if dr.gdr_detail:
                dr_line["GlosaDR"] = dr.gdr_detail
            disc_type = "%"
            if dr.gdr_type == "amount":
                disc_type = "$"
            dr_line["TpoValor"] = disc_type
            dr_line["ValorDR"] = currency_base.round(dr.valor)
            if self.currency_id != currency_base:
                currency_id = self.currency_id
                dr_line["ValorDROtrMnda"] = currency_base._convert(
                    dr.valor, currency_id, self.company_id, self.invoice_date
                )
            if self.document_class_id.sii_code in [34] and (
                self.referencias and self.referencias[0].sii_referencia_TpoDocRef.sii_code == "34"
            ):  # solamente si es exento
                dr_line["IndExeDR"] = 1
            result.append(dr_line)
            lin_dr += 1
        return result

    def _validar_detalle_dte(self, resumen):
        """Impide timbrar un DTE sin líneas de detalle.

        El esquema ``DTE_v10.xsd`` del SII exige al menos un ``Detalle``; si queda
        vacío, la librería rechaza el XML con un mensaje críptico del tipo
        "Element '{...}Referencia': This element is not expected. Expected is
        ( {...}Detalle )". Aquí se reemplaza por un error accionable que nombra las
        líneas excluidas.
        """
        if (resumen or {}).get("Detalle"):
            return
        lineas = self.invoice_line_ids
        if not lineas:
            raise UserError(
                _(
                    "El documento %s no tiene líneas de detalle, por lo que el SII rechazaría "
                    "el DTE: agregue al menos una línea con producto o descripción."
                )
                % self.display_name
            )
        excluidas = "\n".join(
            "  - %s (secuencia %s, cuenta: %s)"
            % (
                line.name or _("sin descripción"),
                line.sequence,
                line.account_id.display_name or _("sin cuenta"),
            )
            for line in lineas[:10]
        )
        if len(lineas) > 10:
            excluidas += "\n  - %s" % (_("... y %s líneas más") % (len(lineas) - 10))
        raise UserError(
            _(
                "El documento %s no generó ninguna línea de detalle para el DTE.\n"
                "Estas líneas no se pueden incluir porque no tienen producto ni descripción, "
                "o les falta la cuenta contable:\n%s\n"
                "Agregue un producto o una descripción a la línea (y su cuenta) antes de validar."
            )
            % (self.display_name, excluidas)
        )

    def _dte(self, n_atencion=None):
        dte = {}
        resumen = self._invoice_lines()
        self._validar_detalle_dte(resumen)
        dte["Encabezado"] = self._encabezado(resumen)
        lin_ref = 1
        ref_lines = []
        if self._context.get("set_pruebas", False):
            RazonRef = "CASO"
            if not self.es_boleta() and n_atencion:
                RazonRef += " " + n_atencion
            RazonRef += "-" + str(self.sii_batch_number)
            ref_line = {}
            ref_line["NroLinRef"] = lin_ref
            if self.es_boleta():
                ref_line["CodRef"] = "SET"
            else:
                ref_line["TpoDocRef"] = "SET"
                ref_line["FolioRef"] = self.get_folio()
                ref_line["FchRef"] = datetime.strftime(datetime.now(), "%Y-%m-%d")
            ref_line["RazonRef"] = RazonRef
            lin_ref = 2
            ref_lines.append(ref_line)
        if self.referencias:
            for ref in self.referencias:
                ref_line = {}
                ref_line["NroLinRef"] = lin_ref
                if not self.es_boleta():
                    if ref.sii_referencia_TpoDocRef:
                        ref_line["TpoDocRef"] = (
                            self._acortar_str(ref.sii_referencia_TpoDocRef.doc_code_prefix, 3)
                            if ref.sii_referencia_TpoDocRef.use_prefix
                            else ref.sii_referencia_TpoDocRef.sii_code
                        )
                        ref_line["FolioRef"] = ref.origen
                    ref_line["FchRef"] = ref.fecha_documento or datetime.strftime(datetime.now(), "%Y-%m-%d")
                if ref.sii_referencia_CodRef not in ["", "none", False]:
                    ref_line["CodRef"] = ref.sii_referencia_CodRef
                ref_line["RazonRef"] = ref.motivo
                if self.es_boleta():
                    ref_line['CodVndor'] = self.user_id.id
                    # ref_lines["CodCaja"] = self.journal_id.point_of_sale_id.name
                ref_lines.append(ref_line)
                lin_ref += 1
        dte["Detalle"] = resumen["Detalle"]
        dte["DscRcgGlobal"] = self._gdr()
        dte["Referencia"] = ref_lines
        if self.comision_ids:
            dte['Comisiones'] = self._comisiones()
        dte["CodIVANoRec"] = self.no_rec_code
        dte["IVAUsoComun"] = self.iva_uso_comun
        dte["moneda_decimales"] = self.currency_id.decimal_places
        return dte

    def _get_datos_empresa(self, company_id):
        signature_id = self.env.user.get_digital_signature(company_id)
        if not signature_id:
            raise UserError(
                _(
                    """There are not a Signature Cert Available for this user, please upload your signature or tell to someelse."""
                )
            )
        emisor = self._emisor()
        return {
            "Emisor": emisor,
            "firma_electronica": signature_id.parametros_firma(),
        }

    def _sii_sanitize_payload(self, datos):
        return sii_sanitize_record_payload(self, datos, self.company_id)

    def _timbrar(self, n_atencion=None):
        folio = self.get_folio()
        datos = self._get_datos_empresa(self.company_id)
        domain_caf = [
            ('start_nm', '<=', folio),
            ('final_nm', '>=', folio),
            ('company_id', '=', self.env.company.id),
            ('document_class_id', '=', self.document_class_id.id),
        ]
        caf = self.env['dte.caf'].search(domain_caf)
        if caf:
            self._validaciones_caf(caf)
        else:
            sequence_id = self.journal_document_class_id.sequence_id
            firma = self.env.user.sudo().get_digital_signature(self.company_id)
            wiz_caf = self.env["dte.caf.apicaf"].create({
                "company_id": self.company_id.id,
                "sequence_id": sequence_id.id,
                "firma": firma.id,
            })
            wiz_caf.conectar_api()
            if not wiz_caf.id_peticion:
                raise CafNotFoundError(self.document_class_id.name)
            if wiz_caf.api_max_autor <= 0:
                raise UserError(
                    _("El SII no autoriza más folios para %s en este momento "
                      "(folios disponibles sin usar: %s). "
                      "Verifique situación tributaria en www.sii.cl")
                    % (self.document_class_id.name, wiz_caf.api_folios_disp)
                )
            wiz_caf.cant_doctos = wiz_caf.api_max_autor
            wiz_caf.obtener_caf()
            caf = self.env['dte.caf'].search(domain_caf)
            if not caf:
                raise CafNotFoundError(self.document_class_id.name)
            self._validaciones_caf(caf)

        datos["Documento"] = [
            {
                "TipoDTE": self.document_class_id.sii_code,
                "caf_file": [caf.caf_file],
                "documentos": [self._dte(n_atencion)],
            },
        ]
        result = fe.timbrar(self._sii_sanitize_payload(datos))
        if result[0].get("error"):
            raise UserError(result[0].get("error"))
        bci = self.get_barcode_img(xml=result[0]["sii_barcode"])
        self.write(
            {
                "sii_xml_dte": result[0]["sii_xml_dte"],
                "sii_barcode": result[0]["sii_barcode"],
                "sii_barcode_img": bci,
            }
        )

    def _crear_envio(self, n_atencion=None, RUTRecep="60803000-K"):
        grupos = {}
        batch = 0
        api = False
        for r in self:
            batch += 1
            # si viene una guía/nota referenciando una factura,
            # que por numeración viene a continuación de la guia/nota,
            # será recahazada la guía porque debe estar declarada la factura primero
            if not r.sii_batch_number or r.sii_batch_number == 0:
                r.sii_batch_number = batch
            if r.es_boleta():
                api = True
            if r.sii_batch_number != 0 and r.es_boleta():
                for i in grupos.keys():
                    if i not in [39, 41]:
                        raise UserError(
                            "No se puede hacer envío masivo con contenido mixto, para este envío solamente boleta electrónica, boleta exenta electrónica o NC de Boleta ( o eliminar los casos descitos del set)"
                        )
            if (
                self._context.get("set_pruebas", False) or r.sii_result == "Rechazado" or not r.sii_xml_dte
            ):  # Retimbrar con número de atención y envío
                r._timbrar(n_atencion)
            grupos.setdefault(r.document_class_id.sii_code, [])
            grupos[r.document_class_id.sii_code].append(
                {"NroDTE": r.sii_batch_number, "sii_xml_request": r.sii_xml_dte, "Folio": r.get_folio(),}
            )
            if r.sii_result in ["Rechazado"] or (
                self._context.get("set_pruebas", False) and r.sii_xml_request.state in ["", "draft", "NoEnviado"]
            ):
                if r.sii_xml_request:
                    if len(r.sii_xml_request.move_ids) == 1:
                        r.sii_xml_request.unlink()
                    else:
                        r.sii_xml_request = False
                r.sii_message = ""
        datos = self[0]._get_datos_empresa(self[0].company_id)
        if self._context.get("set_pruebas", False):
            api = False
        datos.update({
            "api": api,
            "RutReceptor": RUTRecep, "Documento": []})
        for k, v in grupos.items():
            datos["Documento"].append(
                {"TipoDTE": k, "documentos": v,}
            )
        return datos


    def do_dte_send(self, n_atencion=None):
        datos = self._crear_envio(n_atencion)
        envio_id = self[0].sii_xml_request
        if not envio_id:
            envio_id = self.env["sii.xml.envio"].create({
                'name': 'temporal',
                'xml_envio': 'temporal',
                'move_ids': [[6,0, self.ids]],
            })
        datos["ID"] = "Env%s" %envio_id.id
        _logger.info("=== DEBUG do_dte_send: envio_id.id=%s, datos[ID]=%s", envio_id.id, datos["ID"])
        result = fe.timbrar_y_enviar(datos)
        _logger.info("=== DEBUG do_dte_send result keys: %s", list(result.keys()) if result else "None")
        _logger.info("=== DEBUG do_dte_send sii_send_ident: %s", result.get("sii_send_ident") if result else "No result")
        envio = {
            "xml_envio": result.get("sii_xml_request", "temporal"),
            "name": result.get("sii_send_filename", "temporal"),
            "company_id": self[0].company_id.id,
            "user_id": self.env.uid,
            "sii_send_ident": result.get("sii_send_ident"),
            "sii_xml_response": result.get("sii_xml_response"),
            "state": result.get("status"),

        }
        _logger.info("=== DEBUG do_dte_send envio dict: %s", envio)
        envio_id.write(envio)
        _logger.info("=== DEBUG do_dte_send after write: envio_id.sii_send_ident=%s", envio_id.sii_send_ident)
        return envio_id

    def _get_dte_status(self):
        datos = self[0]._get_datos_empresa(self[0].company_id)
        datos["Documento"] = []
        docs = {}
        api = False
        for r in self:
            api = r.es_boleta()
            if r.sii_xml_request.state not in ["Aceptado", "Rechazado"]:
                continue
            docs.setdefault(r.document_class_id.sii_code, [])
            docs[r.document_class_id.sii_code].append(r._dte())
        if not docs:
            _logger.warning("En get_dte_status, no docs")
            return
        if self._context.get("set_pruebas", False):
            api = False
        datos['api'] = api
        for k, v in docs.items():
            datos["Documento"].append({"TipoDTE": k, "documentos": v})
        resultado = fe.consulta_estado_dte(datos)
        if not resultado:
            _logger.warning("En get_dte_status, no resultado")
            return
        for r in self:
            id = "T{}F{}".format(r.document_class_id.sii_code, r.sii_document_number)
            r.sii_result = resultado[id]["status"]
            if resultado[id].get("xml_resp"):
                r.sii_message = resultado[id].get("xml_resp")


    def ask_for_dte_status(self):
        for r in self:
            if not r.sii_xml_request and not r.sii_xml_request.sii_send_ident:
                raise UserError("No se ha enviado aún el documento, aún está en cola de envío interna en odoo")
            if r.sii_xml_request.state not in ["Aceptado", "Rechazado"]:
                r.sii_xml_request.with_context(
                    set_pruebas=self._context.get("set_pruebas", False)).get_send_status(r.env.user)
        try:
            self._get_dte_status()
        except Exception as e:
            _logger.warning("Error al obtener DTE Status: %s" % str(e), exc_info=True)
        for r in self:
            mess = False
            if r.sii_result == "Rechazado":
                mess = {
                    "title": "Documento Rechazado",
                    "message": "%s" % r.name,
                    "type": "dte_notif",
                }
            if r.sii_result == "Anulado":
                r.canceled = True
                try:
                    r.action_invoice_cancel()
                except Exception:
                    _logger.warning("Error al cancelar Documento", exc_info=True)
                mess = {
                    "title": "Documento Anulado",
                    "message": "%s" % r.name,
                    "type": "dte_notif",
                }
            if mess:
                self.env["bus.bus"]._sendone(
                    self.env.user.partner_id,
                    'account.move/display_notification', mess)

    def set_dte_claim(self, claim=False):
        if self.document_class_id.sii_code not in [33, 34, 43]:
            self.claim = claim
            return
        tipo_dte = self.document_class_id.sii_code
        datos = self._get_datos_empresa(self.company_id)
        partner_id = self.commercial_partner_id or self.partner_id.commercial_partner_id
        rut_emisor = partner_id.rut()
        datos["DTEClaim"] = [
            {
                "RUTEmisor": rut_emisor,
                "TipoDTE": tipo_dte,
                "Folio": str(self.sii_document_number),
                "Claim": claim,
            }
        ]
        key = "RUT%sT%sF%s" %(rut_emisor,
                              tipo_dte, str(self.sii_document_number))
        try:
            respuesta = fe.ingreso_reclamo_documento(datos)
            self.claim_description = respuesta[key]
        except Exception as e:
            msg = "Error al ingresar Reclamo DTE"
            _logger.warning("{}: {}".format(msg, str(e)), exc_info=True)
            if e.args[0][0] == 503:
                raise UserError(
                    "%s: Conexión al SII caída/rechazada o el SII está temporalmente fuera de línea, reintente la acción"
                    % (msg)
                )
            raise UserError("{}: {}".format(msg, str(e)))
        self.claim_description = respuesta
        if respuesta.get(key,
                         {'respuesta': {'codResp': 9}})['respuesta']["codResp"] in [0, 7]:
            self.claim = claim


    def get_dte_claim(self):
        tipo_dte = self.document_class_id.sii_code
        datos = self._get_datos_empresa(self.company_id)
        rut_emisor = self.company_id.partner_id.rut()
        if self.move_type in ["in_invoice", "in_refund"]:
            partner_id = self.commercial_partner_id or self.partner_id.commercial_partner_id
            rut_emisor = partner_id.rut()
        datos["DTEClaim"] = [
            {
                "RUTEmisor": rut_emisor,
                "TipoDTE": tipo_dte,
                "Folio": str(self.sii_document_number),
            }
        ]
        try:
            respuesta = fe.consulta_reclamo_documento(datos)
            key = "RUT%sT%sF%s" %(rut_emisor,
                                  tipo_dte, str(self.sii_document_number))
            self.claim_description = respuesta[key]
        except Exception as e:
            if e.args[0][0] == 503:
                raise UserError(
                    "%s: Conexión al SII caída/rechazada o el SII está temporalmente fuera de línea, reintente la acción"
                    % (tools.ustr(e))
                )
            raise UserError(tools.ustr(e))


    def wizard_upload(self):
        return {
            "type": "ir.actions.act_window",
            "res_model": "sii.dte.upload_xml.wizard",
            "src_model": "account.move",
            "view_mode": "form",
            "view_type": "form",
            "views": [(False, "form")],
            "target": "new",
            "tag": "action_upload_xml_wizard",
        }


    def invoice_print(self):
        self.ensure_one()
        self.filtered(lambda inv: not inv.sent).write({"sent": True})
        if self.ticket or (self.document_class_id and self.document_class_id.sii_code == 39):
            return self.env.ref("l10n_cl_fe.action_print_ticket").report_action(self)
        return super(AccountMove, self).invoice_print()


    def print_cedible(self):
        """ Print Cedible
        """
        return self.env.ref("l10n_cl_fe.action_print_cedible").report_action(self)


    def print_copy_cedible(self):
        """ Print Copy and Cedible
        """
        return self.env.ref("l10n_cl_fe.action_print_copy_cedible").report_action(self)

    def send_exchange(self):
        commercial_partner_id = self.commercial_partner_id or self.partner_id.commercial_partner_id
        att = self._create_attachment()
        if commercial_partner_id.es_mipyme:
            return
        body = "XML de Intercambio DTE: %s" % (self.name)
        subject = "XML de Intercambio DTE: %s" % (self.name)
        dte_email_id = self.company_id.dte_email_id or self.env.user.company_id.dte_email_id
        dte_receptors = commercial_partner_id.child_ids + commercial_partner_id
        email_to = commercial_partner_id.dte_email + "," if commercial_partner_id.dte_email else  ""
        for dte_email in dte_receptors:
            if not dte_email.send_dte or not dte_email.email:
                continue
            if dte_email.email in ["facturacionmipyme2@sii.cl", "facturacionmipyme@sii.cl"]:
                resp = self.env["sii.respuesta.cliente"].sudo().search([("exchange_id", "=", att.id)])
                resp.recep_envio = "0"
                continue
            if not dte_email.email in email_to:
                email_to += dte_email.email + ","
        if email_to == "":
            return
        values = {
            "res_id": self.id,
            "email_from": dte_email_id.name_get()[0][1],
            "email_to": email_to[:-1],
            "auto_delete": False,
            "model": "account.move",
            "body": body,
            "subject": subject,
            "attachment_ids": [[6, 0, att.ids]],
        }
        send_mail = self.env["mail.mail"].sudo().create(values)
        send_mail.send()


    def manual_send_exchange(self):
        self.send_exchange()


    def _get_report_base_filename(self):
        self.ensure_one()
        if self.document_class_id:
            string_state = ""
            if self.state == "draft":
                string_state = "en borrador "
            report_string = "{} {} {}".format(
                self.document_class_id.report_name or self.document_class_id.name,
                string_state,
                self.sii_document_number or "",
            )
        else:
            report_string = super(AccountMove, self)._get_report_base_filename()
        return report_string


    def exento(self):
        exento = 0
        for l in self.invoice_line_ids:
            if l.tax_ids[0].amount == 0:
                exento += l.price_subtotal
        return exento if exento > 0 else (exento * -1)

    def comisiones(self):
        total = 0
        for c in self.comision_ids:
            total += c.valor_neto_comision + c.valor_iva_comision + c.valor_exento_comision
        return total

    def getTotalDiscount(self):
        total_discount = 0
        for l in self.invoice_line_ids:
            if not l.account_id:
                continue
            total_discount += l.discount_amount
        return self.currency_id.round(total_discount)


    def sii_header(self):
        W, H = (560, 255)
        img = Image.new("RGB", (W, H), color=(255, 255, 255))

        d = ImageDraw.Draw(img)
        w, h = (0, 0)
        for _i in range(10):
            d.rectangle(((w, h), (550 + w, 220 + h)), outline="black")
            w += 1
            h += 1
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 40)
        d.text((50, 30), "R.U.T.: %s" % self.company_id.document_number, fill=(0, 0, 0), font=font)
        d.text((50, 90), self.document_class_id.name, fill=(0, 0, 0), font=font)
        d.text((220, 150), "N° %s" % self.sii_document_number, fill=(0, 0, 0), font=font)
        font = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 20)
        d.text((200, 235), "SII %s" % self.company_id.sii_regional_office_id.name, fill=(0, 0, 0), font=font)

        buffered = BytesIO()
        img.save(buffered, format="PNG")
        imm = base64.b64encode(buffered.getvalue())
        return imm


    def currency_format(self, val, application='Product Price'):
        code = self._context.get('lang') or self.partner_id.lang
        lang = self.env['res.lang'].search([('code', '=', code)])
        precision = self.env['decimal.precision'].precision_get(application)
        string_digits = '%.{}f'.format(precision)
        res = lang.format(string_digits, val
                          ,grouping=True, monetary=True)
        if self.currency_id.symbol:
            if self.currency_id.position == 'after':
                res = '%s %s' % (res, self.currency_id.symbol)
            elif self.currency_id.position == 'before':
                res = '%s %s' % (self.currency_id.symbol, res)
        return res

    def _compute_show_reset_to_draft_button(self):
        super()._compute_show_reset_to_draft_button()
        sii_blocked = {'EnCola', 'Enviado', 'EnProceso', 'Aceptado', 'Proceso'}
        for move in self:
            if move.journal_id.type == 'purchase' and move.state in ('posted', 'cancel'):
                move.show_reset_to_draft_button = True
            elif move.show_reset_to_draft_button and move.journal_id.type == 'sale' and move.sii_result in sii_blocked:
                move.show_reset_to_draft_button = False
