# -*- coding: utf-8 -*-
"""Lo que comparten las pruebas de los tres módulos."""
import base64
import json
from types import SimpleNamespace
from unittest.mock import patch

import requests
from lxml import etree

from odoo.tools import mute_logger

from .llaves import DS, PIN, firma_valida


class Hacienda(object):
    """Está en el lugar de internet: anota lo que se le envía y siempre contesta que lo recibió."""

    def __init__(self):
        self.recibidos = []

    def post(self, url, data=None, **opciones):
        self.recibidos.append(json.loads(data))
        return SimpleNamespace(status_code=202, headers={}, content=b"")

    def get(self, url, **opciones):
        raise requests.exceptions.ConnectionError("las pruebas no salen a internet")

    @property
    def claves(self):
        return [recibido["clave"] for recibido in self.recibidos]

    @property
    def todo_firmado(self):
        return all(firma_valida(recibido["comprobanteXml"]) for recibido in self.recibidos)


def parchar(prueba, objeto, nombre, falso):
    parche = patch.object(objeto, nombre, falso)
    parche.start()
    prueba.addCleanup(parche.stop)


def silenciar(prueba):
    """Los errores que la prueba provoca a propósito no van al registro: si ahí sale un ERROR, es una falla de verdad."""
    silencio = mute_logger(*("odoo.addons." + modulo for modulo in (
        "cr_electronic_invoice.models.eicr_tools", "cr_electronic_invoice.models.eicr_hacienda",
        "cr_electronic_invoice.wizard.account_invoice_remake_xml_wizard", "cr_pos_electronic_invoice.wizard.pos_order_remake_xml_wizard")))
    silencio.__enter__()
    prueba.addCleanup(silencio.__exit__)


def aislar(prueba):
    """Deja correr el cron de verdad sin salir a internet y sin guardar nada. Devuelve la Hacienda de mentira."""
    silenciar(prueba)
    env, hacienda = prueba.env, Hacienda()
    parchar(prueba, requests, "post", hacienda.post)
    parchar(prueba, requests, "get", hacienda.get)
    parchar(prueba, type(env["eicr.hacienda"]), "get_token", lambda modelo, company: "prueba")

    # en la copia de la base de un cliente puede haber documentos esperando: solo cuentan los que crea la prueba
    for modelo in ("account.invoice", "pos.order", "hr.expense"):
        if modelo in env and "state_tributacion" in env[modelo]._fields:
            env.cr.execute("UPDATE %s SET state_tributacion = 'na' WHERE state_tributacion = 'pendiente'" % env[modelo]._table)
    env.clear()

    # commit y rollback sobre un savepoint: cada prueba sigue siendo una sola transacción
    cr = env.cr
    cr.execute("SAVEPOINT prueba")
    parchar(prueba, cr, "commit", lambda: cr.execute("RELEASE SAVEPOINT prueba; SAVEPOINT prueba"))
    parchar(prueba, cr, "rollback", lambda: cr.execute("ROLLBACK TO SAVEPOINT prueba"))
    return hacienda


def identificacion(env, codigo):
    return env["identification.type"].search([("code", "=", codigo)], limit=1).id


def preparar_emisor(company, llave, cedula="3-101-999999"):
    """Lo que el XML pide de la compañía. Los datos son inventados."""
    env = company.env
    distrito, cabys = env["res.country.district"].search([("county_id.state_id", "!=", False)], limit=1), env["cabys.producto"]
    company.write({
        "vat": cedula, "identification_id": identificacion(env, "02"), "email": "prueba@example.com", "street": "100 metros al norte de la iglesia",
        "state_id": distrito.county_id.state_id.id, "county_id": distrito.county_id.id, "district_id": distrito.id,
        "eicr_environment": "api-stag", "eicr_version_id": env["electronic_invoice.version"].search([("name", "=", "v4.4")]).id,
        "eicr_activity_ids": [(6, 0, env["economic_activity"].search([], limit=1).ids)], "eicr_signature": llave, "eicr_pin": PIN,
        "cabys_product_id": (cabys.search([], limit=1) or cabys.create({"codigo": "2391100000000", "name": "Producto de prueba"})).id})


def crear_cuenta(env, codigo, tipo, **valores):
    return env["account.account"].create(dict(code=codigo, name=codigo, user_type_id=env.ref("account.data_account_type_" + tipo).id, **valores))


def crear_diario(env, codigo, tipo, **valores):
    """Un diario con la numeración de 10 dígitos que pide Hacienda."""
    diario = env["account.journal"].create(dict(name=codigo, code=codigo, type=tipo, **valores))
    diario.sequence_id.write({"prefix": False, "padding": 10, "use_date_range": False})
    return diario


def crear_impuesto_de_servicio(company, tipo="sale"):
    return company.env["account.tax"].create({
        "name": "10%% de servicio (%s)" % tipo, "tax_code": "service", "amount": 10.0, "type_tax_use": tipo, "company_id": company.id})


def xml_de_proveedor(clave, con_receptor=True):
    """La factura que manda un proveedor, con lo justo para aceptarla."""
    persona = "<%s><Identificacion><Tipo>02</Tipo><Numero>%s</Numero></Identificacion></%s>"
    return base64.b64encode((
        '<FacturaElectronica xmlns="https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/facturaElectronica">'
        "<Clave>%050d</Clave><FechaEmision>2026-01-02T10:00:00-06:00</FechaEmision>%s%s"
        "<ResumenFactura><TotalComprobante>1000</TotalComprobante></ResumenFactura></FacturaElectronica>" % (
            clave, persona % ("Emisor", "3101888888", "Emisor"), persona % ("Receptor", "3101999999", "Receptor") if con_receptor else "")
    ).encode())


def raiz(xml_base64):
    """Qué documento es: FacturaElectronica, TiqueteElectronico, ..."""
    return etree.QName(etree.fromstring(base64.b64decode(xml_base64))).localname


def sin_firma(xml_base64):
    """El mismo comprobante sin la firma, como los guardaban las versiones anteriores."""
    documento = etree.fromstring(base64.b64decode(xml_base64))
    bloque = documento.find(".//%sSignature" % DS)
    bloque.getparent().remove(bloque)
    return base64.b64encode(etree.tostring(documento))
