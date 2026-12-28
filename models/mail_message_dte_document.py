# -*- coding: utf-8 -*-
import base64
import logging
import re
import time
from datetime import datetime
from dateutil.relativedelta import relativedelta
from lxml import etree
from markupsafe import Markup
from odoo import api, fields, models, registry
from odoo.exceptions import UserError
from odoo.tools.misc import format_datetime, formatLang
from odoo.tools.safe_eval import safe_eval
from odoo.tools.translate import _

from .dte_product_matcher import normalize_key
from .product_supplierinfo import DTE_MATCH_METHODS
from .supabase_dte import SupabaseDteClient, SupabaseDteError


_logger = logging.getLogger(__name__)

EXISTING_BILL_OUTCOMES = ("replace", "replace_paid", "link_only")
# Bounds of the AI calls of one "match products" run.
AI_DOCUMENT_LIMIT = 10
AI_TIME_BUDGET = 60
try:
    from facturacion_electronica import facturacion_electronica as fe
except ImportError:
    _logger.warning("No se ha podido cargar fe")


class ProcessMailsDocument(models.Model):
    _name = "mail.message.dte.document"
    _description = "Pre Documento Recibido"
    _inherit = ["mail.thread"]

    dte_id = fields.Many2one("mail.message.dte", string="DTE", readonly=True, ondelete="cascade",)
    new_partner = fields.Char(string="Proveedor Nuevo", readonly=True,)
    partner_id = fields.Many2one("res.partner", string="Proveedor",)
    date = fields.Date(string="Fecha Emsisión", readonly=True,)
    number = fields.Char(string="Folio", readonly=True,)
    document_class_id = fields.Many2one(
        "sii.document_class", string="Tipo de Documento", readonly=True, oldname="sii_document_class_id",
    )
    amount = fields.Monetary(string="Monto", readonly=True,)
    monto_no_facturable = fields.Monetary(string="Monto no Facturable", readonly=True,)
    currency_id = fields.Many2one(
        "res.currency", string="Moneda", readonly=True, default=lambda self: self.env.user.company_id.currency_id,
    )
    invoice_line_ids = fields.One2many("mail.message.dte.document.line", "document_id", string="Líneas del Documento",)
    global_descuentos_recargos = fields.One2many("mail.message.dte.document.gdr", "document_id", string="Líneas GDR",)
    company_id = fields.Many2one("res.company", string="Compañía", readonly=True,)
    state = fields.Selection(
        [("draft", "Recibido"), ("accepted", "Aceptado"), ("rejected", "Rechazado"),], default="draft",
    )
    move_id = fields.Many2one("account.move", string="Factura", readonly=True,)
    xml = fields.Text(string="XML Documento", readonly=True,)
    purchase_to_done = fields.Many2many(
        "purchase.order", string="Ordenes de Compra a validar", domain=[("state", "not in", ["accepted", "rejected"])],
    )
    claim = fields.Selection(
        [
            ("N/D", "No definido"),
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
        default="N/D",
    )
    claim_description = fields.Char(string="Detalle Reclamo",)
    claim_ids = fields.One2many("sii.dte.claim", "document_id", strign="Historial de Reclamos")
    sii_message = fields.Text(
        string="Respuesta SII"
    )
    journal_id = fields.Many2one('account.journal', string="Journal Destino")

    _order = "create_date DESC"

    @api.model
    def fetch_dte_supabase(self, *args):
        """Importa un lote de DTE almacenados por el servicio IMAP en Supabase."""
        with registry(self.env.cr.dbname).cursor() as new_cr:
            new_env = api.Environment(new_cr, self.env.uid, self.env.context)
            try:
                result = new_env["mail.message.dte.document"]._sync_dte_supabase()
            except Exception:
                new_cr.rollback()
                _logger.exception("Error al importar DTE desde Supabase")
                raise UserError(
                    _("Ocurrió un error al buscar DTE en Supabase. Revise la configuración y el log del servidor.")
                )
        return result

    @api.model
    def fetch_dte_emails(self, *args):
        """Compatibilidad con llamadas previas del botón de pre-documentos."""
        return self.fetch_dte_supabase(*args)

    @staticmethod
    def _supabase_normalize_rut(value):
        return re.sub(r"[^0-9K]", "", (value or "").upper())

    @api.model
    def _supabase_receiver_ruts(self):
        """RUT receptor(es) a reclamar en Supabase.

        Se restringe a la(s) compañía(s) activa(s) en el contexto de la
        sesión (selector de compañías / company_id), en lugar de todas las
        compañías de la base de datos, para evitar traer DTE de otras
        compañías al hacer clic en "Buscar XML Supabase". El RUT se toma
        de company.partner_id.vat, normalizado a solo dígitos/K (sin
        puntos ni guión), que es el mismo formato que usa la función SQL
        `claim_dte_inbox_documents` al comparar con `rut_receptor`
        (regexp_replace(upper(rut_receptor), '[^0-9K]', '', 'g')).
        """
        ruts = set()
        for company in self.env.companies.sudo():
            partner = company.partner_id
            values = [partner.vat]
            try:
                values.append(partner.rut())
            except Exception:
                _logger.debug("No fue posible obtener RUT de la compañía %s", company.id)
            for value in values:
                rut = self._supabase_normalize_rut(value)
                if rut:
                    ruts.add(rut)
        return sorted(ruts)

    @api.model
    def _import_supabase_dte(self, source):
        document_id = str(source["id"])
        xml_text = source.get("xml_text")
        encoding = source.get("xml_encoding") or "ISO-8859-1"
        if not xml_text:
            raise UserError(_("El DTE %s no contiene XML de texto.") % document_id)
        try:
            xml_file = base64.b64encode(xml_text.encode(encoding)).decode("ascii")
        except (LookupError, UnicodeEncodeError) as error:
            raise UserError(_("No fue posible codificar el DTE %s.") % document_id) from error

        filename = "supabase-%s.xml" % document_id
        dte_model = self.env["mail.message.dte"].sudo()
        dte = dte_model.search([("name", "=", filename)], limit=1)
        if not dte:
            dte = dte_model.create({"name": filename})

        wizard = self.env["sii.dte.upload_xml.wizard"].with_user(
            self.env.ref("base.user_admin").id
        ).create(
            {
                "xml_file": xml_file,
                "filename": filename,
                "xml_encoding": encoding,
                "pre_process": True,
                "dte_id": dte.id,
            }
        )
        document_ids = wizard.confirm(ret=True)
        if not document_ids:
            raise UserError(_("El DTE %s no generó un Pre Documento Recibido.") % document_id)
        return document_ids[0]

    @api.model
    def _sync_dte_supabase(self):
        client = SupabaseDteClient.from_env(self.env)
        receiver_ruts = self._supabase_receiver_ruts()
        if not receiver_ruts:
            raise UserError(_("No hay compañías con RUT configurado para importar DTE desde Supabase."))

        sources = client.claim(receiver_ruts)
        stats = {"claimed": len(sources), "imported": 0, "errors": 0}
        for source in sources:
            document_id = source["id"]
            claim_token = source["claim_token"]
            try:
                odoo_document_id = self._import_supabase_dte(source)
                self.env.cr.commit()
            except Exception as error:
                self.env.cr.rollback()
                stats["errors"] += 1
                _logger.exception("Error al importar DTE Supabase %s", document_id)
                try:
                    client.fail(document_id, claim_token, str(error))
                except SupabaseDteError:
                    _logger.exception("No fue posible registrar el error del DTE Supabase %s", document_id)
                continue

            try:
                client.complete(document_id, claim_token, odoo_document_id)
                stats["imported"] += 1
            except SupabaseDteError:
                # El pre-documento ya fue confirmado en Odoo. La concesión expirará y
                # una nueva ejecución reutilizará el mismo DTE sin crear duplicados.
                _logger.exception("No fue posible confirmar el DTE Supabase %s", document_id)
        _logger.info(
            "Sincronización Supabase DTE: reclamados=%s importados=%s errores=%s",
            stats["claimed"],
            stats["imported"],
            stats["errors"],
        )
        return stats

    @api.model
    def _cron_fetch_dte_supabase(self):
        """Sincroniza cada compañía activa sin depender de la del cron.

        El botón manual conserva la compañía elegida por el usuario, pero un
        cron no tiene ese selector y se ejecuta con una sola compañía por
        defecto.  Si se usara directamente ``fetch_dte_supabase()``, los DTE
        de las demás compañías nunca se reclamarían.
        """
        stats = {"claimed": 0, "imported": 0, "errors": 0}
        companies = self.env["res.company"].sudo().search([("active", "=", True)])
        for company in companies:
            company_model = self.with_company(company).with_context(
                allowed_company_ids=[company.id], company_id=company.id
            )
            try:
                result = company_model.fetch_dte_supabase()
            except UserError:
                _logger.exception(
                    "Falló el cron de importación DTE desde Supabase para la compañía %s",
                    company.display_name,
                )
                stats["errors"] += 1
                continue
            for key in stats:
                stats[key] += result.get(key, 0)
        _logger.info(
            "Cron Supabase DTE: reclamados=%s importados=%s errores=%s",
            stats["claimed"],
            stats["imported"],
            stats["errors"],
        )
        return stats

    @api.model
    def retry_supabase_dte_errors(self):
        client = SupabaseDteClient.from_env(self.env)
        reset_count = client.retry_errors()
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("DTE desde Supabase"),
                "message": _("Se reprogramaron %s DTE con error.") % reset_count,
                "type": "success",
                "sticky": False,
            },
        }

    @api.onchange('purchase_to_done')
    def auto_map_po_lines(self):
        if self._context.get('no_map_po_lines'):
            return
        if not self.purchase_to_done:
            for line in self.invoice_line_ids:
                line.purchase_line_id = False
            return
        lines = self.purchase_to_done[0].order_line
        tot_lines = len(lines)
        for line in self.invoice_line_ids:
            i = line.sequence
            if i <= tot_lines:
                line.purchase_line_id = lines[(i-1)]._origin.id
            else:
                line.purchase_line_id = False

    # ------------------------------------------------------------------
    # Supplier rates learned from the XML
    # ------------------------------------------------------------------

    def _dte_documento(self):
        """``Documento`` node of the stored XML, or ``None``."""
        self.ensure_one()
        xml = re.sub(r"<\?xml\b[^>]*\?>", "", self.xml or "").replace('xmlns="http://www.sii.cl/SiiDte"', "")
        if not xml.strip():
            return None
        root = etree.fromstring(xml, parser=etree.XMLParser(remove_blank_text=True))
        return root if root.tag == "Documento" else root.find(".//Documento")

    def _match_products(self, use_ai=False, index_cache=None):
        """Fill the lines that have no product and the supplier rates, from the stored XML."""
        matcher = self.env["dte.product.matcher"]
        for document in self:
            documento = document._dte_documento()
            if documento is None:
                continue
            if not document.partner_id:
                emisor = documento.find("Encabezado/Emisor")
                if emisor is not None:
                    # Defaults of the wizard: a purchase document being staged.
                    wizard = self.env["sii.dte.upload_xml.wizard"].sudo().create({})
                    document.partner_id = wizard._ensure_supplier(emisor, document.company_id).id
            pending = []
            for node in documento.findall("Detalle"):
                item = matcher.xml_item(node)
                line = document._dte_line(item)
                if not line:
                    continue
                if not line.dte_item_name:
                    line.write({"dte_item_name": item["name"], "dte_item_code": item["code"]})
                # A product removed by hand is not guessed again.
                if not line.product_id and line.dte_match_method != "manual":
                    pending.append((item, line))
            results = matcher.match_items(
                [item for item, _line in pending],
                document.partner_id,
                document.company_id,
                use_ai=use_ai and bool(document.partner_id),
                index_cache=index_cache,
            )
            for (_item, line), result in zip(pending, results):
                if result:
                    line.with_context(dte_auto_match=True).write(
                        {
                            "product_id": result["product"].id,
                            "dte_match_method": result["method"],
                            "dte_match_score": result["score"],
                        }
                    )
            document._upsert_supplierinfo(documento)

    def _match_products_safe(self, use_ai=False, index_cache=None):
        """Same as ``_match_products`` without ever blocking the acceptance of a document."""
        for document in self:
            try:
                with self.env.cr.savepoint():
                    document._match_products(use_ai=use_ai, index_cache=index_cache)
            except Exception:
                _logger.warning("Products of received document %s could not be matched", document.id, exc_info=True)

    def action_match_products(self):
        """Match the products of the selected received documents that are still to be accepted."""
        documents = self.filtered(lambda document: document.state == "draft")
        lines = documents.invoice_line_ids.filtered(
            lambda line: not line.product_id and not (line.name or "").startswith("MontoImpuesto ")
        )
        # The AI is slow: only the first documents of a run use it, so the request cannot time out.
        started, index_cache = time.monotonic(), {}
        for position, document in enumerate(documents):
            use_ai = position < AI_DOCUMENT_LIMIT and time.monotonic() - started < AI_TIME_BUDGET
            document._match_products_safe(use_ai=use_ai, index_cache=index_cache)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Calzar productos"),
                "message": _("%s de %s líneas sin producto quedaron calzadas en %s documento(s).")
                % (len(lines.filtered("product_id")), len(lines), len(documents)),
                "type": "success",
                "next": {"type": "ir.actions.client", "tag": "soft_reload"},
            },
        }

    def _dte_line(self, item):
        """Document line of a ``Detalle`` node (the additional tax lines share sequence numbers)."""
        self.ensure_one()
        lines = self.invoice_line_ids.filtered(
            lambda line: line.sequence == int(item["nro"] or 0)
            and not (line.name or "").startswith("MontoImpuesto ")
        )
        return (lines.filtered(lambda line: line.dte_item_name == item["name"]) or lines)[:1]

    def _upsert_supplierinfo(self, documento):
        """Create or complete the supplier rates of the XML lines. A product already set is never replaced."""
        self.ensure_one()
        partner = self.partner_id.commercial_partner_id
        company = self.company_id
        # Credit and debit notes describe adjustments, not the price of an article.
        if not partner or not company or self.document_class_id.sii_code in (56, 61):
            return
        matcher = self.env["dte.product.matcher"]
        gross_rate = 0.0
        if documento.find("Encabezado//MntBruto") is not None:
            gross_rate = float(documento.findtext("Encabezado/Totales/TasaIVA") or 19)
        date = fields.Date.to_date(documento.findtext("Encabezado/IdDoc/FchEmis") or False) or self.date
        model = self.env["product.supplierinfo"].sudo().with_context(dte_auto_match=True)
        rates = model.search(
            [("partner_id", "=", partner.id), ("company_id", "in", [False, company.id])], order="id desc"
        )
        for node in documento.findall("Detalle"):
            item = matcher.xml_item(node, gross_rate)
            if not item["name"]:
                continue
            code = item["code"]
            found = rates._dte_same_article(code, item["name"])
            line = self._dte_line(item)
            product = line.product_id
            match = {
                "product_id": product.id,
                "product_tmpl_id": product.product_tmpl_id.id,
                "dte_match_method": line.dte_match_method,
                "dte_match_score": line.dte_match_score,
            }
            if not found:
                values = {
                    "partner_id": partner.id,
                    "company_id": company.id,
                    "product_name": item["name"],
                    "product_code": code,
                    "price": item["price"],
                    "currency_id": company.currency_id.id,
                    "dte_price_date": date,
                }
                if product:
                    values.update(match)
                rates |= model.create(values)
                continue
            rate = found.sorted(
                lambda r: (r.company_id != company, bool(r.date_start or r.date_end), bool(r.min_qty),
                           not r.product_tmpl_id)
            )[:1]
            values = {}
            if rate._dte_takes_price(company, date):
                values.update(price=item["price"], dte_price_date=date)
            if not rate.product_name:
                values["product_name"] = item["name"]
            if code and not rate.product_code:
                values["product_code"] = code
            if product and not rate.product_tmpl_id and rate.dte_match_method != "manual":
                values.update(match)
            elif product and not rate.product_id and rate.product_tmpl_id == product.product_tmpl_id:
                values["product_id"] = product.id
            rate.write(values)

    def _emisor(self, company_id):
        Emisor = {}
        Emisor["RUTEmisor"] = company_id.document_number
        Emisor["RznSoc"] = company_id.partner_id.name
        Emisor["GiroEmis"] = company_id.activity_description.name
        if company_id.phone:
            Emisor["Telefono"] = company_id.phone
        Emisor["CorreoEmisor"] = company_id.dte_email_id.name_get()[0][1]
        # Emisor['Actecos'] = self._actecos_emisor()
        Emisor["DirOrigen"] = company_id.street + " " + (company_id.street2 or "")
        if not company_id.city_id:
            raise UserError("Debe ingresar la Comuna de compañía emisora")
        Emisor["CmnaOrigen"] = company_id.city_id.name
        if not company_id.city:
            raise UserError("Debe ingresar la Ciudad de compañía emisora")
        Emisor["CiudadOrigen"] = company_id.city
        Emisor["Modo"] = "produccion" if company_id.dte_service_provider == "SII" else "certificacion"
        Emisor["NroResol"] = company_id.dte_resolution_number
        Emisor["FchResol"] = company_id.dte_resolution_date.strftime("%Y-%m-%d")
        return Emisor

    def _get_datos_empresa(self, company_id):
        signature_id = self.env.user.get_digital_signature(company_id)
        if not signature_id:
            raise UserError(
                _(
                    """There are not a Signature Cert Available for this user, please upload your signature or tell to someelse."""
                )
            )
        emisor = self._emisor(company_id)
        return {
            "Emisor": emisor,
            "firma_electronica": signature_id.parametros_firma(),
        }

    def _id_doc(self):
        IdDoc = {}
        IdDoc["TipoDTE"] = self.document_class_id.sii_code
        IdDoc["Folio"] = self.number
        IdDoc["FchEmis"] = self.date.strftime("%Y-%m-%d")
        return IdDoc

    def get_doc_rut(self):
        if self.new_partner:
            p = self.new_partner.split(' ')
            return p[0]
        commercial_partner_id = self.partner_id.commercial_partner_id or self.partner_id
        return commercial_partner_id.rut()

    def _receptor(self):
        Receptor = {'RUTRecep': self.get_doc_rut()}
        if self.new_partner:
            p = self.new_partner.split(' ')
            Receptor['RznSocRecep'] = ' '
            for s in p[1:]:
                Receptor['RznSocRecep'] += s
        else:
            commercial_partner_id = self.partner_id.commercial_partner_id or self.partner_id
            Receptor['RznSocRecep'] = commercial_partner_id.name
        return Receptor

    def _totales(self):
        return {"MntTotal": self.amount}

    def _encabezado(self,):
        Encabezado = {}
        Encabezado["IdDoc"] = self._id_doc()
        Encabezado["Receptor"] = self._receptor()
        Encabezado["Totales"] = self._totales()
        return Encabezado

    def _dte(self):
        if self.move_id:
            return self.move_id._dte()
        dte = {}
        dte["Encabezado"] = self._encabezado()
        return dte

    @api.onchange("move_id")
    def update_claim(self):
        for r in self.claim_ids:
            r.move_id = self.move_id.id

    @api.model
    def auto_accept_documents(self, limit=50):
        self.env.cr.execute(
            """
            select
                id
            from
                mail_message_dte_document
            where
                create_date + interval '8 days' < now()
                and
                state = 'draft'
            limit {}
            """.format(
                limit
            )
        )
        self.browse([line.get("id") for line in self.env.cr.dictfetchall()])._accept_without_dialog()


    def accept_document(self):
        created = []
        for r in self:
            try:
                r.get_dte_claim()
            except Exception as e:
                _logger.warning("Problema al obtener claim desde accept %s" % str(e), exc_info=True)
            if r.move_id and r.state != "draft":
                continue
            if r.move_id:
                resp = r.move_id.ids
            else:
                r._match_products_safe()
                vals = {
                    "xml_file": r.xml.encode("ISO-8859-1"),
                    "filename": r.dte_id.name,
                    "pre_process": False,
                    "document_id": r.id,
                    "option": "accept",
                }
                val = self.env["sii.dte.upload_xml.wizard"].sudo().create(vals)
                resp = val.confirm(ret=True)
            created.extend(resp)
            r._update_state_from_moves(self.env["account.move"].browse(resp))
        action = {
            'name': _('Accepted Moves'),
            'type': 'ir.actions.act_window',
            'res_model': 'account.move',
            'view_mode': 'tree,form',
        }
        if created:
            action['domain'] = [('id', 'in', created)]
        return action

    # ------------------------------------------------------------------
    # Acceptance that replaces an existing supplier bill (for example an RCV import without product detail)
    # ------------------------------------------------------------------

    def _update_state_from_moves(self, moves):
        """Mark the document accepted following the claim of its bills (the acceptance rule of accept_document)."""
        self.ensure_one()
        if self.company_id.dte_service_provider == "SIICERT":
            self.state = "accepted"
            return
        for move in moves:
            if move.claim in ["ACD", "ERM", "PAG", False]:
                self.state = "accepted"

    def _issuer_vat_variants(self):
        """`vat` values the issuer may have on res.partner, built like the RCV purchase import."""
        self.ensure_one()
        rut = re.sub(r"[^0-9K]", "", (self.get_doc_rut() or "").upper())
        if len(rut) < 2:
            return []
        return self.env["sii.rcv.purchase.wizard"]._vat_variants(rut[:-1].lstrip("0"), rut[-1])

    def _find_existing_bill(self):
        """Supplier bills or credit notes of the same company, issuer, document class and folio."""
        self.ensure_one()
        moves = self.env["account.move"]
        vats = self._issuer_vat_variants()
        if not vats or not self.document_class_id or not (self.number or "").isdigit():
            return moves
        return moves.search(
            [
                ("company_id", "=", self.company_id.id),
                ("move_type", "in", ("in_invoice", "in_refund")),
                ("state", "!=", "cancel"),
                ("document_class_id", "=", self.document_class_id.id),
                ("sii_document_number", "=", int(self.number)),
                ("commercial_partner_id.vat", "in", vats),
            ],
            order="id",
        )

    def _accept_upload_wizard(self):
        """Upload wizard prepared exactly as accept_document prepares it."""
        self.ensure_one()
        return (
            self.env["sii.dte.upload_xml.wizard"]
            .sudo()
            .create(
                {
                    "xml_file": self.xml.encode("ISO-8859-1"),
                    "filename": self.dte_id.name,
                    "pre_process": False,
                    "document_id": self.id,
                    "option": "accept",
                }
            )
        )

    @staticmethod
    def _xml_documento(wizard):
        dtes = wizard._get_dtes()
        documento = dtes[0].find("Documento") if dtes else None
        if documento is None:
            raise UserError(_("El XML del documento no contiene un DTE."))
        return documento

    def _xml_total(self):
        return self._documento_total(self._xml_documento(self._accept_upload_wizard()))

    @staticmethod
    def _bill_has_product_detail(bill):
        return any(line.display_type == "product" and line.product_id for line in bill.invoice_line_ids)

    def _classify_acceptance(self):
        """Return ``(outcome, bills, reason)`` describing what accepting this document does.

        Outcomes: create, link_only, replace, replace_paid, blocked_totals, blocked_multiple, skip.
        """
        self.ensure_one()
        no_bill = self.env["account.move"]
        if self.state != "draft":
            return "skip", no_bill, _("El documento ya no está en estado Recibido.")
        bills = self._find_existing_bill()
        if not bills:
            return "create", no_bill, _("No existe una factura para este documento; se creará desde el XML.")
        if len(bills) > 1:
            return (
                "blocked_multiple",
                bills,
                _("Existe más de una factura para este documento (%s); revíselas antes de aceptar.")
                % ", ".join(bills.mapped("display_name")),
            )
        if self._bill_has_product_detail(bills):
            return "link_only", bills, _("La factura ya tiene detalle de productos; solo se vinculará al documento.")
        if bills._get_reconciled_amls():
            total_xml = self._xml_total()
            currency = bills.currency_id or self.company_id.currency_id
            if currency.compare_amounts(bills.amount_total, total_xml) != 0:
                return (
                    "blocked_totals",
                    bills,
                    _("La factura tiene pagos y su total (%s) es distinto del total del XML (%s).")
                    % (formatLang(self.env, bills.amount_total, currency_obj=currency),
                       formatLang(self.env, total_xml, currency_obj=currency)),
                )
            return (
                "replace_paid",
                bills,
                _("La factura no tiene detalle de productos y tiene pagos; se reemplazará y se volverá a conciliar."),
            )
        return (
            "replace",
            bills,
            _("La factura no tiene detalle de productos (posible registro del RCV); se reemplazará con el XML."),
        )

    def _bill_warnings(self, bill):
        """Warnings shown in the accept dialog for ``bill``: submitted purchase book and lost PO links."""
        self.ensure_one()
        book_warning = po_warning = False
        books = (
            self.env["account.move.book"]
            .sudo()
            .search([("move_ids", "in", bill.ids), ("state", "not in", ("draft", "NoEnviado", "Anulado"))])
        )
        if books:
            states = dict(books._fields["state"]._description_selection(self.env))
            book_warning = " ".join(
                _("La factura pertenece al Libro de Compras %s en estado %s.")
                % (book.periodo_tributario, states.get(book.state, book.state))
                for book in books
            )
        lost = bill.invoice_line_ids.mapped("purchase_line_id") - self.invoice_line_ids.mapped("purchase_line_id")
        if lost:
            po_warning = _(
                "La factura tiene líneas vinculadas a órdenes de compra que el XML no trae; esos vínculos se perderán."
            )
        return {"book_warning": book_warning, "po_warning": po_warning}

    # Keys of _get_data that must not change on a bill that already exists.
    _REPLACE_KEEP_KEYS = (
        "move_type",
        "partner_id",
        "journal_id",
        "company_id",
        "amount_untaxed",
        "amount_total",
        "purchase_to_done",
    )

    def _replace_bill_from_xml(self, bill, post_choice="draft", origin="manual"):
        """Replace the lines, taxes and totals of ``bill`` with the XML of this document, keeping the record.

        Runs inside a savepoint and never commits: any error leaves ``bill`` as it was.
        ``post_choice`` (``draft``/``posted``) is the state chosen in the dialog. A bill with payments is always
        posted again and reconciled with the same payments; its payment state and residual must not change.
        """
        self.ensure_one()
        bill.ensure_one()
        wizard = self._accept_upload_wizard()
        documento = self._xml_documento(wizard)
        currency = bill.currency_id or bill.company_id.currency_id
        previous_total = bill.amount_total
        previous_lines = len(bill.invoice_line_ids.filtered(lambda line: line.display_type == "product"))
        previous_name = bill.name if bill.state == "posted" else False
        counterpart = bill._get_reconciled_amls()
        payment_state, amount_residual = bill.payment_state, bill.amount_residual
        if counterpart and currency.compare_amounts(previous_total, self._documento_total(documento)) != 0:
            raise UserError(
                _("La factura %s tiene pagos y su total es distinto del total del XML; no se reemplaza.")
                % bill.display_name
            )
        to_post = post_choice == "posted" or bool(counterpart)
        with self.env.cr.savepoint():
            self._match_products_safe()
            data = wizard.with_company(bill.company_id)._get_data(documento, bill.company_id)
            for key in self._REPLACE_KEEP_KEYS:
                data.pop(key, None)
            if bill.state == "posted":
                bill.button_draft()
            bill.write(data)
            if to_post:
                bill._post(soft=False)
            wizard._ajustar_redondeo_total(bill, documento, to_post=to_post)
            if previous_name and bill.name != previous_name:
                # l10n_cl_fe's _post renumbers the move: keep the number it already had.
                bill.name = previous_name
            if counterpart:
                self._reconcile_again(bill, counterpart, payment_state, amount_residual)
            origins = {"manual": _("aceptación manual"), "automatic": _("aceptación automática")}
            bill.message_post(
                body=Markup("<p>%s</p><ul><li>%s</li><li>%s</li><li>%s</li><li>%s</li></ul>")
                % (
                    _("Contenido reemplazado desde el XML del documento recibido %s.")
                    % ("%s %s" % (self.document_class_id.name or "", self.number or "")).strip(),
                    _("Total anterior: %s") % formatLang(self.env, previous_total, currency_obj=currency),
                    _("Líneas anteriores: %s") % previous_lines,
                    _("Origen: %s") % origins.get(origin, origin),
                    _("Confirmado por %s el %s") % (self.env.user.name, format_datetime(self.env, fields.Datetime.now())),
                )
            )
        return bill

    @staticmethod
    def _documento_total(documento):
        return float(documento.find("Encabezado/Totales/MntTotal").text)

    @staticmethod
    def _reconcile_again(bill, counterpart, payment_state, amount_residual):
        """Reconcile ``bill`` with the payment lines it had before the replacement and check the result."""
        lines = bill.line_ids.filtered(lambda line: line.account_id in counterpart.account_id and not line.reconciled)
        (lines | counterpart).reconcile()
        # Reconciling through the ORM can leave payment_state stale (for example 'partial' with residual 0).
        bill._compute_payment_state()
        currency = bill.currency_id or bill.company_id.currency_id
        if bill.payment_state != payment_state or currency.compare_amounts(bill.amount_residual, amount_residual):
            raise UserError(
                _("No se pudo volver a conciliar la factura %s con sus pagos (estado %s, saldo %s; antes %s, %s).")
                % (bill.display_name, bill.payment_state, bill.amount_residual, payment_state, amount_residual)
            )

    def _send_acceptance_claim(self, moves):
        """SII acceptance step that do_create_inv runs after creating bills (claim ACD, receipt and approval)."""
        if not moves or self.env.context.get("create_only"):
            return
        self.env["sii.dte.validar.wizard"].create(
            {
                "move_ids": [(6, 0, moves.ids)],
                "action": "ambas",
                "claim": "ACD",
                "estado_dte": "0",
                "tipo": "account.move",
            }
        ).confirm()

    def _accept_existing_bill(self, outcome, bill, post_choice="draft", origin="manual"):
        """Accept this document against ``bill``: replace its content when the outcome says so, then link."""
        self.ensure_one()
        if outcome not in EXISTING_BILL_OUTCOMES:
            raise UserError(_("El documento no se puede aceptar contra la factura existente."))
        try:
            self.get_dte_claim()
        except Exception as e:
            _logger.warning("Problema al obtener claim desde accept %s" % str(e), exc_info=True)
        if outcome in ("replace", "replace_paid"):
            self._replace_bill_from_xml(bill, post_choice, origin)
        self.move_id = bill
        if outcome in ("replace", "replace_paid"):
            self._send_acceptance_claim(bill)
        self._update_state_from_moves(bill)

    def _accept_without_dialog(self):
        """Scheduled acceptance (no dialog).

        An unpaid bill without product lines is replaced from the XML and left in draft, each document in its
        own savepoint. Every other case keeps the accept_document() path, which may commit while creating
        bills, so it runs outside any savepoint. A failing document gets the error on its chatter and the
        batch goes on.
        """
        for document in self:
            try:
                with self.env.cr.savepoint():
                    outcome, bills, _reason = document._classify_acceptance()
                    if outcome == "replace":
                        document._accept_existing_bill("replace", bills, "draft", "automatic")
                if outcome != "replace":
                    document.accept_document()
            except Exception as error:
                _logger.warning("Scheduled acceptance failed for received document %s", document.id, exc_info=True)
                document.message_post(body=_("Error en la aceptación automática: %s") % error)

    def action_open_accept_wizard(self):
        """Open the accept dialog with one line per selected document."""
        lines = []
        for document in self:
            outcome, bills, reason = document._classify_acceptance()
            vals = {"document_id": document.id, "outcome": outcome, "reason": reason}
            if len(bills) == 1:
                vals["bill_id"] = bills.id
                vals.update(document._bill_warnings(bills))
            lines.append((0, 0, vals))
        wizard = self.env["mail.message.dte.accept.wizard"].create({"line_ids": lines})
        return {
            "name": _("Aceptar documentos"),
            "type": "ir.actions.act_window",
            "res_model": "mail.message.dte.accept.wizard",
            "res_id": wizard.id,
            "view_mode": "form",
            "target": "new",
            "context": {"dialog_size": "extra-large"},
        }

    def reject_document(self):
        for r in self:
            if r.xml:
                vals = {
                    "document_ids": [(6, 0, r.ids)],
                    "estado_dte": "2",
                    "action": "validate",
                    "claim": "RCD",
                }
                val = self.env["sii.dte.validar.wizard"].sudo().create(vals)
                val.confirm()
            if r.claim in ["RCD"]:
                r.state = "rejected"

    def set_dte_claim(self, claim):
        if self.document_class_id.sii_code not in [33, 34, 43]:
            self.claim = claim
            return
        folio = self.number
        tipo_dte = self.document_class_id.sii_code
        datos = self._get_datos_empresa(self.company_id)
        rut_emisor = self.get_doc_rut()
        datos["DTEClaim"] = [
            {
                "RUTEmisor": rut_emisor,
                "TipoDTE": tipo_dte,
                "Folio": folio,
                "Claim": claim
            }
        ]
        key = "RUT%sT%sF%s" % (rut_emisor, tipo_dte, folio)
        try:
            respuesta = fe.ingreso_reclamo_documento(datos)[key]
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
        folio = self.number
        tipo_dte = self.document_class_id.sii_code
        datos = self._get_datos_empresa(self.company_id)
        rut_emisor = self.get_doc_rut()
        datos["DTEClaim"] = [
            {
                "RUTEmisor": rut_emisor,
                "TipoDTE": tipo_dte,
                "Folio": folio,
            }
        ]
        try:
            key = "RUT%sT%sF%s" % (rut_emisor, tipo_dte, folio)
            respuesta = fe.consulta_reclamo_documento(datos)[key]
            self.claim_description = respuesta
            if respuesta.get(key,
                             {'respuesta': {'codResp': 9}})['respuesta']["codResp"] in [15]:
                for res in respuesta.listaEventosDoc:
                    if self.claim != "ACD":
                        if self.claim != "ERM":
                            self.claim = res.codEvento
            date_end = self.create_date + relativedelta(days=8)
            if self.claim in ["ACD", "ERM", "PAG"]:
                self.state = "accepted"
            elif date_end <= datetime.now() and self.claim == "N/D":
                self.state = "accepted"
        except Exception as e:
            _logger.warning("Error al obtener aceptación %s" % (str(e)), exc_info=True)
            if self.company_id.dte_service_provider == "SII":
                raise UserError("Error al obtener aceptación: %s" % str(e))

    def get_claim(self):
        date_end = self.create_date + relativedelta(days=8)
        if date_end <= datetime.now() and self.claim == "N/D":
            return self.accept_document()
        self.get_dte_claim()


class ProcessMailsDocumentLines(models.Model):
    _name = "mail.message.dte.document.line"
    _description = "Pre Document Line"
    _order = "sequence, id"

    name = fields.Char(string="Nombre en xml")
    dte_item_name = fields.Char(string="Nombre del proveedor", readonly=True,)
    dte_item_code = fields.Char(string="Código del proveedor", readonly=True,)
    dte_match_method = fields.Selection(DTE_MATCH_METHODS, string="Origen del calce", readonly=True,)
    dte_match_score = fields.Float(string="Puntaje del calce", digits=(3, 2), readonly=True,)
    document_id = fields.Many2one("mail.message.dte.document", string="Documento", ondelete="cascade",)
    sequence = fields.Integer(string="Número de línea", default=1)
    product_id = fields.Many2one("product.product", string="Producto",)
    new_product = fields.Char(string="Nuevo Producto", readonly=True,)
    description = fields.Char(string="Descripción", readonly=True,)
    product_description = fields.Char(string="Descripción Producto", readonly=True,)
    quantity = fields.Float(string="Cantidad", readonly=True,)
    price_unit = fields.Monetary(string="Precio Unitario", readonly=True,)
    discount = fields.Float(string='Discount (%)', readonly=True, digits='Discount', default=0.0,)
    price_subtotal = fields.Monetary(string="Total", readonly=True,)
    product_uom_id = fields.Many2one('uom.uom', string='Unit of Measure', readonly=True)
    currency_id = fields.Many2one(
        "res.currency", string="Moneda", readonly=True, default=lambda self: self.env.user.company_id.currency_id,
    )
    ind_exe = fields.Selection([
            ('1', 'No afecto o exento de IVA (10)'),
            ('2', 'Producto o servicio no es facturable'),
            ('3', 'Garantía de depósito por envases (Cervezas, Jugos, Aguas Minerales, Bebidas Analcohólicas u otros autorizados por Resolución especial)'),
            ('4', 'Ítem No Venta. (Para facturas y guías de despacho (ésta última con Indicador Tipo de Traslado de Bienes igual a 1) y este ítem no será facturado.'),
            ('5', 'Ítem a rebajar. Para guías de despacho NO VENTA que rebajan guía anterior. En el área de referencias se debe indicar la guía anterior.'),
            ('6', 'Producto o servicio no facturable negativo (excepto en liquidaciones-factura)'),
        ],
        string="Indicador Exento"
    )
    company_id = fields.Many2one(
        related='document_id.company_id', store=True, readonly=True, precompute=True,
        index=True,
    )
    tax_ids = fields.Many2many(
        comodel_name='account.tax',
        string="Taxes",
        readonly=True,
        context={'active_test': False},
        check_company=True,
    )
    purchase_line_id = fields.Many2one('purchase.order.line', string="Línea de Órden de Compra")

    def write(self, vals):
        """A product chosen by hand on a line is remembered in the supplier rates."""
        manual = "product_id" in vals and not self.env.context.get("dte_auto_match")
        before = {line.id: line.product_id.id for line in self} if manual else {}
        result = super().write(vals)
        if manual:
            changed = self.filtered(lambda line: before[line.id] != line.product_id.id)
            if changed:
                changed.with_context(dte_auto_match=True).write(
                    {"dte_match_method": "manual", "dte_match_score": 1.0 if vals["product_id"] else 0.0}
                )
                changed._teach_supplier_rates()
        return result

    def _teach_supplier_rates(self):
        """Remember the product chosen on a line, only in the rate of that exact article.

        Quantity tiers, dated rates and rates shared by all companies are never touched, and clearing a line
        does not change any rate.
        """
        model = self.env["product.supplierinfo"].sudo().with_context(dte_auto_match=True)
        for line in self:
            document = line.document_id
            partner = document.partner_id.commercial_partner_id
            company = document.company_id
            product = line.product_id
            name = line.dte_item_name or line.name
            if not product or not partner or not company or not name:
                continue
            if document.document_class_id.sii_code in (56, 61):
                continue
            key, code = normalize_key(name), (line.dte_item_code or "").strip()
            rates = model.search(
                [
                    ("partner_id", "=", partner.id),
                    ("company_id", "=", company.id),
                    ("min_qty", "=", 0),
                    ("date_start", "=", False),
                    ("date_end", "=", False),
                ]
            ).filtered(
                lambda rate: normalize_key(rate.product_name) == key and (rate.product_code or "").strip() == code
            )
            values = {
                "product_id": product.id,
                "product_tmpl_id": product.product_tmpl_id.id,
                "dte_match_method": "manual",
                "dte_match_score": 1.0,
            }
            if rates:
                rates.write(values)
            else:
                rates = model.create(
                    dict(
                        values,
                        partner_id=partner.id,
                        company_id=company.id,
                        product_name=name,
                        product_code=code or False,
                        price=line.price_unit,
                        currency_id=company.currency_id.id,
                        dte_price_date=document.date,
                    )
                )
            rates._propagate_to_dte_lines()


class MMDTEDGlobalDescuentoRecargo(models.Model):
    _name = "mail.message.dte.document.gdr"
    _description = "Linea de descuento global dte document"

    def _get_name(self):
        for g in self:
            type = "Descuento"
            if g.type == "R":
                type = "Recargo"
            calculo = "Porcentaje"
            if g.gdr_type == "amount":
                calculo = "Monto"
            g.name = type + "-" + calculo + ": " + (g.gdr_detail or "")

    name = fields.Char(compute="_get_name", string="Name")
    type = fields.Selection(
        [("D", "Descuento"), ("R", "Recargo"),],
        string="Seleccione Descuento/Recargo Global",
        default="D",
        required=True,
    )
    valor = fields.Float(
        string="Descuento/Recargo Global", default=0.00, required=True, digits="Global DR"
    )
    gdr_type = fields.Selection(
        [("amount", "Monto"), ("percent", "Porcentaje"),], string="Tipo de descuento", default="percent", required=True,
    )
    gdr_detail = fields.Char(string="Razón del descuento")
    amount_untaxed_global_dr = fields.Float(string="Descuento/Recargo Global", default=0.00)
    aplicacion = fields.Selection([("flete", "Flete"), ("seguro", "Seguro"),], string="Aplicación del Desc/Rec",)
    impuesto = fields.Selection(
        [("afectos", "Solo Afectos"), ("exentos", "Solo Exentos"), ("no_facturables", "Solo No Facturables")],
        default="afectos",
    )
    document_id = fields.Many2one("mail.message.dte.document", string="DTE", copy=False,)
    account_id = fields.Many2one('account.account', string='Account',
        company_dependent=True,
        domain="[('deprecated', '=', False), ('company_id', '=', current_company_id)]",
        #default=lambda self: self.move_id.journal_id.default_gd_account_id if self.type == 'D' else self.move_id.journal_id.default_gr_account_id
    )
