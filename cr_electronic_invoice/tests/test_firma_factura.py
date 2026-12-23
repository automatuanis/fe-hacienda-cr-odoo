# -*- coding: utf-8 -*-
import base64

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, at_install, post_install

from .comun import (
    aislar, crear_cuenta, crear_diario, crear_impuesto_de_servicio, identificacion, parchar, preparar_emisor, raiz, sin_firma, xml_de_proveedor)
from .llaves import crear_llave, firma_valida


@at_install(False)     # Odoo 11 solo corre las at_install en bases con datos de demostración
@post_install(True)
class TestFirmaFactura(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super(TestFirmaFactura, cls).setUpClass()
        cls.nueva, _ = crear_llave("nueva")
        cls.vencida, _ = crear_llave("anterior", desde=-400, hasta=-35)

    def setUp(self):
        super(TestFirmaFactura, self).setUp()
        self.hacienda = aislar(self)
        self.company = self.env.user.company_id
        preparar_emisor(self.company, self.nueva)
        self.por_cobrar = crear_cuenta(self.env, "PRUEBA1", "receivable", reconcile=True)
        self.cliente = self.env["res.partner"].create({"name": "Cliente de prueba", "property_account_receivable_id": self.por_cobrar.id})
        self.diario = crear_diario(self.env, "PRB", "sale")
        self.producto = self.env["product.product"].create({"name": "Servicio", "type": "service"})
        self.ingresos = crear_cuenta(self.env, "PRUEBA2", "revenue")

    def factura(self, impuestos=(), **valores):
        linea = {"product_id": self.producto.id, "name": "Servicio", "price_unit": 1000.0, "account_id": self.ingresos.id, "invoice_line_tax_ids": [(4, i.id) for i in impuestos]}
        return self.env["account.invoice"].create(dict({
            "partner_id": self.cliente.id, "journal_id": self.diario.id, "account_id": self.por_cobrar.id, "invoice_line_ids": [(0, 0, linea)]}, **valores))

    def con_cedula(self):
        self.cliente.write({"vat": "9-9999-9999", "identification_id": identificacion(self.env, "01")})

    def cron(self):
        self.env.cr.commit()        # el cron empieza con todo guardado
        self.env["eicr.hacienda"]._validahacienda()

    def pedida_en_caja(self, **valores):
        """Una factura que pidió la caja mientras la llave no servía: queda guardada y espera la firma."""
        self.company.eicr_signature = self.vencida
        factura = self.factura(**valores)
        factura.with_context(pos_picking_id=False).action_invoice_open()
        self.assertFalse(factura.xml_comprobante)
        return factura

    def test_con_una_llave_que_sirve_se_valida_y_se_envia(self):
        factura = self.factura()
        factura.action_invoice_open()
        self.assertEqual((factura.state, factura.state_tributacion), ("open", "pendiente"))
        self.assertTrue(firma_valida(factura.xml_comprobante))
        self.assertEqual(factura.fname_xml_comprobante, "TiqueteElectronico_%s.xml" % factura.number_electronic)
        self.cron()
        self.assertEqual(self.hacienda.claves, [factura.number_electronic])
        self.assertTrue(self.hacienda.todo_firmado)
        self.assertEqual(factura.state_tributacion, "recibido")

    def test_con_una_llave_vencida_no_se_valida(self):
        self.company.eicr_signature = self.vencida
        factura = self.factura()
        with self.assertRaises(UserError) as error, self.env.cr.savepoint(), self.env.clear_upon_failure():
            factura.action_invoice_open()
        self.assertIn("no está vigente", error.exception.name)
        self.assertEqual(factura.state, "draft")
        self.assertFalse(factura.xml_comprobante)

    def test_regenerar_con_una_llave_vencida_deja_la_factura_como_estaba(self):
        factura = self.factura()
        factura.action_invoice_open()
        factura.state_tributacion = "rechazado"
        factura.invalidate_cache()      # leído de la base, como lo ve el usuario
        antes = (factura.number, factura.number_electronic, factura.xml_comprobante, factura.fecha)
        self.company.eicr_signature = self.vencida
        self.env["eicr.remake_xml"].create({"invoice_id": factura.id, "keep_date": False, "new_date": "2026-02-03"}).action_remake_xml_confirm()
        self.assertEqual((factura.number, factura.number_electronic, factura.xml_comprobante, factura.fecha), antes)
        self.assertEqual(factura.state_tributacion, "rechazado")
        aviso = factura.message_ids[0].body
        self.assertIn("no está vigente", aviso)
        self.assertNotIn("('", aviso)

    def test_un_xml_viejo_sin_firma_no_sale_y_se_vuelve_a_firmar(self):
        factura = self.factura()
        factura.action_invoice_open()
        clave = factura.number_electronic
        factura.xml_comprobante = sin_firma(factura.xml_comprobante)
        self.cron()
        self.assertEqual(self.hacienda.recibidos, [])
        self.assertEqual(factura.state_tributacion, "pendiente")
        self.assertIn("no tenía firma", factura.respuesta_tributacion)
        self.cron()
        self.assertEqual(self.hacienda.claves, [clave])
        self.assertTrue(self.hacienda.todo_firmado)
        self.assertFalse(factura.respuesta_tributacion)

    def test_las_que_esperan_la_firma_no_ocupan_los_lugares_de_las_que_ya_la_tienen(self):
        lista = self.factura()
        lista.action_invoice_open()
        for _ in range(5):          # más que los 4 documentos por vuelta, y más nuevas
            self.pedida_en_caja()
        self.cron()
        self.assertEqual(self.hacienda.claves, [lista.number_electronic])

    def test_una_factura_cancelada_mientras_esperaba_no_se_firma(self):
        factura = self.pedida_en_caja()
        factura.journal_id.update_posted = True
        factura.action_invoice_cancel()
        mensaje = factura.respuesta_tributacion
        self.company.eicr_signature = self.nueva
        self.cron()
        self.assertEqual((factura.state, factura.xml_comprobante, factura.respuesta_tributacion, self.hacienda.recibidos), ("cancel", False, mensaje, []))

    def test_firmada_otro_dia_lleva_la_tasa_de_cambio_de_su_fecha(self):
        moneda = self.env["res.currency"].create({"name": "PRB", "symbol": "P"})
        for dia, colones in (("2026-01-01", 500.0), ("2026-02-01", 520.0)):
            self.env["res.currency.rate"].create({"currency_id": moneda.id, "name": dia, "rate": 1 / colones, "company_id": self.company.id})
        factura = self.pedida_en_caja(currency_id=moneda.id)
        factura.write({"fecha": "2026-01-15 10:00:00", "date_issuance": "2026-01-15T10:00:00-06:00"})
        self.company.eicr_signature = self.nueva
        self.cron()
        self.assertIn(b"<TipoCambio>500.0</TipoCambio>", base64.b64decode(factura.xml_comprobante))

    def test_firmada_por_el_cron_lleva_la_tasa_de_cambio_de_su_compania(self):
        """El usuario del cron es de una sola compañía."""
        moneda, otra = self.env["res.currency"].create({"name": "PRB", "symbol": "P"}), self.env["res.company"].create({"name": "Otra S.A."})
        for company, colones in ((self.company, 500.0), (otra, 520.0)):
            self.env["res.currency.rate"].create({"currency_id": moneda.id, "name": "2026-01-01", "rate": 1 / colones, "company_id": company.id})
        factura = self.pedida_en_caja(currency_id=moneda.id)
        self.company.eicr_signature = self.nueva
        self.env.user.write({"company_ids": [(4, otra.id)], "company_id": otra.id})
        self.cron()
        self.assertIn(b"<TipoCambio>500.0</TipoCambio>", base64.b64decode(factura.xml_comprobante))

    def test_una_que_ya_no_espera_la_firma_no_se_firma(self):
        """Mientras el cron firma una, otro usuario puede cancelar la siguiente."""
        primera, segunda = self.pedida_en_caja(), self.pedida_en_caja()
        for minuto, factura in enumerate((primera, segunda)):
            self.env.cr.execute("UPDATE account_invoice SET write_date = now() - interval '1 day' + %s * interval '1 minute' WHERE id = %s", [minuto, factura.id])
        self.company.eicr_signature = self.nueva
        tools = type(self.env["eicr.tools"])
        original = tools._firmar_documento

        def firmar(modelo, documento):
            if documento == primera:
                modelo.env.cr.execute("UPDATE account_invoice SET state = 'cancel' WHERE id = %s", [segunda.id])
            return original(modelo, documento)

        parchar(self, tools, "_firmar_documento", firmar)
        self.cron()
        self.assertEqual((self.hacienda.claves, segunda.xml_comprobante), ([primera.number_electronic], False))

    def test_si_no_se_puede_probar_la_llave_sale_lo_que_ya_tiene_firma(self):
        lista = self.factura()
        lista.action_invoice_open()
        espera = self.pedida_en_caja()

        def disco_lleno(modelo, xml, company):
            raise OSError("No space left on device")

        parchar(self, type(self.env["eicr.tools"]), "_firmar_xml", disco_lleno)
        self.cron()
        self.assertEqual(self.hacienda.claves, [lista.number_electronic])
        self.assertEqual(espera.state_tributacion, "pendiente")
        self.assertIn("No space left on device", espera.respuesta_tributacion)

    def test_el_cargo_de_servicio_cuando_hay_varios_impuestos_de_servicio(self):
        """El cron ve los de todas las compañías, y una puede tener el de ventas y el de compras."""
        servicio = crear_impuesto_de_servicio(self.company)
        crear_impuesto_de_servicio(self.company, "purchase")
        crear_impuesto_de_servicio(self.env["res.company"].create({"name": "Otra S.A."}))
        factura = self.pedida_en_caja(impuestos=servicio)
        self.company.eicr_signature = self.nueva
        self.cron()
        xml = base64.b64decode(factura.xml_comprobante)
        self.assertIn(b"<MontoCargo>100.0</MontoCargo>", xml)
        self.assertIn(b"<MontoTotalLinea>1000.0</MontoTotalLinea>", xml)

    def test_una_nota_de_credito_sin_firma_se_firma_y_se_envia(self):
        self.con_cedula()
        original = self.factura()
        original.action_invoice_open()
        original.state_tributacion = "aceptado"
        nota = self.factura(type="out_refund", name="Devolución", refund_invoice_id=original.id, reference_code_id=self.env["reference.code"].search([], limit=1).id)
        nota.action_invoice_open()
        nota.xml_comprobante = sin_firma(nota.xml_comprobante)
        self.cron()
        self.cron()
        self.assertEqual((self.hacienda.claves, raiz(nota.xml_comprobante)), ([nota.number_electronic], "NotaCreditoElectronica"))

    def test_enviar_por_correo_una_factura_que_espera_la_firma(self):
        ventana = self.pedida_en_caja().action_invoice_sent()
        self.assertEqual(ventana["res_model"], "mail.compose.message")

    def test_el_cron_no_firma_por_su_cuenta_las_de_proveedor(self):
        por_pagar = crear_cuenta(self.env, "PRUEBA3", "payable", reconcile=True)
        factura = self.factura(type="in_invoice", account_id=por_pagar.id, journal_id=crear_diario(self.env, "PRV", "purchase").id)
        factura.action_invoice_open()
        factura.write({"state_tributacion": "pendiente", "xml_supplier_approval": xml_de_proveedor(1)})
        self.cron()
        self.assertEqual((factura.state_tributacion, factura.xml_comprobante, self.hacienda.recibidos), ("pendiente", False, []))
        # si el usuario la pide, sí se firma y se envía
        factura.action_enviar_aceptacion({})
        # una que guardó sin firma una versión anterior no sale, y el mensaje dice qué hacer
        factura.xml_comprobante = sin_firma(factura.xml_comprobante)
        self.cron()
        self.assertEqual((factura.state_tributacion, factura.xml_comprobante, self.hacienda.recibidos), ("pendiente", False, []))
        self.assertIn("Enviar Mensaje Receptor", factura.respuesta_tributacion)
        factura.action_enviar_aceptacion({})
        self.assertFalse(factura.respuesta_tributacion)
        self.cron()
        self.assertEqual((factura.state_tributacion, self.hacienda.todo_firmado), ("recibido", True))

    def test_regenerar_una_de_proveedor_que_no_se_puede_aceptar_la_deja_como_estaba(self):
        por_pagar = crear_cuenta(self.env, "PRUEBA3", "payable", reconcile=True)
        factura = self.factura(
            type="in_invoice", account_id=por_pagar.id, journal_id=crear_diario(self.env, "PRV", "purchase").id, xml_supplier_approval=xml_de_proveedor(1))
        factura.action_invoice_open()
        factura.write({"state_tributacion": "rechazado", "xml_supplier_approval": xml_de_proveedor(1, con_receptor=False)})
        factura.invalidate_cache()      # leído de la base, como lo ve el usuario
        antes = (factura.number, factura.number_electronic, factura.xml_comprobante, factura.state_tributacion)
        self.assertTrue(factura.xml_comprobante)
        self.env["eicr.remake_xml"].create({"invoice_id": factura.id}).action_remake_xml_confirm()
        self.assertEqual((factura.number, factura.number_electronic, factura.xml_comprobante, factura.state_tributacion), antes)
        self.assertIn("no trae los datos para aceptarlo", factura.message_ids[0].body)

    def test_el_tipo_de_documento_lo_decide_el_numero(self):
        for version in ("v4.3", "v4.4"):
            self.company.eicr_version_id = self.env["electronic_invoice.version"].search([("name", "=", version)])
            self.cliente.write({"vat": False, "identification_id": False})
            factura = self.factura()
            factura.action_invoice_open()
            self.assertEqual((factura.number[8:10], raiz(factura.xml_comprobante)), ("04", "TiqueteElectronico"))
            # el cliente da su cédula después: el número ya es de tiquete, y una factura con ese número sería rechazada
            self.con_cedula()
            factura.state_tributacion = "rechazado"
            self.env["eicr.remake_xml"].create({"invoice_id": factura.id}).action_remake_xml_confirm()
            self.assertEqual((factura.number[8:10], raiz(factura.xml_comprobante)), ("04", "TiqueteElectronico"))
            self.assertNotIn(b"<Receptor>", base64.b64decode(factura.xml_comprobante))
            # con un número nuevo sí puede ser una factura
            factura.state_tributacion = "rechazado"
            self.env["eicr.remake_xml"].create({"invoice_id": factura.id, "keep_clave": False}).action_remake_xml_confirm()
            self.assertEqual((factura.number[8:10], raiz(factura.xml_comprobante)), ("01", "FacturaElectronica"))

            factura = self.factura()
            factura.action_invoice_open()
            self.assertEqual((factura.number[8:10], raiz(factura.xml_comprobante)), ("01", "FacturaElectronica"))
            self.assertIn(b"<Receptor>", base64.b64decode(factura.xml_comprobante))
            self.cliente.identification_id = identificacion(self.env, "05")
            with self.assertRaises(UserError) as error:
                self.env["eicr.tools"].get_xml(factura)
            self.assertIn("no tiene una identificación válida", error.exception.name)

    def test_el_archivo_de_una_nota_de_credito_dice_lo_que_es(self):
        self.con_cedula()
        original = self.factura()
        original.action_invoice_open()
        nota = self.factura(type="out_refund", name="Devolución", refund_invoice_id=original.id, reference_code_id=self.env["reference.code"].search([], limit=1).id)
        nota.action_invoice_open()
        self.assertEqual(raiz(nota.xml_comprobante), "NotaCreditoElectronica")
        self.assertEqual(nota.fname_xml_comprobante, "NotaCreditoElectronica_%s.xml" % nota.number_electronic)
