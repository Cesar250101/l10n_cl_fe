"""Minimal client for the SII "Registro de Compras y Ventas" (RCV) web services.

Authenticates with the company digital certificate (``sii.firma``) and queries the
``consdcvinternetui`` facade. Certificate and key are written to a private temporary
directory only for the lifetime of the client and always removed on exit.
Never log the certificate, the key or the session token.
"""
import json
import logging
import os
import re
import shutil
import tempfile
import textwrap
import uuid

import requests

from odoo import _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

AUTH_URL = "https://herculesr.sii.cl/cgi_AUT2000/CAutInicio.cgi"
AUTH_REFERENCE = "https://misiir.sii.cl/cgi_misii/siihome.cgi"
LOGOUT_URL = "https://zeusr.sii.cl/cgi_AUT2000/autTermino.cgi"
FACADE_URL = "https://www4.sii.cl/consdcvinternetui/services/data/facadeService/"
FACADE_NAMESPACE = "cl.sii.sdi.lob.diii.consdcv.data.api.interfaces.FacadeService/"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0 Safari/537.36"
)
TIMEOUT = 60


def _to_pem(value, label):
    """Return ``value`` as PEM text; accept PEM, bare base64 body, str or bytes."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="ignore")
    value = (value or "").strip()
    if value.startswith("b'") or value.startswith('b"'):
        # Text field that stored the repr of a bytes value.
        value = value[2:-1].replace("\\n", "\n")
    if "-----BEGIN" in value:
        return value + "\n"
    body = re.sub(r"\s+", "", value)
    return "-----BEGIN %s-----\n%s\n-----END %s-----\n" % (label, "\n".join(textwrap.wrap(body, 64)), label)


def split_rut(document_number):
    """'77.509.714-0' -> ('77509714', '0')."""
    clean = re.sub(r"[^0-9Kk]", "", document_number or "").upper()
    if len(clean) < 2:
        raise UserError(_("La compañía no tiene un RUT válido configurado."))
    return clean[:-1].lstrip("0") or "0", clean[-1]


class SiiRcvClient:
    """Use as a context manager: ``with SiiRcvClient(firma, company) as client: ...``."""

    def __init__(self, firma, company):
        if not firma:
            raise UserError(_("No hay una firma electrónica válida para la compañía %s.") % company.name)
        self.firma = firma
        self.company = company
        self.rut, self.dv = split_rut(company.document_number or company.vat)
        self.tmp_dir = None
        self.token = None
        self.session = None

    # -- lifecycle -------------------------------------------------------
    def __enter__(self):
        try:
            self._write_credentials()
            self.session = requests.Session()
            self.session.headers.update({"User-Agent": USER_AGENT})
            self.login()
        except BaseException:
            self.close()
            raise
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def close(self):
        if self.session is not None:
            if self.token:
                self._logout()
            try:
                self.session.close()
            except Exception:  # pragma: no cover - closing must never fail the caller
                pass
        if self.tmp_dir and os.path.isdir(self.tmp_dir):
            shutil.rmtree(self.tmp_dir, ignore_errors=True)
        self.token = None

    def _logout(self):
        # The SII caps the authenticated sessions per user and refuses new logins
        # once the cap is reached, so every session we open has to be closed.
        try:
            self.session.get(LOGOUT_URL, timeout=TIMEOUT)
        except requests.exceptions.RequestException as error:
            _logger.warning("SII RCV logout failed: %s", error.__class__.__name__)

    def _write_credentials(self):
        self.tmp_dir = tempfile.mkdtemp(prefix="sii_rcv_")
        self.cert_path = os.path.join(self.tmp_dir, "cert.pem")
        self.key_path = os.path.join(self.tmp_dir, "key.pem")
        for path, value, label in (
            (self.cert_path, self.firma.cert, "CERTIFICATE"),
            (self.key_path, self.firma.priv_key, "PRIVATE KEY"),
        ):
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(_to_pem(value, label))

    # -- HTTP --------------------------------------------------------------
    def _post(self, url, **kwargs):
        kwargs.setdefault("timeout", TIMEOUT)
        try:
            response = self.session.post(url, **kwargs)
        except requests.exceptions.RequestException as error:
            _logger.warning("SII RCV request to %s failed: %s", url, error.__class__.__name__)
            raise UserError(_("No fue posible conectarse con el SII: %s") % error.__class__.__name__)
        if response.status_code != 200:
            raise UserError(_("El SII respondió con el código HTTP %s.") % response.status_code)
        return response

    @staticmethod
    def _decode(content):
        if isinstance(content, str):
            return content
        try:
            return content.decode("utf-8")
        except UnicodeDecodeError:
            return content.decode("latin-1")

    def login(self):
        response = self._post(
            AUTH_URL,
            data={"referencia": AUTH_REFERENCE},
            cert=(self.cert_path, self.key_path),
        )
        self.token = self.session.cookies.get("TOKEN")
        if not self.token:
            # A refused login is a 200 page whose only content is an alert().
            alert = re.search(r"alert\('(.*?)'\)", self._decode(response.content), re.S)
            if alert:
                raise UserError(_("El SII no permitió iniciar sesión: %s") % alert.group(1).replace("\\n", "\n"))
            raise UserError(_(
                "El SII no entregó una sesión al autenticar con el certificado digital. "
                "Revise que la firma esté vigente y autorizada para la compañía."
            ))

    def _call(self, method, data, allow_empty=False):
        payload = {
            "metaData": {
                "namespace": FACADE_NAMESPACE + method,
                "conversationId": self.token,
                "transactionId": str(uuid.uuid4()),
                "page": None,
            },
            "data": data,
        }
        response = self._post(
            FACADE_URL + method,
            data=json.dumps(payload),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "Referer": "https://www4.sii.cl/consdcvinternetui/",
            },
        )
        try:
            result = json.loads(self._decode(response.content))
        except ValueError:
            raise UserError(_("El SII entregó una respuesta inválida al consultar el Registro de Compras."))
        rows = result.get("data") if isinstance(result, dict) else None
        if isinstance(rows, list):
            return rows
        status = (result.get("respEstado") or {}) if isinstance(result, dict) else {}
        code = status.get("codRespuesta")
        if code in (None, 0) or allow_empty:
            if code not in (None, 0):
                _logger.info("SII RCV %s returned no data (code %s)", method, code)
            return []
        raise UserError(_("El SII rechazó la consulta del Registro de Compras: %s") % (
            status.get("msgeRespuesta") or code))

    # -- facade ------------------------------------------------------------
    def get_summary(self, period):
        """Purchase summary per document type for ``period`` ('AAAAMM')."""
        return self._call("getResumen", {
            "rutEmisor": self.rut,
            "dvEmisor": self.dv,
            "ptributario": period,
            "estadoContab": "REGISTRO",
            "operacion": "COMPRA",
            "busquedaInicial": True,
        }, allow_empty=True)

    def get_purchase_detail(self, period, doc_type):
        """Purchase documents of type ``doc_type`` registered in ``period``."""
        return self._call("getDetalleCompra", {
            "rutEmisor": self.rut,
            "dvEmisor": self.dv,
            "ptributario": period,
            "codTipoDoc": int(doc_type),
            "operacion": "COMPRA",
            "estadoContab": "REGISTRO",
        })
