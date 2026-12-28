import json
import logging
import re
import unicodedata
from difflib import SequenceMatcher

from odoo import api, models

_logger = logging.getLogger(__name__)

# Thresholds of the name similarity.
ACCEPT_SCORE = 0.85
ACCEPT_MARGIN = 0.08
SUPPLIER_BONUS = 0.1
CANDIDATE_SCORE = 0.3
CODE_NAME_SCORE = 0.5
MAX_CANDIDATES = 10

# unit spelling -> (measure kind, factor to the base unit)
UNITS = {
    "mcg": ("mass", 0.001),
    "ug": ("mass", 0.001),
    "mg": ("mass", 1),
    "g": ("mass", 1000),
    "gr": ("mass", 1000),
    "grs": ("mass", 1000),
    "gramos": ("mass", 1000),
    "kg": ("mass", 1000000),
    "kgs": ("mass", 1000000),
    "kilo": ("mass", 1000000),
    "kilos": ("mass", 1000000),
    "ml": ("volume", 1),
    "cc": ("volume", 1),
    "cl": ("volume", 10),
    "l": ("volume", 1000),
    "lt": ("volume", 1000),
    "lts": ("volume", 1000),
    "litro": ("volume", 1000),
    "litros": ("volume", 1000),
    "gal": ("volume", 3785.41),
    "gl": ("volume", 3785.41),
    "galon": ("volume", 3785.41),
    "galones": ("volume", 3785.41),
    "mm": ("length", 1),
    "cm": ("length", 10),
    "cms": ("length", 10),
    "m": ("length", 1000),
    "mt": ("length", 1000),
    "mts": ("length", 1000),
    "metro": ("length", 1000),
    "metros": ("length", 1000),
    "ui": ("ui", 1),
    "%": ("percent", 1),
}
BASE_UNITS = {"mass": "mg", "volume": "ml", "length": "mm", "ui": "ui", "percent": "%"}
MEASURE_RE = re.compile(
    r"(\d+(?:\.\d+)?)(?:\s*(%s)(?![a-z]))?" % "|".join(sorted(map(re.escape, UNITS), key=len, reverse=True))
)
# Paint is sold by the gallon: "1/4 GL" is a quarter and a bare "GL" is one gallon.
GALLON_FRACTION_RE = re.compile(r"(?<![\d.,/])([1-9])\s*/\s*([1-9]\d?)(?=\s*(?:gal|gl|galon|galones)(?![a-z]))")
BARE_GALLON_RE = re.compile(r"(\d\s*)?(?<![a-z])(?:gal|gl|galon)(?![a-z])")
# A count of units in one line of the invoice: 6X4L, 24 UN, PACK 12, 350cc x 6. Dimensions are not packs.
_CONTENT = r"(?:ml|cc|cl|l|lt|lts|litros?|g|gr|grs|kg|kgs|kilos?|gl|gal)(?![a-z])"
PACK_RES = tuple(
    re.compile(pattern)
    for pattern in (
        r"(?<![\d.,/])(\d{1,4})\s*[x*]\s*\d+(?:[.,]\d+)?\s*" + _CONTENT,
        r"(?<![\d.,/])(\d{1,4})\s*(?:u|un|und|unds|uni|unid|unids|unidad|unidades)(?![a-z])",
        r"(?<![a-z])(?:pack|display)\s*(?:de|x)?\s*(\d{1,4})(?![\d.,x*])",
        r"\d\s*" + _CONTENT + r"\s*[x*]\s*(\d{1,4})(?![\d.,]|\s*[a-z])",
    )
)
STOPWORDS = {"de", "del", "la", "las", "el", "los", "con", "para", "por", "en", "x", "y", "un", "und", "uni", "unid"}
SIZE_WORDS = {"chico", "chica", "pequeno", "pequena", "mediano", "mediana", "medium", "grande", "large", "small"}
# Chilean thousands separator: 1.000 is one thousand (0.500 stays a decimal).
THOUSANDS_RE = re.compile(r"(?<![\d.,])[1-9]\d{0,2}(?:\.\d{3})+(?![\d.])")


def _ascii(text):
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(char for char in decomposed if not unicodedata.combining(char)).lower()


def pack_counts(text):
    """Quantities of units that a name says come together; one unit is not a pack."""
    text = _ascii(text)
    return {int(count) for pattern in PACK_RES for count in pattern.findall(text) if int(count) > 1}


def normalize_key(text):
    """Accent, case and punctuation insensitive form used to compare supplier names."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", _ascii(text)).split())


def _strip_codes(text):
    """Drop internal codes written between brackets or parentheses, but keep measures."""
    text = re.sub(r"\[[^\]]*\]", " ", text)

    def replace(match):
        content = match.group(1).strip()
        measure = MEASURE_RE.fullmatch(content)
        # A long number without a unit is an article code, not a measure.
        if (measure and (measure.group(2) or len(content) < 5)) or " " in content or not re.search(r"\d", content):
            return " %s " % content
        return " "

    return re.sub(r"\(([^()]*)\)", replace, text)


def parse_name(text):
    """Return ``(tokens, measures)`` of a product name.

    Measures are converted to one unit per kind and kept in the order written: 6 x 1 is not 1 x 6.
    """
    measures = []

    def replace(match):
        number, unit = float(match.group(1)), match.group(2)
        kind, factor = UNITS[unit] if unit else ("n", 1)
        value = round(number * factor, 6)
        measures.append((kind, value))
        return " %.15g%s " % (value, BASE_UNITS.get(kind, ""))

    text = THOUSANDS_RE.sub(lambda match: match.group(0).replace(".", ""), _strip_codes(_ascii(text)))
    text = re.sub(r"(?<=\d),(?=\d)", ".", text)
    text = GALLON_FRACTION_RE.sub(lambda match: "%.15g" % (float(match.group(1)) / float(match.group(2))), text)
    text = BARE_GALLON_RE.sub(lambda match: match.group(0) if match.group(1) else " 1 gal", text)
    text = MEASURE_RE.sub(replace, text)
    tokens = [token.strip(".") for token in re.findall(r"[a-z0-9.%+]+", text)]
    return [token for token in tokens if token and token not in STOPWORDS], tuple(measures)


def _same_token(first, second):
    if first == second:
        return True
    # Model codes and numbers are never abbreviations of each other.
    if any(char.isdigit() for char in first + second):
        return False
    return min(len(first), len(second)) >= 3 and (first.startswith(second) or second.startswith(first))


def _join_split_words(tokens, other):
    """Join two consecutive words that the other name writes as one (extra cubriente, extracubriente)."""
    words, joined, position = set(other), [], 0
    while position < len(tokens):
        pair = tokens[position : position + 2]
        if len(pair) == 2 and all(word.isalpha() for word in pair) and "".join(pair) in words:
            joined.append("".join(pair))
            position += 2
        else:
            joined.append(tokens[position])
            position += 1
    return joined


def _align(first, second):
    first = _join_split_words(first, second)
    return first, _join_split_words(second, first)


def _unmatched(first, second):
    """Tokens of each list without an equal or abbreviated token in the other one."""
    rest_first, rest_second = [], list(second)
    for token in first:
        found = next((other for other in rest_second if _same_token(token, other)), None)
        if found:
            rest_second.remove(found)
        else:
            rest_first.append(token)
    return rest_first, rest_second


def _discriminating(token):
    """Sizes, letters, short codes and anything with digits tell articles apart."""
    return len(token) <= 3 or token in SIZE_WORDS or any(char.isdigit() for char in token)


def compatible_names(first, second):
    """Whether two parsed names can name the same article without anybody checking it.

    Measures must be equal and in the same order, only one of the names may have extra words
    (rojo against azul is a different article) and none of those words may be discriminating.
    """
    if first[1] != second[1]:
        return False
    rest_first, rest_second = _unmatched(*_align(first[0], second[0]))
    if rest_first and rest_second:
        return False
    return not any(_discriminating(token) for token in rest_first + rest_second)


def similarity(first, second):
    """Score between 0 and 1 of two token lists."""
    if not first or not second:
        return 0.0
    first, second = _align(first, second)
    ordered_first, ordered_second = " ".join(sorted(first)), " ".join(sorted(second))
    if ordered_first == ordered_second:
        return 1.0
    common = len(first) - len(_unmatched(first, second)[0])
    dice = 2.0 * common / (len(first) + len(second))
    return (dice + SequenceMatcher(None, ordered_first, ordered_second, autojunk=False).ratio()) / 2.0


def measures_conflict(first, second):
    """True when both names state a measure of the same kind with different values."""
    for kind in {kind for kind, _value in first} & {kind for kind, _value in second}:
        if {value for k, value in first if k == kind} != {value for k, value in second if k == kind}:
            return True
    return False


def same_dte_article(code, name, other_code, other_name):
    """Whether two supplier descriptions name the same article.

    Issuers reuse generic codes on every line, so an equal code still needs compatible names.
    """
    code, other_code = (code or "").strip(), (other_code or "").strip()
    if code and other_code and code != other_code:
        return False
    key = normalize_key(name)
    if not key:
        return False
    if key == normalize_key(other_name):
        return True
    if not code or code != other_code:
        return False
    parsed, other = parse_name(name), parse_name(other_name)
    return compatible_names(parsed, other) and similarity(parsed[0], other[0]) >= CODE_NAME_SCORE


class ProductIndex:
    """Products that can be bought by a company, prepared once to compare many lines."""

    def __init__(self, rows):
        self.entries = {}
        self.by_token = {}
        self.by_barcode = {}
        self.by_code = {}
        for product_id, name, barcode, code in rows:
            tokens, measures = parse_name(name)
            self.entries[product_id] = (name, tokens, measures)
            self.add_tokens(product_id, tokens)
            if barcode:
                self.by_barcode.setdefault(barcode.strip(), []).append(product_id)
            if code:
                self.by_code.setdefault(code.strip().lower(), []).append(product_id)

    def add_tokens(self, product_id, tokens):
        for token in tokens:
            if len(token) >= 3 and not token[0].isdigit():
                self.by_token.setdefault(token[:3], set()).add(product_id)

    def candidates(self, tokens):
        found = set()
        for token in tokens:
            if len(token) >= 3 and not token[0].isdigit():
                found |= self.by_token.get(token[:3], set())
        return found


class DteProductMatcher(models.AbstractModel):
    _name = "dte.product.matcher"
    _description = "Product matcher for supplier DTE lines"

    @api.model
    def match_items(self, items, partner, company, use_ai=True, index_cache=None):
        """Match the lines of one supplier document.

        ``items`` is a list of dicts with ``name``, ``code`` and ``barcode``. The result has one element per
        item: ``False`` or a dict with ``product``, ``method`` and ``score``. ``index_cache`` is a dict that
        callers matching many documents share to index the products of each company once.
        """
        results = [False] * len(items)
        partners = partner | partner.commercial_partner_id
        rates = self._supplier_rates(partners, company)
        index = None
        doubts = {}
        for position, item in enumerate(items):
            name = (item.get("name") or "").strip()
            if not name:
                continue
            blocked, product = self._learned_product(rates, item, company)
            if blocked:
                continue
            if product:
                results[position] = {"product": product, "method": "learned", "score": 1.0}
                continue
            if index is None:
                index = index_cache.get(company.id) if index_cache is not None else None
                if index is None:
                    index = self._build_index(company)
                    if index_cache is not None:
                        index_cache[company.id] = index
                supplier_products = self._supplier_products(rates, index)
            result, candidates = self._match_index(item, index, supplier_products)
            if result:
                results[position] = result
            elif candidates:
                doubts[position] = candidates
        if doubts and use_ai:
            for position, result in self._ai_match(items, doubts, index, company).items():
                results[position] = result
        return results

    @api.model
    def xml_item(self, line, gross_rate=0.0):
        """Data of a ``Detalle`` node. ``gross_rate`` is the VAT rate included in its prices, if any."""
        code = barcode = False
        for node in line.findall("CdgItem"):
            value = (node.findtext("VlrCodigo") or "").strip()
            if not value:
                continue
            code = value
            if node.findtext("TpoCodigo") == "ean13":
                barcode = value
        price = line.findtext("PrcItem")
        if price is None:
            price = float(line.findtext("MontoItem") or 0) / (float(line.findtext("QtyItem") or 1) or 1)
        price = float(price)
        if gross_rate and line.find("IndExe") is None:
            price /= 1 + gross_rate / 100.0
        return {
            "nro": line.findtext("NroLinDet"),
            "name": (line.findtext("NmbItem") or "").strip(),
            "code": code,
            "barcode": barcode,
            "price": price,
        }

    # ------------------------------------------------------------------ learned supplier rates

    def _supplier_rates(self, partners, company):
        if not partners:
            return self.env["product.supplierinfo"]
        rates = (
            self.env["product.supplierinfo"]
            .sudo()
            .search([("partner_id", "in", partners.ids), ("company_id", "in", [False, company.id])], order="id desc")
        )
        # Rates corrected by hand win over the automatic ones.
        return rates.sorted(lambda rate: rate.dte_match_method != "manual")

    def _allowed(self, product, company):
        return bool(
            product
            and product.active
            and product.purchase_ok
            and (not product.company_id or product.company_id == company)
        )

    def _learned_product(self, rates, item, company):
        """Return ``(blocked, product)`` from the rates already known for this supplier."""
        for rate in rates._dte_same_article((item.get("code") or "").strip(), item.get("name")):
            product = rate.product_id or rate.product_tmpl_id.product_variant_id
            if self._allowed(product, company):
                return False, self.env["product.product"].browse(product.id)
            if not rate.product_tmpl_id and rate.dte_match_method == "manual":
                # The user removed the product by hand: do not guess it again.
                return True, False
        return False, False

    # ------------------------------------------------------------------ product index

    def _build_index(self, company):
        products = (
            self.env["product.product"]
            .sudo()
            .search_read(
                [("active", "=", True), ("purchase_ok", "=", True), ("company_id", "in", [False, company.id])],
                ["name", "barcode", "default_code", "product_template_variant_value_ids"],
                order="id",
            )
        )
        value_ids = {value_id for row in products for value_id in row["product_template_variant_value_ids"]}
        values = {
            value.id: value.name for value in self.env["product.template.attribute.value"].sudo().browse(value_ids)
        }
        return ProductIndex(
            (
                row["id"],
                " ".join([row["name"] or ""] + [values[i] for i in row["product_template_variant_value_ids"]]),
                row["barcode"],
                row["default_code"],
            )
            for row in products
        )

    def _supplier_products(self, rates, index):
        """Products that already have a rate of this supplier, with the names the supplier gives them."""
        supplier_products = {}
        for rate in rates:
            product_ids = rate.product_id.ids or rate.product_tmpl_id.product_variant_ids.ids
            for product_id in product_ids:
                if product_id not in index.entries:
                    continue
                aliases = supplier_products.setdefault(product_id, [])
                if rate.product_name:
                    tokens, measures = parse_name(rate.product_name)
                    aliases.append((tokens, measures))
                    index.add_tokens(product_id, tokens)
        return supplier_products

    def _score(self, parsed, index, supplier_products, product_id):
        """Best ``(compatible, score, measures)`` among the product name and the supplier names for it."""
        _name, product_tokens, product_measures = index.entries[product_id]
        names = [(product_tokens, product_measures)] + supplier_products.get(product_id, [])
        return max(
            ((compatible_names(parsed, other), similarity(parsed[0], other[0]), other[1]) for other in names),
            key=lambda entry: entry[:2],
        )

    def _match_index(self, item, index, supplier_products):
        """Barcode, internal reference and name similarity. Return ``(result, doubtful candidates)``."""
        product_model = self.env["product.product"]
        parsed = parse_name(item.get("name"))
        tokens, measures = parsed
        pack = pack_counts(item.get("name"))
        barcode = (item.get("barcode") or "").strip()
        found = index.by_barcode.get(barcode) if barcode else None
        if found:
            return {"product": product_model.browse(found[0]), "method": "barcode", "score": 1.0}, []
        code = (item.get("code") or "").strip().lower()
        for product_id in index.by_code.get(code, []) if code else []:
            if pack_counts(index.entries[product_id][0]) != pack:
                continue
            compatible, score, _measures = self._score(parsed, index, supplier_products, product_id)
            if compatible and score >= CODE_NAME_SCORE:
                return {"product": product_model.browse(product_id), "method": "code", "score": score}, []

        scored = []
        for product_id in index.candidates(tokens):
            # A box of 24 must not be taken as one unit: quantity and cost would be wrong.
            if pack_counts(index.entries[product_id][0]) != pack:
                continue
            compatible, score, product_measures = self._score(parsed, index, supplier_products, product_id)
            if score < CANDIDATE_SCORE or measures_conflict(measures, product_measures):
                continue
            rank = score + (SUPPLIER_BONUS if product_id in supplier_products else 0.0)
            scored.append((rank, score, compatible, product_id))
        scored.sort(key=lambda entry: (-entry[0], entry[3]))

        # Automatic acceptance needs compatible names, a high score and a clear advantage.
        exact = [entry for entry in scored if entry[2]]
        if exact:
            rank, score, _same, product_id = exact[0]
            if score >= ACCEPT_SCORE and (len(exact) == 1 or rank - exact[1][0] >= ACCEPT_MARGIN):
                return {"product": product_model.browse(product_id), "method": "name", "score": score}, []
        return False, [(product_id, score) for _rank, score, _same, product_id in scored[:MAX_CANDIDATES]]

    # ------------------------------------------------------------------ AI for the doubtful lines

    def _ai_client(self):
        """AI configured for each company under Accounting, if any."""
        return self.env["dte.ai.config"]

    def _ai_match(self, items, doubts, index, company):
        """One call per document. Only line names and candidate product names are sent."""
        client = self._ai_client()
        if client is None:
            return {}
        system = (
            "You match supplier invoice lines with catalog products. For each line choose the candidate that is "
            "the same article or null when unsure. Always answer null when the size, model, colour or measure "
            "differ, including the order of dimensions. A wrong match is worse than no match. Answer only JSON: "
            '{"matches": [{"line": <line>, "product_id": <id or null>}]}'
        )
        payload = {
            "lines": [
                {
                    "line": position,
                    "name": items[position]["name"],
                    "candidates": [{"id": pid, "name": index.entries[pid][0]} for pid, _score in candidates],
                }
                for position, candidates in doubts.items()
            ]
        }
        results = {}
        try:
            answer = client.chat(
                "analysis", system, json.dumps(payload, ensure_ascii=False), company=company, json_mode=True
            )
            if not answer.get("ok"):
                # No error text means the company has no AI configured: nothing to report.
                if answer.get("error"):
                    _logger.warning("Product matching without AI: %s", answer["error"])
                return {}
            text = re.sub(r"^\s*```(?:json)?|```\s*$", "", answer.get("text") or "")
            for match in json.loads(text)["matches"]:
                candidates = dict(doubts.get(match.get("line"), []))
                product_id = match.get("product_id")
                if product_id in candidates:
                    results[match["line"]] = {
                        "product": self.env["product.product"].browse(product_id),
                        "method": "ai",
                        "score": candidates[product_id],
                    }
        except Exception:
            _logger.warning("Product matching without AI: invalid answer", exc_info=True)
        return results
