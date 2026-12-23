# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.tools import (
    DEFAULT_SERVER_DATE_FORMAT as DATE_FORMAT,
    DEFAULT_SERVER_DATETIME_FORMAT as DATETIME_FORMAT,
)
from odoo.exceptions import UserError, except_orm
import requests
import json
from datetime import datetime, timedelta
from lxml import etree
import logging
import re
import random
import os
import subprocess
import tempfile
import uuid
import base64
import psycopg2
import pytz, ast
import sys

EICR_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S-06:00"

_logger = logging.getLogger(__name__)


class ElectronicInvoiceCostaRicaTools(models.AbstractModel):
    _name = "eicr.tools"

    @api.model
    def module_installed(self, name):
        module = self.env["ir.module.module"].search([("name", "=", name)], limit=1)
        return True if module and module.state == "installed" else False

    @api.model
    def datetime_str(self, datetime_obj=None):
        if datetime_obj is None:
            now_utc = datetime.now(pytz.timezone("UTC"))
            datetime_obj = now_utc.astimezone(pytz.timezone("America/Costa_Rica"))
        return datetime_obj.strftime(EICR_DATE_FORMAT)

    @api.model
    def datetime_obj(self, datetime_str=None):
        if datetime_str is None:
            datetime_str = self.datetime_str()
        return datetime.strptime(datetime_str, EICR_DATE_FORMAT)

    @api.model
    def _get_clave_de_xml(self, xml):
        try:
            xml = base64.b64decode(xml)
            Documento = etree.tostring(etree.fromstring(xml)).decode()
            Documento = etree.fromstring(re.sub(' xmlns="[^"]+"', "", Documento, count=1))
            Clave = Documento.find("Clave")
            return Clave.text
        except Exception as e:
            print("Error con % %" % (xml, e))
            return False

    def get_sequence(self, object):
        if object._name == "account.invoice":
            return object.journal_id.sequence_id
        elif object._name == "pos.order":
            return object.config_id.sequence_id
        elif object._name == "hr.expense":
            diario = self.env["account.journal"].search(
                [("company_id", "=", object.company_id.id), ("type", "=", "purchase")]
            )
            if len(diario) > 1:
                diario = diario.sorted(key=lambda i: i.id)[0]
            return diario.sequence_id
        else:
            return False

    def _get_consecutivo(self, object):
        # tipo de documento
        if object._name == "account.invoice":
            receptor_valido = self._validar_receptor(object.partner_id)
            numeracion = object.number
            diario = object.journal_id
            tipo = "05"
            if object.type == "out_invoice":
                tipo = "01"  # Factura Electrónica
                if (
                    object.company_id.eicr_version_id.name in ("v4.3", "v4.4")
                    and not receptor_valido
                ):
                    tipo = "04"  # Tiquete Electrónico
            elif object.type == "out_refund" and object.amount_total_signed > 0:
                tipo = "02"  # Nota Débito
            elif object.type == "out_refund" and object.amount_total_signed <= 0:
                tipo = "03"  # Nota Crédito
            elif object.type in ("in_invoice", "in_refund"):
                if object.state_invoice_partner == "1":
                    tipo = "05"  # Aceptado
                elif object.state_invoice_partner == "2":
                    tipo = "06"  # Aceptado Parcialmente
                elif object.state_invoice_partner == "3":
                    tipo = "07"  # Rechazado
        elif object._name == "pos.order":
            numeracion = object.name
            diario = object.sale_journal
            tipo = "01" if object.partner_id and self._validar_receptor(object.partner_id) else "04"
        elif object._name == "hr.expense":
            diario = self.env["account.journal"].search(
                [("company_id", "=", object.company_id.id), ("type", "=", "purchase")]
            )
            if len(diario) > 1:
                diario = diario.sorted(key=lambda i: i.id)[0]
            numeracion = object.number
            if not numeracion:
                # se revisa antes de pedirlo: el cron lo intenta muchas veces, y un número pedido ya no vuelve
                if len(re.sub("[^0-9]", "", diario.sequence_id.get_next_char(0))) != 10:
                    return False
                numeracion = diario.sequence_id.next_by_id()
            if object.state_invoice_partner == "2":
                tipo = "06"  # Aceptado Parcialmente
            elif object.state_invoice_partner == "3":
                tipo = "07"  # Rechazado
            else:
                tipo = "05"  # Aceptado
        else:
            return False

        # numeracion
        numeracion = re.sub("[^0-9]", "", numeracion)

        if len(numeracion) == 20:
            return numeracion
        elif len(numeracion) != 10:
            _logger.info(
                "La numeración debe de tener 10 dígitos, revisar la secuencia de numeración."
            )
            return False

        # sucursal
        sucursal = re.sub("[^0-9]", "", str(diario.sucursal)).zfill(3)

        # terminal
        terminal = re.sub("[^0-9]", "", str(diario.terminal)).zfill(5)
        if object._name == "pos.order":
            terminal = "0000%s" % object.config_id.sequence_id.code

        # consecutivo
        consecutivo = sucursal + terminal + tipo + numeracion

        if len(consecutivo) != 20:
            _logger.info("Algo anda mal con el consecutivo :( %s" % consecutivo)
            return False

        _logger.info("se genera el consecutivo %s para %s" % (consecutivo, object))

        return consecutivo

    def _get_clave(self, object):
        if (
            object._name == "account.invoice" and object.type in ("in_invoice", "in_refund")
        ) or object._name == "hr.expense":
            return self._get_clave_de_xml(object.xml_supplier_approval)

        if object._name == "account.invoice" and object.type in ("out_invoice", "out_refund"):
            consecutivo = object.number

        if object._name == "pos.order":
            consecutivo = object.name

        # f) consecutivo
        if len(consecutivo) != 20 or not consecutivo.isdigit():
            consecutivo = self._get_consecutivo(object)

        # a) código de pais
        codigo_de_pais = "506"

        # fecha
        fecha = datetime.strptime(object.fecha, "%Y-%m-%d %H:%M:%S")

        # b) día
        dia = fecha.strftime("%d")
        # c) mes
        mes = fecha.strftime("%m")
        # d) año
        anio = fecha.strftime("%y")

        # identificación
        identificacion = re.sub("[^0-9]", "", object.company_id.vat or "")

        if not object.company_id.identification_id:
            raise UserError(
                "Seleccione el tipo de identificación del emisor en el perfil de la compañía"
            )
        if object.company_id.identification_id.code == "01" and len(identificacion) != 9:
            raise UserError("La Cédula Física del emisor debe de tener 9 dígitos")
        elif object.company_id.identification_id.code == "02" and len(identificacion) != 10:
            raise UserError("La Cédula Jurídica del emisor debe de tener 10 dígitos")
        elif object.company_id.identification_id.code == "03" and not (
            len(identificacion) == 11 or len(identificacion) == 12
        ):
            raise UserError("La identificación DIMEX del emisor debe de tener 11 o 12 dígitos")
        elif object.company_id.identification_id.code == "04" and len(identificacion) != 10:
            raise UserError("La identificación NITE del emisor debe de tener 10 dígitos")

        identificacion = identificacion.zfill(12)

        # g) situación
        situacion = "1"

        # h) código de seguridad
        codigo_de_seguridad = str(random.randint(1, 99999999)).zfill(8)

        # clave
        clave = (
            codigo_de_pais
            + dia
            + mes
            + anio
            + identificacion
            + consecutivo
            + situacion
            + codigo_de_seguridad
        )

        if len(clave) != 50:
            _logger.info("Algo anda mal con la clave :( %s" % clave)
            return False

        _logger.info("se genera la clave %s para %s" % (clave, object))
        return clave

    def _validar_receptor(self, partner_id):
        if partner_id in (None, False):
            return False
        if not partner_id.vat:
            return False
        identificacion = re.sub("[^0-9]", "", partner_id.vat)
        if not partner_id.identification_id:
            partner_id.action_update_info()
        if not partner_id.identification_id:
            return False

        if partner_id.identification_id.code == "01" and len(identificacion) != 9:
            return False
        elif partner_id.identification_id.code == "02" and len(identificacion) != 10:
            return False
        elif partner_id.identification_id.code == "03" and not (
            len(identificacion) == 11 or len(identificacion) == 12
        ):
            return False
        elif partner_id.identification_id.code == "04" and len(identificacion) != 10:
            return False
        elif partner_id.identification_id.code == "05":
            return False

        return True

    def _receptor_segun_numero(self, partner_id, numero):
        """¿Lleva receptor el documento? Lo decide su número: 01 es factura y 04 es tiquete.

        Si se firma después de la venta, o se regenera el XML, los datos del cliente pueden haber cambiado. Cuando el
        XML no es del tipo que dice el número, Hacienda lo rechaza (código -78)."""
        valido = self._validar_receptor(partner_id)
        if numero[8:10] == "04":
            return False
        if numero[8:10] == "01" and not valido:
            raise UserError(
                "El número es de factura electrónica y el cliente %s no tiene una identificación válida. "
                "Corríjala en el contacto." % (partner_id.name or "")
            )
        return valido

    @api.model
    def validar_xml_proveedor(self, xml):
        _logger.info("validando xml de proveedor")

        xml = base64.b64decode(xml)
        xml = etree.tostring(etree.fromstring(xml)).decode()
        xml = re.sub(' xmlns="[^"]+"', "", xml)
        xml = etree.fromstring(xml)
        document = xml.tag

        if (
            xml.find("Clave") is None
            or xml.find("FechaEmision") is None
            or xml.find("Emisor") is None
            or xml.find("Emisor").find("Identificacion") is None
            or xml.find("Emisor").find("Identificacion").find("Tipo") is None
            or xml.find("Emisor").find("Identificacion").find("Numero") is None
            or xml.find("Receptor") is None
            or xml.find("Receptor").find("Identificacion") is None
            or xml.find("Receptor").find("Identificacion").find("Tipo") is None
            or xml.find("Receptor").find("Identificacion").find("Numero") is None
            or xml.find("ResumenFactura") is None
            or xml.find("ResumenFactura").find("TotalComprobante") is None
        ):
            _logger.info("xml de proveedor inválido")
            return False

        return True

    @api.model
    def eicr_habilitado(self, company_id):
        return False if company_id.eicr_environment == "disabled" else True

    @api.model
    def _es_mensaje_aceptacion(self, object):
        if (
            object._name == "account.invoice"
            and object.type in ("in_invoice", "in_refund")
            or object._name == "hr.expense"
        ):
            return True
        else:
            return False

    @api.model
    def _enviar_email(self, object):
        if object.state_tributacion != "aceptado":
            _logger.info(
                "documento %s estado %s, no vamos a enviar el email"
                % (object, object.state_tributacion)
            )
            return False

        if not object.partner_id:
            _logger.info("documento %s sin cliente, no vamos a enviar el email" % object)
            return False

        if not object.partner_id.email:
            _logger.info("Cliente %s sin email, no vamos a enviar el email" % object.partner_id)
            return False

        if (
            object._name == "account.invoice" and object.type != "out_invoice"
        ) or object._name == "hr.expense":
            return False

        if object._name == "account.invoice":
            email_template = self.env.ref("account.email_template_edi_invoice", False)
        if object._name == "pos.order":
            email_template = self.env.ref(
                "cr_pos_electronic_invoice.email_template_pos_invoice", False
            )

        comprobante = self.env["ir.attachment"].search(
            [
                ("res_model", "=", object._name),
                ("res_id", "=", object.id),
                ("res_field", "=", "xml_comprobante"),
            ],
            limit=1,
        )
        comprobante.name = object.fname_xml_comprobante
        comprobante.datas_fname = object.fname_xml_comprobante

        attachments = comprobante

        if object.xml_respuesta_tributacion:
            respuesta = self.env["ir.attachment"].search(
                [
                    ("res_model", "=", object._name),
                    ("res_id", "=", object.id),
                    ("res_field", "=", "xml_respuesta_tributacion"),
                ],
                limit=1,
            )
            respuesta.name = object.fname_xml_respuesta_tributacion
            respuesta.datas_fname = object.fname_xml_respuesta_tributacion

            attachments = attachments | respuesta

        email_template.attachment_ids = [(6, 0, attachments.mapped("id"))]

        email_to = object.partner_id.email_facturas or object.partner_id.email
        _logger.info("emailing to %s" % email_to)

        email_template.with_context(type="binary", default_type="binary").send_mail(
            object.id, raise_exception=False, force_send=True, email_values={"email_to": email_to}
        )  # default_type='binary'

        email_template.attachment_ids = [(5)]

        if object._name == "account.invoice":
            object.sent = True

    @api.model
    def enviar_aceptacion(self, object):
        if not self._es_mensaje_aceptacion(object):
            _logger.info("%s no es documento aceptable por hacienda" % object)
            object.state_tributacion = "na"
            return False

        if not object.xml_supplier_approval:
            _logger.info("%s sin xml de proveedor" % object)
            object.state_tributacion = "na"
            return False

        if not object.xml_comprobante:
            object.xml_comprobante = self.get_xml(object)
            if object.xml_comprobante:
                object.fname_xml_comprobante = (
                    "MensajeReceptor_" + object.number_electronic + ".xml"
                )
                object.state_tributacion = "pendiente"
                object.respuesta_tributacion = False
            else:
                object.state_tributacion = "na"

    @api.model
    def get_xml(self, object):
        object.ensure_one()
        if object._name == "account.invoice":
            if object.type in ("out_invoice", "out_refund"):
                if object.company_id.eicr_version_id.name == "v4.3":
                    Documento = self._get_xml_FE_NC_ND_43(object)
                elif object.company_id.eicr_version_id.name == "v4.4":
                    Documento = self._get_xml_FE_NC_ND_44(object)
            elif object.type in ("in_invoice", "in_refund"):
                Documento = self._get_xml_MR_account_invoice(object)
        elif object._name == "pos.order":
            if object.company_id.eicr_version_id.name == "v4.3":
                Documento = self._get_xml_order_43(object)
            elif object.company_id.eicr_version_id.name == "v4.4":
                Documento = self._get_xml_order_44(object)
            else:
                # Default to v4.3 for backwards compatibility
                Documento = self._get_xml_order_43(object)
        elif object._name == "hr.expense":
            Documento = self._get_xml_MR_hr_expense(object)

        if Documento is None or Documento is False:
            return False

        _logger.info("Documento %s" % Documento)
        xml = etree.tostring(Documento, encoding="UTF-8", xml_declaration=True, pretty_print=True)
        xml_base64_encoded = base64.b64encode(xml).decode("utf-8")
        xml_base64_encoded_firmado = self._firmar_xml(xml_base64_encoded, object.company_id)

        return xml_base64_encoded_firmado

    def _get_xml_MR(self, object, consecutivo):
        xml = base64.b64decode(object.xml_supplier_approval)
        _logger.info("xml %s" % xml)

        factura = etree.tostring(etree.fromstring(xml)).decode()

        if not self.validar_xml_proveedor(object.xml_supplier_approval):
            return False

        factura = etree.fromstring(re.sub(' xmlns="[^"]+"', "", factura, count=1))

        Emisor = factura.find("Emisor")
        Receptor = factura.find("Receptor")
        TotalImpuesto = factura.find("ResumenFactura").find("TotalImpuesto")
        TotalComprobante = factura.find("ResumenFactura").find("TotalComprobante")

        emisor = object.company_id

        # MensajeReceptor 4.3

        documento = "MensajeReceptor"  # MensajeReceptor

        if object.company_id.eicr_version_id.name == "v4.3":
            xmlns = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/mensajeReceptor"
            schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/mensajeReceptor  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2016/v4.3/MensajeReceptor_V4.3.xsd"
        elif object.company_id.eicr_version_id.name == "v4.4":
            xmlns = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/mensajeReceptor"
            schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/mensajeReceptor  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2024/v4.4/MensajeReceptor_V4.4.xsd"
        else:
            raise UserError("La versión de facturación electrónica no es válida.")

        xsi = "http://www.w3.org/2001/XMLSchema-instance"
        xsd = "http://www.w3.org/2001/XMLSchema"
        ds = "http://www.w3.org/2000/09/xmldsig#"

        nsmap = {None: xmlns, "xsd": xsd, "xsi": xsi, "ds": ds}
        attrib = {"{" + xsi + "}schemaLocation": schemaLocation}

        Documento = etree.Element(documento, attrib=attrib, nsmap=nsmap)

        # Clave
        Clave = etree.Element("Clave")
        Clave.text = factura.find("Clave").text
        object.number_electronic = Clave.text
        Documento.append(Clave)

        # NumeroCedulaEmisor
        NumeroCedulaEmisor = etree.Element("NumeroCedulaEmisor")
        NumeroCedulaEmisor.text = factura.find("Emisor").find("Identificacion").find("Numero").text
        Documento.append(NumeroCedulaEmisor)

        now_utc = datetime.now(pytz.timezone("UTC"))
        now_cr = now_utc.astimezone(pytz.timezone("America/Costa_Rica"))
        date_cr = now_cr.strftime("%Y-%m-%dT%H:%M:%S-06:00")

        object.date_issuance = date_cr

        # FechaEmisionDoc
        FechaEmisionDoc = etree.Element("FechaEmisionDoc")
        FechaEmisionDoc.text = date_cr  # date_cr
        Documento.append(FechaEmisionDoc)

        # Mensaje
        Mensaje = etree.Element("Mensaje")
        Mensaje.text = object.state_invoice_partner or "01"  # state_invoice_partner
        Documento.append(Mensaje)

        # DetalleMensaje
        DetalleMensaje = etree.Element("DetalleMensaje")
        DetalleMensaje.text = "Mensaje de " + emisor.name  # emisor.name
        Documento.append(DetalleMensaje)

        if TotalImpuesto is not None:
            # MontoTotalImpuesto
            MontoTotalImpuesto = etree.Element("MontoTotalImpuesto")
            MontoTotalImpuesto.text = TotalImpuesto.text  # TotalImpuesto.text
            Documento.append(MontoTotalImpuesto)

            if Mensaje.text != "3":
                # CodigoActividad
                CodigoActividad = etree.Element("CodigoActividad")
                CodigoActividad.text = object.company_id.eicr_activity_ids[0].code
                Documento.append(CodigoActividad)

                # CondicionImpuesto
                if not object.credito_iva_condicion:
                    object.credito_iva_condicion = self.env.ref(
                        "cr_electronic_invoice.CreditConditions_1"
                    )
                CondicionImpuesto = etree.Element("CondicionImpuesto")
                CondicionImpuesto.text = object.credito_iva_condicion.sequence
                Documento.append(CondicionImpuesto)

                # MontoTotalImpuestoAcreditar
                if not object.credito_iva:
                    object.credito_iva = 100.0
                MontoTotalImpuestoAcreditar = etree.Element("MontoTotalImpuestoAcreditar")
                montoTotalImpuestoAcreditar = float(TotalImpuesto.text) * object.credito_iva / 100.0
                MontoTotalImpuestoAcreditar.text = str(round(montoTotalImpuestoAcreditar, 2))
                Documento.append(MontoTotalImpuestoAcreditar)

        # TotalFactura
        TotalFactura = etree.Element("TotalFactura")
        TotalFactura.text = TotalComprobante.text  # TotalComprobante.text
        Documento.append(TotalFactura)

        identificacion = re.sub("[^0-9]", "", emisor.vat or "")

        if not emisor.identification_id:
            raise UserError(
                "Seleccione el tipo de identificación del emisor en el perfil de la compañía"
            )
        elif emisor.identification_id.code == "01" and len(identificacion) != 9:
            raise UserError("La Cédula Física del emisor debe de tener 9 dígitos")
        elif emisor.identification_id.code == "02" and len(identificacion) != 10:
            raise UserError("La Cédula Jurídica del emisor debe de tener 10 dígitos")
        elif emisor.identification_id.code == "03" and (
            len(identificacion) != 11 or len(identificacion) != 12
        ):
            raise UserError("La identificación DIMEX del emisor debe de tener 11 o 12 dígitos")
        elif emisor.identification_id.code == "04" and len(identificacion) != 10:
            raise UserError("La identificación NITE del emisor debe de tener 10 dígitos")

        # NumeroCedulaReceptor
        NumeroCedulaReceptor = etree.Element("NumeroCedulaReceptor")
        NumeroCedulaReceptor.text = identificacion
        Documento.append(NumeroCedulaReceptor)

        # NumeroConsecutivoReceptor
        NumeroConsecutivoReceptor = etree.Element("NumeroConsecutivoReceptor")
        NumeroConsecutivoReceptor.text = consecutivo
        Documento.append(NumeroConsecutivoReceptor)

        return Documento

    def _get_xml_MR_account_invoice(self, invoice):
        if not invoice.number:
            _logger.error("Factura sin consecutivo %s", invoice)
            return False

        if not invoice.number.isdigit():
            _logger.error("Error de numeración %s", invoice.number)
            return False

        if len(invoice.number) != 20:
            consecutivo = self._get_consecutivo(invoice)
            if not consecutivo:
                _logger.error("Error de consecutivo %s" % invoice.number)
                return False

            invoice.number = consecutivo
        return self._get_xml_MR(invoice, invoice.number)

    def _get_xml_MR_hr_expense(self, expense):
        consecutivo = self._get_consecutivo(expense)
        if not consecutivo:
            raise UserError("La numeración del diario de compras debe tener 10 dígitos.")
        expense.number = consecutivo
        return self._get_xml_MR(expense, expense.number)

    @api.model
    def _get_xml_order_43(self, order):
        if not order.name:
            _logger.error("Tiquete sin consecutivo %s" % order)
            return False

        if len(order.name) != 20:
            consecutivo = self._get_consecutivo(order)
            if not consecutivo:
                _logger.error("Error de consecutivo %s" % order.name)
                return False

            order.name = consecutivo

        if not order.number_electronic:
            clave = self._get_clave(order)
            if not clave:
                _logger.error("Error de clave %s" % order)
                return False

            order.number_electronic = clave

        if len(order.number_electronic) != 50:
            _logger.error("Error de clave %s" % order.number_electronic)
            return False

        emisor = order.company_id
        receptor = order.partner_id

        receptor_valido = self._receptor_segun_numero(receptor, order.name)

        # FacturacionElectronica 4.3
        decimales = 2

        if receptor_valido:
            documento = "FacturaElectronica"  # Factura Electrónica
            xmlns = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/facturaElectronica"
            schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/facturaElectronica  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2016/v4.3/FacturaElectronica_V4.3.xsd"
        else:
            documento = "TiqueteElectronico"  # Tiquete Electrónico
            xmlns = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/tiqueteElectronico"
            schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/tiqueteElectronico  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2016/v4.3/TiqueteElectronico_V4.3.xsd"

        xsi = "http://www.w3.org/2001/XMLSchema-instance"
        xsd = "http://www.w3.org/2001/XMLSchema"
        ds = "http://www.w3.org/2000/09/xmldsig#"

        nsmap = {None: xmlns, "xsd": xsd, "xsi": xsi, "ds": ds}
        attrib = {"{" + xsi + "}schemaLocation": schemaLocation}

        Documento = etree.Element(documento, attrib=attrib, nsmap=nsmap)

        # Clave
        Clave = etree.Element("Clave")
        Clave.text = order.number_electronic
        Documento.append(Clave)

        # CodigoActividad
        CodigoActividad = etree.Element("CodigoActividad")
        CodigoActividad.text = order.company_id.eicr_activity_ids[0].code
        Documento.append(CodigoActividad)

        # NumeroConsecutivo
        NumeroConsecutivo = etree.Element("NumeroConsecutivo")
        NumeroConsecutivo.text = order.name  # order.name
        Documento.append(NumeroConsecutivo)

        # FechaEmision
        FechaEmision = etree.Element("FechaEmision")
        FechaEmision.text = datetime.strptime(order.fecha, "%Y-%m-%d %H:%M:%S").strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        Documento.append(FechaEmision)

        # Emisor
        Emisor = etree.Element("Emisor")

        Nombre = etree.Element("Nombre")
        Nombre.text = emisor.name
        Emisor.append(Nombre)

        identificacion = re.sub("[^0-9]", "", emisor.vat or "")

        if not emisor.identification_id:
            raise UserError(
                "Seleccione el tipo de identificación del emisor en el perfil de la compañía"
            )
        elif emisor.identification_id.code == "01" and len(identificacion) != 9:
            raise UserError("La Cédula Física del emisor debe de tener 9 dígitos")
        elif emisor.identification_id.code == "02" and len(identificacion) != 10:
            raise UserError("La Cédula Jurídica del emisor debe de tener 10 dígitos")
        elif emisor.identification_id.code == "03" and not (
            len(identificacion) == 11 or len(identificacion) == 12
        ):
            raise UserError("La identificación DIMEX del emisor debe de tener 11 o 12 dígitos")
        elif emisor.identification_id.code == "04" and len(identificacion) != 10:
            raise UserError("La identificación NITE del emisor debe de tener 10 dígitos")

        Identificacion = etree.Element("Identificacion")

        Tipo = etree.Element("Tipo")
        Tipo.text = emisor.identification_id.code
        Identificacion.append(Tipo)

        Numero = etree.Element("Numero")
        Numero.text = identificacion
        Identificacion.append(Numero)

        Emisor.append(Identificacion)

        if emisor.commercial_name:
            NombreComercial = etree.Element("NombreComercial")
            NombreComercial.text = emisor.commercial_name
            Emisor.append(NombreComercial)

        if not emisor.state_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado la Provincia"
            )
        if not emisor.county_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado el Cantón"
            )
        if not emisor.district_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado el Distrito"
            )
        if not emisor.street:
            raise UserError(
                "La dirección del emisor está incompleta, no se han digitado las señas de la dirección"
            )

        Ubicacion = etree.Element("Ubicacion")

        Provincia = etree.Element("Provincia")
        Provincia.text = emisor.partner_id.state_id.code  # state_id.code
        Ubicacion.append(Provincia)

        Canton = etree.Element("Canton")
        Canton.text = emisor.county_id.code  # county_id.code
        Ubicacion.append(Canton)

        Distrito = etree.Element("Distrito")
        Distrito.text = emisor.district_id.code  # district_id.code
        Ubicacion.append(Distrito)

        if emisor.partner_id.neighborhood_id and emisor.partner_id.neighborhood_id.code:
            Barrio = etree.Element("Barrio")
            Barrio.text = emisor.neighborhood_id.code  # neighborhood_id.code
            Ubicacion.append(Barrio)

        OtrasSenas = etree.Element("OtrasSenas")
        OtrasSenas.text = emisor.street or "Sin otras señas"  # emisor.street
        Ubicacion.append(OtrasSenas)

        Emisor.append(Ubicacion)

        telefono = emisor.partner_id.phone or emisor.partner_id.mobile
        if telefono:
            telefono = re.sub("[^0-9]", "", telefono)
            if telefono and len(telefono) >= 8 and len(telefono) <= 20:
                Telefono = etree.Element("Telefono")

                CodigoPais = etree.Element("CodigoPais")
                CodigoPais.text = "506"  # '506'
                Telefono.append(CodigoPais)

                NumTelefono = etree.Element("NumTelefono")
                NumTelefono.text = telefono[:8]  # telefono

                Telefono.append(NumTelefono)

                Emisor.append(Telefono)

        if not emisor.email or not re.match(
            "^[(a-z0-9\_\-\.)]+@[(a-z0-9\_\-\.)]+\.[(a-z)]{2,15}$", emisor.email.lower()
        ):
            raise UserError("El correo electrónico del emisor es inválido.")

        CorreoElectronico = etree.Element("CorreoElectronico")
        CorreoElectronico.text = emisor.email.lower()  # emisor.email
        Emisor.append(CorreoElectronico)

        Documento.append(Emisor)

        # Receptor
        if receptor_valido:
            Receptor = etree.Element("Receptor")

            Nombre = etree.Element("Nombre")
            Nombre.text = receptor.name
            Receptor.append(Nombre)

            identificacion = re.sub("[^0-9]", "", receptor.vat)

            Identificacion = etree.Element("Identificacion")

            Tipo = etree.Element("Tipo")
            Tipo.text = receptor.identification_id.code
            Identificacion.append(Tipo)

            Numero = etree.Element("Numero")
            Numero.text = identificacion
            Identificacion.append(Numero)

            Receptor.append(Identificacion)

            if (
                receptor.state_id
                and receptor.county_id
                and receptor.district_id
                and receptor.street
            ):
                Ubicacion = etree.Element("Ubicacion")

                Provincia = etree.Element("Provincia")
                Provincia.text = receptor.state_id.code
                Ubicacion.append(Provincia)

                Canton = etree.Element("Canton")
                Canton.text = receptor.county_id.code
                Ubicacion.append(Canton)

                Distrito = etree.Element("Distrito")
                Distrito.text = receptor.district_id.code
                Ubicacion.append(Distrito)

                if receptor.neighborhood_id:
                    Barrio = etree.Element("Barrio")
                    Barrio.text = receptor.neighborhood_id.code
                    Ubicacion.append(Barrio)

                OtrasSenas = etree.Element("OtrasSenas")
                OtrasSenas.text = receptor.street
                Ubicacion.append(OtrasSenas)

                Receptor.append(Ubicacion)

            telefono = receptor.phone or receptor.mobile
            if telefono:
                telefono = re.sub("[^0-9]", "", telefono)
                if telefono and len(telefono) >= 8 and len(telefono) <= 20:
                    Telefono = etree.Element("Telefono")

                    CodigoPais = etree.Element("CodigoPais")
                    CodigoPais.text = "506"
                    Telefono.append(CodigoPais)

                    NumTelefono = etree.Element("NumTelefono")
                    NumTelefono.text = telefono[:8]
                    Telefono.append(NumTelefono)

                    Receptor.append(Telefono)

            if receptor.email and re.match(
                "^[(a-z0-9\_\-\.)]+@[(a-z0-9\_\-\.)]+\.[(a-z)]{2,15}$", receptor.email.lower()
            ):
                CorreoElectronico = etree.Element("CorreoElectronico")
                CorreoElectronico.text = receptor.email
                Receptor.append(CorreoElectronico)

            Documento.append(Receptor)

        # Condicion Venta
        CondicionVenta = etree.Element("CondicionVenta")
        CondicionVenta.text = "01"
        Documento.append(CondicionVenta)

        # MedioPago
        MedioPago = etree.Element("MedioPago")
        MedioPago.text = "01"
        Documento.append(MedioPago)

        # DetalleServicio
        DetalleServicio = etree.Element("DetalleServicio")

        totalServiciosGravados = 0.0
        totalServiciosExentos = 0.0
        totalMercanciasGravadas = 0.0
        totalMercanciasExentas = 0.0

        totalDescuentosMercanciasExentas = 0.0
        totalDescuentosMercanciasGravadas = 0.0
        totalDescuentosServiciosExentos = 0.0
        totalDescuentosServiciosGravados = 0.0

        totalImpuesto = 0.0

        impuestoServicio = self.env["account.tax"].search([("tax_code", "=", "service")])
        servicio = (
            True
            if impuestoServicio in order.lines.mapped("tax_ids_after_fiscal_position")
            else False
        )
        totalImpuestoServicio = 0.0

        indice = 1
        for linea in order.lines:
            LineaDetalle = etree.Element("LineaDetalle")

            NumeroLinea = etree.Element("NumeroLinea")
            NumeroLinea.text = "%s" % indice  # indice + 1
            LineaDetalle.append(NumeroLinea)

            Codigo = etree.Element("Codigo")
            if linea.product_id and linea.product_id.cabys_code:
                Codigo.text = linea.product_id.cabys_code
            elif linea.product_id.categ_id and linea.product_id.categ_id.cabys_code:
                Codigo.text = linea.product_id.categ_id.cabys_code
            elif order.company_id.cabys_product_id:
                Codigo.text = order.company_id.cabys_product_id.codigo
            else:
                raise UserError(
                    "No se ha seleccionado un código Cabys para [%s]" % linea.name[:200]
                )
            LineaDetalle.append(Codigo)

            if linea.product_id.default_code:
                CodigoComercial = etree.Element("CodigoComercial")

                Tipo = etree.Element("Tipo")
                Tipo.text = "04"  # Código de uso interno
                CodigoComercial.append(Tipo)

                Codigo = etree.Element("Codigo")
                Codigo.text = linea.product_id.default_code
                CodigoComercial.append(Codigo)

                LineaDetalle.append(CodigoComercial)

            Cantidad = etree.Element("Cantidad")
            Cantidad.text = str(linea.qty)  # linea.qty
            LineaDetalle.append(Cantidad)

            UnidadMedida = etree.Element("UnidadMedida")
            UnidadMedida.text = (
                "Sp" if (linea.product_id and linea.product_id.type == "service") else "Unid"
            )

            LineaDetalle.append(UnidadMedida)

            Detalle = etree.Element("Detalle")
            Detalle.text = linea.product_id.product_tmpl_id.name  # product_tmpl_id.name
            LineaDetalle.append(Detalle)

            precioUnitario = linea.price_unit

            PrecioUnitario = etree.Element("PrecioUnitario")
            PrecioUnitario.text = str(round(precioUnitario, decimales))
            LineaDetalle.append(PrecioUnitario)

            MontoTotal = etree.Element("MontoTotal")
            montoTotal = precioUnitario * linea.qty
            MontoTotal.text = str(round(montoTotal, decimales))

            LineaDetalle.append(MontoTotal)

            if linea.discount:
                Descuento = etree.Element("Descuento")

                MontoDescuento = etree.Element("MontoDescuento")
                montoDescuento = montoTotal - linea.price_subtotal
                if linea.tax_ids_after_fiscal_position:
                    if linea.product_id and linea.product_id.type == "service":
                        totalDescuentosServiciosGravados += montoDescuento
                    else:
                        totalDescuentosMercanciasGravadas += montoDescuento
                else:
                    if linea.product_id and linea.product_id.type == "service":
                        totalDescuentosServiciosExentos += montoDescuento
                    else:
                        totalDescuentosMercanciasExentas += montoDescuento

                MontoDescuento.text = str(round(montoDescuento, decimales))
                Descuento.append(MontoDescuento)

                NaturalezaDescuento = etree.Element("NaturalezaDescuento")
                NaturalezaDescuento.text = "Descuento Comercial"
                Descuento.append(NaturalezaDescuento)

                LineaDetalle.append(Descuento)

            SubTotal = etree.Element("SubTotal")
            SubTotal.text = str(round(linea.price_subtotal, decimales))
            LineaDetalle.append(SubTotal)

            impuestos = linea.tax_ids_after_fiscal_position - impuestoServicio

            if impuestos:
                for impuesto in linea.tax_ids_after_fiscal_position:
                    if impuesto.tax_code != "service":
                        Impuesto = etree.Element("Impuesto")

                        Codigo = etree.Element("Codigo")
                        Codigo.text = impuesto.tax_code
                        Impuesto.append(Codigo)

                        if impuesto.tax_code == "01":
                            CodigoTarifa = etree.Element("CodigoTarifa")
                            CodigoTarifa.text = impuesto.iva_tax_code
                            Impuesto.append(CodigoTarifa)

                            Tarifa = etree.Element("Tarifa")
                            Tarifa.text = str(round(impuesto.amount, decimales))
                            Impuesto.append(Tarifa)

                        Monto = etree.Element("Monto")
                        monto = linea.price_subtotal * impuesto.amount / 100.0
                        totalImpuesto += monto
                        Monto.text = str(round(monto, decimales))
                        Impuesto.append(Monto)

                        LineaDetalle.append(Impuesto)

                        if linea.product_id and linea.product_id.type == "service":
                            totalServiciosGravados += linea.price_subtotal
                        else:
                            totalMercanciasGravadas += linea.price_subtotal

            else:
                if linea.product_id and linea.product_id.type == "service":
                    totalServiciosExentos += linea.price_subtotal
                else:
                    totalMercanciasExentas += linea.price_subtotal

            MontoTotalLinea = etree.Element("MontoTotalLinea")
            montoTotalLinea = linea.price_subtotal_incl
            if impuestoServicio in linea.tax_ids_after_fiscal_position:
                _logger.info("mndl %s" % montoTotalLinea)
                deduccion = (
                    montoTotalLinea
                    * 10.0
                    / (100.0 + sum(linea.tax_ids_after_fiscal_position.mapped("amount")))
                )
                _logger.info("mndl %s" % deduccion)
                montoTotalLinea -= deduccion
                _logger.info("mndl %s" % montoTotalLinea)
                totalImpuestoServicio += deduccion
            MontoTotalLinea.text = str(round(montoTotalLinea, decimales))
            LineaDetalle.append(MontoTotalLinea)

            DetalleServicio.append(LineaDetalle)
            indice += 1

        Documento.append(DetalleServicio)

        if servicio:
            # Otros Cargos
            OtrosCargos = etree.Element("OtrosCargos")

            TipoDocumento = etree.Element("TipoDocumento")
            TipoDocumento.text = "06"
            OtrosCargos.append(TipoDocumento)

            Detalle = etree.Element("Detalle")
            Detalle.text = "Cargo de Servicio (10%)"
            OtrosCargos.append(Detalle)

            Porcentaje = etree.Element("Porcentaje")
            Porcentaje.text = "10.0"
            OtrosCargos.append(Porcentaje)

            MontoCargo = etree.Element("MontoCargo")
            MontoCargo.text = str(round(totalImpuestoServicio, decimales))
            OtrosCargos.append(MontoCargo)

            Documento.append(OtrosCargos)

        # ResumenFactura
        ResumenFactura = etree.Element("ResumenFactura")

        if totalServiciosGravados:
            TotalServGravados = etree.Element("TotalServGravados")
            TotalServGravados.text = str(
                round(totalServiciosGravados + totalDescuentosServiciosGravados, decimales)
            )
            ResumenFactura.append(TotalServGravados)

        if totalServiciosExentos:
            TotalServExentos = etree.Element("TotalServExentos")
            TotalServExentos.text = str(
                round(totalServiciosExentos + totalDescuentosServiciosExentos, decimales)
            )
            ResumenFactura.append(TotalServExentos)

        if totalMercanciasGravadas:
            TotalMercanciasGravadas = etree.Element("TotalMercanciasGravadas")
            TotalMercanciasGravadas.text = str(
                round(totalMercanciasGravadas + totalDescuentosMercanciasGravadas, decimales)
            )
            ResumenFactura.append(TotalMercanciasGravadas)

        if totalMercanciasExentas:
            TotalMercanciasExentas = etree.Element("TotalMercanciasExentas")
            TotalMercanciasExentas.text = str(
                round(totalMercanciasExentas + totalDescuentosMercanciasExentas, decimales)
            )
            ResumenFactura.append(TotalMercanciasExentas)

        if totalServiciosGravados + totalMercanciasGravadas:
            TotalGravado = etree.Element("TotalGravado")
            TotalGravado.text = str(
                round(
                    totalServiciosGravados
                    + totalDescuentosServiciosGravados
                    + totalMercanciasGravadas
                    + totalDescuentosMercanciasGravadas,
                    decimales,
                )
            )
            ResumenFactura.append(TotalGravado)

        if totalServiciosExentos + totalMercanciasExentas:
            TotalExento = etree.Element("TotalExento")
            TotalExento.text = str(
                round(
                    totalServiciosExentos
                    + totalDescuentosServiciosExentos
                    + totalMercanciasExentas
                    + totalDescuentosMercanciasExentas,
                    decimales,
                )
            )
            ResumenFactura.append(TotalExento)

        TotalVenta = etree.Element("TotalVenta")
        _logger.info("total %s tax %s" % (order.amount_total, order.amount_tax))
        totalVenta = order.amount_total - order.amount_tax
        totalVenta += (
            totalDescuentosServiciosGravados
            + totalDescuentosMercanciasGravadas
            + totalDescuentosServiciosExentos
            + totalDescuentosMercanciasExentas
        )

        TotalVenta.text = str(round(totalVenta, decimales))
        ResumenFactura.append(TotalVenta)

        if (
            totalDescuentosServiciosGravados
            + totalDescuentosMercanciasGravadas
            + totalDescuentosServiciosExentos
            + totalDescuentosMercanciasExentas
        ):
            TotalDescuentos = etree.Element("TotalDescuentos")
            TotalDescuentos.text = str(
                round(
                    totalDescuentosServiciosGravados
                    + totalDescuentosMercanciasGravadas
                    + totalDescuentosServiciosExentos
                    + totalDescuentosMercanciasExentas,
                    decimales,
                )
            )
            ResumenFactura.append(TotalDescuentos)

        TotalVentaNeta = etree.Element("TotalVentaNeta")
        totalVentaNeta = order.amount_total - order.amount_tax

        TotalVentaNeta.text = str(round(totalVentaNeta, decimales))
        ResumenFactura.append(TotalVentaNeta)

        if order.amount_tax:
            TotalImpuesto = etree.Element("TotalImpuesto")
            TotalImpuesto.text = str(round(totalImpuesto, decimales))
            ResumenFactura.append(TotalImpuesto)

        if servicio:
            TotalOtrosCargos = etree.Element("TotalOtrosCargos")
            TotalOtrosCargos.text = str(round(totalImpuestoServicio, decimales))
            ResumenFactura.append(TotalOtrosCargos)

        TotalComprobante = etree.Element("TotalComprobante")
        TotalComprobante.text = str(round(order.amount_total, decimales))
        ResumenFactura.append(TotalComprobante)

        Documento.append(ResumenFactura)

        return Documento

    @api.model
    def _get_xml_order_44(self, order):
        """Generate XML for POS orders using v4.4 schema"""
        if not order.name:
            _logger.error("Tiquete sin consecutivo %s" % order)
            return False

        if len(order.name) != 20:
            consecutivo = self._get_consecutivo(order)
            if not consecutivo:
                _logger.error("Error de consecutivo %s" % order.name)
                return False

            order.name = consecutivo

        if not order.number_electronic:
            clave = self._get_clave(order)
            if not clave:
                _logger.error("Error de clave %s" % order)
                return False

            order.number_electronic = clave

        if len(order.number_electronic) != 50:
            _logger.error("Error de clave %s" % order.number_electronic)
            return False

        emisor = order.company_id
        receptor = order.partner_id

        receptor_valido = self._receptor_segun_numero(receptor, order.name)

        # FacturacionElectronica 4.4
        decimales = 2

        if receptor_valido:
            documento = "FacturaElectronica"  # Factura Electrónica
            xmlns = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/facturaElectronica"
            schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/facturaElectronica  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2024/v4.4/FacturaElectronica_V4.4.xsd"
        else:
            documento = "TiqueteElectronico"  # Tiquete Electrónico
            xmlns = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/tiqueteElectronico"
            schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/tiqueteElectronico  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2024/v4.4/TiqueteElectronico_V4.4.xsd"

        xsi = "http://www.w3.org/2001/XMLSchema-instance"
        xsd = "http://www.w3.org/2001/XMLSchema"
        ds = "http://www.w3.org/2000/09/xmldsig#"

        nsmap = {None: xmlns, "xsd": xsd, "xsi": xsi, "ds": ds}
        attrib = {"{" + xsi + "}schemaLocation": schemaLocation}

        Documento = etree.Element(documento, attrib=attrib, nsmap=nsmap)

        # Clave
        Clave = etree.Element("Clave")
        Clave.text = order.number_electronic
        Documento.append(Clave)

        # ProveedorSistemas (NEW in v4.4)
        ProveedorSistemas = etree.Element("ProveedorSistemas")
        ProveedorSistemas.text = re.sub("[^0-9]", "", emisor.vat or "")
        Documento.append(ProveedorSistemas)

        # CodigoActividadEmisor (renamed from CodigoActividad in v4.3)
        CodigoActividadEmisor = etree.Element("CodigoActividadEmisor")
        CodigoActividadEmisor.text = order.company_id.eicr_activity_ids[0].code
        Documento.append(CodigoActividadEmisor)

        # CodigoActividadReceptor (NEW in v4.4, only for FacturaElectronica)
        if receptor_valido and documento == "FacturaElectronica":
            # Always refresh receptor info from Hacienda API to get current activity codes
            try:
                self.actualizar_info(receptor)
            except Exception as e:
                _logger.warning(
                    "Could not update receptor info for %s: %s" % (receptor.name, str(e))
                )
            actividad_receptor = receptor._eicr_activity()
            if actividad_receptor:
                CodigoActividadReceptor = etree.Element("CodigoActividadReceptor")
                CodigoActividadReceptor.text = actividad_receptor.code
                Documento.append(CodigoActividadReceptor)

        # NumeroConsecutivo
        NumeroConsecutivo = etree.Element("NumeroConsecutivo")
        NumeroConsecutivo.text = order.name
        Documento.append(NumeroConsecutivo)

        # FechaEmision
        FechaEmision = etree.Element("FechaEmision")
        FechaEmision.text = datetime.strptime(order.fecha, "%Y-%m-%d %H:%M:%S").strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        Documento.append(FechaEmision)

        # Emisor
        Emisor = etree.Element("Emisor")

        Nombre = etree.Element("Nombre")
        Nombre.text = emisor.name
        Emisor.append(Nombre)

        identificacion = re.sub("[^0-9]", "", emisor.vat or "")

        if not emisor.identification_id:
            raise UserError(
                "Seleccione el tipo de identificación del emisor en el perfil de la compañía"
            )
        elif emisor.identification_id.code == "01" and len(identificacion) != 9:
            raise UserError("La Cédula Física del emisor debe de tener 9 dígitos")
        elif emisor.identification_id.code == "02" and len(identificacion) != 10:
            raise UserError("La Cédula Jurídica del emisor debe de tener 10 dígitos")
        elif emisor.identification_id.code == "03" and not (
            len(identificacion) == 11 or len(identificacion) == 12
        ):
            raise UserError("La identificación DIMEX del emisor debe de tener 11 o 12 dígitos")
        elif emisor.identification_id.code == "04" and len(identificacion) != 10:
            raise UserError("La identificación NITE del emisor debe de tener 10 dígitos")

        Identificacion = etree.Element("Identificacion")

        Tipo = etree.Element("Tipo")
        Tipo.text = emisor.identification_id.code
        Identificacion.append(Tipo)

        Numero = etree.Element("Numero")
        Numero.text = identificacion
        Identificacion.append(Numero)

        Emisor.append(Identificacion)

        if emisor.commercial_name:
            NombreComercial = etree.Element("NombreComercial")
            NombreComercial.text = emisor.commercial_name
            Emisor.append(NombreComercial)

        if not emisor.state_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado la Provincia"
            )
        if not emisor.county_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado el Cantón"
            )
        if not emisor.district_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado el Distrito"
            )
        if not emisor.street:
            raise UserError(
                "La dirección del emisor está incompleta, no se han digitado las señas de la dirección"
            )

        Ubicacion = etree.Element("Ubicacion")

        Provincia = etree.Element("Provincia")
        Provincia.text = emisor.partner_id.state_id.code
        Ubicacion.append(Provincia)

        Canton = etree.Element("Canton")
        Canton.text = emisor.county_id.code
        Ubicacion.append(Canton)

        Distrito = etree.Element("Distrito")
        Distrito.text = emisor.district_id.code
        Ubicacion.append(Distrito)

        # v4.4 change: Barrio uses name instead of code, min 5 chars
        if emisor.neighborhood_id and len(emisor.neighborhood_id.name) >= 5:
            Barrio = etree.Element("Barrio")
            Barrio.text = emisor.neighborhood_id.name
            Ubicacion.append(Barrio)

        OtrasSenas = etree.Element("OtrasSenas")
        OtrasSenas.text = emisor.street or "Sin otras señas"
        Ubicacion.append(OtrasSenas)

        Emisor.append(Ubicacion)

        telefono = emisor.partner_id.phone or emisor.partner_id.mobile
        if telefono:
            telefono = re.sub("[^0-9]", "", telefono)
            if telefono and len(telefono) >= 8 and len(telefono) <= 20:
                Telefono = etree.Element("Telefono")

                CodigoPais = etree.Element("CodigoPais")
                CodigoPais.text = "506"
                Telefono.append(CodigoPais)

                NumTelefono = etree.Element("NumTelefono")
                NumTelefono.text = telefono[:8]

                Telefono.append(NumTelefono)

                Emisor.append(Telefono)

        if not emisor.email or not re.match(
            "^[(a-z0-9\_\-\.)]+@[(a-z0-9\_\-\.)]+\.[(a-z)]{2,15}$", emisor.email.lower()
        ):
            raise UserError("El correo electrónico del emisor es inválido.")

        CorreoElectronico = etree.Element("CorreoElectronico")
        CorreoElectronico.text = emisor.email.lower()
        Emisor.append(CorreoElectronico)

        Documento.append(Emisor)

        # Receptor
        if receptor_valido:
            Receptor = etree.Element("Receptor")

            Nombre = etree.Element("Nombre")
            Nombre.text = receptor.name
            Receptor.append(Nombre)

            identificacion = re.sub("[^0-9]", "", receptor.vat)

            Identificacion = etree.Element("Identificacion")

            Tipo = etree.Element("Tipo")
            Tipo.text = receptor.identification_id.code
            Identificacion.append(Tipo)

            Numero = etree.Element("Numero")
            Numero.text = identificacion
            Identificacion.append(Numero)

            Receptor.append(Identificacion)

            if (
                receptor.state_id
                and receptor.county_id
                and receptor.district_id
                and receptor.street
            ):
                Ubicacion = etree.Element("Ubicacion")

                Provincia = etree.Element("Provincia")
                Provincia.text = receptor.state_id.code
                Ubicacion.append(Provincia)

                Canton = etree.Element("Canton")
                Canton.text = receptor.county_id.code
                Ubicacion.append(Canton)

                Distrito = etree.Element("Distrito")
                Distrito.text = receptor.district_id.code
                Ubicacion.append(Distrito)

                # v4.4 change: Barrio uses name instead of code, min 5 chars
                if receptor.neighborhood_id and len(receptor.neighborhood_id.name) >= 5:
                    Barrio = etree.Element("Barrio")
                    Barrio.text = receptor.neighborhood_id.name
                    Ubicacion.append(Barrio)

                OtrasSenas = etree.Element("OtrasSenas")
                OtrasSenas.text = receptor.street
                Ubicacion.append(OtrasSenas)

                Receptor.append(Ubicacion)

            telefono = receptor.phone or receptor.mobile
            if telefono:
                telefono = re.sub("[^0-9]", "", telefono)
                if telefono and len(telefono) >= 8 and len(telefono) <= 20:
                    Telefono = etree.Element("Telefono")

                    CodigoPais = etree.Element("CodigoPais")
                    CodigoPais.text = "506"
                    Telefono.append(CodigoPais)

                    NumTelefono = etree.Element("NumTelefono")
                    NumTelefono.text = telefono[:8]
                    Telefono.append(NumTelefono)

                    Receptor.append(Telefono)

            if receptor.email and re.match(
                "^[(a-z0-9\_\-\.)]+@[(a-z0-9\_\-\.)]+\.[(a-z)]{2,15}$", receptor.email.lower()
            ):
                CorreoElectronico = etree.Element("CorreoElectronico")
                CorreoElectronico.text = receptor.email
                Receptor.append(CorreoElectronico)

            Documento.append(Receptor)

        # Condicion Venta
        CondicionVenta = etree.Element("CondicionVenta")
        CondicionVenta.text = "01"  # POS orders are typically cash sales
        Documento.append(CondicionVenta)

        # DetalleServicio
        DetalleServicio = etree.Element("DetalleServicio")

        totalServiciosGravados = round(0.00, decimales)
        totalServiciosExentos = round(0.00, decimales)
        totalServExonerado = round(0.00, decimales)
        totalServNoSujeto = round(0.00, decimales)
        totalMercanciasGravadas = round(0.00, decimales)
        totalMercanciasExentas = round(0.00, decimales)
        totalMercExonerada = round(0.00, decimales)
        totalMercNoSujeta = round(0.00, decimales)

        totalDescuentosServiciosGravados = round(0.00, decimales)
        totalDescuentosServiciosExentos = round(0.00, decimales)
        totalDescuentosServiciosExonerados = round(0.00, decimales)
        totalDescuentosServiciosNoSujeto = round(0.00, decimales)
        totalDescuentosMercanciasGravadas = round(0.00, decimales)
        totalDescuentosMercanciasExentas = round(0.00, decimales)
        totalDescuentosMercanciasExoneradas = round(0.00, decimales)
        totalDescuentosMercanciasNoSujeta = round(0.00, decimales)

        totalImpuesto = round(0.00, decimales)
        totalExonerado = round(0.00, decimales)

        # El cargo de servicio de mesa se aplica al total de la factura
        servicio_de_mesa_tax = self.env["account.tax"].search(
            [("tax_code", "=", "service"), ("company_id", "=", order.company_id.id)]
        )
        # Check if any line has the table service tax
        es_servicio_de_mesa = False
        for linea in order.lines:
            if servicio_de_mesa_tax & linea.tax_ids_after_fiscal_position:
                es_servicio_de_mesa = True
                break
        totalImpuestoServicio = 0.0

        indice = 1
        for linea in order.lines:
            es_servicio = linea.product_id and linea.product_id.type == "service"
            es_mercancia = not es_servicio

            # Classify line: No Sujeto, Exento, Gravado, Exonerado
            # Using same logic as _get_xml_FE_NC_ND_44
            linea_iva = (
                linea.tax_ids_after_fiscal_position.filtered(
                    lambda tax_id: tax_id.tax_code == "01"
                    and tax_id.amount >= 0
                    and not tax_id.has_exoneration
                )
                - servicio_de_mesa_tax
            )
            linea_iva_exoneracion = (
                linea.tax_ids_after_fiscal_position.filtered(
                    lambda tax_id: tax_id.amount < 0 and tax_id.has_exoneration
                )
                - servicio_de_mesa_tax
            )

            if len(linea_iva) > 1:
                raise UserError(
                    "El producto %s solo debe tener una entrada de IVA asociada"
                    % linea.product_id.product_tmpl_id.name[:200]
                )
            if len(linea_iva_exoneracion) > 1:
                raise UserError(
                    "El producto %s solo debe tener una entrada de IVA exonerada asociada"
                    % linea.product_id.product_tmpl_id.name[:200]
                )

            # Determinar si tiene IVA configurado
            tiene_iva_configurado = len(linea_iva) > 0

            if not tiene_iva_configurado:
                # No Sujeto: Sin IVA configurado
                es_no_sujeto = True
                es_exento = False
                es_gravado = False
                es_exonerado = False
            elif linea_iva.iva_tax_code == "10":
                # Exento: Tarifa Exenta específica (código 10)
                es_no_sujeto = False
                es_exento = True
                es_gravado = False
                es_exonerado = False
            elif linea_iva.amount == 0:
                # No Sujeto: IVA configurado al 0% (código 01)
                es_no_sujeto = True
                es_exento = False
                es_gravado = False
                es_exonerado = False
            elif linea_iva.amount > 0:
                # Gravado: IVA > 0
                es_no_sujeto = False
                es_exento = False
                es_gravado = True
                if linea_iva_exoneracion:
                    # Exonerado: IVA > 0 + deducción (IVA < 0)
                    es_exonerado = True
                else:
                    es_exonerado = False
            else:
                # Caso no esperado
                es_no_sujeto = False
                es_exento = False
                es_gravado = False
                es_exonerado = False

            # Porcentaje de exoneración sobre la tarifa (solo aplica si es_exonerado True)
            ratio_exoneracion = 0.0
            if es_exonerado and linea_iva and linea_iva_exoneracion:
                try:
                    ratio_exoneracion = abs(linea_iva_exoneracion.amount) / (
                        linea_iva.amount or 1.0
                    )
                except Exception:
                    ratio_exoneracion = 0.0
                if ratio_exoneracion < 0:
                    ratio_exoneracion = 0.0
                if ratio_exoneracion > 1:
                    ratio_exoneracion = 1.0

            LineaDetalle = etree.Element("LineaDetalle")

            NumeroLinea = etree.Element("NumeroLinea")
            NumeroLinea.text = "%s" % indice
            LineaDetalle.append(NumeroLinea)

            # v4.4 change: Codigo -> CodigoCABYS
            CodigoCABYS = etree.Element("CodigoCABYS")
            if linea.product_id and linea.product_id.cabys_code:
                CodigoCABYS.text = linea.product_id.cabys_code
            elif linea.product_id.categ_id and linea.product_id.categ_id.cabys_code:
                CodigoCABYS.text = linea.product_id.categ_id.cabys_code
            elif order.company_id.cabys_product_id:
                CodigoCABYS.text = order.company_id.cabys_product_id.codigo
            else:
                raise UserError(
                    "No se ha seleccionado un código Cabys para [%s]" % linea.product_id.name[:200]
                )
            LineaDetalle.append(CodigoCABYS)

            if linea.product_id.default_code:
                CodigoComercial = etree.Element("CodigoComercial")

                Tipo = etree.Element("Tipo")
                Tipo.text = "04"  # Código de uso interno
                CodigoComercial.append(Tipo)

                Codigo = etree.Element("Codigo")
                Codigo.text = linea.product_id.default_code
                CodigoComercial.append(Codigo)

                LineaDetalle.append(CodigoComercial)

            Cantidad = etree.Element("Cantidad")
            Cantidad.text = str(linea.qty)
            LineaDetalle.append(Cantidad)

            UnidadMedida = etree.Element("UnidadMedida")
            UnidadMedida.text = "Sp" if es_servicio else "Unid"
            LineaDetalle.append(UnidadMedida)

            Detalle = etree.Element("Detalle")
            Detalle.text = linea.product_id.product_tmpl_id.name[:200]
            LineaDetalle.append(Detalle)

            precioUnitario = linea.price_unit

            PrecioUnitario = etree.Element("PrecioUnitario")
            PrecioUnitario.text = str(round(precioUnitario, decimales))
            LineaDetalle.append(PrecioUnitario)

            MontoTotal = etree.Element("MontoTotal")
            montoTotal = precioUnitario * linea.qty
            MontoTotal.text = str(round(montoTotal, decimales))
            LineaDetalle.append(MontoTotal)

            if linea.discount:
                Descuento = etree.Element("Descuento")

                MontoDescuento = etree.Element("MontoDescuento")
                montoDescuento = round(montoTotal - linea.price_subtotal, decimales)

                if es_no_sujeto:
                    # Incluye productos sin IVA y productos con IVA al 0%
                    if es_servicio:
                        totalDescuentosServiciosNoSujeto += montoDescuento
                    elif es_mercancia:
                        totalDescuentosMercanciasNoSujeta += montoDescuento
                elif es_exonerado:
                    # Se reparte el descuento proporcionalmente entre la parte exonerada y la parte gravada
                    descuento_exonerado = round(montoDescuento * ratio_exoneracion, decimales)
                    descuento_gravado = round(montoDescuento - descuento_exonerado, decimales)
                    if es_servicio:
                        totalDescuentosServiciosExonerados += descuento_exonerado
                        totalDescuentosServiciosGravados += descuento_gravado
                    elif es_mercancia:
                        totalDescuentosMercanciasExoneradas += descuento_exonerado
                        totalDescuentosMercanciasGravadas += descuento_gravado
                elif es_exento:
                    if es_servicio:
                        totalDescuentosServiciosExentos += montoDescuento
                    elif es_mercancia:
                        totalDescuentosMercanciasExentas += montoDescuento
                elif es_gravado:
                    if es_servicio:
                        totalDescuentosServiciosGravados += montoDescuento
                    elif es_mercancia:
                        totalDescuentosMercanciasGravadas += montoDescuento

                MontoDescuento.text = str(montoDescuento)
                Descuento.append(MontoDescuento)

                # v4.4 NEW: CodigoDescuento
                CodigoDescuento = etree.Element("CodigoDescuento")
                CodigoDescuento.text = "07"  # Descuento comercial
                Descuento.append(CodigoDescuento)

                NaturalezaDescuento = etree.Element("NaturalezaDescuento")
                NaturalezaDescuento.text = "Descuento Comercial"
                Descuento.append(NaturalezaDescuento)

                LineaDetalle.append(Descuento)

            SubTotal = etree.Element("SubTotal")
            SubTotal.text = str(round(linea.price_subtotal, decimales))
            LineaDetalle.append(SubTotal)

            # v4.4 NEW: BaseImponible
            BaseImponible = etree.Element("BaseImponible")
            BaseImponible.text = str(round(linea.price_subtotal, decimales))
            LineaDetalle.append(BaseImponible)

            monto_impuesto_linea = 0.0
            monto_exonerado_linea = 0.0

            # Acumular totales según clasificación para ResumenFactura
            if es_no_sujeto:
                # No tax found, but v4.4 requires Impuesto element
                # Add 0% IVA as "No Sujeto"
                Impuesto = etree.Element("Impuesto")

                Codigo = etree.Element("Codigo")
                Codigo.text = "01"  # IVA
                Impuesto.append(Codigo)

                CodigoTarifaIVA = etree.Element("CodigoTarifaIVA")
                CodigoTarifaIVA.text = "01"  # Code 01 = 0% (No Sujeto/Exento)
                Impuesto.append(CodigoTarifaIVA)

                Tarifa = etree.Element("Tarifa")
                Tarifa.text = "0.0"
                Impuesto.append(Tarifa)

                Monto = etree.Element("Monto")
                Monto.text = "0.0"
                Impuesto.append(Monto)

                LineaDetalle.append(Impuesto)

                # v4.4: ImpuestoAsumidoEmisorFabrica e ImpuestoNeto son obligatorios cuando hay Impuesto
                ImpuestoAsumidoEmisorFabrica = etree.Element("ImpuestoAsumidoEmisorFabrica")
                ImpuestoAsumidoEmisorFabrica.text = "0"
                LineaDetalle.append(ImpuestoAsumidoEmisorFabrica)

                ImpuestoNeto = etree.Element("ImpuestoNeto")
                ImpuestoNeto.text = "0.0"
                LineaDetalle.append(ImpuestoNeto)

                # Still classify as No Sujeto for totals
                # Use gross amount (price_unit * qty) to match Hacienda validation
                if es_servicio:
                    totalServNoSujeto += linea.price_unit * linea.qty
                elif es_mercancia:
                    totalMercNoSujeta += linea.price_unit * linea.qty
            elif es_exento:
                # Exento: Update totals only
                # Use gross amount (price_unit * qty) to match Hacienda validation
                if es_servicio:
                    totalServiciosExentos += linea.price_unit * linea.qty
                elif es_mercancia:
                    totalMercanciasExentas += linea.price_unit * linea.qty

            # Incluir elemento <Impuesto> si hay IVA configurado (incluso si amount == 0)
            if tiene_iva_configurado:
                Impuesto = etree.Element("Impuesto")

                Codigo = etree.Element("Codigo")
                Codigo.text = linea_iva.tax_code
                Impuesto.append(Codigo)

                CodigoTarifaIVA = etree.Element("CodigoTarifaIVA")
                CodigoTarifaIVA.text = linea_iva.iva_tax_code
                Impuesto.append(CodigoTarifaIVA)

                Tarifa = etree.Element("Tarifa")
                Tarifa.text = str(round(linea_iva.amount, decimales))
                Impuesto.append(Tarifa)

                monto_iva = round(linea.price_subtotal * linea_iva.amount / 100.00, decimales)
                monto_impuesto_linea += monto_iva

                Monto = etree.Element("Monto")
                Monto.text = str(round(monto_iva, decimales))
                Impuesto.append(Monto)

                if es_exonerado:
                    monto_exonerado = round(
                        linea.price_subtotal * linea_iva_exoneracion.amount / 100.00, decimales
                    )
                    monto_exonerado_linea += monto_exonerado
                    Exoneracion = etree.Element("Exoneracion")

                    # Note: POS orders might not have exoneration_id field
                    # This is kept for compatibility but may need to be checked
                    if hasattr(linea, "exoneration_id") and linea.exoneration_id:
                        TipoDocumentoEX1 = etree.Element("TipoDocumentoEX1")
                        TipoDocumentoEX1.text = linea.exoneration_id.tipo_documento_id.code
                        Exoneracion.append(TipoDocumentoEX1)

                        NumeroDocumento = etree.Element("NumeroDocumento")
                        NumeroDocumento.text = linea.exoneration_id.name
                        Exoneracion.append(NumeroDocumento)

                        Articulo = etree.Element("Articulo")
                        Articulo.text = "1"
                        Exoneracion.append(Articulo)

                        Inciso = etree.Element("Inciso")
                        Inciso.text = "0"
                        Exoneracion.append(Inciso)

                        NombreInstitucion = etree.Element("NombreInstitucion")
                        NombreInstitucion.text = linea.exoneration_id.nombre_institucion_id.code
                        Exoneracion.append(NombreInstitucion)

                        FechaEmisionEX = etree.Element("FechaEmisionEX")
                        fecha_emision = datetime.strptime(
                            linea.exoneration_id.fecha_emision, "%Y-%m-%d"
                        )
                        FechaEmisionEX.text = fecha_emision.strftime("%Y-%m-%dT%H:%M:%S")
                        Exoneracion.append(FechaEmisionEX)

                        TarifaExonerada = etree.Element("TarifaExonerada")
                        TarifaExonerada.text = str(int(linea.exoneration_id.percentage_exoneration))
                        Exoneracion.append(TarifaExonerada)

                        MontoExoneracion = etree.Element("MontoExoneracion")
                        MontoExoneracion.text = str(round(abs(monto_exonerado), decimales))
                        Exoneracion.append(MontoExoneracion)
                        Impuesto.append(Exoneracion)

                LineaDetalle.append(Impuesto)

                # Accumulate totals based on classification
                if es_exonerado:
                    # Se reparte la base imponible entre Gravado y Exonerado según porcentaje de exoneración de la tarifa
                    base_linea = linea.price_unit * linea.qty
                    base_exonerada = round(base_linea * ratio_exoneracion, decimales)
                    base_gravada = round(base_linea - base_exonerada, decimales)
                    if es_servicio:
                        totalServExonerado += base_exonerada
                        totalServiciosGravados += base_gravada
                    elif es_mercancia:
                        totalMercExonerada += base_exonerada
                        totalMercanciasGravadas += base_gravada
                elif es_gravado:
                    if es_servicio:
                        serviciosGravados = linea.price_unit * linea.qty
                        totalServiciosGravados += serviciosGravados
                    elif es_mercancia:
                        mercanciasGravadas = linea.price_unit * linea.qty
                        totalMercanciasGravadas += mercanciasGravadas

                # ImpuestoAsumidoEmisorFabrica e ImpuestoNeto se incluyen SIEMPRE que hay elemento Impuesto
                # En v4.4, el elemento Impuesto es obligatorio para todas las líneas, incluso con tarifa 0%
                impuesto_neto = monto_iva + monto_exonerado_linea

                ImpuestoAsumidoEmisorFabrica = etree.Element("ImpuestoAsumidoEmisorFabrica")
                ImpuestoAsumidoEmisorFabrica.text = "0"
                LineaDetalle.append(ImpuestoAsumidoEmisorFabrica)

                ImpuestoNeto = etree.Element("ImpuestoNeto")
                ImpuestoNeto.text = str(round(impuesto_neto, decimales))
                LineaDetalle.append(ImpuestoNeto)

            totalImpuesto += monto_impuesto_linea
            totalExonerado += monto_exonerado_linea

            # Calculate table service for this line (to be reported in OtrosCargos)
            # Table service is 10% of the subtotal (base amount before taxes)
            if servicio_de_mesa_tax & linea.tax_ids_after_fiscal_position:
                table_service_linea = round(linea.price_subtotal * 0.10, decimales)
                totalImpuestoServicio += table_service_linea

            # MontoTotalLinea = SubTotal + ImpuestoNeto
            # This should NOT include table service (which goes in OtrosCargos)
            MontoTotalLinea = etree.Element("MontoTotalLinea")
            montoTotalLinea = linea.price_subtotal + monto_impuesto_linea + monto_exonerado_linea
            MontoTotalLinea.text = str(round(montoTotalLinea, decimales))
            LineaDetalle.append(MontoTotalLinea)

            DetalleServicio.append(LineaDetalle)
            indice += 1

        Documento.append(DetalleServicio)

        # Add OtrosCargos if table service was accumulated
        # Check both the flag and the actual amount to be safe
        if es_servicio_de_mesa or totalImpuestoServicio > 0:
            # Otros Cargos
            OtrosCargos = etree.Element("OtrosCargos")

            TipoDocumentoOC = etree.Element("TipoDocumentoOC")
            TipoDocumentoOC.text = "06"
            OtrosCargos.append(TipoDocumentoOC)

            Detalle = etree.Element("Detalle")
            Detalle.text = "Cargo de Servicio (10%)"
            OtrosCargos.append(Detalle)

            PorcentajeOC = etree.Element("PorcentajeOC")
            PorcentajeOC.text = "10.0"
            OtrosCargos.append(PorcentajeOC)

            MontoCargo = etree.Element("MontoCargo")
            MontoCargo.text = str(round(totalImpuestoServicio, decimales))
            OtrosCargos.append(MontoCargo)

            Documento.append(OtrosCargos)

        # ResumenFactura
        ResumenFactura = etree.Element("ResumenFactura")

        # CodigoTipoMoneda (not in v4.3 for POS, adding for completeness in v4.4)
        CodigoTipoMoneda = etree.Element("CodigoTipoMoneda")

        CodigoMoneda = etree.Element("CodigoMoneda")
        CodigoMoneda.text = order.pricelist_id.currency_id.name
        CodigoTipoMoneda.append(CodigoMoneda)

        TipoCambio = etree.Element("TipoCambio")
        TipoCambio.text = str(round(1.0 / order.pricelist_id.currency_id.rate, decimales))
        CodigoTipoMoneda.append(TipoCambio)

        ResumenFactura.append(CodigoTipoMoneda)

        if totalServiciosGravados:
            TotalServGravados = etree.Element("TotalServGravados")
            TotalServGravados.text = str(round(totalServiciosGravados, decimales))
            ResumenFactura.append(TotalServGravados)

        if totalServiciosExentos:
            TotalServExentos = etree.Element("TotalServExentos")
            TotalServExentos.text = str(round(totalServiciosExentos, decimales))
            ResumenFactura.append(TotalServExentos)

        # v4.4 NEW: TotalServExonerado
        if totalServExonerado:
            TotalServExonerado = etree.Element("TotalServExonerado")
            TotalServExonerado.text = str(round(totalServExonerado, decimales))
            ResumenFactura.append(TotalServExonerado)

        # v4.4 NEW: TotalServNoSujeto
        if totalServNoSujeto:
            TotalServNoSujeto = etree.Element("TotalServNoSujeto")
            TotalServNoSujeto.text = str(round(totalServNoSujeto, decimales))
            ResumenFactura.append(TotalServNoSujeto)

        if totalMercanciasGravadas:
            TotalMercanciasGravadas = etree.Element("TotalMercanciasGravadas")
            TotalMercanciasGravadas.text = str(round(totalMercanciasGravadas, decimales))
            ResumenFactura.append(TotalMercanciasGravadas)

        if totalMercanciasExentas:
            TotalMercanciasExentas = etree.Element("TotalMercanciasExentas")
            TotalMercanciasExentas.text = str(round(totalMercanciasExentas, decimales))
            ResumenFactura.append(TotalMercanciasExentas)

        # v4.4 NEW: TotalMercExonerada
        if totalMercExonerada:
            TotalMercExonerada = etree.Element("TotalMercExonerada")
            TotalMercExonerada.text = str(round(totalMercExonerada, decimales))
            ResumenFactura.append(TotalMercExonerada)

        # v4.4 NEW: TotalMercNoSujeta
        if totalMercNoSujeta:
            TotalMercNoSujeta = etree.Element("TotalMercNoSujeta")
            TotalMercNoSujeta.text = str(round(totalMercNoSujeta, decimales))
            ResumenFactura.append(TotalMercNoSujeta)

        total_gravado = totalServiciosGravados + totalMercanciasGravadas
        if total_gravado:
            TotalGravado = etree.Element("TotalGravado")
            TotalGravado.text = str(round(total_gravado, decimales))
            ResumenFactura.append(TotalGravado)

        total_exento = totalServiciosExentos + totalMercanciasExentas
        if total_exento:
            TotalExento = etree.Element("TotalExento")
            TotalExento.text = str(round(total_exento, decimales))
            ResumenFactura.append(TotalExento)

        # v4.4 NEW: TotalExonerado
        total_exonerado = totalServExonerado + totalMercExonerada
        if total_exonerado:
            TotalExonerado = etree.Element("TotalExonerado")
            TotalExonerado.text = str(round(total_exonerado, decimales))
            ResumenFactura.append(TotalExonerado)

        # v4.4 NEW: TotalNoSujeto
        total_no_sujeto = totalServNoSujeto + totalMercNoSujeta
        if total_no_sujeto:
            TotalNoSujeto = etree.Element("TotalNoSujeto")
            TotalNoSujeto.text = str(round(total_no_sujeto, decimales))
            ResumenFactura.append(TotalNoSujeto)

        total_venta = total_gravado + total_exento + total_exonerado + total_no_sujeto

        TotalVenta = etree.Element("TotalVenta")
        TotalVenta.text = str(round(total_venta, decimales))
        ResumenFactura.append(TotalVenta)

        total_descuentos = (
            totalDescuentosServiciosGravados
            + totalDescuentosServiciosExentos
            + totalDescuentosServiciosExonerados
            + totalDescuentosServiciosNoSujeto
            + totalDescuentosMercanciasGravadas
            + totalDescuentosMercanciasExentas
            + totalDescuentosMercanciasExoneradas
            + totalDescuentosMercanciasNoSujeta
        )

        if total_descuentos:
            TotalDescuentos = etree.Element("TotalDescuentos")
            TotalDescuentos.text = str(round(total_descuentos, decimales))
            ResumenFactura.append(TotalDescuentos)

        total_venta_neta = total_venta - total_descuentos

        TotalVentaNeta = etree.Element("TotalVentaNeta")
        TotalVentaNeta.text = str(round(total_venta_neta, decimales))
        ResumenFactura.append(TotalVentaNeta)

        # v4.4: TotalDesgloseImpuesto (detailed tax breakdown)
        if (totalImpuesto + totalExonerado) > 0:
            # Get unique taxes from order lines (excluding servicio_de_mesa_tax)
            # Aggregate positive taxes (>= 0) and negative exoneration taxes separately
            taxes_used = {}
            exoneration_used = {}

            for linea in order.lines:
                for tax in linea.tax_ids_after_fiscal_position - servicio_de_mesa_tax:
                    if tax.amount >= 0 and not tax.has_exoneration:
                        # Regular positive tax
                        if tax.id not in taxes_used:
                            taxes_used[tax.id] = {"tax": tax, "monto": 0.0}
                        monto_tax = round(linea.price_subtotal * tax.amount / 100.0, decimales)
                        taxes_used[tax.id]["monto"] += monto_tax
                    elif tax.amount < 0 and tax.has_exoneration:
                        # Exoneration tax (negative)
                        if tax.id not in exoneration_used:
                            exoneration_used[tax.id] = {"tax": tax, "monto": 0.0}
                        monto_exon = round(linea.price_subtotal * tax.amount / 100.0, decimales)
                        exoneration_used[tax.id]["monto"] += monto_exon

            # For each IVA tax, combine with its exoneration if present
            # Group by tax_code and iva_tax_code
            impuestos_agregados = {}

            for tax_data in taxes_used.values():
                tax = tax_data["tax"]
                key = (tax.tax_code, tax.iva_tax_code if tax.tax_code == "01" else "")

                if key not in impuestos_agregados:
                    impuestos_agregados[key] = {"tax": tax, "monto": 0.0}
                impuestos_agregados[key]["monto"] += tax_data["monto"]

            # Add exoneration amounts to their corresponding base tax
            for exon_data in exoneration_used.values():
                exon_tax = exon_data["tax"]
                # Find the corresponding base IVA tax (code 01)
                key = ("01", exon_tax.iva_tax_code if hasattr(exon_tax, "iva_tax_code") else "08")

                if key in impuestos_agregados:
                    # Add the negative exoneration (which reduces total)
                    impuestos_agregados[key]["monto"] += exon_data["monto"]

            # Create TotalDesgloseImpuesto for each unique tax
            for tax_data in impuestos_agregados.values():
                tax = tax_data["tax"]
                monto = tax_data["monto"]

                # Only include if the net amount after exoneration is >= 0
                if monto >= 0:
                    TotalDesgloseImpuesto = etree.Element("TotalDesgloseImpuesto")

                    Codigo = etree.Element("Codigo")
                    Codigo.text = tax.tax_code
                    TotalDesgloseImpuesto.append(Codigo)

                    if tax.tax_code == "01":
                        CodigoTarifaIVA = etree.Element("CodigoTarifaIVA")
                        CodigoTarifaIVA.text = tax.iva_tax_code
                        TotalDesgloseImpuesto.append(CodigoTarifaIVA)

                    TotalMontoImpuesto = etree.Element("TotalMontoImpuesto")
                    TotalMontoImpuesto.text = str(round(monto, decimales))
                    TotalDesgloseImpuesto.append(TotalMontoImpuesto)

                    ResumenFactura.append(TotalDesgloseImpuesto)

            TotalImpuesto = etree.Element("TotalImpuesto")
            # TotalImpuesto should be the sum of all TotalDesgloseImpuesto
            total_impuesto_a_reportar = sum(
                [data["monto"] for data in impuestos_agregados.values() if data["monto"] >= 0]
            )
            TotalImpuesto.text = str(round(total_impuesto_a_reportar, decimales))
            ResumenFactura.append(TotalImpuesto)

            # v4.4 NEW: TotalImpAsumEmisorFabrica
            TotalImpAsumEmisorFabrica = etree.Element("TotalImpAsumEmisorFabrica")
            TotalImpAsumEmisorFabrica.text = "0"
            ResumenFactura.append(TotalImpAsumEmisorFabrica)

        # Add TotalOtrosCargos if table service was accumulated
        if es_servicio_de_mesa or totalImpuestoServicio > 0:
            TotalOtrosCargos = etree.Element("TotalOtrosCargos")
            TotalOtrosCargos.text = str(round(totalImpuestoServicio, decimales))
            ResumenFactura.append(TotalOtrosCargos)

        # v4.4: MedioPago is more complex and conditional
        # Not required for credit conditions (02, 08, 10)
        if CondicionVenta.text not in ["02", "08", "10"]:
            MedioPago = etree.Element("MedioPago")

            TipoMedioPago = etree.Element("TipoMedioPago")
            TipoMedioPago.text = "01"  # POS typically uses cash/card
            MedioPago.append(TipoMedioPago)

            ResumenFactura.append(MedioPago)

        TotalComprobante = etree.Element("TotalComprobante")
        TotalComprobante.text = str(round(order.amount_total, decimales))
        ResumenFactura.append(TotalComprobante)

        Documento.append(ResumenFactura)

        return Documento

    def _get_xml_FE_NC_ND_43(self, invoice):
        if invoice.type not in ("out_invoice", "out_refund"):
            _logger.error("No es factura de cliente %s", invoice)
            return False

        if not invoice.number:
            _logger.error("Factura sin consecutivo %s", invoice)
            return False

        if not invoice.number.isdigit():
            _logger.error("Error de numeración %s", invoice.number)
            return False

        if len(invoice.number) != 20:
            consecutivo = self._get_consecutivo(invoice)
            if not consecutivo:
                _logger.error("Error de consecutivo %s" % invoice.number)
                return False

            invoice.number = consecutivo

        if not invoice.number_electronic:
            clave = self._get_clave(invoice)
            if not clave:
                _logger.error("Error de clave %s" % invoice)
                return False

            invoice.number_electronic = clave

        if len(invoice.number_electronic) != 50:
            _logger.error("Error de clave %s" % invoice.number_electronic)
            return False

        emisor = invoice.company_id
        receptor = invoice.partner_id

        receptor_valido = self._receptor_segun_numero(receptor, invoice.number)

        # FacturaElectronica 4.3 y Nota de Crédito 4.3
        decimales = 2

        if invoice.type == "out_invoice":
            if receptor_valido:
                documento = "FacturaElectronica"  # Factura Electrónica
                xmlns = (
                    "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/facturaElectronica"
                )
                schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/facturaElectronica  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2016/v4.3/FacturaElectronica_V4.3.xsd"
            else:
                documento = "TiqueteElectronico"  # Tiquete Electrónico
                xmlns = (
                    "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/tiqueteElectronico"
                )
                schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/tiqueteElectronico  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2016/v4.3/TiqueteElectronico_V4.3.xsd"

        elif invoice.type == "out_refund":
            documento = "NotaCreditoElectronica"  # Nota de Crédito
            xmlns = (
                "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/notaCreditoElectronica"
            )
            schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/notaCreditoElectronica  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2016/v4.3/NotaCreditoElectronica_V4.3.xsd"
        else:
            _logger.info("tipo de documento no implementado %s" % invoice.type)
            return False

        xsi = "http://www.w3.org/2001/XMLSchema-instance"
        xsd = "http://www.w3.org/2001/XMLSchema"
        ds = "http://www.w3.org/2000/09/xmldsig#"

        nsmap = {None: xmlns, "xsd": xsd, "xsi": xsi, "ds": ds}
        attrib = {"{" + xsi + "}schemaLocation": schemaLocation}

        Documento = etree.Element(documento, attrib=attrib, nsmap=nsmap)

        # Clave
        Clave = etree.Element("Clave")
        Clave.text = invoice.number_electronic
        Documento.append(Clave)

        # CodigoActividad
        CodigoActividad = etree.Element("CodigoActividad")
        CodigoActividad.text = invoice.company_id.eicr_activity_ids[0].code
        Documento.append(CodigoActividad)

        # NumeroConsecutivo
        NumeroConsecutivo = etree.Element("NumeroConsecutivo")
        NumeroConsecutivo.text = invoice.number
        Documento.append(NumeroConsecutivo)

        # FechaEmision
        FechaEmision = etree.Element("FechaEmision")
        FechaEmision.text = datetime.strptime(invoice.fecha, "%Y-%m-%d %H:%M:%S").strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        Documento.append(FechaEmision)

        # Emisor
        Emisor = etree.Element("Emisor")

        Nombre = etree.Element("Nombre")
        Nombre.text = emisor.name
        Emisor.append(Nombre)

        identificacion = re.sub("[^0-9]", "", emisor.vat or "")

        if not emisor.identification_id:
            raise UserError(
                "Seleccione el tipo de identificación del emisor en el perfil de la compañía"
            )
        elif emisor.identification_id.code == "01" and len(identificacion) != 9:
            raise UserError("La Cédula Física del emisor debe de tener 9 dígitos")
        elif emisor.identification_id.code == "02" and len(identificacion) != 10:
            raise UserError("La Cédula Jurídica del emisor debe de tener 10 dígitos")
        elif emisor.identification_id.code == "03" and not (
            len(identificacion) == 11 or len(identificacion) == 12
        ):
            raise UserError("La identificación DIMEX del emisor debe de tener 11 o 12 dígitos")
        elif emisor.identification_id.code == "04" and len(identificacion) != 10:
            raise UserError("La identificación NITE del emisor debe de tener 10 dígitos")

        Identificacion = etree.Element("Identificacion")

        Tipo = etree.Element("Tipo")
        Tipo.text = emisor.identification_id.code
        Identificacion.append(Tipo)

        Numero = etree.Element("Numero")
        Numero.text = identificacion
        Identificacion.append(Numero)

        Emisor.append(Identificacion)

        if emisor.commercial_name:
            NombreComercial = etree.Element("NombreComercial")
            NombreComercial.text = emisor.commercial_name
            Emisor.append(NombreComercial)

        if not emisor.state_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado la Provincia"
            )
        if not emisor.county_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado el Cantón"
            )
        if not emisor.district_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado el Distrito"
            )
        if not emisor.street:
            raise UserError(
                "La dirección del emisor está incompleta, no se han digitado las señas de la dirección"
            )

        Ubicacion = etree.Element("Ubicacion")

        Provincia = etree.Element("Provincia")
        Provincia.text = emisor.partner_id.state_id.code
        Ubicacion.append(Provincia)

        Canton = etree.Element("Canton")
        Canton.text = emisor.county_id.code
        Ubicacion.append(Canton)

        Distrito = etree.Element("Distrito")
        Distrito.text = emisor.district_id.code
        Ubicacion.append(Distrito)

        if emisor.partner_id.neighborhood_id:
            Barrio = etree.Element("Barrio")
            Barrio.text = emisor.neighborhood_id.code
            Ubicacion.append(Barrio)

        OtrasSenas = etree.Element("OtrasSenas")
        OtrasSenas.text = emisor.street or "Sin otras señas"
        Ubicacion.append(OtrasSenas)

        Emisor.append(Ubicacion)

        telefono = emisor.partner_id.phone or emisor.partner_id.mobile
        if telefono:
            telefono = re.sub("[^0-9]", "", telefono)
            if telefono and len(telefono) >= 8 and len(telefono) <= 20:
                Telefono = etree.Element("Telefono")

                CodigoPais = etree.Element("CodigoPais")
                CodigoPais.text = "506"
                Telefono.append(CodigoPais)

                NumTelefono = etree.Element("NumTelefono")
                NumTelefono.text = telefono[:8]

                Telefono.append(NumTelefono)

                Emisor.append(Telefono)

        if not emisor.email or not re.match(
            "^[(a-z0-9\_\-\.)]+@[(a-z0-9\_\-\.)]+\.[(a-z)]{2,15}$", emisor.email.lower()
        ):
            raise UserError("El correo electrónico del emisor es inválido.")

        CorreoElectronico = etree.Element("CorreoElectronico")
        CorreoElectronico.text = emisor.email.lower()
        Emisor.append(CorreoElectronico)

        Documento.append(Emisor)

        # Receptor
        if receptor_valido:
            Receptor = etree.Element("Receptor")

            Nombre = etree.Element("Nombre")
            Nombre.text = receptor.name
            Receptor.append(Nombre)

            identificacion = re.sub("[^0-9]", "", receptor.vat)

            Identificacion = etree.Element("Identificacion")

            Tipo = etree.Element("Tipo")
            Tipo.text = receptor.identification_id.code
            Identificacion.append(Tipo)

            Numero = etree.Element("Numero")
            Numero.text = identificacion
            Identificacion.append(Numero)

            Receptor.append(Identificacion)

            if (
                receptor.state_id
                and receptor.county_id
                and receptor.district_id
                and receptor.street
            ):
                Ubicacion = etree.Element("Ubicacion")

                Provincia = etree.Element("Provincia")
                Provincia.text = receptor.state_id.code
                Ubicacion.append(Provincia)

                Canton = etree.Element("Canton")
                Canton.text = receptor.county_id.code
                Ubicacion.append(Canton)

                Distrito = etree.Element("Distrito")
                Distrito.text = receptor.district_id.code
                Ubicacion.append(Distrito)

                if receptor.neighborhood_id:
                    Barrio = etree.Element("Barrio")
                    Barrio.text = receptor.neighborhood_id.code
                    Ubicacion.append(Barrio)

                OtrasSenas = etree.Element("OtrasSenas")
                OtrasSenas.text = receptor.street
                Ubicacion.append(OtrasSenas)

                Receptor.append(Ubicacion)

            telefono = receptor.phone or receptor.mobile
            if telefono:
                telefono = re.sub("[^0-9]", "", telefono)
                if telefono and len(telefono) >= 8 and len(telefono) <= 20:
                    Telefono = etree.Element("Telefono")

                    CodigoPais = etree.Element("CodigoPais")
                    CodigoPais.text = "506"
                    Telefono.append(CodigoPais)

                    NumTelefono = etree.Element("NumTelefono")
                    NumTelefono.text = telefono[:8]
                    Telefono.append(NumTelefono)

                    Receptor.append(Telefono)

            if receptor.email and re.match(
                "^[(a-z0-9\_\-\.)]+@[(a-z0-9\_\-\.)]+\.[(a-z)]{2,15}$", receptor.email.lower()
            ):
                CorreoElectronico = etree.Element("CorreoElectronico")
                CorreoElectronico.text = receptor.email
                Receptor.append(CorreoElectronico)

            Documento.append(Receptor)

        # Condicion Venta
        CondicionVenta = etree.Element("CondicionVenta")
        if invoice.payment_term_id:
            CondicionVenta.text = "02"
            Documento.append(CondicionVenta)

            PlazoCredito = etree.Element("PlazoCredito")
            timedelta(7)
            fecha_de_factura = datetime.strptime(invoice.date_invoice, "%Y-%m-%d")
            fecha_de_vencimiento = datetime.strptime(invoice.date_due, "%Y-%m-%d")
            PlazoCredito.text = str((fecha_de_factura - fecha_de_vencimiento).days)
            Documento.append(PlazoCredito)
        else:
            CondicionVenta.text = "01"
            Documento.append(CondicionVenta)

        # MedioPago
        MedioPago = etree.Element("MedioPago")
        MedioPago.text = invoice.payment_methods_id.sequence if invoice.payment_methods_id else "01"
        Documento.append(MedioPago)

        # DetalleServicio
        DetalleServicio = etree.Element("DetalleServicio")

        totalServiciosGravados = round(0.00, decimales)
        totalServiciosExentos = round(0.00, decimales)
        totalServExonerado = round(0.00, decimales)
        totalMercanciasGravadas = round(0.00, decimales)
        totalMercanciasExentas = round(0.00, decimales)
        totalMercExonerada = round(0.00, decimales)

        totalDescuentosMercanciasExentas = round(0.00, decimales)
        totalDescuentosMercanciasGravadas = round(0.00, decimales)
        totalDescuentosServiciosExentos = round(0.00, decimales)
        totalDescuentosServiciosGravados = round(0.00, decimales)

        totalImpuesto = round(0.00, decimales)
        totalExonerado = round(0.00, decimales)

        impuestoIVADevuelto = self.env["account.tax"].search(
            [
                ("tax_code", "=", "01"),
                ("iva_tax_code", "=", "04"),
                ("type_tax_use", "=", "sale"),
                ("amount", "=", -4),
            ]
        )
        totalIVADevuelto = 0.0

        impuestoServicio = self.env["account.tax"].search([("tax_code", "=", "service")])
        servicio = (
            True
            if impuestoServicio in invoice.invoice_line_ids.mapped("invoice_line_tax_ids")
            else False
        )
        totalImpuestoServicio = 0.0

        for indice, linea in enumerate(invoice.invoice_line_ids.sorted(lambda l: l.sequence)):
            LineaDetalle = etree.Element("LineaDetalle")

            NumeroLinea = etree.Element("NumeroLinea")
            NumeroLinea.text = "%s" % (indice + 1)
            LineaDetalle.append(NumeroLinea)

            Codigo = etree.Element("Codigo")
            if linea.product_id and linea.product_id.cabys_code:
                Codigo.text = linea.product_id.cabys_code
            elif linea.product_id.categ_id and linea.product_id.categ_id.cabys_code:
                Codigo.text = linea.product_id.categ_id.cabys_code
            elif invoice.company_id.cabys_product_id:
                Codigo.text = invoice.company_id.cabys_product_id.codigo
            else:
                raise UserError(
                    "No se ha seleccionado un código Cabys para [%s]" % linea.name[:200]
                )
            LineaDetalle.append(Codigo)

            if linea.product_id.default_code:
                CodigoComercial = etree.Element("CodigoComercial")

                Tipo = etree.Element("Tipo")
                Tipo.text = "04"  # Código de uso interno
                CodigoComercial.append(Tipo)

                Codigo = etree.Element("Codigo")
                Codigo.text = linea.product_id.default_code
                CodigoComercial.append(Codigo)

                LineaDetalle.append(CodigoComercial)

            Cantidad = etree.Element("Cantidad")
            Cantidad.text = str(linea.quantity)
            LineaDetalle.append(Cantidad)

            UnidadMedida = etree.Element("UnidadMedida")
            UnidadMedida.text = (
                "Sp" if (linea.product_id and linea.product_id.type == "service") else "Unid"
            )

            LineaDetalle.append(UnidadMedida)

            Detalle = etree.Element("Detalle")
            Detalle.text = linea.name[:200]
            LineaDetalle.append(Detalle)

            PrecioUnitario = etree.Element("PrecioUnitario")
            PrecioUnitario.text = str(round(linea.price_unit, decimales))
            LineaDetalle.append(PrecioUnitario)

            MontoTotal = etree.Element("MontoTotal")
            montoTotal = round(linea.price_unit, decimales) * round(linea.quantity, decimales)
            MontoTotal.text = str(round(montoTotal, decimales))

            LineaDetalle.append(MontoTotal)

            if linea.discount:
                Descuento = etree.Element("Descuento")

                MontoDescuento = etree.Element("MontoDescuento")
                montoDescuento = round(
                    round(montoTotal, decimales) - round(linea.price_subtotal, decimales), decimales
                )
                if linea.invoice_line_tax_ids:
                    if linea.product_id and linea.product_id.type == "service":
                        totalDescuentosServiciosGravados += montoDescuento
                    else:
                        totalDescuentosMercanciasGravadas += montoDescuento
                else:
                    if linea.product_id and linea.product_id.type == "service":
                        totalDescuentosServiciosExentos += montoDescuento
                    else:
                        totalDescuentosMercanciasExentas += montoDescuento

                MontoDescuento.text = str(montoDescuento)
                Descuento.append(MontoDescuento)

                NaturalezaDescuento = etree.Element("NaturalezaDescuento")
                NaturalezaDescuento.text = "Descuento Comercial"
                Descuento.append(NaturalezaDescuento)

                LineaDetalle.append(Descuento)

            SubTotal = etree.Element("SubTotal")
            SubTotal.text = str(round(linea.price_subtotal, decimales))
            LineaDetalle.append(SubTotal)

            impuestos = linea.invoice_line_tax_ids - impuestoServicio - impuestoIVADevuelto

            if impuestos:
                for impuesto in impuestos:
                    monto = round(linea.price_subtotal * impuesto.amount / 100.00, decimales)

                    if impuesto.has_exoneration:
                        totalExonerado += abs(monto)
                        Exoneracion = etree.Element("Exoneracion")

                        TipoDocumento = etree.Element("TipoDocumento")
                        TipoDocumento.text = linea.exoneration_id.tipo_documento_id.code
                        Exoneracion.append(TipoDocumento)

                        NumeroDocumento = etree.Element("NumeroDocumento")
                        NumeroDocumento.text = linea.exoneration_id.name
                        Exoneracion.append(NumeroDocumento)

                        NombreInstitucion = etree.Element("NombreInstitucion")
                        NombreInstitucion.text = linea.exoneration_id.nombre_institucion
                        Exoneracion.append(NombreInstitucion)

                        FechaEmision = etree.Element("FechaEmision")
                        fecha_emision = datetime.strptime(
                            linea.exoneration_id.fecha_emision, "%Y-%m-%d"
                        )
                        FechaEmision.text = fecha_emision.strftime("%Y-%m-%dT%H:%M:%S")
                        Exoneracion.append(FechaEmision)

                        PorcentajeExoneracion = etree.Element("PorcentajeExoneracion")
                        PorcentajeExoneracion.text = str(
                            int(linea.exoneration_id.percentage_exoneration)
                        )
                        Exoneracion.append(PorcentajeExoneracion)

                        MontoExoneracion = etree.Element("MontoExoneracion")
                        MontoExoneracion.text = str(round(abs(monto), decimales))
                        Exoneracion.append(MontoExoneracion)

                        totalImpuesto += monto
                        Impuesto = LineaDetalle.find("Impuesto")
                        Impuesto.append(Exoneracion)
                        print(Impuesto)

                        # exoneration tax
                        exonerated_tax_id = linea.invoice_line_tax_ids.filtered(
                            lambda t: t.has_exoneration
                        )

                        ImpuestoNeto = etree.Element("ImpuestoNeto")
                        monto_exoneracion = round(
                            linea.price_subtotal * exonerated_tax_id.amount / 100.00, decimales
                        )
                        ImpuestoNeto.text = str(round(monto - monto_exoneracion, decimales))

                        Impuesto.addnext(ImpuestoNeto)

                        if linea.product_id and linea.product_id.type == "service":
                            totalServiciosGravados -= linea.price_subtotal
                            totalServExonerado += linea.price_subtotal
                        else:
                            totalMercanciasGravadas -= linea.price_subtotal
                            totalMercExonerada += linea.price_subtotal

                    else:
                        Impuesto = etree.Element("Impuesto")

                        Codigo = etree.Element("Codigo")
                        Codigo.text = impuesto.tax_code
                        Impuesto.append(Codigo)

                        if impuesto.tax_code == "01":
                            CodigoTarifa = etree.Element("CodigoTarifa")
                            CodigoTarifa.text = impuesto.iva_tax_code
                            Impuesto.append(CodigoTarifa)

                            Tarifa = etree.Element("Tarifa")
                            Tarifa.text = str(round(impuesto.amount, decimales))
                            Impuesto.append(Tarifa)

                        Monto = etree.Element("Monto")

                        totalImpuesto += monto
                        Monto.text = str(round(monto, decimales))
                        Impuesto.append(Monto)

                        LineaDetalle.append(Impuesto)

                        if linea.product_id and linea.product_id.type == "service":
                            totalServiciosGravados += linea.price_subtotal
                        else:
                            totalMercanciasGravadas += linea.price_subtotal

            else:
                if linea.product_id and linea.product_id.type == "service":
                    totalServiciosExentos += linea.price_subtotal
                else:
                    totalMercanciasExentas += linea.price_subtotal

            ivaDevuelto = abs(
                sum(
                    linea.invoice_line_tax_ids.filtered(lambda t: t == impuestoIVADevuelto).mapped(
                        lambda t: round(linea.price_subtotal * t.amount / 100.00, decimales)
                    )
                )
            )
            MontoTotalLinea = etree.Element("MontoTotalLinea")
            montoTotalLinea = linea.price_total + ivaDevuelto
            totalIVADevuelto += ivaDevuelto
            if impuestoServicio in linea.invoice_line_tax_ids:
                _logger.info("mndl %s" % montoTotalLinea)
                deduccion = (
                    montoTotalLinea
                    * 10.0
                    / (100.0 + sum(linea.invoice_line_tax_ids.mapped("amount")))
                )
                _logger.info("mndl %s" % deduccion)
                montoTotalLinea -= deduccion
                _logger.info("mndl %s" % montoTotalLinea)
                totalImpuestoServicio += deduccion
            MontoTotalLinea.text = str(round(montoTotalLinea, decimales))
            LineaDetalle.append(MontoTotalLinea)

            DetalleServicio.append(LineaDetalle)

        Documento.append(DetalleServicio)

        if servicio:
            # Otros Cargos
            OtrosCargos = etree.Element("OtrosCargos")

            TipoDocumento = etree.Element("TipoDocumento")
            TipoDocumento.text = "06"
            OtrosCargos.append(TipoDocumento)

            Detalle = etree.Element("Detalle")
            Detalle.text = "Cargo de Servicio (10%)"
            OtrosCargos.append(Detalle)

            Porcentaje = etree.Element("Porcentaje")
            Porcentaje.text = "10.0"
            OtrosCargos.append(Porcentaje)

            MontoCargo = etree.Element("MontoCargo")
            MontoCargo.text = str(round(totalImpuestoServicio, decimales))
            OtrosCargos.append(MontoCargo)

            Documento.append(OtrosCargos)

        # ResumenFactura
        ResumenFactura = etree.Element("ResumenFactura")

        CodigoTipoMoneda = etree.Element("CodigoTipoMoneda")

        CodigoMoneda = etree.Element("CodigoMoneda")
        CodigoMoneda.text = invoice.currency_id.name
        CodigoTipoMoneda.append(CodigoMoneda)

        TipoCambio = etree.Element("TipoCambio")
        TipoCambio.text = str(round(1.0 / invoice.currency_id.rate, decimales))
        CodigoTipoMoneda.append(TipoCambio)

        ResumenFactura.append(CodigoTipoMoneda)

        if totalServiciosGravados or totalServExonerado:
            TotalServGravados = etree.Element("TotalServGravados")
            TotalServGravados.text = str(
                round(totalServiciosGravados + totalDescuentosServiciosGravados, decimales)
            )
            ResumenFactura.append(TotalServGravados)

        if totalServiciosExentos:
            TotalServExentos = etree.Element("TotalServExentos")
            TotalServExentos.text = str(
                round(totalServiciosExentos + totalDescuentosServiciosExentos, decimales)
            )
            ResumenFactura.append(TotalServExentos)

        if totalServExonerado:
            TotalServExonerado = etree.Element("TotalServExonerado")
            TotalServExonerado.text = str(round(totalServExonerado, decimales))
            ResumenFactura.append(TotalServExonerado)

        if totalMercanciasGravadas or totalMercExonerada:
            TotalMercanciasGravadas = etree.Element("TotalMercanciasGravadas")
            TotalMercanciasGravadas.text = str(
                round(totalMercanciasGravadas + totalDescuentosMercanciasGravadas, decimales)
            )
            ResumenFactura.append(TotalMercanciasGravadas)

        if totalMercanciasExentas:
            TotalMercanciasExentas = etree.Element("TotalMercanciasExentas")
            TotalMercanciasExentas.text = str(
                round(totalMercanciasExentas + totalDescuentosMercanciasExentas, decimales)
            )
            ResumenFactura.append(TotalMercanciasExentas)

        if totalMercExonerada:
            TotalMercExonerada = etree.Element("TotalMercExonerada")
            TotalMercExonerada.text = str(round(totalMercExonerada, decimales))
            ResumenFactura.append(TotalMercExonerada)

        if (
            totalServiciosGravados
            or totalMercanciasGravadas
            or totalServExonerado
            or totalMercExonerada
        ):
            TotalGravado = etree.Element("TotalGravado")
            TotalGravado.text = str(
                round(
                    totalServiciosGravados
                    + totalDescuentosServiciosGravados
                    + totalMercanciasGravadas
                    + totalDescuentosMercanciasGravadas,
                    decimales,
                )
            )
            ResumenFactura.append(TotalGravado)

        if totalServiciosExentos + totalMercanciasExentas:
            TotalExento = etree.Element("TotalExento")
            TotalExento.text = str(
                round(
                    totalServiciosExentos
                    + totalDescuentosServiciosExentos
                    + totalMercanciasExentas
                    + totalDescuentosMercanciasExentas,
                    decimales,
                )
            )
            ResumenFactura.append(TotalExento)

        if totalServExonerado or totalMercExonerada:
            TotalExonerado = etree.Element("TotalExonerado")
            TotalExonerado.text = str(round(totalServExonerado + totalMercExonerada, decimales))
            ResumenFactura.append(TotalExonerado)

        TotalVenta = etree.Element("TotalVenta")
        TotalVenta.text = str(
            round(
                invoice.amount_untaxed
                + totalDescuentosServiciosGravados
                + totalDescuentosMercanciasGravadas
                + totalDescuentosServiciosExentos
                + totalDescuentosMercanciasExentas,
                decimales,
            )
        )
        ResumenFactura.append(TotalVenta)

        if (
            totalDescuentosServiciosGravados
            + totalDescuentosMercanciasGravadas
            + totalDescuentosServiciosExentos
            + totalDescuentosMercanciasExentas
        ):
            TotalDescuentos = etree.Element("TotalDescuentos")
            TotalDescuentos.text = str(
                round(
                    totalDescuentosServiciosGravados
                    + totalDescuentosMercanciasGravadas
                    + totalDescuentosServiciosExentos
                    + totalDescuentosMercanciasExentas,
                    decimales,
                )
            )
            ResumenFactura.append(TotalDescuentos)

        TotalVentaNeta = etree.Element("TotalVentaNeta")
        TotalVentaNeta.text = str(round(invoice.amount_untaxed, decimales))
        ResumenFactura.append(TotalVentaNeta)

        if totalImpuesto:
            TotalImpuesto = etree.Element("TotalImpuesto")
            # TotalImpuesto debe coincidir con la suma de TotalDesgloseImpuesto
            # Para el caso con exoneración, debe ser el impuesto neto cobrado
            total_impuesto_a_reportar = impuesto_cobrado
            for invoice_tax_line in tax_line_ids:
                total_impuesto_a_reportar += invoice_tax_line.amount
            TotalImpuesto.text = str(round(total_impuesto_a_reportar, decimales))
            ResumenFactura.append(TotalImpuesto)

            if totalIVADevuelto:
                TotalIVADevuelto = etree.Element("TotalIVADevuelto")
                TotalIVADevuelto.text = str(round(totalIVADevuelto, decimales))
                ResumenFactura.append(TotalIVADevuelto)

        if servicio:
            TotalOtrosCargos = etree.Element("TotalOtrosCargos")
            TotalOtrosCargos.text = str(round(totalImpuestoServicio, decimales))
            ResumenFactura.append(TotalOtrosCargos)

        TotalComprobante = etree.Element("TotalComprobante")
        TotalComprobante.text = str(round(invoice.amount_total, decimales))
        ResumenFactura.append(TotalComprobante)

        Documento.append(ResumenFactura)
        if invoice.type == "out_invoice" and invoice.partner_id.extra_node_ids:
            for extra_node in invoice.partner_id.extra_node_ids:
                Nodo = etree.Element(extra_node.node_location.strip())
                node = extra_node.get_node(invoice)
                msg = "\n"
                for e in node:
                    Nodo.append(e)
                    msg += "%s %s\n" % (e.tag, e.text)
                if extra_node.show_in_report:
                    if invoice.comment:
                        invoice.comment += msg
                    else:
                        invoice.comment = msg
            Documento.append(Nodo)

        if invoice.type == "out_refund":
            if invoice.refund_invoice_id.type == "out_invoice":
                tipo = "01"
            elif invoice.refund_invoice_id.type == "out_refund":
                tipo = "03"

            InformacionReferencia = etree.Element("InformacionReferencia")

            TipoDoc = etree.Element("TipoDoc")
            TipoDoc.text = tipo
            InformacionReferencia.append(TipoDoc)

            Numero = etree.Element("Numero")
            Numero.text = (
                invoice.refund_invoice_id.number_electronic or invoice.refund_invoice_id.number
            )
            InformacionReferencia.append(Numero)

            FechaEmision = etree.Element("FechaEmision")
            if not invoice.refund_invoice_id.date_issuance:
                now_utc = datetime.now(pytz.timezone("UTC"))
                now_cr = now_utc.astimezone(pytz.timezone("America/Costa_Rica"))
                invoice.refund_invoice_id.fecha = now_cr.strftime("%Y-%m-%d %H:%M:%S")
                invoice.refund_invoice_id.date_issuance = now_cr.strftime("%Y-%m-%dT%H:%M:%S-06:00")

            FechaEmision.text = invoice.refund_invoice_id.date_issuance
            InformacionReferencia.append(FechaEmision)

            Codigo = etree.Element("Codigo")
            Codigo.text = invoice.reference_code_id.code
            InformacionReferencia.append(Codigo)

            Razon = etree.Element("Razon")
            Razon.text = invoice.name[:180] or "Error en Factura"
            InformacionReferencia.append(Razon)

            Documento.append(InformacionReferencia)

        return Documento

    def _get_xml_FE_NC_ND_44(self, invoice):
        if invoice.type not in ("out_invoice", "out_refund"):
            _logger.error("No es factura de cliente %s", invoice)
            return False

        if not invoice.number:
            _logger.error("Factura sin consecutivo %s", invoice)
            return False

        if not invoice.number.isdigit():
            _logger.error("Error de numeración %s", invoice.number)
            return False

        if len(invoice.number) != 20:
            consecutivo = self._get_consecutivo(invoice)
            if not consecutivo:
                _logger.error("Error de consecutivo %s" % invoice.number)
                return False

            invoice.number = consecutivo

        if not invoice.number_electronic:
            clave = self._get_clave(invoice)
            if not clave:
                _logger.error("Error de clave %s" % invoice)
                return False

            invoice.number_electronic = clave

        if len(invoice.number_electronic) != 50:
            _logger.error("Error de clave %s" % invoice.number_electronic)
            return False

        emisor = invoice.company_id
        receptor = invoice.partner_id

        receptor_valido = self._receptor_segun_numero(receptor, invoice.number)

        # FacturaElectronica 4.4 y Nota de Crédito 4.4
        decimales = 2

        if invoice.type == "out_invoice":
            if receptor_valido:
                documento = "FacturaElectronica"  # Factura Electrónica
                xmlns = (
                    "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/facturaElectronica"
                )
                schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/facturaElectronica  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2024/v4.4/FacturaElectronica_V4.4.xsd"
            else:
                documento = "TiqueteElectronico"  # Tiquete Electrónico
                xmlns = (
                    "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/tiqueteElectronico"
                )
                schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/tiqueteElectronico  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2024/v4.4/TiqueteElectronico_V4.4.xsd"

        elif invoice.type == "out_refund":
            documento = "NotaCreditoElectronica"  # Nota de Crédito
            xmlns = (
                "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/notaCreditoElectronica"
            )
            schemaLocation = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/notaCreditoElectronica  https://www.hacienda.go.cr/ATV/ComprobanteElectronico/docs/esquemas/2024/v4.4/NotaCreditoElectronica_V4.4.xsd"
        else:
            _logger.info("tipo de documento no implementado %s" % invoice.type)
            return False

        xsi = "http://www.w3.org/2001/XMLSchema-instance"
        xsd = "http://www.w3.org/2001/XMLSchema"
        ds = "http://www.w3.org/2000/09/xmldsig#"

        nsmap = {None: xmlns, "xsd": xsd, "xsi": xsi, "ds": ds}
        attrib = {"{" + xsi + "}schemaLocation": schemaLocation}

        Documento = etree.Element(documento, attrib=attrib, nsmap=nsmap)

        # Clave
        Clave = etree.Element("Clave")
        Clave.text = invoice.number_electronic
        Documento.append(Clave)

        # ProveedorSistemas
        ProveedorSistemas = etree.Element("ProveedorSistemas")
        ProveedorSistemas.text = re.sub("[^0-9]", "", emisor.vat or "")
        Documento.append(ProveedorSistemas)

        # CodigoActividadEmisor
        CodigoActividadEmisor = etree.Element("CodigoActividadEmisor")
        if not invoice.company_id.eicr_activity_ids:
            raise UserError(
                _(
                    "The company '%s' has no economic activities configured. "
                    "Please configure at least one economic activity before issuing electronic invoices."
                )
                % (invoice.company_id.name or "")
            )
        CodigoActividadEmisor.text = invoice.company_id.eicr_activity_ids[0].code
        Documento.append(CodigoActividadEmisor)

        # CodigoActividadReceptor
        actividad_receptor = invoice.partner_id._eicr_activity()
        if documento in ["FacturaElectronica", "NotaCreditoElectronica"] and actividad_receptor:
            CodigoActividadReceptor = etree.Element("CodigoActividadReceptor")
            CodigoActividadReceptor.text = actividad_receptor.code
            Documento.append(CodigoActividadReceptor)

        # NumeroConsecutivo
        NumeroConsecutivo = etree.Element("NumeroConsecutivo")
        NumeroConsecutivo.text = invoice.number
        Documento.append(NumeroConsecutivo)

        # FechaEmision
        FechaEmision = etree.Element("FechaEmision")
        FechaEmision.text = datetime.strptime(invoice.fecha, "%Y-%m-%d %H:%M:%S").strftime(
            "%Y-%m-%dT%H:%M:%S"
        )
        Documento.append(FechaEmision)

        # Emisor
        Emisor = etree.Element("Emisor")

        Nombre = etree.Element("Nombre")
        Nombre.text = emisor.name
        Emisor.append(Nombre)

        identificacion = re.sub("[^0-9]", "", emisor.vat or "")

        if not emisor.identification_id:
            raise UserError(
                "Seleccione el tipo de identificación del emisor en el perfil de la compañía"
            )
        elif emisor.identification_id.code == "01" and len(identificacion) != 9:
            raise UserError("La Cédula Física del emisor debe de tener 9 dígitos")
        elif emisor.identification_id.code == "02" and len(identificacion) != 10:
            raise UserError("La Cédula Jurídica del emisor debe de tener 10 dígitos")
        elif emisor.identification_id.code == "03" and not (
            len(identificacion) == 11 or len(identificacion) == 12
        ):
            raise UserError("La identificación DIMEX del emisor debe de tener 11 o 12 dígitos")
        elif emisor.identification_id.code == "04" and len(identificacion) != 10:
            raise UserError("La identificación NITE del emisor debe de tener 10 dígitos")

        Identificacion = etree.Element("Identificacion")

        Tipo = etree.Element("Tipo")
        Tipo.text = emisor.identification_id.code
        Identificacion.append(Tipo)

        Numero = etree.Element("Numero")
        Numero.text = identificacion
        Identificacion.append(Numero)

        Emisor.append(Identificacion)

        if emisor.commercial_name:
            NombreComercial = etree.Element("NombreComercial")
            NombreComercial.text = emisor.commercial_name
            Emisor.append(NombreComercial)

        if not emisor.state_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado la Provincia"
            )
        if not emisor.county_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado el Cantón"
            )
        if not emisor.district_id:
            raise UserError(
                "La dirección del emisor está incompleta, no se ha seleccionado el Distrito"
            )
        if not emisor.street:
            raise UserError(
                "La dirección del emisor está incompleta, no se han digitado las señas de la dirección"
            )

        Ubicacion = etree.Element("Ubicacion")

        Provincia = etree.Element("Provincia")
        Provincia.text = emisor.partner_id.state_id.code
        Ubicacion.append(Provincia)

        Canton = etree.Element("Canton")
        Canton.text = emisor.county_id.code
        Ubicacion.append(Canton)

        Distrito = etree.Element("Distrito")
        Distrito.text = emisor.district_id.code
        Ubicacion.append(Distrito)

        if emisor.neighborhood_id and len(emisor.neighborhood_id.name) >= 5:
            Barrio = etree.Element("Barrio")
            Barrio.text = emisor.neighborhood_id.name
            Ubicacion.append(Barrio)

        OtrasSenas = etree.Element("OtrasSenas")
        OtrasSenas.text = emisor.street or "Sin otras señas"
        Ubicacion.append(OtrasSenas)

        Emisor.append(Ubicacion)

        telefono = emisor.partner_id.phone or emisor.partner_id.mobile
        if telefono:
            telefono = re.sub("[^0-9]", "", telefono)
            if telefono and len(telefono) >= 8 and len(telefono) <= 20:
                Telefono = etree.Element("Telefono")

                CodigoPais = etree.Element("CodigoPais")
                CodigoPais.text = "506"
                Telefono.append(CodigoPais)

                NumTelefono = etree.Element("NumTelefono")
                NumTelefono.text = telefono[:8]

                Telefono.append(NumTelefono)

                Emisor.append(Telefono)

        if not emisor.email or not re.match(
            "^[(a-z0-9\_\-\.)]+@[(a-z0-9\_\-\.)]+\.[(a-z)]{2,15}$", emisor.email.lower()
        ):
            raise UserError("El correo electrónico del emisor es inválido.")

        CorreoElectronico = etree.Element("CorreoElectronico")
        CorreoElectronico.text = emisor.email.lower()
        Emisor.append(CorreoElectronico)

        Documento.append(Emisor)

        # Receptor
        if receptor_valido:
            Receptor = etree.Element("Receptor")

            Nombre = etree.Element("Nombre")
            Nombre.text = receptor.name
            Receptor.append(Nombre)

            identificacion = re.sub("[^0-9]", "", receptor.vat)

            Identificacion = etree.Element("Identificacion")

            Tipo = etree.Element("Tipo")
            Tipo.text = receptor.identification_id.code
            Identificacion.append(Tipo)

            Numero = etree.Element("Numero")
            Numero.text = identificacion
            Identificacion.append(Numero)

            Receptor.append(Identificacion)

            if (
                receptor.state_id
                and receptor.county_id
                and receptor.district_id
                and receptor.street
            ):
                Ubicacion = etree.Element("Ubicacion")

                Provincia = etree.Element("Provincia")
                Provincia.text = receptor.state_id.code
                Ubicacion.append(Provincia)

                Canton = etree.Element("Canton")
                Canton.text = receptor.county_id.code
                Ubicacion.append(Canton)

                Distrito = etree.Element("Distrito")
                Distrito.text = receptor.district_id.code
                Ubicacion.append(Distrito)

                if receptor.neighborhood_id and len(receptor.neighborhood_id.name) >= 5:
                    Barrio = etree.Element("Barrio")
                    Barrio.text = receptor.neighborhood_id.name
                    Ubicacion.append(Barrio)

                OtrasSenas = etree.Element("OtrasSenas")
                OtrasSenas.text = receptor.street
                Ubicacion.append(OtrasSenas)

                Receptor.append(Ubicacion)

            telefono = receptor.phone or receptor.mobile
            if telefono:
                telefono = re.sub("[^0-9]", "", telefono)
                if telefono and len(telefono) >= 8 and len(telefono) <= 20:
                    Telefono = etree.Element("Telefono")

                    CodigoPais = etree.Element("CodigoPais")
                    CodigoPais.text = "506"
                    Telefono.append(CodigoPais)

                    NumTelefono = etree.Element("NumTelefono")
                    NumTelefono.text = telefono[:8]
                    Telefono.append(NumTelefono)

                    Receptor.append(Telefono)

            if receptor.email and re.match(
                "^[(a-z0-9\_\-\.)]+@[(a-z0-9\_\-\.)]+\.[(a-z)]{2,15}$", receptor.email.lower()
            ):
                CorreoElectronico = etree.Element("CorreoElectronico")
                CorreoElectronico.text = receptor.email
                Receptor.append(CorreoElectronico)

            Documento.append(Receptor)

        # Condicion Venta
        CondicionVenta = etree.Element("CondicionVenta")
        if (
            invoice.payment_term_id
            and len(invoice.payment_term_id.line_ids) > 0
            and invoice.payment_term_id.line_ids[0].value == "balance"
            and invoice.payment_term_id.line_ids[0].days > 0
        ):
            CondicionVenta.text = "02"
            Documento.append(CondicionVenta)

            PlazoCredito = etree.Element("PlazoCredito")
            timedelta(7)
            fecha_de_factura = datetime.strptime(invoice.date_invoice, "%Y-%m-%d")
            fecha_de_vencimiento = datetime.strptime(invoice.date_due, "%Y-%m-%d")
            PlazoCredito.text = str(abs((fecha_de_vencimiento - fecha_de_factura).days))
            Documento.append(PlazoCredito)
        else:
            CondicionVenta.text = "01"
            Documento.append(CondicionVenta)

        # DetalleServicio
        DetalleServicio = etree.Element("DetalleServicio")

        totalServiciosGravados = round(0.00, decimales)
        totalServiciosExentos = round(0.00, decimales)
        totalServExonerado = round(0.00, decimales)
        totalServNoSujeto = round(0.00, decimales)
        totalMercanciasGravadas = round(0.00, decimales)
        totalMercanciasExentas = round(0.00, decimales)
        totalMercExonerada = round(0.00, decimales)
        totalMercNoSujeta = round(0.00, decimales)

        totalGravado = round(0.00, decimales)
        totalExento = round(0.00, decimales)
        totalExonerado = round(0.00, decimales)
        totalNoSujeto = round(0.00, decimales)

        totalVenta = round(0.00, decimales)

        totalDescuentos = round(0.00, decimales)

        totalDescuentosServiciosGravados = round(0.00, decimales)
        totalDescuentosServiciosExentos = round(0.00, decimales)
        totalDescuentosServiciosExonerados = round(0.00, decimales)
        totalDescuentosServiciosNoSujeto = round(0.00, decimales)
        totalDescuentosMercanciasGravadas = round(0.00, decimales)
        totalDescuentosMercanciasExentas = round(0.00, decimales)
        totalDescuentosMercanciasExoneradas = round(0.00, decimales)
        totalDescuentosMercanciasNoSujeta = round(0.00, decimales)

        totalImpuesto = round(0.00, decimales)
        totalExonerado = round(0.00, decimales)

        impuestoIVADevuelto = self.env["account.tax"].search(
            [
                ("tax_code", "=", "01"),
                ("iva_tax_code", "=", "04"),
                ("type_tax_use", "=", "sale"),
                ("amount", "=", -4),
                ("company_id", "=", invoice.company_id.id),
            ]
        )
        totalIVADevuelto = 0.0

        # El cargo de servicio de mesa se aplica al total de la factura
        # pueden ser varios: uno de ventas y otro de compras, y el cron ve los de todas las compañías
        servicio_de_mesa_tax = self.env["account.tax"].search([("tax_code", "=", "service")])
        es_servicio_de_mesa = (
            True
            if servicio_de_mesa_tax & invoice.invoice_line_ids.mapped("invoice_line_tax_ids")
            else False
        )
        totalImpuestoServicio = 0.0

        for indice, linea in enumerate(invoice.invoice_line_ids.sorted(lambda l: l.sequence)):
            es_servicio = linea.product_id and linea.product_id.type == "service"
            es_mercancia = not es_servicio

            # Clasificamos:
            # No Sujeto: No IVA o IVA == 0 -> no_sujeto
            # Exento: IVA configurado con tarifa exenta (iva_tax_code == "10")
            # Gravado: IVA > 0 -> grabado
            # Exonerado: IVA > 0 + deducción (IVA < 0) -> exonerado

            linea_iva = linea.invoice_line_tax_ids.filtered(
                lambda tax_id: tax_id.tax_code == "01"
                and tax_id.amount >= 0
                and not tax_id.has_exoneration
            )
            linea_iva_exoneracion = linea.invoice_line_tax_ids.filtered(
                lambda tax_id: tax_id.amount < 0 and tax_id.has_exoneration
            )

            if len(linea_iva) > 1:
                raise UserError(
                    "El producto %s solo debe tener una entrada de IVA asociada" % linea.name[:200]
                )
            if len(linea_iva_exoneracion) > 1:
                raise UserError(
                    "El producto %s solo debe tener una entrada de IVA exonerada asociada"
                    % linea.name[:200]
                )
            if linea_iva_exoneracion and not linea.exoneration_id:
                raise UserError(
                    "El producto %s debe tener una exoneración asociada" % linea.name[:200]
                )

            # Determinar si tiene IVA configurado
            tiene_iva_configurado = len(linea_iva) > 0

            if not tiene_iva_configurado:
                # No Sujeto: Sin IVA configurado
                es_no_sujeto = True
                es_exento = False
                es_gravado = False
                es_exonerado = False
            elif linea_iva.iva_tax_code == "10":
                # Exento: Tarifa Exenta específica (código 10)
                es_no_sujeto = False
                es_exento = True
                es_gravado = False
                es_exonerado = False
            elif linea_iva.amount == 0:
                # No Sujeto: IVA configurado al 0% (código 01)
                es_no_sujeto = True
                es_exento = False
                es_gravado = False
                es_exonerado = False
            elif linea_iva.amount > 0:
                # Gravado: IVA > 0
                es_no_sujeto = False
                es_exento = False
                es_gravado = True
                if linea_iva_exoneracion:
                    # Exonerado: IVA > 0 + deducción (IVA < 0)
                    es_exonerado = True
                else:
                    es_exonerado = False
            else:
                # Caso no esperado
                es_no_sujeto = False
                es_exento = False
                es_gravado = False
                es_exonerado = False

            # Porcentaje de exoneración sobre la tarifa (solo aplica si es_exonerado True)
            ratio_exoneracion = 0.0
            if "es_exonerado" in locals() and es_exonerado and linea_iva and linea_iva_exoneracion:
                try:
                    ratio_exoneracion = abs(linea_iva_exoneracion.amount) / (
                        linea_iva.amount or 1.0
                    )
                except Exception:
                    ratio_exoneracion = 0.0
                if ratio_exoneracion < 0:
                    ratio_exoneracion = 0.0
                if ratio_exoneracion > 1:
                    ratio_exoneracion = 1.0

            # Contruimos el XML
            LineaDetalle = etree.Element("LineaDetalle")

            NumeroLinea = etree.Element("NumeroLinea")
            NumeroLinea.text = "%s" % (indice + 1)
            LineaDetalle.append(NumeroLinea)

            CodigoCABYS = etree.Element("CodigoCABYS")
            if linea.product_id and linea.product_id.cabys_code:
                CodigoCABYS.text = linea.product_id.cabys_code
            elif linea.product_id.categ_id and linea.product_id.categ_id.cabys_code:
                CodigoCABYS.text = linea.product_id.categ_id.cabys_code
            elif invoice.company_id.cabys_product_id:
                CodigoCABYS.text = invoice.company_id.cabys_product_id.codigo
            else:
                raise UserError(
                    "No se ha seleccionado un código Cabys para [%s]" % linea.name[:200]
                )
            LineaDetalle.append(CodigoCABYS)

            if linea.product_id.default_code:
                CodigoComercial = etree.Element("CodigoComercial")

                Tipo = etree.Element("Tipo")
                Tipo.text = "04"  # Código de uso interno
                CodigoComercial.append(Tipo)

                Codigo = etree.Element("Codigo")
                Codigo.text = linea.product_id.default_code
                CodigoComercial.append(Codigo)

                LineaDetalle.append(CodigoComercial)

            Cantidad = etree.Element("Cantidad")
            Cantidad.text = str(linea.quantity)
            LineaDetalle.append(Cantidad)

            UnidadMedida = etree.Element("UnidadMedida")
            UnidadMedida.text = "Sp" if es_servicio else "Unid"

            LineaDetalle.append(UnidadMedida)

            Detalle = etree.Element("Detalle")
            Detalle.text = linea.name[:200]
            LineaDetalle.append(Detalle)

            PrecioUnitario = etree.Element("PrecioUnitario")
            PrecioUnitario.text = str(round(linea.price_unit, decimales))
            LineaDetalle.append(PrecioUnitario)

            MontoTotal = etree.Element("MontoTotal")
            montoTotal = round(linea.price_unit, decimales) * round(linea.quantity, decimales)
            MontoTotal.text = str(round(montoTotal, decimales))

            LineaDetalle.append(MontoTotal)

            if linea.discount:
                Descuento = etree.Element("Descuento")

                MontoDescuento = etree.Element("MontoDescuento")
                montoDescuento = round(
                    round(montoTotal, decimales) - round(linea.price_subtotal, decimales), decimales
                )

                if es_no_sujeto:
                    # Incluye productos sin IVA y productos con IVA al 0%
                    if es_servicio:
                        totalDescuentosServiciosNoSujeto += montoDescuento
                    elif es_mercancia:
                        totalDescuentosMercanciasNoSujeta += montoDescuento
                elif es_exonerado:
                    # Se reparte el descuento proporcionalmente entre la parte exonerada y la parte gravada
                    descuento_exonerado = round(montoDescuento * ratio_exoneracion, decimales)
                    descuento_gravado = round(montoDescuento - descuento_exonerado, decimales)
                    if es_servicio:
                        totalDescuentosServiciosExonerados += descuento_exonerado
                        totalDescuentosServiciosGravados += descuento_gravado
                    elif es_mercancia:
                        totalDescuentosMercanciasExoneradas += descuento_exonerado
                        totalDescuentosMercanciasGravadas += descuento_gravado
                elif es_gravado:
                    if es_servicio:
                        totalDescuentosServiciosGravados += montoDescuento
                    elif es_mercancia:
                        totalDescuentosMercanciasGravadas += montoDescuento

                MontoDescuento.text = str(montoDescuento)
                Descuento.append(MontoDescuento)

                CodigoDescuento = etree.Element("CodigoDescuento")
                CodigoDescuento.text = "07"
                Descuento.append(CodigoDescuento)

                NaturalezaDescuento = etree.Element("NaturalezaDescuento")
                NaturalezaDescuento.text = "Descuento Comercial"
                Descuento.append(NaturalezaDescuento)

                LineaDetalle.append(Descuento)

            SubTotal = etree.Element("SubTotal")
            SubTotal.text = str(round(linea.price_subtotal, decimales))
            LineaDetalle.append(SubTotal)

            BaseImponible = etree.Element("BaseImponible")
            BaseImponible.text = str(round(linea.price_subtotal, decimales))
            LineaDetalle.append(BaseImponible)

            impuestos = linea.invoice_line_tax_ids - servicio_de_mesa_tax - impuestoIVADevuelto
            monto_exoneracion_linea = 0
            monto_impuestos = 0

            total_impuestos_linea = 0
            total_exonerado_linea = 0

            monto_iva = 0.0
            monto_exonerado = 0.0

            # Acumular totales según clasificación para ResumenFactura
            if es_no_sujeto:
                if es_servicio:
                    totalServNoSujeto += linea.price_subtotal
                elif es_mercancia:
                    totalMercNoSujeta += linea.price_subtotal

                if not tiene_iva_configurado:
                    # Sin impuestos configurados: agregar bloque obligatorio de IVA 0%
                    Impuesto = etree.Element("Impuesto")

                    Codigo = etree.Element("Codigo")
                    Codigo.text = "01"  # IVA
                    Impuesto.append(Codigo)

                    CodigoTarifaIVA = etree.Element("CodigoTarifaIVA")
                    CodigoTarifaIVA.text = "01"  # 0%
                    Impuesto.append(CodigoTarifaIVA)

                    Tarifa = etree.Element("Tarifa")
                    Tarifa.text = "0.0"
                    Impuesto.append(Tarifa)

                    Monto = etree.Element("Monto")
                    Monto.text = "0.0"
                    Impuesto.append(Monto)

                    LineaDetalle.append(Impuesto)

                    ImpuestoAsumidoEmisorFabrica = etree.Element("ImpuestoAsumidoEmisorFabrica")
                    ImpuestoAsumidoEmisorFabrica.text = "0"
                    LineaDetalle.append(ImpuestoAsumidoEmisorFabrica)

                    ImpuestoNeto = etree.Element("ImpuestoNeto")
                    ImpuestoNeto.text = "0.0"
                    LineaDetalle.append(ImpuestoNeto)
            elif es_exento:
                if es_servicio:
                    totalServiciosExentos += linea.price_subtotal
                elif es_mercancia:
                    totalMercanciasExentas += linea.price_subtotal

            # Incluir elemento <Impuesto> si hay IVA configurado (incluso si amount == 0)
            if tiene_iva_configurado:
                Impuesto = etree.Element("Impuesto")

                Codigo = etree.Element("Codigo")
                Codigo.text = linea_iva.tax_code
                Impuesto.append(Codigo)

                CodigoTarifaIVA = etree.Element("CodigoTarifaIVA")
                CodigoTarifaIVA.text = linea_iva.iva_tax_code
                Impuesto.append(CodigoTarifaIVA)

                Tarifa = etree.Element("Tarifa")
                Tarifa.text = str(round(linea_iva.amount, decimales))
                Impuesto.append(Tarifa)

                monto_iva = round(linea.price_subtotal * linea_iva.amount / 100.00, decimales)
                total_impuestos_linea += monto_iva

                Monto = etree.Element("Monto")
                Monto.text = str(round(monto_iva, decimales))
                Impuesto.append(Monto)

                if es_exonerado:
                    monto_exonerado = round(
                        linea.price_subtotal * linea_iva_exoneracion.amount / 100.00, decimales
                    )
                    total_exonerado_linea += monto_exonerado
                    Exoneracion = etree.Element("Exoneracion")

                    TipoDocumentoEX1 = etree.Element("TipoDocumentoEX1")
                    TipoDocumentoEX1.text = linea.exoneration_id.tipo_documento_id.code
                    Exoneracion.append(TipoDocumentoEX1)

                    NumeroDocumento = etree.Element("NumeroDocumento")
                    NumeroDocumento.text = linea.exoneration_id.name
                    Exoneracion.append(NumeroDocumento)

                    Articulo = etree.Element("Articulo")
                    Articulo.text = "1"
                    Exoneracion.append(Articulo)

                    Inciso = etree.Element("Inciso")
                    Inciso.text = "0"
                    Exoneracion.append(Inciso)

                    NombreInstitucion = etree.Element("NombreInstitucion")
                    NombreInstitucion.text = linea.exoneration_id.nombre_institucion_id.code
                    Exoneracion.append(NombreInstitucion)

                    FechaEmisionEX = etree.Element("FechaEmisionEX")
                    fecha_emision = datetime.strptime(
                        linea.exoneration_id.fecha_emision, "%Y-%m-%d"
                    )
                    FechaEmisionEX.text = fecha_emision.strftime("%Y-%m-%dT%H:%M:%S")
                    Exoneracion.append(FechaEmisionEX)

                    TarifaExonerada = etree.Element("TarifaExonerada")
                    TarifaExonerada.text = str(int(linea.exoneration_id.percentage_exoneration))
                    Exoneracion.append(TarifaExonerada)

                    MontoExoneracion = etree.Element("MontoExoneracion")
                    MontoExoneracion.text = str(round(abs(monto_exonerado), decimales))
                    Exoneracion.append(MontoExoneracion)
                    Impuesto.append(Exoneracion)

                LineaDetalle.append(Impuesto)

                # Nota: es_exento ya no se usa en v4.4, productos con IVA 0% son es_no_sujeto
                if es_exonerado:
                    # Se reparte la base imponible entre Gravado y Exonerado según porcentaje de exoneración de la tarifa
                    base_linea = linea.price_unit * linea.quantity
                    base_exonerada = round(base_linea * ratio_exoneracion, decimales)
                    base_gravada = round(base_linea - base_exonerada, decimales)
                    if es_servicio:
                        totalServExonerado += base_exonerada
                        totalServiciosGravados += base_gravada
                    elif es_mercancia:
                        totalMercExonerada += base_exonerada
                        totalMercanciasGravadas += base_gravada
                elif es_gravado:
                    if es_servicio:
                        serviciosGravados = linea.price_unit * linea.quantity
                        totalServiciosGravados += serviciosGravados
                        # totalServiciosGravados += linea.price_subtotal
                    elif es_mercancia:
                        mercanciasGravadas = linea.price_unit * linea.quantity
                        totalMercanciasGravadas += mercanciasGravadas
                        # totalMercanciasGravadas += linea.price_subtotal

                # ImpuestoAsumidoEmisorFabrica e ImpuestoNeto se incluyen SIEMPRE que hay elemento Impuesto
                # En v4.4, el elemento Impuesto es obligatorio para todas las líneas, incluso con tarifa 0%
                impuesto_neto = monto_iva + monto_exonerado

                ImpuestoAsumidoEmisorFabrica = etree.Element("ImpuestoAsumidoEmisorFabrica")
                ImpuestoAsumidoEmisorFabrica.text = "0"
                LineaDetalle.append(ImpuestoAsumidoEmisorFabrica)

                ImpuestoNeto = etree.Element("ImpuestoNeto")
                ImpuestoNeto.text = str(round(impuesto_neto, decimales))
                LineaDetalle.append(ImpuestoNeto)

            ivaDevuelto = abs(
                sum(
                    linea.invoice_line_tax_ids.filtered(lambda t: t == impuestoIVADevuelto).mapped(
                        lambda t: round(linea.price_subtotal * t.amount / 100.00, decimales)
                    )
                )
            )

            MontoTotalLinea = etree.Element("MontoTotalLinea")
            montoTotalLinea = linea.price_total + ivaDevuelto
            totalIVADevuelto += ivaDevuelto
            if servicio_de_mesa_tax & linea.invoice_line_tax_ids:
                _logger.info("mndl %s" % montoTotalLinea)
                deduccion = (
                    montoTotalLinea
                    * 10.0
                    / (100.0 + sum(linea.invoice_line_tax_ids.mapped("amount")))
                )
                _logger.info("mndl %s" % deduccion)
                montoTotalLinea -= deduccion
                _logger.info("mndl %s" % montoTotalLinea)
                totalImpuestoServicio += deduccion
            MontoTotalLinea.text = str(round(montoTotalLinea, decimales))
            LineaDetalle.append(MontoTotalLinea)

            DetalleServicio.append(LineaDetalle)

            totalImpuesto += total_impuestos_linea
            totalExonerado += total_exonerado_linea

        Documento.append(DetalleServicio)

        if es_servicio_de_mesa:
            # Otros Cargos
            OtrosCargos = etree.Element("OtrosCargos")

            TipoDocumento = etree.Element("TipoDocumento")
            TipoDocumento.text = "06"
            OtrosCargos.append(TipoDocumento)

            Detalle = etree.Element("Detalle")
            Detalle.text = "Cargo de Servicio (10%)"
            OtrosCargos.append(Detalle)

            Porcentaje = etree.Element("Porcentaje")
            Porcentaje.text = "10.0"
            OtrosCargos.append(Porcentaje)

            MontoCargo = etree.Element("MontoCargo")
            MontoCargo.text = str(round(totalImpuestoServicio, decimales))
            OtrosCargos.append(MontoCargo)

            Documento.append(OtrosCargos)

        # ResumenFactura
        ResumenFactura = etree.Element("ResumenFactura")

        CodigoTipoMoneda = etree.Element("CodigoTipoMoneda")

        CodigoMoneda = etree.Element("CodigoMoneda")
        CodigoMoneda.text = invoice.currency_id.name
        CodigoTipoMoneda.append(CodigoMoneda)

        TipoCambio = etree.Element("TipoCambio")
        TipoCambio.text = str(round(1.0 / invoice.currency_id.rate, decimales))
        CodigoTipoMoneda.append(TipoCambio)

        ResumenFactura.append(CodigoTipoMoneda)

        if totalServiciosGravados:
            TotalServGravados = etree.Element("TotalServGravados")
            # TotalServGravados.text = str(round(totalServiciosGravados + totalDescuentosServiciosGravados, decimales))
            TotalServGravados.text = str(round(totalServiciosGravados, decimales))
            ResumenFactura.append(TotalServGravados)

        if totalServiciosExentos:
            TotalServExentos = etree.Element("TotalServExentos")
            # TotalServExentos.text = str(round(totalServiciosExentos + totalDescuentosServiciosExentos, decimales))
            TotalServExentos.text = str(round(totalServiciosExentos, decimales))
            ResumenFactura.append(TotalServExentos)

        if totalServExonerado:
            TotalServExonerado = etree.Element("TotalServExonerado")
            # TotalServExonerado.text = str(round(totalServExonerado + totalDescuentosServiciosExonerados, decimales))
            TotalServExonerado.text = str(round(totalServExonerado, decimales))
            ResumenFactura.append(TotalServExonerado)

        if totalServNoSujeto:
            TotalServNoSujeto = etree.Element("TotalServNoSujeto")
            # TotalServNoSujeto.text = str(round(totalServNoSujeto + totalDescuentosServiciosNoSujeto, decimales))
            TotalServNoSujeto.text = str(round(totalServNoSujeto, decimales))

            ResumenFactura.append(TotalServNoSujeto)

        if totalMercanciasGravadas:
            TotalMercanciasGravadas = etree.Element("TotalMercanciasGravadas")
            TotalMercanciasGravadas.text = str(round(totalMercanciasGravadas, decimales))
            # TotalMercanciasGravadas.text = str(
            #     round(totalMercanciasGravadas + totalDescuentosMercanciasGravadas, decimales)
            # )
            ResumenFactura.append(TotalMercanciasGravadas)

        if totalMercanciasExentas:
            TotalMercanciasExentas = etree.Element("TotalMercanciasExentas")
            TotalMercanciasExentas.text = str(round(totalMercanciasExentas, decimales))
            # TotalMercanciasExentas.text = str(
            #     round(totalMercanciasExentas + totalDescuentosMercanciasExentas, decimales)
            # )
            ResumenFactura.append(TotalMercanciasExentas)

        if totalMercExonerada:
            TotalMercExonerada = etree.Element("TotalMercExonerada")
            TotalMercExonerada.text = str(round(totalMercExonerada, decimales))
            # TotalMercExonerada.text = str(round(totalMercExonerada + totalDescuentosMercanciasExoneradas, decimales))
            ResumenFactura.append(TotalMercExonerada)

        if totalMercNoSujeta:
            TotalMercNoSujeta = etree.Element("TotalMercNoSujeta")
            TotalMercNoSujeta.text = str(round(totalMercNoSujeta, decimales))
            # TotalMercNoSujeta.text = str(round(totalMercNoSujeta + totalDescuentosMercanciasNoSujeta, decimales))
            ResumenFactura.append(TotalMercNoSujeta)

        # total_gravado = totalServiciosGravados + totalDescuentosServiciosGravados+ totalMercanciasGravadas + totalDescuentosMercanciasGravadas
        total_gravado = totalServiciosGravados + totalMercanciasGravadas
        if total_gravado:
            TotalGravado = etree.Element("TotalGravado")
            TotalGravado.text = str(
                round(
                    total_gravado,
                    decimales,
                )
            )
            ResumenFactura.append(TotalGravado)

        total_exento = totalServiciosExentos + totalMercanciasExentas
        if total_exento:
            TotalExento = etree.Element("TotalExento")
            TotalExento.text = str(
                round(
                    total_exento,
                    decimales,
                )
            )
            ResumenFactura.append(TotalExento)

        total_exonerado = totalServExonerado + totalMercExonerada
        if total_exonerado:
            TotalExonerado = etree.Element("TotalExonerado")
            TotalExonerado.text = str(
                round(
                    total_exonerado,
                    decimales,
                )
            )
            ResumenFactura.append(TotalExonerado)

        total_no_sujeto = (
            totalServNoSujeto
            + totalDescuentosServiciosNoSujeto
            + totalMercNoSujeta
            + totalDescuentosMercanciasNoSujeta
        )
        if total_no_sujeto:
            TotalNoSujeto = etree.Element("TotalNoSujeto")
            TotalNoSujeto.text = str(
                round(
                    total_no_sujeto,
                    decimales,
                )
            )
            ResumenFactura.append(TotalNoSujeto)

        total_venta = total_gravado + total_exento + total_exonerado + total_no_sujeto

        TotalVenta = etree.Element("TotalVenta")
        TotalVenta.text = str(
            round(
                total_venta,
                decimales,
            )
        )
        ResumenFactura.append(TotalVenta)

        total_descuentos = (
            totalDescuentosServiciosGravados
            + totalDescuentosServiciosExentos
            + totalDescuentosServiciosExonerados
            + totalDescuentosServiciosNoSujeto
            + totalDescuentosMercanciasGravadas
            + totalDescuentosMercanciasExentas
            + totalDescuentosMercanciasExoneradas
            + totalDescuentosMercanciasNoSujeta
        )

        if total_descuentos:
            TotalDescuentos = etree.Element("TotalDescuentos")
            TotalDescuentos.text = str(round(total_descuentos, decimales))
            ResumenFactura.append(TotalDescuentos)

        total_venta_neta = total_venta - total_descuentos

        TotalVentaNeta = etree.Element("TotalVentaNeta")
        TotalVentaNeta.text = str(round(total_venta_neta, decimales))
        ResumenFactura.append(TotalVentaNeta)

        # TotalDesgloseImpuesto

        if (totalImpuesto + totalExonerado) > 0:
            linea_invoice_iva = invoice.tax_line_ids.filtered(
                lambda invoice_tax_id: invoice_tax_id.tax_id.tax_code == "01"
                and invoice_tax_id.tax_id.amount >= 0
                and not invoice_tax_id.tax_id.has_exoneration
            )
            linea_invoice_iva_exoneracion = invoice.tax_line_ids.filtered(
                lambda invoice_tax_id: invoice_tax_id.tax_id.amount < 0
                and invoice_tax_id.tax_id.has_exoneration
            )

            monto_impuesto = linea_invoice_iva.amount
            monto_exonerado = (
                linea_invoice_iva_exoneracion.amount if linea_invoice_iva_exoneracion else 0.0
            )
            impuesto_cobrado = monto_impuesto + monto_exonerado

            if impuesto_cobrado >= 0:
                TotalDesgloseImpuesto = etree.Element("TotalDesgloseImpuesto")

                Codigo = etree.Element("Codigo")
                Codigo.text = linea_invoice_iva.tax_id.tax_code
                TotalDesgloseImpuesto.append(Codigo)

                if linea_invoice_iva.tax_id.tax_code == "01":
                    CodigoTarifaIVA = etree.Element("CodigoTarifaIVA")
                    CodigoTarifaIVA.text = linea_invoice_iva.tax_id.iva_tax_code
                    TotalDesgloseImpuesto.append(CodigoTarifaIVA)

                TotalMontoImpuesto = etree.Element("TotalMontoImpuesto")
                TotalMontoImpuesto.text = str(round(impuesto_cobrado, decimales))
                TotalDesgloseImpuesto.append(TotalMontoImpuesto)

                ResumenFactura.append(TotalDesgloseImpuesto)

            # El resto de impuestos
            tax_line_ids = invoice.tax_line_ids - linea_invoice_iva - linea_invoice_iva_exoneracion
            tax_line_ids = tax_line_ids.filtered(lambda tax_line_id: tax_line_id.amount > 0)

            for invoice_tax_line in tax_line_ids:
                if impuesto_cobrado >= 0:
                    TotalDesgloseImpuesto = etree.Element("TotalDesgloseImpuesto")

                    Codigo = etree.Element("Codigo")
                    Codigo.text = invoice_tax_line.tax_id.tax_code
                    TotalDesgloseImpuesto.append(Codigo)

                    if invoice_tax_line.tax_id.tax_code == "01":
                        CodigoTarifaIVA = etree.Element("CodigoTarifaIVA")
                        CodigoTarifaIVA.text = invoice_tax_line.tax_id.iva_tax_code
                        TotalDesgloseImpuesto.append(CodigoTarifaIVA)

                    TotalMontoImpuesto = etree.Element("TotalMontoImpuesto")
                    TotalMontoImpuesto.text = str(round(invoice_tax_line.amount_total, decimales))
                    TotalDesgloseImpuesto.append(TotalMontoImpuesto)

                    ResumenFactura.append(TotalDesgloseImpuesto)

            TotalImpuesto = etree.Element("TotalImpuesto")
            # TotalImpuesto debe coincidir con la suma de TotalDesgloseImpuesto
            # Para el caso con exoneración, debe ser el impuesto neto cobrado
            total_impuesto_a_reportar = impuesto_cobrado
            for invoice_tax_line in tax_line_ids:
                total_impuesto_a_reportar += invoice_tax_line.amount
            TotalImpuesto.text = str(round(total_impuesto_a_reportar, decimales))
            ResumenFactura.append(TotalImpuesto)

            TotalImpAsumEmisorFabrica = etree.Element("TotalImpAsumEmisorFabrica")
            TotalImpAsumEmisorFabrica.text = "0"
            ResumenFactura.append(TotalImpAsumEmisorFabrica)

            if totalIVADevuelto:
                TotalIVADevuelto = etree.Element("TotalIVADevuelto")
                TotalIVADevuelto.text = str(round(totalIVADevuelto, decimales))
                ResumenFactura.append(TotalIVADevuelto)

        if es_servicio_de_mesa:
            TotalOtrosCargos = etree.Element("TotalOtrosCargos")
            TotalOtrosCargos.text = str(round(totalImpuestoServicio, decimales))
            ResumenFactura.append(TotalOtrosCargos)

        # MedioPago
        # Este campo es de carácter obligatorio en todos los casos,
        # excepto cuando se utilice en el campo condición de la venta,
        # los códigos 02, 08 y 10, correspondientes a crédito.
        # 02 Credito
        # 08 Servicios prestados al Estado
        # 10 Venta a crédito en IVA hasta 90 días (Artículo 27 LIVA)
        if CondicionVenta.text not in ["02", "08", "10"]:
            # MedioPago
            MedioPago = etree.Element("MedioPago")

            # TipoMedioPago -> MedioPago
            TipoMedioPago = etree.Element("TipoMedioPago")
            TipoMedioPago.text = (
                invoice.payment_methods_id.sequence if invoice.payment_methods_id else "01"
            )
            MedioPago.append(TipoMedioPago)

            # MedioPagoOtros
            # Será obligatorio en caso de utilizar el código 99 de
            # Otros" de la nota 6. Se debe describir puntualmente
            # el medio de pago utilizado
            if invoice.payment_methods_id.sequence in ["99"]:
                # MedioPagoOtros -> MedioPago
                MedioPagoOtros = etree.Element("MedioPagoOtros")
                MedioPagoOtros.text = "Otros"
                MedioPago.append(MedioPagoOtros)

            # TotalMedioPago
            # Se deberá detallar el monto correspondiente al tipo
            # de pago seleccionado. Se volverá obligatorio
            # cuando se utilice más de un medio de pago.
            # TODO: utilizar más de un medio de pago.
            #  -> disabled for now
            # TotalMedioPago -> MedioPago
            # TotalMedioPago = etree.Element("TotalMedioPago")
            # TotalMedioPago.text = "abc"
            # MedioPago.append(TotalMedioPago)

            # MedioPago -> ResumenFactura
            ResumenFactura.append(MedioPago)

        TotalComprobante = etree.Element("TotalComprobante")
        TotalComprobante.text = str(round(invoice.amount_total, decimales))
        ResumenFactura.append(TotalComprobante)

        Documento.append(ResumenFactura)

        # Fin de XML

        if invoice.type == "out_invoice" and invoice.partner_id.extra_node_ids:
            for extra_node in invoice.partner_id.extra_node_ids:
                Nodo = etree.Element(extra_node.node_location.strip())
                node = extra_node.get_node(invoice)
                msg = "\n"
                for e in node:
                    Nodo.append(e)
                    msg += "%s %s\n" % (e.tag, e.text)
                if extra_node.show_in_report:
                    if invoice.comment:
                        invoice.comment += msg
                    else:
                        invoice.comment = msg
            Documento.append(Nodo)

        if invoice.type == "out_refund":
            if invoice.refund_invoice_id.type == "out_invoice":
                tipo = "01"
            elif invoice.refund_invoice_id.type == "out_refund":
                tipo = "03"

            InformacionReferencia = etree.Element("InformacionReferencia")

            TipoDocIR = etree.Element("TipoDocIR")
            TipoDocIR.text = tipo
            InformacionReferencia.append(TipoDocIR)

            Numero = etree.Element("Numero")
            Numero.text = (
                invoice.refund_invoice_id.number_electronic or invoice.refund_invoice_id.number
            )
            InformacionReferencia.append(Numero)

            FechaEmisionIR = etree.Element("FechaEmisionIR")
            if not invoice.refund_invoice_id.date_issuance:
                now_utc = datetime.now(pytz.timezone("UTC"))
                now_cr = now_utc.astimezone(pytz.timezone("America/Costa_Rica"))
                invoice.refund_invoice_id.fecha = now_cr.strftime("%Y-%m-%d %H:%M:%S")
                invoice.refund_invoice_id.date_issuance = now_cr.strftime("%Y-%m-%dT%H:%M:%S-06:00")

            FechaEmisionIR.text = invoice.refund_invoice_id.date_issuance
            InformacionReferencia.append(FechaEmisionIR)

            Codigo = etree.Element("Codigo")
            Codigo.text = invoice.reference_code_id.code
            InformacionReferencia.append(Codigo)

            Razon = etree.Element("Razon")
            Razon.text = invoice.name[:180] or "Error en Factura"
            InformacionReferencia.append(Razon)

            Documento.append(InformacionReferencia)

        return Documento

    def _llave_para_firmar(self, llave, pin, directorio):
        """Deja la llave criptográfica en un PKCS#12 que el firmador puede abrir. Devuelve (archivo, contraseña).

        Hacienda entrega ahora las llaves cifradas con AES-256. El Java 8 de la imagen de Odoo 11 solo abre las
        anteriores (RC2/3DES). openssl abre las dos, así que se pasa siempre al formato anterior, con una contraseña de
        un solo uso: el PIN no llega a la lista de procesos y la llave nunca queda sin cifrar en el disco."""
        original, abierta, convertida = [
            os.path.join(directorio, nombre) for nombre in ("llave.p12", "llave.pem", "llave_java.p12")
        ]
        with open(original, "wb") as archivo:
            archivo.write(llave)
        clave = uuid.uuid4().hex

        def openssl(*argumentos):
            return subprocess.run(
                ("openssl", "pkcs12", "-passout", "env:EICR_CLAVE") + argumentos,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=dict(os.environ, EICR_PIN=pin, EICR_CLAVE=clave),
                timeout=60,
            )

        try:
            # OpenSSL 3 solo abre las llaves RC2 con -legacy; OpenSSL 1.1 no conoce esa opción
            for extra in ((), ("-legacy",)):
                proceso = openssl("-in", original, "-passin", "env:EICR_PIN", "-out", abierta, *extra)
                if proceso.returncode == 0:
                    break
                if b"invalid password" in proceso.stderr:
                    raise UserError("El PIN no abre la llave criptográfica.")
            else:
                raise UserError("La llave criptográfica no es un archivo .p12 válido.")
            proceso = openssl("-export", "-in", abierta, "-passin", "env:EICR_CLAVE", "-out", convertida,
                              "-keypbe", "PBE-SHA1-3DES", "-certpbe", "PBE-SHA1-3DES", "-macalg", "sha1")
        except (OSError, subprocess.TimeoutExpired) as e:
            # sin openssl queda lo de antes: el firmador abre las llaves anteriores
            _logger.warning("No se pudo usar openssl, se firma con la llave original: %s", e)
            return original, pin
        if proceso.returncode:
            _logger.warning("openssl no pudo convertir la llave, se firma con la original: %s", proceso.stderr)
            return original, pin
        return convertida, clave

    def _tiene_firma(self, xml):
        try:
            firma = etree.fromstring(xml).find(".//{http://www.w3.org/2000/09/xmldsig#}SignatureValue")
        except etree.XMLSyntaxError:
            return False
        return firma is not None and bool((firma.text or "").strip())

    def _causa_sin_firma(self, salida):
        """La salida del firmador, en palabras que el usuario puede usar."""

        def fecha(texto):  # TUE OCT 13 20:58:25 UTC 2026
            partes = texto.split()
            meses = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
            if len(partes) == 6 and partes[1] in meses:
                return "%s/%02d/%s" % (partes[2], meses.index(partes[1]) + 1, partes[5])
            return texto.strip()

        vigencia = re.search(r"only valid between (.+) and (.+)", salida)
        if vigencia:
            desde, hasta = fecha(vigencia.group(1)), fecha(vigencia.group(2))
            return "La llave criptográfica no está vigente: vale del %s al %s." % (desde, hasta)
        errores = re.findall(r"^(?:Caused by: )?([\w.]+(?:Exception|Error)\b.*)$", salida, re.MULTILINE)
        return "El firmador respondió: %s" % (errores[-1].strip() if errores else "nada")

    def _firmar_xml(self, xml, company_id):
        """Firma el comprobante (base64) y lo devuelve firmado (base64).

        Si no se puede firmar lanza UserError con la causa. Un comprobante sin firma nunca sale de aquí: Hacienda lo
        rechaza con "La cantidad de firmas en el documento debe ser [1] y se recibieron [0]"."""
        if not company_id.eicr_signature:
            raise UserError("Agregue la firma digital en el perfil de la compañía.")

        # firmador de johann04 https://github.com/johann04/xades-signer-cr
        modulo = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
        firmador = os.path.join(modulo, "bin", "xadessignercr.jar")

        try:
            # una carpeta privada por firma: la llave no queda en el módulo y dos firmas a la vez no se mezclan
            with tempfile.TemporaryDirectory(prefix="eicr_") as directorio:
                llave, clave = self._llave_para_firmar(
                    base64.b64decode(company_id.eicr_signature), company_id.eicr_pin or "", directorio
                )
                entrada = os.path.join(directorio, "comprobante.xml")
                salida = os.path.join(directorio, "firmado.xml")
                with open(entrada, "wb") as archivo:
                    archivo.write(base64.b64decode(xml))
                try:
                    proceso = subprocess.run(
                        ["java", "-jar", firmador, "sign", llave, clave, entrada, salida],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        timeout=120,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    _logger.exception("No se pudo ejecutar el firmador")
                    raise UserError("No se pudo ejecutar el firmador.")
                firmado = b""
                if os.path.exists(salida):
                    with open(salida, "rb") as archivo:
                        firmado = archivo.read()
            # el firmador termina con código 0 aunque no firme: lo que cuenta es la firma
            if not self._tiene_firma(firmado):
                detalle = proceso.stdout.decode("utf-8", "replace")
                _logger.error("El firmador no firmó con la llave de %s: %s", company_id.name, detalle)
                raise UserError(self._causa_sin_firma(detalle))
        except UserError as e:
            raise UserError("No se pudo firmar el comprobante de %s, no se envía. %s" % (company_id.name, e.name))

        return base64.b64encode(firmado).decode("utf-8")

    def _llave_no_firma(self, company_id):
        """Prueba la llave de la compañía. Devuelve la causa si no firma, o False si firma."""
        try:
            self._firmar_xml(base64.b64encode(b"<Prueba/>"), company_id)
        except UserError as e:
            return e.name
        except Exception as e:  # el disco lleno, por ejemplo: lo que ya tiene la firma se envía igual
            _logger.exception("No se pudo probar la llave de %s", company_id.name)
            return "No se pudo probar la llave criptográfica: %s" % e
        return False

    def _detenidos_por_llave(self, documentos):
        """De los documentos que esperan la firma, los de compañías cuya llave no firma. Les deja la causa a la vista.

        La llave se prueba una vez por compañía: así no se repite el mismo error con cada documento, y la llave de una
        compañía no detiene los documentos de las otras."""
        detenidos = documentos.browse()
        for company in documentos.mapped("company_id"):
            causa = self._llave_no_firma(company)
            if causa:
                esperan = documentos.filtered(lambda d: d.company_id == company)
                _logger.error("%s: %s documentos esperan la firma. %s", documentos._name, len(esperan), causa)
                esperan.filtered(lambda d: d.respuesta_tributacion != causa).write({"respuesta_tributacion": causa})
                detenidos |= esperan
        return detenidos

    @api.model
    def _firmar_documento(self, documento):
        """Genera y firma el XML del documento y lo deja listo para enviar. Devuelve True si lo logró.

        Si no, el documento queda pendiente con la causa a la vista, y el cron lo intenta de nuevo. Así una venta ya
        hecha no se pierde ni detiene la caja porque hoy la llave no sirva."""
        # se firme cuando se firme, la tasa de cambio es la del día de la emisión y la de su compañía: el usuario del cron puede ser de otra.
        # El cron tampoco tiene idioma: usa el de la compañía
        contexto = {
            "date": "fecha" in documento._fields and documento.fecha,
            "company_id": documento.company_id.id,
            "lang": self.env.context.get("lang") or documento.company_id.partner_id.lang,
        }
        estado, xml = "pendiente", False
        try:
            xml = self.get_xml(documento.with_context(**contexto))
            if xml:
                causa = False
            elif self._es_mensaje_aceptacion(documento):
                estado, causa = "na", "El XML del proveedor no trae los datos para aceptarlo."
            else:
                causa = "No se pudo generar el XML, revise la numeración."
        except psycopg2.Error:
            raise  # la transacción ya no sirve: no se puede guardar ni la causa
        except except_orm as e:
            causa = e.name
            _logger.error("%s sin firmar: %s", documento, causa)
        except Exception as e:
            causa = "No se pudo generar el XML: %s" % e
            _logger.exception("%s sin firmar", documento)

        valores = {"state_tributacion": estado, "respuesta_tributacion": causa}
        if xml:
            tipo = etree.QName(etree.fromstring(base64.b64decode(xml))).localname
            valores.update(xml_comprobante=xml, fname_xml_comprobante="%s_%s.xml" % (tipo, documento.number_electronic))
        documento.write(valores)
        return bool(xml)

    @api.model
    def _firmar_pendientes(self, modelo, dominio, max_documentos):
        """El cron firma los documentos que quedaron pendientes sin XML, empezando por los que llevan más tiempo esperando.

        Al que vuelve a fallar se le guarda la causa y pasa al final de la fila: unos pocos con datos malos no detienen
        a los demás."""
        dominio = dominio + [
            ("state_tributacion", "=", "pendiente"),
            ("xml_comprobante", "=", False),
            ("company_id.eicr_environment", "!=", "disabled"),
        ]
        esperan = modelo.search(dominio, order="write_date, id")
        esperan -= self._detenidos_por_llave(esperan)
        self.env.cr.commit()
        for documento in esperan[:max_documentos]:
            self.env.clear()  # otro usuario pudo cambiarlo, firmarlo o cancelarlo mientras se firmaba el anterior
            try:
                if modelo.search_count(dominio + [("id", "=", documento.id)]):
                    self._firmar_documento(documento)
                self.env.cr.commit()
            except Exception:  # por ejemplo, alguien guardó o borró el mismo documento a la vez
                self.env.cr.rollback()
                self.env.clear()
                _logger.exception("%s sin firmar", documento)

    def _process_supplier_invoice(self, invoice):
        _logger.info("_process_supplier_invoice %s" % invoice)
        xml = etree.fromstring(base64.b64decode(invoice.xml_supplier_approval))
        namespace = xml.nsmap[None]
        xml_string = etree.tostring(xml).decode()
        xml_string = re.sub(' xmlns="[^"]+"', "", xml_string)
        xml_no_namespace = etree.fromstring(xml_string)
        document = xml_no_namespace.tag
        _logger.info("document %s namespace %s" % (document, namespace))

        v43 = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.3/"
        v44 = "https://cdn.comprobanteselectronicos.go.cr/xml-schemas/v4.4/"

        if document not in ("FacturaElectronica", "TiqueteElectronico"):
            raise UserError(
                _(
                    "Debe de seleccionar una FacturaElectronica o TiqueteElectronico.\nEl documento seleccionado es %s"
                    % document
                )
            )

        if not (namespace.startswith(v43) or namespace.startswith(v44)):
            logging.info("invalid namespace %s" % namespace)
            raise UserError(_("Versión %s de %s no soportada." % (namespace, document)))

        if (
            xml_no_namespace.find("Clave") is None
            or xml_no_namespace.find("FechaEmision") is None
            or xml_no_namespace.find("Emisor") is None
            or xml_no_namespace.find("Emisor").find("Identificacion") is None
            or xml_no_namespace.find("Emisor").find("Identificacion").find("Tipo") is None
            or xml_no_namespace.find("Emisor").find("Identificacion").find("Numero") is None
            or xml_no_namespace.find("Receptor") is None
            or xml_no_namespace.find("Receptor").find("Identificacion") is None
            or xml_no_namespace.find("Receptor").find("Identificacion").find("Tipo") is None
            or xml_no_namespace.find("Receptor").find("Identificacion").find("Numero") is None
            or xml_no_namespace.find("ResumenFactura") is None
            or xml_no_namespace.find("ResumenFactura").find("TotalComprobante") is None
        ):
            logging.info("imcomplete xml document")
            raise UserError(_("%s parece incompleto" % document))

        xml_string = etree.tostring(xml).decode()
        company_id = self.env["eicr.tools"].get_company_from_xml(xml_string)

        if not company_id:
            raise UserError(_("%s seleccionada no está dirigida a esta compañía." % document))

        if company_id and company_id != self.env.user.company_id:
            raise UserError(
                _("Debe de cambiar a la compañia %s para poder procesar este xml" % company_id.name)
            )

        if namespace.startswith(v43):
            return self._proccess_supplier_invoicev43(invoice, xml_no_namespace)
        elif namespace.startswith(v44):
            return self._proccess_supplier_invoicev44(invoice, xml_no_namespace)
        else:
            raise UserError(_("Versión de Factura Electrónica no soportada.\n%s" % namespace))

    def _proccess_supplier_invoicev44(self, invoice, xml):
        """
        Complete and robust v4.4 supplier invoice processing, mapping all new/changed fields.
        """
        _logger.info("_proccess_supplier_invoicev44 %s" % invoice)

        # Extract document type
        document = xml.tag

        # Validate document type for v4.4
        if document not in ("FacturaElectronica", "TiqueteElectronico"):
            raise UserError(
                _(
                    "Debe de seleccionar una FacturaElectronica o TiqueteElectronico (v4.4).\nEl documento seleccionado es %s"
                    % document
                )
            )

        # Validate required fields (add v4.4-specific fields)
        required_fields = [
            ("Clave",),
            ("ProveedorSistemas",),
            ("CodigoActividadEmisor",),
            ("NumeroConsecutivo",),
            ("FechaEmision",),
            ("Emisor",),
            ("Emisor", "Identificacion"),
            ("Emisor", "Identificacion", "Tipo"),
            ("Emisor", "Identificacion", "Numero"),
            ("Receptor",),
            ("Receptor", "Identificacion"),
            ("Receptor", "Identificacion", "Tipo"),
            ("Receptor", "Identificacion", "Numero"),
            ("ResumenFactura",),
            ("ResumenFactura", "TotalComprobante"),
        ]
        for path in required_fields:
            node = xml
            for tag in path:
                node = node.find(tag) if node is not None else None
            if node is None:
                _logger.info("imcomplete xml document (missing %s)" % "/".join(path))
                raise UserError(_("%s parece incompleto (falta %s)" % (document, "/".join(path))))

        # Company validation (same as v4.3)
        string = etree.tostring(xml).decode()
        company_id = self.env["eicr.tools"].get_company_from_xml(string)
        if not company_id:
            raise UserError(_("%s seleccionada no está dirigida a esta compañía." % document))
        if company_id and company_id != self.env.user.company_id:
            raise UserError(
                _("Debe de cambiar a la compañia %s para poder procesar este xml" % company_id.name)
            )

        # --- v4.4-specific logic ---
        # Parse and map new/changed fields
        # v4.4-specific fields (store in custom fields if needed)
        # proveedor_sistemas = xml.find('ProveedorSistemas').text
        # codigo_actividad_emisor = xml.find('CodigoActividadEmisor').text
        # codigo_actividad_receptor = xml.find('CodigoActividadReceptor').text if xml.find('CodigoActividadReceptor') is not None else None
        numero_consecutivo = xml.find("NumeroConsecutivo").text
        fecha_emision = xml.find("FechaEmision").text

        # Emisor and Receptor parsing (structure similar to v4.3, but with possible new fields)
        emisor = xml.find("Emisor")

        # CondicionVenta and related fields
        condicion_venta = xml.find("CondicionVenta").text
        # condicion_venta_otros = xml.find('CondicionVentaOtros').text if xml.find('CondicionVentaOtros') is not None else None
        plazo_credito = (
            xml.find("PlazoCredito").text if xml.find("PlazoCredito") is not None else None
        )

        # DetalleServicio/LineaDetalle (v4.4: CodigoCABYS, new fields)
        detalle_servicio = xml.find("DetalleServicio")
        lineas = detalle_servicio.findall("LineaDetalle") if detalle_servicio is not None else []

        # OtrosCargos (v4.4: TipoDocumentoOC, etc.)
        otros_cargos = xml.findall("OtrosCargos")

        # ResumenFactura (new fields in v4.4)
        resumen_factura = xml.find("ResumenFactura")
        codigo_tipo_moneda = resumen_factura.find("CodigoTipoMoneda")
        codigo_moneda = (
            codigo_tipo_moneda.find("CodigoMoneda").text
            if codigo_tipo_moneda is not None
            and codigo_tipo_moneda.find("CodigoMoneda") is not None
            else "CRC"
        )

        # InformacionReferencia (v4.4: new/changed fields)
        referencias = xml.findall("InformacionReferencia")

        # Partner (supplier) logic (reuse v4.3 logic, but ensure new fields are handled)
        emisor_vat = emisor.find("Identificacion").find("Numero").text
        emisor_tipo = emisor.find("Identificacion").find("Tipo").text
        supplier = (
            self.env["res.partner"]
            .search([])
            .filtered(lambda p: re.sub("[^0-9]", "", p.vat or "") == emisor_vat)
        )
        supplier = supplier.filtered(lambda p: not p.parent_id)
        if not supplier:
            ctx = self.env.context.copy()
            ctx.pop("default_type", False)
            tipo = self.env["identification.type"].search([("code", "=", emisor_tipo)])
            is_company = True if tipo.code == "02" else False
            phone_code = ""
            if emisor.find("Telefono") and emisor.find("Telefono").find("CodigoPais"):
                phone_code = emisor.find("Telefono").find("CodigoPais").text
            phone = ""
            if emisor.find("Telefono") and emisor.find("Telefono").find("NumTelefono"):
                phone = emisor.find("Telefono").find("NumTelefono").text
            email = (
                emisor.find("CorreoElectronico").text
                if emisor.find("CorreoElectronico") is not None
                else ""
            )
            name = emisor.find("Nombre").text
            supplier = (
                self.env["res.partner"]
                .with_context(ctx)
                .create(
                    {
                        "name": name,
                        "email": email,
                        "phone_code": phone_code,
                        "phone": phone,
                        "vat": emisor_vat,
                        "identification_id": tipo.id,
                        "is_company": is_company,
                        "customer": False,
                        "supplier": True,
                    }
                )
            )
            _logger.info("nuevo proveedor %s" % supplier)
        elif len(supplier) > 1:
            message = (
                "Existen %s contactos con la identificación del emisor del comprobante:\n"
                % len(supplier)
            )
            for contact in supplier:
                message += "%s %s\n" % (contact.name, contact.vat)
            raise UserError(_(message))
        invoice.partner_id = supplier
        invoice.date_invoice = fecha_emision
        invoice.reference = numero_consecutivo

        # Payment term logic (reuse v4.3, but handle new codes)
        if condicion_venta == "02" and plazo_credito:
            plazo_dias = 0
            try:
                plazo_dias = int(plazo_credito)
            except Exception:
                plazo_dias = 0
            if plazo_dias > 0:
                candidate_terms = self.env["account.payment.term"].search(
                    [
                        ("company_id", "in", [company_id.id, False]),
                        ("line_ids.value", "=", "balance"),
                        ("line_ids.days", "=", plazo_dias),
                    ]
                )
                payment_term = None
                for term in candidate_terms:
                    if len(term.line_ids) == 1:
                        payment_term = term
                        break
                if not payment_term:
                    term_name = "%s días" % plazo_dias
                    payment_term = self.env["account.payment.term"].create(
                        {
                            "name": term_name,
                            "note": term_name,
                            "company_id": company_id.id,
                            "line_ids": [
                                (
                                    0,
                                    0,
                                    {
                                        "value": "balance",
                                        "days": plazo_dias,
                                    },
                                )
                            ],
                        }
                    )
                invoice.payment_term_id = payment_term.id
            else:
                invoice.payment_term_id = self.env.ref("account.account_payment_term_immediate").id
        else:
            invoice.payment_term_id = self.env.ref("account.account_payment_term_immediate").id

        # Currency
        invoice.currency_id = self.env["res.currency"].search([("name", "=", codigo_moneda)])

        # Invoice lines (v4.4: CodigoCABYS, new fields)
        for linea in lineas:
            # Parse cantidad to handle comma decimal separators (e.g., "1,5" -> 1.5)
            cantidad_text = linea.find("Cantidad").text
            cantidad = float(cantidad_text.replace(",", ".")) if cantidad_text else 0.0

            # Parse precio_unitario to handle comma decimal separators
            precio_unitario_text = linea.find("PrecioUnitario").text
            precio_unitario = (
                float(precio_unitario_text.replace(",", ".")) if precio_unitario_text else 0.0
            )

            descripcion = linea.find("Detalle").text

            # Parse total to handle comma decimal separators
            total_text = linea.find("MontoTotal").text
            total = float(total_text.replace(",", ".")) if total_text else 0.0
            codigo_cabys = (
                linea.find("CodigoCABYS").text if linea.find("CodigoCABYS") is not None else ""
            )
            unidad_medida = (
                linea.find("UnidadMedida").text
                if linea.find("UnidadMedida") is not None
                else "Unid"
            )
            descuento = linea.find("Descuento")
            porcentaje_descuento = 0.0
            if descuento is not None and descuento.find("MontoDescuento") is not None:
                monto_descuento_text = descuento.find("MontoDescuento").text
                monto_descuento = (
                    float(monto_descuento_text.replace(",", ".")) if monto_descuento_text else 0.0
                )
                porcentaje_descuento = monto_descuento * 100 / total if total else 0.0
            # Taxes (Impuesto)
            impuestos = linea.findall("Impuesto")
            taxes = self.env["account.tax"]
            for impuesto in impuestos:
                codigo = impuesto.find("Codigo").text
                codigo_tarifa = (
                    impuesto.find("CodigoTarifaIVA").text
                    if impuesto.find("CodigoTarifaIVA") is not None
                    else None
                )
                if codigo == "01" and codigo_tarifa:
                    tax = (
                        self.env["account.tax"]
                        .sudo()
                        .search(
                            [
                                ("type_tax_use", "=", "purchase"),
                                ("tax_code", "=", codigo),
                                ("iva_tax_code", "=", codigo_tarifa),
                                ("company_id", "=", company_id.id),
                            ]
                        )
                    )
                    taxes += tax
                elif codigo == "02":
                    tax = self.env.ref("l10n_cr.1_account_tax_template_ISC_0", False)
                    taxes += tax
            taxes_ids = [(6, 0, taxes.mapped("id"))] if taxes else False
            vals = {
                "quantity": cantidad,
                "price_unit": precio_unitario,
                "invoice_id": invoice.id,
                "name": descripcion,
                "account_id": invoice.journal_id.default_debit_account_id.id,
                "invoice_line_tax_ids": taxes_ids,
                "discount": porcentaje_descuento,
                "company_id": company_id.id,
                "cabys_code": codigo_cabys,
                "unidad_medida": unidad_medida,
            }
            if isinstance(invoice.id, int):
                line = self.env["account.invoice.line"].sudo().create(vals)
                # invoice.invoice_line_ids += line
            else:
                line = self.env["account.invoice.line"].new(vals)

        # OtrosCargos
        for cargo in otros_cargos:
            detalle = cargo.find("Detalle").text if cargo.find("Detalle") is not None else ""
            monto_text = (
                cargo.find("MontoCargo").text if cargo.find("MontoCargo") is not None else "0.0"
            )
            monto = float(monto_text.replace(",", ".")) if monto_text else 0.0
            vals = {
                "quantity": 1,
                "price_unit": monto,
                "invoice_id": invoice.id,
                "name": detalle,
                "account_id": invoice.journal_id.default_debit_account_id.id,
                "company_id": company_id.id,
            }
            if isinstance(invoice.id, int):
                line = self.env["account.invoice.line"].sudo().create(vals)
            else:
                line = self.env["account.invoice.line"].sudo().new(vals)
            invoice.invoice_line_ids += line

        # Set invoice account to account payable
        account_type_id = self.env["account.account.type"].search(
            [("type", "=", "payable")], limit=1
        )
        account_id = (
            self.env["account.account"]
            .sudo()
            .search([("user_type_id", "=", account_type_id.id), ("company_id", "=", company_id.id)])
        )
        if len(account_id) > 1:
            account_id = account_id.filtered(lambda a: a.code == "0-211001")
        invoice.account_id = account_id

        # InformacionReferencia (for completeness, not always present)
        for ref in referencias:
            # You may want to map these to a custom model or log for traceability
            pass

        if isinstance(invoice.id, int):
            invoice.invalidate_cache()
            invoice.compute_taxes()

        # Optionally, store v4.4-specific fields in custom fields or logs
        # e.g., invoice.x_proveedor_sistemas = proveedor_sistemas
        #       invoice.x_codigo_actividad_emisor = codigo_actividad_emisor
        #       invoice.x_codigo_actividad_receptor = codigo_actividad_receptor

        return invoice

    def generate_mensaje_receptor_v44(self, invoice, xml):
        """
        Generate MensajeReceptor XML for v4.4. This is a stub for future implementation.
        """
        # TODO: Implement MensajeReceptor_V_4_4 generation logic
        pass

    def _proccess_supplier_invoicev43(self, invoice, xml):
        _logger.info("_proccess_supplier_invoicev43 %s" % invoice)

        string = etree.tostring(xml).decode()
        company_id = self.env["eicr.tools"].get_company_from_xml(string)
        _logger.info(company_id)
        if not company_id:
            return False

        NumeroConsecutivo = xml.find("NumeroConsecutivo")
        Emisor = xml.find("Emisor")

        PlazoCredito = xml.find("PlazoCredito")

        emisor_vat = Emisor.find("Identificacion").find("Numero").text
        emisor_tipo = Emisor.find("Identificacion").find("Tipo").text

        supplier = (
            self.env["res.partner"]
            .search([])
            .filtered(lambda p: re.sub("[^0-9]", "", p.vat or "") == emisor_vat)
        )
        # partners with parent are contacts
        supplier = supplier.filtered(lambda p: not p.parent_id)

        if not supplier:
            ctx = self.env.context.copy()
            ctx.pop("default_type", False)
            tipo = self.env["identification.type"].search([("code", "=", emisor_tipo)])

            is_company = True if tipo.code == "02" else False

            phone_code = ""
            if Emisor.find("Telefono") and Emisor.find("Telefono").find("CodigoPais"):
                phone_code = Emisor.find("Telefono").find("CodigoPais").text

            phone = ""
            if Emisor.find("Telefono") and Emisor.find("Telefono").find("NumTelefono"):
                phone = Emisor.find("Telefono").find("NumTelefono").text

            email = Emisor.find("CorreoElectronico").text
            name = Emisor.find("Nombre").text

            supplier = (
                self.env["res.partner"]
                .with_context(ctx)
                .create(
                    {
                        "name": name,
                        "email": email,
                        "phone_code": phone_code,
                        "phone": phone,
                        "vat": emisor_vat,
                        "identification_id": tipo.id,
                        "is_company": is_company,
                        "customer": False,
                        "supplier": True,
                    }
                )
            )
            _logger.info("nuevo proveedor %s" % supplier)
        # if more that two partners, we notify the user
        elif len(supplier) > 1:
            message = (
                "Existen %s contactos con la identificación del emisor del comprobante:\n"
                % len(supplier)
            )
            for contact in supplier:
                message += "%s %s\n" % (contact.name, contact.vat)
            raise UserError(_(message))

        _logger.info("supplier %s" % supplier)
        invoice.partner_id = supplier
        invoice.date_invoice = xml.find("FechaEmision").text

        invoice.reference = NumeroConsecutivo.text

        if xml.find("CondicionVenta").text == "02":  # crédito
            plazo_dias = 0
            plazo_text = (
                PlazoCredito.text.strip() if PlazoCredito is not None and PlazoCredito.text else ""
            )

            try:
                # Case 1: PlazoCredito is a specific date (YYYY-MM-DD)
                fecha_de_vencimiento = datetime.strptime(plazo_text, "%Y-%m-%d")
                fecha_de_factura = datetime.strptime(invoice.date_invoice, "%Y-%m-%d")
                plazo_dias = (fecha_de_vencimiento - fecha_de_factura).days
                _logger.info("PlazoCredito is a specific date. Calculated days: %s" % plazo_dias)

            except (ValueError, TypeError):
                # Case 2: PlazoCredito is a number of days (e.g., "30", "15 dias")
                try:
                    plazo_string = re.sub("[^0-9]", "", plazo_text)
                    if plazo_string and len(plazo_string) <= 3:
                        plazo_dias = int(plazo_string)
                    _logger.info("PlazoCredito is a number of days: %s" % plazo_dias)
                except (ValueError, TypeError):
                    _logger.warning(
                        'Could not parse PlazoCredito: "%s". Assuming immediate payment.'
                        % plazo_text
                    )
                    plazo_dias = 0

            if plazo_dias > 0:
                # Find or create a payment term for the calculated number of days
                candidate_terms = self.env["account.payment.term"].search(
                    [
                        ("company_id", "in", [company_id.id, False]),
                        ("line_ids.value", "=", "balance"),
                        ("line_ids.days", "=", plazo_dias),
                    ]
                )

                payment_term = None
                # Now, filter for terms that have ONLY one line to ensure it's not a multi-payment term.
                for term in candidate_terms:
                    if len(term.line_ids) == 1:
                        payment_term = term
                        _logger.info(
                            "Found existing payment term by days: %s (ID: %s)"
                            % (term.name, term.id)
                        )
                        break  # Found the best match

                if not payment_term:
                    term_name = "%s días" % plazo_dias
                    _logger.info("No suitable payment term found. Creating new one: %s" % term_name)
                    payment_term = self.env["account.payment.term"].create(
                        {
                            "name": term_name,
                            "note": term_name,
                            "company_id": company_id.id,
                            "line_ids": [
                                (
                                    0,
                                    0,
                                    {
                                        "value": "balance",
                                        "days": plazo_dias,
                                    },
                                )
                            ],
                        }
                    )

                # Assign the payment term. Odoo will calculate date_due automatically.
                invoice.payment_term_id = payment_term.id
                _logger.info(
                    "Set payment_term_id to %s (%s)" % (payment_term.id, payment_term.name)
                )
            else:
                # Case for 0 days credit or parsing failure
                invoice.payment_term_id = self.env.ref("account.account_payment_term_immediate").id

        else:  # '01' Contado (Cash)
            invoice.payment_term_id = self.env.ref("account.account_payment_term_immediate").id

        # --- End of CondicionVenta Credito ---

        moneda = xml.find("ResumenFactura").find("CodigoTipoMoneda")
        codigo = moneda.find("CodigoMoneda").text if moneda else "CRC"
        invoice.currency_id = self.env["res.currency"].search([("name", "=", codigo)])

        OtrosCargos = xml.findall("OtrosCargos")
        print(OtrosCargos)
        otros_cargos = self.env["account.tax"]
        for cargo in OtrosCargos:
            code = cargo.find("TipoDocumento").text
            if code == "06":
                tax = self.env["account.tax"].search(
                    [
                        ("type_tax_use", "=", "purchase"),
                        ("tax_code", "=", "service"),
                        ("company_id", "=", company_id.id),
                    ]
                )
                otros_cargos += tax

        lineas = xml.find("DetalleServicio")
        for linea in lineas:
            _logger.info("linea %s de %s %s" % (lineas.index(linea) + 1, len(lineas), linea))

            impuestos = linea.findall("Impuesto")
            _logger.info("impuestos %s" % impuestos)
            taxes = self.env["account.tax"]
            taxes += otros_cargos
            for impuesto in impuestos:
                _logger.info(
                    "impuesto %s de %s %s"
                    % (impuestos.index(impuesto) + 1, len(impuestos), impuesto)
                )

                Codigo = impuesto.find("Codigo")

                if Codigo.text == "01":  # iva
                    CodigoTarifa = impuesto.find("CodigoTarifa")
                    tax = (
                        self.env["account.tax"]
                        .sudo()
                        .search(
                            [
                                ("type_tax_use", "=", "purchase"),
                                ("tax_code", "=", Codigo.text),
                                ("iva_tax_code", "=", CodigoTarifa.text),
                                ("company_id", "=", company_id.id),
                            ]
                        )
                    )
                    _logger.info("tax %s" % tax)
                    taxes += tax
                elif Codigo.text == "02":  # ISC
                    tax = self.env.ref("l10n_cr.1_account_tax_template_ISC_0", False)
                    _logger.info("tax %s" % tax)
                    taxes += tax

            if taxes:
                taxes = [(6, 0, taxes.mapped("id"))]
            _logger.info("taxes %s" % taxes)

            cantidad = linea.find("Cantidad").text
            precio_unitario = linea.find("PrecioUnitario").text
            descripcion = linea.find("Detalle").text
            total = linea.find("MontoTotal").text

            _logger.info("%s %s a %s = %s" % (cantidad, descripcion, precio_unitario, total))

            porcentajeDescuento = 0.0
            Descuento = linea.find("Descuento")
            if Descuento is not None and Descuento.find("MontoDescuento") is not None:
                _logger.info("hay descuento")
                montoDescuento = float(Descuento.find("MontoDescuento").text)
                porcentajeDescuento = montoDescuento * 100 / float(total) if float(total) else 0.0
                _logger.info("descuento de %s %s " % (porcentajeDescuento, montoDescuento))

            vals = {
                "quantity": cantidad,
                "price_unit": precio_unitario,
                "invoice_id": invoice.id,
                "name": descripcion,
                "account_id": invoice.journal_id.default_debit_account_id.id,
                "invoice_line_tax_ids": taxes,
                "discount": porcentajeDescuento,
                "company_id": company_id.id,
            }
            _logger.info("new line for %s with %s" % (invoice, vals))
            # invoice.write({'invoice_line_ids': [4, ]})
            if isinstance(invoice.id, int):
                line = self.env["account.invoice.line"].sudo().create(vals)
            else:
                line = self.env["account.invoice.line"].new(vals)

        _logger.info(":::3 lineas %s" % len(invoice.invoice_line_ids))

        # set invoice account to account payable
        account_type_id = self.env["account.account.type"].search(
            [("type", "=", "payable")], limit=1
        )
        _logger.info("account_type_id %s" % account_type_id)
        account_id = (
            self.env["account.account"]
            .sudo()
            .search([("user_type_id", "=", account_type_id.id), ("company_id", "=", company_id.id)])
        )
        if len(account_id) > 1:
            account_id = account_id.filtered(lambda a: a.code == "0-211001")
        invoice.account_id = account_id

        for cargo in xml.findall("OtrosCargos"):
            tipo = cargo.find("TipoDocumento").text
            vals = {
                "quantity": 1,
                "price_unit": cargo.find("MontoCargo").text,
                "invoice_id": invoice.id,
                "name": cargo.find("Detalle").text,
                "account_id": invoice.journal_id.default_debit_account_id.id,
                "company_id": company_id.id,
            }
            if isinstance(invoice.id, int):
                line = self.env["account.invoice.line"].sudo().create(vals)
            else:
                line = self.env["account.invoice.line"].sudo().new(vals)
            invoice.invoice_line_ids += line

        if isinstance(invoice.id, int):
            invoice.invalidate_cache()
            invoice.compute_taxes()

    @api.model
    def get_partner_emisor(self, base64_encoded_xml):
        try:
            xml = base64.b64decode(base64_encoded_xml)
            factura = etree.tostring(etree.fromstring(xml)).decode()
            factura = etree.fromstring(re.sub(' xmlns="[^"]+"', "", factura, count=1))
            Emisor = factura.find("Emisor")
            vat = Emisor.find("Identificacion").find("Numero").text
            all_partners = self.env["res.partner"].search([])
            return all_partners.filtered(lambda p: re.sub("[^0-9]", "", p.vat or "") == vat)
        except Exception as e:
            _logger.info("algo salió mal con el xml %s" % self)
            _logger.info(e)
            return None

    @api.model
    def new_partner_from_xml(self, base64_encoded_xml, supplier=True, customer=False):
        try:
            xml = base64.b64decode(base64_encoded_xml)
            factura = etree.tostring(etree.fromstring(xml)).decode()
            factura = etree.fromstring(re.sub(' xmlns="[^"]+"', "", factura, count=1))
            Emisor = factura.find("Emisor")

            ctx = self.env.context.copy()
            ctx.pop("default_type", False)
            tipo = self.env["identification.type"].search(
                [("code", "=", Emisor.find("Identificacion").find("Tipo").text)]
            )

            is_company = True if tipo.code == "02" else False

            phone_code = ""
            if Emisor.find("Telefono") is not None and Emisor.find("Telefono").find("CodigoPais"):
                phone_code = Emisor.find("Telefono").find("CodigoPais").text

            phone = ""
            if Emisor.find("Telefono") is not None and Emisor.find("Telefono").find("NumTelefono"):
                phone = Emisor.find("Telefono").find("NumTelefono").text

            email = Emisor.find("CorreoElectronico").text
            name = Emisor.find("Nombre").text

            proveedor = (
                self.env["res.partner"]
                .with_context(ctx)
                .create(
                    {
                        "name": name,
                        "email": email,
                        "phone_code": phone_code,
                        "phone": phone,
                        "vat": Emisor.find("Identificacion").find("Numero").text,
                        "identification.type": tipo.id,
                        "is_company": is_company,
                        "customer": customer,
                        "supplier": supplier,
                    }
                )
            )

            proveedor.action_update_info()
            _logger.info("nuevo proveedor %s" % proveedor)
            return proveedor
        except Exception as e:
            _logger.info("algo salió mal creando el contacto del xml de %s" % self)
            _logger.info(e)
            return None

    @api.model
    def actualizar_info(self, partner_id):
        _logger.info("Updating partner info for %s (ID: %s)" % (partner_id.name, partner_id.id))
        info = self.env["eicr.hacienda"].get_info_contribuyente(partner_id.vat)
        if info:
            _logger.info("API response received for VAT %s" % partner_id.vat)

            # tipo de identificación
            if "tipoIdentificacion" in info:
                partner_id.identification_id = self.env["identification.type"].search(
                    [("code", "=", info["tipoIdentificacion"])]
                )
                if info["tipoIdentificacion"] in ("01", "03", "04"):
                    partner_id.is_company = False
                elif info["tipoIdentificacion"] in ("02"):
                    partner_id.is_company = True
                _logger.info("Set identification type: %s" % info["tipoIdentificacion"])

            # actividad económica - Updated for new API format (CIIU4 only)
            if "actividades" in info:
                activities_data = []

                for actividad in info["actividades"]:
                    if actividad.get("estado") == "A":  # Only active activities
                        ciiu4_code = actividad.get("codigo")
                        descripcion = actividad.get("descripcion", "")
                        if ciiu4_code:
                            activities_data.append({"code": ciiu4_code, "descripcion": descripcion})
                            _logger.info(
                                "Found CIIU4 activity: %s - %s" % (ciiu4_code, descripcion)
                            )

                if activities_data:
                    # Get unique codes
                    unique_codes = list(set([a["code"] for a in activities_data]))
                    _logger.info(
                        "Searching for CIIU4 economic activities with codes: %s" % unique_codes
                    )

                    # Find existing activities
                    found_activities = self.env["economic_activity"].search(
                        [
                            ("code", "in", unique_codes),
                            ("tipo", "=", "ciiu4"),
                        ]
                    )
                    found_codes = found_activities.mapped("code")

                    # Create missing activities
                    missing_codes = [code for code in unique_codes if code not in found_codes]
                    if missing_codes:
                        _logger.info(
                            "Creating %d missing CIIU4 economic activities: %s"
                            % (len(missing_codes), missing_codes)
                        )
                        for activity_data in activities_data:
                            if activity_data["code"] in missing_codes:
                                new_activity = self.env["economic_activity"].create(
                                    {
                                        "code": activity_data["code"],
                                        "name": activity_data["descripcion"],
                                        "tipo": "ciiu4",
                                    }
                                )
                                found_activities |= new_activity
                                _logger.info(
                                    "Created CIIU4 activity: %s - %s"
                                    % (activity_data["code"], activity_data["descripcion"])
                                )

                    # Set activities from API
                    partner_id.eicr_activity_ids = found_activities
                    _logger.info("Set %d CIIU4 economic activities for partner" % len(found_activities))
                    # Keep the user's chosen activity only while Hacienda still lists it as active
                    if partner_id.eicr_activity_id and partner_id.eicr_activity_id not in found_activities:
                        partner_id.eicr_activity_id = False
                else:
                    # API returned empty or no active activities - clear partner activities
                    partner_id.eicr_activity_ids = False
                    if partner_id.eicr_activity_id:
                        partner_id.eicr_activity_id = False
                    _logger.warning("API returned no active activities - cleared partner activities")
            else:
                _logger.warning("No activities field in API response")

            # nombre
            if "nombre" in info and partner_id.name in ("", "My Company", None, False):
                partner_id.name = info["nombre"]
                _logger.info("Updated partner name to: %s" % info["nombre"])

            # régimen tributario
            if (
                "regimen" in info
                and isinstance(info["regimen"], dict)
                and "codigo" in info["regimen"]
            ):
                partner_id.eicr_regimen = str(info["regimen"]["codigo"])
                _logger.info(
                    "Set tax regime: %s - %s"
                    % (
                        info["regimen"]["codigo"],
                        info["regimen"].get("descripcion", ""),
                    )
                )

            # Log additional information if available
            if "situacion" in info:
                situacion = info["situacion"]
                _logger.info(
                    "Tax situation - Estado: %s, Moroso: %s, Omiso: %s"
                    % (
                        situacion.get("estado", "N/A"),
                        situacion.get("moroso", "N/A"),
                        situacion.get("omiso", "N/A"),
                    )
                )
                if "mensaje" in situacion:
                    _logger.warning("Tax situation message: %s" % situacion["mensaje"])
        else:
            _logger.warning("No information received from API for VAT: %s" % partner_id.vat)

    def _get_partner_from_xml(self, xml_encoded, customer=False, supplier=True):
        xml = etree.fromstring(base64.b64decode(xml_encoded))
        xml = etree.tostring(xml).decode()
        xml = re.sub(' xmlns="[^"]+"', "", xml)
        xml = etree.fromstring(xml)

        if (
            xml.find("Emisor") is None
            or xml.find("Emisor").find("Identificacion") is None
            or xml.find("Emisor").find("Identificacion").find("Tipo") is None
            or xml.find("Emisor").find("Identificacion").find("Numero") is None
        ):
            return None

        Emisor = xml.find("Emisor")
        emisor_vat = Emisor.find("Identificacion").find("Numero").text
        emisor_tipo = Emisor.find("Identificacion").find("Tipo").text

        partner = (
            self.env["res.partner"]
            .search([])
            .filtered(lambda p: re.sub("[^0-9]", "", p.vat or "") == emisor_vat)
        )
        # partners with parent are contacts
        partner = partner.filtered(lambda p: not p.parent_id)

        if not partner:
            ctx = self.env.context.copy()
            ctx.pop("default_type", False)
            tipo = self.env["identification.type"].search([("code", "=", emisor_tipo)])

            is_company = True if tipo.code == "02" else False

            phone_code = ""
            if Emisor.find("Telefono") and Emisor.find("Telefono").find("CodigoPais"):
                phone_code = Emisor.find("Telefono").find("CodigoPais").text

            phone = ""
            if Emisor.find("Telefono") and Emisor.find("Telefono").find("NumTelefono"):
                phone = Emisor.find("Telefono").find("NumTelefono").text

            email = Emisor.find("CorreoElectronico").text
            name = Emisor.find("Nombre").text

            partner = (
                self.env["res.partner"]
                .with_context(ctx)
                .create(
                    {
                        "name": name,
                        "email": email,
                        "phone_code": phone_code,
                        "phone": phone,
                        "vat": emisor_vat,
                        "identification_id": tipo.id,
                        "is_company": is_company,
                        "customer": customer,
                        "supplier": supplier,
                    }
                )
            )
            _logger.info("nuevo proveedor %s" % partner)
        return partner

    @api.model
    def new_invoice_from_xml(self, xml_encoded, xml_filename, type="in_invoice"):
        partner_id = self._get_partner_from_xml(xml_encoded)
        journal = self.env["account.journal"].search([("type", "=", "purchase")], limit=1)
        # 0-211001 0-Cuentas por pagar a proveedores
        account = self.env.ref("l10n_cr.1_account_account_template_0_211001")
        invoice = self.env["account.invoice"].create(
            {
                "type": type,
                "xml_supplier_approval": xml_encoded,
                "fname_xml_supplier_approval": xml_filename,
                "journal_id": journal.id,
                "account_id": account.id,
                "partner_id": partner_id.id,
            }
        )

        self._process_supplier_invoice(invoice)
        invoice.compute_taxes()
        return invoice

    def _validar_xml_proveedor(self, xml):
        _logger.info("validando xml de proveedor")
        _logger.info(xml)
        xml = bytes(xml, encoding="utf-8")
        xml = etree.fromstring(xml)
        xml = etree.tostring(xml)
        xml = xml.decode()
        xml = re.sub(' xmlns="[^"]+"', "", xml, count=1)
        xml = etree.fromstring(xml)
        document = xml.tag

        if document not in ("FacturaElectronica", "TiqueteElectronico"):
            message = (
                "El archivo xml debe ser una FacturaElectronica o TiqueteElectronico.\n%s es un documento inválido"
                % document
            )
            _logger.info("%s" % (message))
            return False
            # raise UserError(message)

        if (
            xml.find("Clave") is None
            or xml.find("FechaEmision") is None
            or xml.find("Emisor") is None
            or xml.find("Emisor").find("Identificacion") is None
            or xml.find("Emisor").find("Identificacion").find("Tipo") is None
            or xml.find("Emisor").find("Identificacion").find("Numero") is None
            or xml.find("Receptor") is None
            or xml.find("Receptor").find("Identificacion") is None
            or xml.find("Receptor").find("Identificacion").find("Tipo") is None
            or xml.find("Receptor").find("Identificacion").find("Numero") is None
            or xml.find("ResumenFactura") is None
            or xml.find("ResumenFactura").find("TotalComprobante") is None
        ):
            message = (
                "El archivo xml parece estar incompleto, no se puede procesar.\nDocumento %s"
                % document
            )
            _logger.info("%s" % (message))
            return False
            # raise UserError(message)

        return True

    def get_company_from_xml(self, xml):
        string = xml
        if self._validar_xml_proveedor(string):
            xml = bytes(xml, encoding="utf-8")
            xml = etree.fromstring(xml)
            xml = etree.tostring(xml)
            xml = xml.decode()
            xml = re.sub(' xmlns="[^"]+"', "", xml, count=1)
            xml = etree.fromstring(xml)
            vat_receptor = xml.find("Receptor").find("Identificacion").find("Numero").text
            company_id = (
                self.env["res.company"]
                .sudo()
                .search([])
                .filtered(lambda c: re.sub("[^0-9]", "", c.vat or "") == vat_receptor)
            )
            _logger.info("vat %s company %s" % (vat_receptor, company_id))
            return company_id if company_id else False
