import base64
import json
from unittest import mock

import requests
from lxml import etree

from odoo import sql_db
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tools import mute_logger

from odoo.addons.l10n_cl_fe.tests.common_folio import FolioCommon


COMPANY_RUT = "77777777-7"


def _rut(body):
    """RUT with its check digit, so partner validations accept it."""
    total = sum(int(digit) * (position % 6 + 2) for position, digit in enumerate(reversed(str(body))))
    return "%s-%s" % (body, "0123456789K0"[11 - total % 11])


NEW_SUPPLIER_RUT = _rut(77913572)

DETAIL = (
    "<Detalle><NroLinDet>{nro}</NroLinDet>{code}<NmbItem>{name}</NmbItem>{exempt}<QtyItem>{qty}</QtyItem>"
    "<PrcItem>{price}</PrcItem><MontoItem>{amount}</MontoItem></Detalle>"
)


def _detail_xml(nro, line):
    code = ""
    if line.get("code"):
        code = "<CdgItem><TpoCodigo>INT1</TpoCodigo><VlrCodigo>%s</VlrCodigo></CdgItem>" % line["code"]
    qty, price = line.get("qty", 1), line.get("price", 1000)
    return DETAIL.format(
        nro=nro, code=code, name=line["name"], exempt="", qty=qty, price=price, amount=int(qty * price)
    )


def _dte_xml(folio, lines, rut=NEW_SUPPLIER_RUT, sii_code=33, gross=False, emitter=None):
    if emitter is None:
        emitter = (
            "<RznSoc>Importadora Zumbra SpA</RznSoc><GiroEmis>Ferreteria</GiroEmis>"
            "<DirOrigen>Calle 1</DirOrigen><CmnaOrigen>Santiago</CmnaOrigen>"
        )
    return (
        '<DTE version="1.0"><Documento ID="T{code}F{folio}"><Encabezado>'
        "<IdDoc><TipoDTE>{code}</TipoDTE><Folio>{folio}</Folio><FchEmis>2026-12-05</FchEmis>{gross}</IdDoc>"
        "<Emisor><RUTEmisor>{rut}</RUTEmisor>{emitter}</Emisor>"
        "<Receptor><RUTRecep>{company}</RUTRecep><RznSocRecep>Empresa Prueba</RznSocRecep></Receptor>"
        "<Totales><MntNeto>1000</MntNeto><TasaIVA>19</TasaIVA><IVA>190</IVA><MntTotal>1190</MntTotal></Totales>"
        "</Encabezado>{details}</Documento></DTE>"
    ).format(
        code=sii_code,
        folio=folio,
        gross="<MntBruto>1</MntBruto>" if gross else "",
        rut=rut,
        emitter=emitter,
        company=COMPANY_RUT,
        details="".join(_detail_xml(nro, line) for nro, line in enumerate(lines, start=1)),
    )


def _no_commit(self):
    """Replacement for Cursor.commit: tests never write to the database for real."""
    return None


def _no_network(*args, **kwargs):
    raise AssertionError("Network access is not allowed in TestDteSupplierMatch")


class FakeAiClient:
    """Stands in for blc.ai.client: records the prompts and answers what the test decides."""

    def __init__(self, answer=None, ok=True, error=None):
        self.answer = answer
        self.ok = ok
        self.error = error
        self.calls = []

    def chat(self, task, system, user_text, company=None, json_mode=False, images=None):
        self.calls.append(user_text)
        if self.error:
            raise self.error
        payload = json.loads(user_text)
        answer = self.answer(payload) if callable(self.answer) else self.answer
        return {"ok": self.ok, "text": answer if isinstance(answer, str) else json.dumps(answer), "error": False}


@tagged("-at_install", "post_install")
class TestDteSupplierMatch(FolioCommon):
    """Supplier pricelists filled from incoming DTE XML."""

    @classmethod
    def setUpClass(cls, chart_template_ref=None):
        # Safeguard: no code reached by these tests may commit (in_test_mode() is False here).
        cls._start_class_patch(mock.patch.object(sql_db.Cursor, "commit", _no_commit))
        super().setUpClass(chart_template_ref=chart_template_ref)
        cls._start_class_patch(mock.patch.object(requests.sessions.Session, "request", _no_network))
        # No test reaches a real AI provider, installed or not: the client is absent unless a test fakes it.
        matcher_model = type(cls.env["dte.product.matcher"])
        cls._start_class_patch(mock.patch.object(matcher_model, "_ai_client", lambda self: None))

        cls.company = cls.company_data["company"]
        cls.company.partner_id.write({"vat": "CL777777777", "document_number": "77.777.777-7"})
        cls.supplier = cls.env["res.partner"].create(
            {
                "name": "Proveedor Calce SpA",
                "vat": "CL765432103",
                "document_number": "76.543.210-3",
                "company_type": "company",
                "company_id": cls.company.id,
            }
        )
        # Fixtures to accept documents without calling the SII.
        document_model = type(cls.env["mail.message.dte.document"])
        cls._start_class_patch(mock.patch.object(document_model, "get_dte_claim", lambda self: None))
        cls._start_class_patch(mock.patch.object(type(cls.env["sii.dte.validar.wizard"]), "confirm", lambda self: None))
        journal = cls.company_data["default_journal_purchase"]
        journal.document_class_ids = [(6, 0, cls.env["sii.document_class"].search([("sii_code", "=", 33)]).ids)]

    @classmethod
    def _start_class_patch(cls, patcher):
        patcher.start()
        cls.addClassCleanup(patcher.stop)

    # ------------------------------------------------------------------ helpers

    def _product(self, name, **vals):
        values = {"name": name, "type": "consu", "company_id": self.company.id}
        values.update(vals)
        return self.env["product.product"].create(values)

    def _rate(self, product=None, **vals):
        values = {"partner_id": self.supplier.id, "company_id": self.company.id}
        if product:
            values.update({"product_id": product.id, "product_tmpl_id": product.product_tmpl_id.id})
        values.update(vals)
        return self.env["product.supplierinfo"].create(values)

    def _match(self, name, code=False, barcode=False, use_ai=False, partner=None):
        item = {"name": name, "code": code, "barcode": barcode}
        return self.env["dte.product.matcher"].match_items(
            [item], self.supplier if partner is None else partner, self.company, use_ai=use_ai
        )[0]

    def _with_ai(self, client):
        matcher_model = type(self.env["dte.product.matcher"])
        return mock.patch.object(matcher_model, "_ai_client", lambda self_: client)

    def assertMatch(self, result, product, method):
        self.assertTrue(result, "expected a match")
        self.assertEqual(result["product"], product)
        self.assertEqual(result["method"], method)

    # ------------------------------------------------------------------ T1 matcher

    def test_learned_rate_by_supplier_code_comes_first(self):
        product = self._product("Zyxqa interno uno")
        self._product("Vrelko broca cobalto")
        self._rate(product, product_code="PRV-778", product_name="Vrelko broca cobalto reforzada")
        self.assertMatch(self._match("Vrelko broca cobalto", code="PRV-778"), product, "learned")

    def test_learned_rate_by_normalized_name(self):
        product = self._product("Zyxqa interno dos")
        self._rate(product, product_name="CAÑERÍA  Plomza,  galvanizada")
        self.assertMatch(self._match("caneria plomza galvanizada"), product, "learned")

    def test_manual_rate_without_product_blocks_the_match(self):
        self._product("Vrelko tarugo nylon")
        self._rate(product_name="Vrelko tarugo nylon", dte_match_method="manual")
        self.assertFalse(self._match("Vrelko tarugo nylon"))

    def test_barcode(self):
        product = self._product("Zyxqa interno tres", barcode="ZZ7800000000017")
        self.assertMatch(self._match("Texto distinto", barcode="ZZ7800000000017"), product, "barcode")

    def test_internal_reference_needs_a_similar_name(self):
        product = self._product("Vrelko disco corte inoxidable", default_code="ZZREF-55")
        self.assertMatch(self._match("VRELKO DISCO DE CORTE", code="ZZREF-55"), product, "code")
        self.assertFalse(self._match("Vrelko manguera zumbra", code="ZZREF-55"))

    def test_name_similarity_ignores_accents_codes_and_unit_spelling(self):
        product = self._product("Vrelkofén cápsulas 500 mg")
        result = self._match("VRELKOFEN CAPS 500MG (AB-9912)")
        self.assertMatch(result, product, "name")
        self.assertGreaterEqual(result["score"], 0.85)

    def test_different_dose_never_matches(self):
        self._product("Vrelkozol comprimidos 100 mg")
        self.assertFalse(self._match("Vrelkozol comprimidos 200 mg"))

    def test_equivalent_units_match(self):
        product = self._product("Vrelko pegamento contacto 1 kg")
        self.assertMatch(self._match("Vrelko pegamento contacto 1000 grs"), product, "name")

    def test_bare_gallon_abbreviation_and_split_words_match(self):
        product = self._product("VRELKO LATEX EXTRACUBRIENTE BLANCO 1 gal - ZUMBRA")
        self._product("VRELKO LATEX EXTRACUBRIENTE TINETA 4 gal - ZUMBRA")
        result = self._match("VRELKO LATEX EXTRA CUBRIENTE BLANCO GL ZUMBRA (41702001)(E1)", code="ZUMBRA0050")
        self.assertMatch(result, product, "name")

    def test_fraction_of_gallon_is_not_read_as_whole_gallons(self):
        self._product("Vrelko esmalte sintetico rojo 4 gal")
        product = self._product("Vrelko esmalte sintetico rojo 0.25 gal")
        self.assertMatch(self._match("Vrelko esmalte sintetico rojo 1/4 GL"), product, "name")

    def test_a_pack_is_not_matched_to_the_single_unit(self):
        unit = self._product("Vrelko refrigerante verde 4 L", default_code="ZZPACK-1")
        client = FakeAiClient(lambda payload: {"matches": [{"line": 0, "product_id": unit.id}]})
        with self._with_ai(client):
            self.assertFalse(self._match("Vrelko refrigerante verde 6X4L", code="ZZPACK-1", use_ai=True))
        self.assertFalse(client.calls, "a product of another quantity is not even offered to the AI")
        self._product("Vrelko pino aroma frutilla")
        self.assertFalse(self._match("Vrelko pino aroma frutilla 24 UN"))

    def test_a_pack_matches_the_product_of_the_same_pack(self):
        product = self._product("Vrelko pino aroma vainilla 24 unidades")
        self.assertMatch(self._match("Vrelko pino aroma vainilla 24 UN"), product, "name")

    def test_dimensions_are_not_packs(self):
        product = self._product("Vrelko pastelon liso 40x40")
        self.assertMatch(self._match("VRELKO PASTELON LISO 40 X 40"), product, "name")

    def test_ambiguous_names_are_not_accepted(self):
        self._product("Vrelko codo sanitario gris")
        self._product("Vrelko codo sanitario gris")
        self.assertFalse(self._match("Vrelko codo sanitario gris"))

    def test_product_with_supplier_rate_wins_a_tie(self):
        self._product("Vrelko tee sanitaria gris")
        preferred = self._product("Vrelko tee sanitaria gris")
        self._rate(preferred, product_name="Nombre antiguo del proveedor")
        self.assertMatch(self._match("Vrelko tee sanitaria gris"), preferred, "name")

    def test_only_purchasable_products_of_the_company(self):
        self._product("Vrelko lija grano fino", purchase_ok=False)
        other = self.env["res.company"].create({"name": "Otra Calce"})
        # Written after creation: other modules may force the company of a new product.
        foreign = self._product("Vrelko lija grano grueso")
        foreign.product_tmpl_id.company_id = other
        self.assertEqual(foreign.company_id, other)
        self.assertFalse(self._match("Vrelko lija grano fino"))
        self.assertFalse(self._match("Vrelko lija grano grueso"))

    def test_ai_decides_a_doubtful_line(self):
        product = self._product("Vrelko sellante silqxado transparente")
        client = FakeAiClient(lambda payload: {"matches": [{"line": 0, "product_id": product.id}]})
        with self._with_ai(client):
            result = self._match("Silqx vrelko incolora", use_ai=True)
        self.assertMatch(result, product, "ai")
        sent = json.loads(client.calls[0])
        self.assertEqual(set(sent), {"lines"})
        self.assertEqual(set(sent["lines"][0]), {"line", "name", "candidates"})
        self.assertEqual(set(sent["lines"][0]["candidates"][0]), {"id", "name"})
        self.assertNotIn(self.supplier.name, client.calls[0])

    def test_ai_answer_outside_the_candidates_is_ignored(self):
        self._product("Vrelko sellante silqxado transparente")
        outsider = self._product("Plomza martillo carpintero")
        client = FakeAiClient({"matches": [{"line": 0, "product_id": outsider.id}]})
        with self._with_ai(client):
            self.assertFalse(self._match("Silqx vrelko incolora", use_ai=True))
        self.assertEqual(len(client.calls), 1)

    def test_ai_failure_leaves_the_line_without_product(self):
        self._product("Vrelko sellante silqxado transparente")
        for client in (
            FakeAiClient(error=ValueError("boom")),
            FakeAiClient("not json"),
            FakeAiClient({"matches": []}, ok=False),
        ):
            with self._with_ai(client):
                self.assertFalse(self._match("Silqx vrelko incolora", use_ai=True))
        self.assertFalse(self._match("Silqx vrelko incolora", use_ai=True), "without the AI module")

    def test_one_ai_call_for_the_whole_document(self):
        self._product("Vrelko sellante silqxado transparente")
        self._product("Vrelqz adhesivo montajix blanco")
        client = FakeAiClient({"matches": []})
        items = [{"name": "Silqx vrelko incolora"}, {"name": "Vrelqz montajix albo"}]
        with self._with_ai(client):
            results = self.env["dte.product.matcher"].match_items(items, self.supplier, self.company)
        self.assertEqual(results, [False, False])
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(len(json.loads(client.calls[0])["lines"]), 2)

    # ------------------------------------------------------------------ T2 XML arrival

    def _arrive(self, folio, lines, **kwargs):
        xml = _dte_xml(folio, lines, **kwargs)
        wizard = self.env["sii.dte.upload_xml.wizard"].create(
            {
                "xml_file": base64.b64encode(xml.encode("ISO-8859-1")),
                "filename": "zz_calce_%s.xml" % folio,
                "pre_process": True,
            }
        )
        ids = wizard.confirm(ret=True)
        document = self.env["mail.message.dte.document"].browse(ids)
        self.assertEqual(len(document), 1)
        self.assertEqual(document.company_id, self.company)
        return document

    def _suppliers(self, rut=NEW_SUPPLIER_RUT):
        return self.env["res.partner"].search([("vat", "=", "CL" + rut.replace("-", ""))])

    def _rates_of(self, partner):
        return self.env["product.supplierinfo"].search([("partner_id", "=", partner.id)], order="id")

    def test_arrival_creates_supplier_matches_lines_and_fills_rates(self):
        product = self._product("Vrelko abrazadera zincada 25 mm")
        products_before = self.env["product.template"].with_context(active_test=False).search_count([])
        document = self._arrive(
            990001,
            [
                {"name": "VRELKO ABRAZADERA ZINCADA 25MM", "code": "AB-25", "price": 150, "qty": 4},
                {"name": "Qwzz repuesto inexistente", "price": 700},
            ],
        )
        partner = self._suppliers()
        self.assertEqual(len(partner), 1)
        self.assertEqual(partner.name, "Importadora Zumbra SpA")
        self.assertEqual(partner.company_id, self.company)
        self.assertEqual(document.partner_id, partner)
        matched, unmatched = document.invoice_line_ids.sorted("sequence")
        self.assertEqual(matched.product_id, product)
        self.assertEqual(matched.dte_match_method, "name")
        self.assertEqual(matched.dte_item_name, "VRELKO ABRAZADERA ZINCADA 25MM")
        self.assertEqual(matched.dte_item_code, "AB-25")
        self.assertFalse(unmatched.product_id)
        self.assertEqual(unmatched.new_product, "Qwzz repuesto inexistente")
        self.assertEqual(
            self.env["product.template"].with_context(active_test=False).search_count([]), products_before
        )
        first, second = self._rates_of(partner)
        self.assertEqual((first.product_id, first.product_tmpl_id), (product, product.product_tmpl_id))
        self.assertEqual((first.product_name, first.product_code), ("VRELKO ABRAZADERA ZINCADA 25MM", "AB-25"))
        self.assertEqual((first.price, first.currency_id), (150, self.company.currency_id))
        self.assertEqual((first.company_id, first.dte_match_method), (self.company, "name"))
        self.assertFalse(second.product_tmpl_id)
        self.assertFalse(second.dte_match_method)
        self.assertEqual((second.product_name, second.price), ("Qwzz repuesto inexistente", 700))

    def test_arrival_reuses_the_existing_contact(self):
        rut = _rut(7913572)
        existing = self.env["res.partner"].create(
            {"name": "Contacto previo", "vat": "CL0" + rut.replace("-", ""), "company_id": False}
        )
        count = self.env["res.partner"].search_count([])
        document = self._arrive(990002, [{"name": "Qwzz cosa uno"}], rut=rut)
        self.assertEqual(document.partner_id, existing)
        self.assertEqual(self.env["res.partner"].search_count([]), count)

    def test_next_xml_updates_the_rate_without_replacing_its_product(self):
        product = self._product("Vrelko bisagra bronce")
        other = self._product("Zyxqa elegido por el usuario")
        self._arrive(990003, [{"name": "Vrelko bisagra bronce", "code": "BB-1", "price": 100}])
        rate = self._rates_of(self._suppliers())
        self.assertEqual(rate.product_id, product)
        rate.write({"product_id": other.id, "product_tmpl_id": other.product_tmpl_id.id})
        document = self._arrive(990004, [{"name": "Vrelko bisagra bronce", "code": "BB-1", "price": 130}])
        self.assertEqual(self._rates_of(self._suppliers()), rate)
        self.assertEqual((rate.price, rate.product_id), (130, other))
        self.assertEqual(document.invoice_line_ids.product_id, other)
        self.assertEqual(document.invoice_line_ids.dte_match_method, "learned")

    def test_arrival_tolerates_missing_emitter_nodes(self):
        document = self._arrive(
            990005, [{"name": "Qwzz cosa dos"}], emitter="<RznSocEmisor>Zumbra sin giro</RznSocEmisor>"
        )
        self.assertEqual(document.partner_id.name, "Zumbra sin giro")

    def test_gross_prices_are_stored_net(self):
        self._arrive(990006, [{"name": "Qwzz cosa bruta", "price": 1190}], gross=True)
        self.assertAlmostEqual(self._rates_of(self._suppliers()).price, 1000, places=2)

    def test_credit_notes_do_not_touch_the_rates(self):
        document = self._arrive(990007, [{"name": "Qwzz ajuste"}], sii_code=61)
        self.assertTrue(document.partner_id)
        self.assertFalse(self._rates_of(document.partner_id))

    def test_rate_failure_does_not_block_the_document(self):
        document_model = type(self.env["mail.message.dte.document"])
        matcher_model = type(self.env["dte.product.matcher"])

        def boom(*args, **kwargs):
            raise ValueError("boom")

        with mock.patch.object(document_model, "_upsert_supplierinfo", boom), mock.patch.object(
            matcher_model, "match_items", boom
        ), mute_logger("odoo.addons.l10n_cl_fe.wizard.upload_xml"):
            document = self._arrive(990008, [{"name": "Qwzz cosa tres"}])
        self.assertEqual(len(document.invoice_line_ids), 1)
        self.assertTrue(document.xml)

    def test_arrival_asks_the_ai_once_for_the_document(self):
        product = self._product("Vrelko sellante silqxado transparente")
        client = FakeAiClient(lambda payload: {"matches": [{"line": 0, "product_id": product.id}]})
        with self._with_ai(client):
            document = self._arrive(990009, [{"name": "Silqx vrelko incolora"}])
        self.assertEqual(len(client.calls), 1)
        self.assertEqual(document.invoice_line_ids.product_id, product)
        self.assertEqual(document.invoice_line_ids.dte_match_method, "ai")

    # ------------------------------------------------------------------ T3 manual learning

    def test_correcting_a_rate_updates_the_received_lines(self):
        product = self._product("Zyxqa elegido en la ficha")
        document = self._arrive(990101, [{"name": "Qwzz correa dentada", "code": "CD-9"}])
        accepted = self._arrive(990102, [{"name": "Qwzz correa dentada", "code": "CD-9"}])
        accepted.state = "accepted"
        rate = self._rates_of(document.partner_id)
        rate.write({"product_id": product.id})
        self.assertEqual((rate.product_tmpl_id, rate.dte_match_method), (product.product_tmpl_id, "manual"))
        self.assertEqual(document.invoice_line_ids.product_id, product)
        self.assertEqual(document.invoice_line_ids.dte_match_method, "manual")
        self.assertFalse(accepted.invoice_line_ids.product_id)

    def test_choosing_only_the_template_uses_its_variant(self):
        product = self._product("Zyxqa solo plantilla")
        document = self._arrive(990103, [{"name": "Qwzz polea tensora"}])
        self._rates_of(document.partner_id).write({"product_tmpl_id": product.product_tmpl_id.id})
        self.assertEqual(document.invoice_line_ids.product_id, product)

    def test_correcting_a_line_teaches_the_rate(self):
        product = self._product("Zyxqa elegido en la linea")
        document = self._arrive(990104, [{"name": "Qwzz rodamiento sellado", "code": "RS-1", "price": 300}])
        document.invoice_line_ids.product_id = product
        self.assertEqual(document.invoice_line_ids.dte_match_method, "manual")
        rate = self._rates_of(document.partner_id)
        self.assertEqual((rate.product_id, rate.product_tmpl_id), (product, product.product_tmpl_id))
        self.assertEqual(rate.dte_match_method, "manual")
        following = self._arrive(990105, [{"name": "Qwzz rodamiento sellado", "code": "RS-1"}])
        self.assertEqual(following.invoice_line_ids.product_id, product)

    def test_line_correction_creates_the_missing_rate(self):
        product = self._product("Zyxqa sin tarifa previa")
        document = self._arrive(990106, [{"name": "Qwzz perno anclaje", "price": 80}])
        self._rates_of(document.partner_id).unlink()
        document.invoice_line_ids.product_id = product
        rate = self._rates_of(document.partner_id)
        self.assertEqual((rate.product_id, rate.product_name, rate.price), (product, "Qwzz perno anclaje", 80))

    def test_partner_form_shows_the_supplier_rates(self):
        arch = self.env["res.partner"].get_view(self.env.ref("base.view_partner_form").id, "form")["arch"]
        self.assertIn('name="dte_supplierinfo_ids"', arch)
        self.assertIn("dte_match_method", arch)
        rate = self._rate(self._product("Zyxqa ficha"))
        self.assertIn(rate, self.supplier.dte_supplierinfo_ids)

    # ------------------------------------------------------------------ T4 acceptance

    def _search_product(self, name, code=False):
        detail = etree.fromstring(_detail_xml(1, {"name": name, "code": code}))
        wizard = self.env["sii.dte.upload_xml.wizard"].create({"pre_process": False})
        document = self.env["mail.message.dte.document"].new({"partner_id": self.supplier.id})
        return wizard._buscar_producto(document, detail, self.company)

    def _accept(self, document):
        document.with_context(dte_accept_post_choice="draft").accept_document()
        self.assertTrue(document.move_id, document.message_ids.mapped("body"))
        return document.move_id.invoice_line_ids.filtered(lambda line: line.display_type == "product")

    def _template_count(self):
        return self.env["product.template"].with_context(active_test=False).search_count([])

    def test_several_rates_of_the_article_are_accepted(self):
        first, second = self._product("Zyxqa primera tarifa"), self._product("Zyxqa segunda tarifa")
        self._rate(first, product_code="DUP-1", product_name="Qwzz doble")
        self._rate(second, product_code="DUP-1", product_name="Qwzz doble", min_qty=10)
        self.assertIn(self._search_product("Qwzz doble", code="DUP-1"), first | second)

    def test_rate_without_product_is_completed_on_acceptance(self):
        rate = self._rate(product_name="Qwzz sin plantilla")
        count = self._template_count()
        product = self._search_product("Qwzz sin plantilla")
        self.assertEqual(self._template_count(), count + 1)
        self.assertEqual(self._rates_of(self.supplier), rate)
        self.assertEqual(rate.product_id, product)

    def test_archived_rate_product_is_still_reported(self):
        product = self._product("Zyxqa archivado")
        self._rate(product, product_name="Qwzz descontinuado")
        product.product_tmpl_id.active = False
        with self.assertRaisesRegex(UserError, "archivado"):
            self._search_product("Qwzz descontinuado")

    def test_supplier_code_alone_does_not_pick_an_internal_reference(self):
        product = self._product("Zyxqa referencia ajena", default_code="ZZREF-99")
        self.assertNotEqual(self._search_product("Qwzz otra cosa", code="ZZREF-99"), product)

    def test_accepting_fills_the_lines_that_had_no_product(self):
        document = self._arrive(990201, [{"name": "Qwzz empaquetadura culata"}])
        self.assertFalse(document.invoice_line_ids.product_id)
        product = self._product("Qwzz empaquetadura culata")
        count = self._template_count()
        lines = self._accept(document)
        self.assertEqual(lines.product_id, product)
        self.assertEqual(document.invoice_line_ids.product_id, product)
        self.assertEqual(self._template_count(), count)
        self.assertEqual(self._rates_of(document.partner_id).product_id, product)

    def test_accepting_an_unmatched_line_still_creates_the_product(self):
        document = self._arrive(990202, [{"name": "Qwzz articulo totalmente nuevo"}])
        count = self._template_count()
        lines = self._accept(document)
        self.assertEqual(self._template_count(), count + 1)
        rate = self._rates_of(document.partner_id)
        self.assertEqual(len(rate), 1)
        self.assertEqual(rate.product_id, lines.product_id)

    # ------------------------------------------------------------------ T5 received documents

    def _old_document(self, folio, lines, rut=NEW_SUPPLIER_RUT):
        """Document received before supplier matching existed: no supplier and no line data."""
        emitter_rut = rut
        xml = _dte_xml(folio, lines, rut=emitter_rut)
        return self.env["mail.message.dte.document"].create(
            {
                "dte_id": self.env["mail.message.dte"].create({"name": "zz_antiguo_%s.xml" % folio}).id,
                "company_id": self.company.id,
                "document_class_id": self.env["sii.document_class"].search([("sii_code", "=", 33)], limit=1).id,
                "number": str(folio),
                "new_partner": "%s Importadora Zumbra SpA" % emitter_rut,
                "xml": xml,
                "invoice_line_ids": [
                    (0, 0, {"sequence": nro, "name": line["name"]}) for nro, line in enumerate(lines, start=1)
                ],
            }
        )

    def test_match_products_on_received_documents(self):
        product = self._product("Vrelko prensaestopa nylon")
        document = self._old_document(
            990301, [{"name": "Vrelko prensaestopa nylon", "code": "PN-1", "price": 90}, {"name": "Qwzz sin calce"}]
        )
        count = self._template_count()
        action = document.action_match_products()
        self.assertEqual(action["tag"], "display_notification")
        self.assertIn("1 de 2", action["params"]["message"])
        partner = self._suppliers()
        self.assertEqual(document.partner_id, partner)
        matched, unmatched = document.invoice_line_ids.sorted("sequence")
        self.assertEqual((matched.product_id, matched.dte_item_code), (product, "PN-1"))
        self.assertEqual(matched.dte_match_method, "name")
        self.assertFalse(unmatched.product_id)
        self.assertEqual(len(self._rates_of(partner)), 2)
        self.assertEqual(self._template_count(), count)

    def test_match_products_skips_processed_documents(self):
        self._product("Vrelko prensaestopa nylon")
        document = self._old_document(990302, [{"name": "Vrelko prensaestopa nylon"}])
        document.state = "rejected"
        document.action_match_products()
        self.assertFalse(document.partner_id)
        self.assertFalse(document.invoice_line_ids.product_id)

    def test_match_products_is_offered_on_the_document_list(self):
        action = self.env.ref("l10n_cl_fe.action_dte_document_match_products")
        self.assertEqual(action.binding_model_id.model, "mail.message.dte.document")
        self.assertIn("list", action.binding_view_types)


    # ------------------------------------------------------------------ review 1: discriminating differences

    def test_similar_names_of_different_articles_are_not_accepted(self):
        pairs = [
            ("Vrelko guante nitrilo reforzado industrial talla M", "Vrelko guante nitrilo reforzado industrial talla L"),
            ("Vrelko transmisor diferencial presion serie HE", "Vrelko transmisor diferencial presion serie HI"),
            ("Vrelko interruptor termomagnetico riel tipo A", "Vrelko interruptor termomagnetico riel tipo B"),
            ("Vrelko reduccion bronce hilo exterior 6 X 1", "Vrelko reduccion bronce hilo exterior 1 X 6"),
            ("Vrelko solvente dielectrico envase 1.000 ML", "Vrelko solvente dielectrico envase 1 ML"),
            ("Vrelko cable libre halogeno flexible rojo", "Vrelko cable libre halogeno flexible azul"),
        ]
        for catalog, supplier_name in pairs:
            with self.subTest(supplier_name=supplier_name):
                product = self._product(catalog)
                self.assertFalse(self._match(supplier_name))
                product.active = False

    def test_chilean_thousands_separator(self):
        product = self._product("Vrelko desengrasante 1000 ml")
        self.assertMatch(self._match("Vrelko desengrasante 1.000 ML"), product, "name")

    def test_ai_is_told_to_reject_different_sizes(self):
        self._product("Vrelko sellante silqxado transparente")
        client = FakeAiClient({"matches": []})
        systems = []
        original = client.chat

        def chat(task, system, user_text, **kwargs):
            systems.append(system)
            return original(task, system, user_text, **kwargs)

        client.chat = chat
        with self._with_ai(client):
            self._match("Silqx vrelko incolora", use_ai=True)
        self.assertIn("size, model, colour or measure", systems[0])


    # ------------------------------------------------------------------ review 2: generic supplier codes

    def test_a_generic_supplier_code_does_not_identify_the_article(self):
        product = self._product("Zyxqa interno codigo generico")
        self._rate(product, product_code="001", product_name="Vrelko flete regional")
        self.assertFalse(self._match("Qwzz bomba sumergible", code="001"))
        self.assertMatch(self._match("VRELKO FLETE REGIONAL", code="001"), product, "learned")

    def test_generic_code_lines_get_their_own_rates(self):
        self._arrive(
            990401,
            [{"name": "Qwzz primera cosa", "code": "001", "price": 100}, {"name": "Qwzz otra distinta", "code": "001"}],
        )
        rates = self._rates_of(self._suppliers())
        self.assertEqual(rates.mapped("product_name"), ["Qwzz primera cosa", "Qwzz otra distinta"])
        self.assertEqual(rates.mapped("price"), [100, 1000])


    # ------------------------------------------------------------------ review 3: narrow manual propagation

    def test_line_correction_only_touches_the_exact_rate(self):
        document = self._arrive(990501, [{"name": "Qwzz valvula esfera", "code": "VE-1", "price": 500}])
        partner = document.partner_id
        exact = self._rates_of(partner)
        kept = self._product("Zyxqa producto anterior")
        chosen = self._product("Zyxqa producto corregido")
        others = (
            self._rate(kept, partner_id=partner.id, product_code="VE-1", product_name="Qwzz valvula esfera", min_qty=10)
            | self._rate(
                kept, partner_id=partner.id, product_code="VE-1", product_name="Qwzz valvula esfera",
                date_end="2026-01-31",
            )
            | self._rate(
                kept, partner_id=partner.id, product_code="VE-1", product_name="Qwzz valvula esfera", company_id=False
            )
            | self._rate(kept, partner_id=partner.id, product_code="VE-1", product_name="Qwzz valvula de retencion")
        )
        document.invoice_line_ids.product_id = chosen
        self.assertEqual(exact.product_id, chosen)
        self.assertEqual(others.product_id, kept)

    def test_clearing_a_line_keeps_the_rates(self):
        self._product("Vrelko grillete galvanizado")
        document = self._arrive(990502, [{"name": "Vrelko grillete galvanizado"}])
        rate = self._rates_of(document.partner_id)
        product = rate.product_id
        self.assertTrue(product)
        document.invoice_line_ids.product_id = False
        self.assertEqual((rate.product_id, rate.dte_match_method), (product, "name"))
        self.assertEqual(document.invoice_line_ids.dte_match_method, "manual")


    # ------------------------------------------------------------------ review 4: price updates

    def test_price_updates_only_the_plain_company_rate(self):
        document = self._arrive(990601, [{"name": "Qwzz manometro", "price": 100}])
        partner = document.partner_id
        rate = self._rates_of(partner)
        self.assertEqual(str(rate.dte_price_date), "2026-12-05")
        usd = self.env.ref("base.USD")
        usd.active = True
        common = {"partner_id": partner.id, "product_name": "Qwzz manometro", "price": 1}
        others = (
            self._rate(company_id=False, **common)
            | self._rate(min_qty=10, **common)
            | self._rate(date_end="2027-12-31", **common)
        )
        self._arrive(990602, [{"name": "Qwzz manometro", "price": 130}])
        self.assertEqual(rate.price, 130)
        self.assertEqual(others.mapped("price"), [1, 1, 1])
        rate.currency_id = usd
        self._arrive(990603, [{"name": "Qwzz manometro", "price": 150}])
        self.assertEqual((rate.price, rate.currency_id), (130, usd))

    def test_a_global_rate_keeps_its_price(self):
        document = self._arrive(990604, [{"name": "Qwzz otra cosa"}])
        partner = document.partner_id
        self._rates_of(partner).unlink()
        rate = self._rate(company_id=False, partner_id=partner.id, product_name="Qwzz presostato", price=1)
        self._arrive(990605, [{"name": "Qwzz presostato", "price": 130}])
        self.assertEqual((self._rates_of(partner), rate.price), (rate, 1))

    def test_an_older_document_does_not_change_the_price(self):
        document = self._arrive(990606, [{"name": "Qwzz termostato", "price": 200}])
        rate = self._rates_of(document.partner_id)
        xml = _dte_xml(990607, [{"name": "Qwzz termostato", "price": 90}]).replace("2026-12-05", "2026-01-15")
        self.env["sii.dte.upload_xml.wizard"].create(
            {"xml_file": base64.b64encode(xml.encode("ISO-8859-1")), "filename": "zz_calce_990607.xml"}
        ).confirm(ret=True)
        self.assertEqual((rate.price, str(rate.dte_price_date)), (200, "2026-12-05"))


    # ------------------------------------------------------------------ review 5: one supplier contact

    def _foreign_contact(self, rut):
        other = self.env["res.company"].create({"name": "Ajena Calce %s" % rut})
        contact = self.env["res.partner"].create(
            {"name": "Contacto de otra empresa", "vat": "CL" + rut.replace("-", ""), "company_id": other.id}
        )
        self.assertEqual(contact.company_id, other)
        return contact

    def test_contact_of_another_company_is_shared_when_supported(self):
        if "partner_company_ids" not in self.env["res.partner"]._fields:
            self.skipTest("base_localizacion_clientes is not installed")
        rut = _rut(77913573)
        contact = self._foreign_contact(rut)
        other = contact.company_id
        document = self._arrive(990701, [{"name": "Qwzz cosa compartida"}], rut=rut)
        self.assertEqual(document.partner_id, contact)
        self.assertIn(self.company, contact.partner_company_ids)
        self.assertEqual(contact.company_id, other)

    def test_contact_of_another_company_is_not_used_without_sharing(self):
        rut = _rut(77913574)
        contact = self._foreign_contact(rut)
        wizard_model = type(self.env["sii.dte.upload_xml.wizard"])
        with mock.patch.object(wizard_model, "_shares_contacts", lambda self_: False, create=True):
            document = self._arrive(990702, [{"name": "Qwzz cosa privada"}], rut=rut)
            self.assertNotEqual(document.partner_id, contact)
            self.assertEqual(document.partner_id.company_id, self.company)
            self._accept(document)
            self.assertEqual(document.move_id.partner_id, document.partner_id)
        self.assertEqual(len(self._suppliers(rut)), 2)

    def test_staging_and_acceptance_use_the_same_supplier(self):
        document = self._arrive(990703, [{"name": "Qwzz cosa unica"}])
        self._accept(document)
        self.assertEqual(document.move_id.partner_id, document.partner_id)
        self.assertEqual(len(self._suppliers()), 1)

    def test_acceptance_of_an_old_document_creates_the_supplier_in_its_company(self):
        self.env.user.company_ids |= self.env["res.company"].create({"name": "Activa Calce"})
        document = self._old_document(990704, [{"name": "Qwzz cosa antigua"}])
        wizard = document._accept_upload_wizard()
        documento = document._xml_documento(wizard)
        data = wizard._prepare_invoice(documento, self.company, wizard._get_journal("33", self.company))
        partner = self.env["res.partner"].browse(data["partner_id"])
        self.assertEqual(partner.company_id, self.company)
        self.assertEqual(self._suppliers(), partner)


    # ------------------------------------------------------------------ review 6: bounded AI

    def _doubtful_document(self, folio):
        """Received document with a line that only the AI could match, created without any AI."""
        document = self._arrive(folio, [{"name": "Silqx vrelko incolora"}])
        self.assertFalse(document.invoice_line_ids.product_id)
        return document

    def test_acceptance_never_calls_the_ai(self):
        self._product("Vrelko sellante silqxado transparente")
        document = self._doubtful_document(990801)
        client = FakeAiClient({"matches": []})
        with self._with_ai(client):
            self._accept(document)
        self.assertFalse(client.calls)

    def test_replacing_a_bill_never_calls_the_ai(self):
        self._product("Vrelko sellante silqxado transparente")
        document = self._doubtful_document(990802)
        journal = self.company_data["default_journal_purchase"]
        bill = self.env["account.move"].create(
            {
                "move_type": "in_invoice",
                "journal_id": journal.id,
                "partner_id": document.partner_id.id,
                "invoice_date": "2026-12-05",
                "document_class_id": document.document_class_id.id,
                "sii_document_number": 990802,
                "invoice_line_ids": [
                    (0, 0, {"name": "RCV", "price_unit": 1000, "account_id": journal.default_account_id.id})
                ],
            }
        )
        client = FakeAiClient({"matches": []})
        with self._with_ai(client):
            document._replace_bill_from_xml(bill, "draft", "manual")
        self.assertFalse(client.calls)

    def test_match_products_bounds_the_ai_calls(self):
        self._product("Vrelko sellante silqxado transparente")
        documents = self.env["mail.message.dte.document"]
        for folio in range(990810, 990822):
            documents |= self._old_document(folio, [{"name": "Silqx vrelko incolora"}])
        client = FakeAiClient({"matches": []})
        with self._with_ai(client):
            documents.action_match_products()
        self.assertEqual(len(client.calls), 10)
        self.assertEqual(len(documents.partner_id), 1)
        self.assertEqual(len(documents.filtered("partner_id")), 12)


    # ------------------------------------------------------------------ review 7: who edits the rates

    def test_only_purchase_managers_and_system_edit_the_partner_tab(self):
        users = {}
        for login, group in (
            ("zz_calce_comprador", "purchase.group_purchase_user"),
            ("zz_calce_jefe", "purchase.group_purchase_manager"),
            ("zz_calce_sistema", "base.group_system"),
        ):
            users[login] = (
                self.env["res.users"]
                .with_context(no_reset_password=True)
                .create(
                    {
                        "name": login,
                        "login": login,
                        "company_id": self.company.id,
                        "company_ids": [(6, 0, self.company.ids)],
                        "groups_id": [
                            (6, 0, [self.env.ref("base.group_user").id, self.env.ref("purchase.group_purchase_user").id,
                                    self.env.ref(group).id])
                        ],
                    }
                )
            )
        readonly = {
            login: self.supplier.with_user(user).dte_rates_readonly for login, user in users.items()
        }
        self.assertEqual(readonly, {"zz_calce_comprador": True, "zz_calce_jefe": False, "zz_calce_sistema": False})
        arch = self.env["res.partner"].with_user(users["zz_calce_comprador"]).get_view(
            self.env.ref("base.view_partner_form").id, "form"
        )["arch"]
        node = etree.fromstring(arch).xpath("//field[@name='dte_supplierinfo_ids']")[0]
        self.assertIn("dte_rates_readonly", node.get("modifiers"))
