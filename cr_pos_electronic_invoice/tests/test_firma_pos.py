# -*- coding: utf-8 -*-
import base64

import psycopg2.extensions

from odoo import fields
from odoo.addons.cr_electronic_invoice.tests.comun import (
    aislar, crear_cuenta, crear_diario, crear_impuesto_de_servicio, identificacion, parchar, preparar_emisor, raiz, sin_firma)
from odoo.addons.cr_electronic_invoice.tests.llaves import crear_llave, firma_valida
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, at_install, post_install
from odoo.tools import mute_logger


@at_install(False)     # Odoo 11 solo corre las at_install en bases con datos de demostración
@post_install(True)
class TestFirmaPos(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super(TestFirmaPos, cls).setUpClass()
        cls.nueva, _ = crear_llave('nueva')
        cls.vencida, _ = crear_llave('anterior', desde=-400, hasta=-35)

    def setUp(self):
        super(TestFirmaPos, self).setUp()
        self.hacienda = aislar(self)
        self.company = self.env.user.company_id
        preparar_emisor(self.company, self.vencida)
        self.producto = self.env['product.product'].create({
            'name': 'Café', 'list_price': 1000.0, 'available_in_pos': True,
            'property_account_income_id': crear_cuenta(self.env, 'POSPRB3', 'revenue').id})
        cobrar = crear_cuenta(self.env, 'POSPRB1', 'receivable', reconcile=True)
        self.env.user.partner_id.property_account_receivable_id = cobrar
        self.cliente = self.env['res.partner'].create({'name': 'Cliente de prueba', 'property_account_receivable_id': cobrar.id})
        liquidez = crear_cuenta(self.env, 'POSPRB2', 'liquidity')
        self.caja = self.env['account.journal'].create({
            'name': 'Caja', 'code': 'CJPRB', 'type': 'cash', 'journal_user': True,
            'default_debit_account_id': liquidez.id, 'default_credit_account_id': liquidez.id})
        config = self.env['pos.config'].create({
            'name': 'Caja de prueba', 'journal_id': crear_diario(self.env, 'VTPRB', 'sale').id, 'journal_ids': [(6, 0, self.caja.ids)],
            'invoice_journal_id': crear_diario(self.env, 'FCPRB', 'sale').id})
        config.sequence_id.write({'prefix': False, 'padding': 10, 'code': '1'})
        config.open_session_cb()
        self.sesion = config.current_session_id
        self.numero = 0

    def vender(self, cliente=None, factura=False, impuestos=()):
        """Una venta tal como la manda la pantalla del punto de venta."""
        self.numero += 1
        impuesto = sum(10.0 * i.amount for i in impuestos)
        referencia = '00001-001-%04d' % self.numero
        ids = self.env['pos.order'].create_from_ui([{'id': referencia, 'to_invoice': factura, 'data': {
            'name': 'Order ' + referencia, 'uid': referencia, 'user_id': self.env.uid, 'pos_session_id': self.sesion.id, 'sequence_number': self.numero,
            'creation_date': fields.Datetime.now(), 'partner_id': cliente and cliente.id, 'fiscal_position_id': False,
            'pricelist_id': self.sesion.config_id.pricelist_id.id,
            'amount_paid': 1000.0 + impuesto, 'amount_total': 1000.0 + impuesto, 'amount_tax': impuesto, 'amount_return': 0.0,
            'lines': [[0, 0, {'product_id': self.producto.id, 'qty': 1, 'price_unit': 1000.0, 'discount': 0, 'pack_lot_ids': [],
                              'tax_ids': [[6, False, [i.id for i in impuestos]]]}]],
            'statement_ids': [[0, 0, {'name': fields.Datetime.now(), 'amount': 1000.0 + impuesto, 'journal_id': self.caja.id, 'account_id': self.caja.default_debit_account_id.id,
                                      'statement_id': self.sesion.statement_ids[0].id}]]}}])
        return self.env['pos.order'].browse(ids)

    def cron(self, **opciones):
        self.hacienda.recibidos[:] = []
        self.env.cr.commit()        # el cron empieza con todo guardado
        self.env['eicr.hacienda']._validahacienda(**opciones)
        self.assertTrue(self.hacienda.todo_firmado)

    def test_con_una_llave_que_sirve_se_firma_al_vender_y_se_envia(self):
        self.company.eicr_signature = self.nueva
        orden = self.vender()
        self.assertEqual((orden.state, orden.state_tributacion), ('paid', 'pendiente'))
        self.assertTrue(firma_valida(orden.xml_comprobante))
        self.assertEqual(orden.fname_xml_comprobante, 'TiqueteElectronico_%s.xml' % orden.number_electronic)
        self.cron()
        self.assertEqual(self.hacienda.claves, [orden.number_electronic])
        self.assertEqual(orden.state_tributacion, 'recibido')

    def test_con_una_llave_vencida_la_venta_se_guarda_y_se_ve_la_causa(self):
        orden = self.vender()
        self.assertEqual((orden.state, orden.state_tributacion), ('paid', 'pendiente'))
        self.assertFalse(orden.xml_comprobante)
        self.assertIn('no está vigente', orden.respuesta_tributacion)

    def test_el_cargo_de_servicio_cuando_hay_varios_impuestos_de_servicio(self):
        """Una compañía puede tener el de ventas y el de compras."""
        self.company.eicr_signature = self.nueva
        servicio = crear_impuesto_de_servicio(self.company)
        crear_impuesto_de_servicio(self.company, 'purchase')
        xml = base64.b64decode(self.vender(impuestos=servicio).xml_comprobante)
        self.assertIn(b'<MontoCargo>100.0</MontoCargo>', xml)
        self.assertIn(b'<MontoTotalLinea>1000.0</MontoTotalLinea>', xml)

    def test_pedir_factura_en_la_caja_con_una_llave_vencida_no_detiene_la_venta(self):
        orden = self.vender(self.cliente, factura=True)
        factura = orden.invoice_id
        self.assertEqual((orden.state, factura.state, factura.state_tributacion), ('invoiced', 'open', 'pendiente'))
        self.assertFalse(factura.xml_comprobante)
        self.assertIn('no está vigente', factura.respuesta_tributacion)
        clave = factura.number_electronic
        self.company.eicr_signature = self.nueva
        self.cron()
        self.assertIn(clave, self.hacienda.claves)
        self.assertEqual(factura.state_tributacion, 'recibido')

    def test_una_venta_que_no_se_puede_convertir_en_xml_se_guarda_igual(self):
        self.company.write({'eicr_signature': self.nueva, 'eicr_activity_ids': [(5,)]})
        orden = self.vender()
        self.assertEqual((orden.state, orden.state_tributacion), ('paid', 'pendiente'))
        self.assertIn('No se pudo generar el XML', orden.respuesta_tributacion)

    def test_el_cron_no_envia_ni_esconde_lo_que_no_esta_firmado(self):
        ordenes = self.vender() | self.vender() | self.vender()
        intentos, original = [], type(self.env['eicr.tools'])._firmar_xml
        parchar(self, type(self.env['eicr.tools']), '_firmar_xml', lambda s, xml, c: intentos.append(c) or original(s, xml, c))
        self.cron()
        self.assertEqual(self.hacienda.recibidos, [])
        self.assertEqual(set(ordenes.mapped('state_tributacion')), {'pendiente'}, "'na' las escondería")
        self.assertEqual(len(intentos), 1, 'la llave se prueba una vez, no una por orden')

    def test_un_xml_viejo_sin_firma_no_sale_y_se_vuelve_a_firmar(self):
        self.company.eicr_signature = self.nueva
        orden = self.vender()
        clave = orden.number_electronic
        orden.xml_comprobante = sin_firma(orden.xml_comprobante)
        self.cron()
        self.assertEqual((self.hacienda.recibidos, orden.state_tributacion), ([], 'pendiente'))
        self.cron()
        self.assertEqual((self.hacienda.claves, orden.state_tributacion), ([clave], 'recibido'))

    def test_el_cron_no_toca_las_de_una_compania_sin_facturacion_electronica(self):
        orden = self.vender()
        self.company.write({'eicr_signature': self.nueva, 'eicr_environment': 'disabled'})
        self.cron()
        self.assertEqual((orden.xml_comprobante, self.hacienda.recibidos), (False, []))

    def test_la_causa_que_se_ve_es_la_de_hoy(self):
        orden = self.vender()
        self.assertIn('no está vigente', orden.respuesta_tributacion)
        self.company.write({'eicr_signature': self.nueva, 'eicr_pin': 'pin-equivocado'})
        self.cron()
        self.assertIn('El PIN no abre la llave', orden.respuesta_tributacion)

    def test_el_cron_firma_y_envia_cuando_la_llave_vuelve_a_servir(self):
        orden = self.vender()
        antes = (orden.number_electronic, orden.name, orden.fecha)
        self.company.eicr_signature = self.nueva
        self.cron()
        self.assertTrue(firma_valida(orden.xml_comprobante))
        self.assertEqual(self.hacienda.claves, [antes[0]])
        self.assertEqual((orden.number_electronic, orden.name, orden.fecha), antes)
        self.assertFalse(orden.respuesta_tributacion)

    def test_el_cron_escribe_los_productos_en_el_idioma_de_la_compania(self):
        self.env['res.lang'].load_lang('es_CR')
        self.company.partner_id.lang = 'es_CR'
        self.producto.with_context(lang='es_CR').name = 'Café chorreado'
        orden = self.vender()
        self.company.eicr_signature = self.nueva
        self.cron()
        self.assertIn('<Detalle>Café chorreado</Detalle>', base64.b64decode(orden.xml_comprobante).decode())

    def test_el_cron_firma_por_tandas(self):
        ordenes = [self.vender() for _ in range(3)]
        self.company.eicr_signature = self.nueva
        self.cron(max_documentos=2)
        self.assertEqual([bool(o.xml_comprobante) for o in ordenes], [True, True, False])
        self.cron(max_documentos=2)
        self.assertTrue(ordenes[2].xml_comprobante)

    def test_la_llave_vencida_de_una_compania_no_detiene_a_otra(self):
        otra = self.env['res.company'].create({'name': 'Otra S.A.'})
        preparar_emisor(otra, self.nueva, '3-101-777777')
        detenidas = self.vender() | self.vender() | self.vender() | self.vender() | self.vender()
        orden = self.vender()
        orden.company_id = otra
        self.cron()
        self.assertEqual(self.hacienda.claves, [orden.number_electronic])
        self.assertFalse(any(detenidas.mapped('xml_comprobante')))

    def test_las_que_esperan_la_firma_no_ocupan_los_lugares_de_las_que_ya_la_tienen(self):
        otra = self.env['res.company'].create({'name': 'Otra S.A.'})
        preparar_emisor(otra, self.nueva, '3-101-777777')
        orden = self.vender()
        orden.company_id = otra
        for _ in range(5):          # más que los 4 documentos por vuelta, y más nuevas
            self.vender()
        self.cron()
        self.assertEqual(self.hacienda.claves, [orden.number_electronic])

    def test_una_caja_de_una_compania_sin_facturacion_electronica(self):
        """No se le pide nada a la llave, y la venta no se envía si la facturación se habilita después."""
        self.company.eicr_environment = 'disabled'
        orden = self.vender()
        self.assertEqual((orden.state, orden.state_tributacion, orden.respuesta_tributacion), ('paid', 'na', False))
        self.company.write({'eicr_environment': 'api-stag', 'eicr_signature': self.nueva})
        self.cron()
        self.assertEqual((orden.xml_comprobante, self.hacienda.recibidos), (False, []))

    def al_firmar(self, orden, hacer):
        """Hace algo justo antes de que el cron firme esa orden."""
        tools = type(self.env['eicr.tools'])
        original = tools._firmar_documento
        parchar(self, tools, '_firmar_documento', lambda s, d: (d == orden and hacer(s.env.cr), original(s, d))[1])

    def test_un_error_de_la_base_en_una_no_pierde_las_demas(self):
        """Es lo que pasa cuando alguien guarda la misma orden a la vez: la transacción ya no sirve."""
        otra = self.env['res.company'].create({'name': 'Otra S.A.'})
        preparar_emisor(otra, self.vencida, '3-101-777777')
        detenida = self.vender()
        detenida.write({'company_id': otra.id, 'respuesta_tributacion': False})
        ordenes = [self.vender() for _ in range(3)]
        self.company.eicr_signature = self.nueva
        for falla in (ordenes[0], ordenes[2]):
            self.al_firmar(falla, lambda cr: cr.execute('SELECT 1/0'))
        self.poner_en_fila(ordenes)
        with mute_logger('odoo.sql_db'):
            self.cron()
        self.assertEqual([bool(o.xml_comprobante) for o in ordenes], [False, True, False])
        self.assertIn('no está vigente', detenida.respuesta_tributacion)

    def test_un_choque_con_otro_usuario_llega_a_odoo_para_que_lo_repita(self):
        """Odoo repite la petición cuando la base avisa que dos usuarios chocaron. Si ese error se pierde, la venta falla en la caja."""
        def choque(tools, documento):
            raise psycopg2.extensions.TransactionRollbackError()
        parchar(self, type(self.env['eicr.tools']), 'get_xml', choque)
        with self.assertRaises(psycopg2.extensions.TransactionRollbackError):
            self.vender()

    def test_el_cron_respeta_lo_que_otro_usuario_cambio_mientras_tanto(self):
        primera, segunda = self.vender(), self.vender()
        nueva = segunda.number_electronic[:-8] + '12345678'
        self.company.eicr_signature = self.nueva
        self.al_firmar(primera, lambda cr: cr.execute('UPDATE pos_order SET number_electronic = %s WHERE id = %s', [nueva, segunda.id]))
        self.poner_en_fila(primera + segunda)
        self.cron()
        self.assertIn(nueva.encode(), base64.b64decode(segunda.xml_comprobante))

    def test_las_ordenes_con_datos_malos_no_detienen_a_las_demas(self):
        """Hay más órdenes malas que lugares en una vuelta: las que fallan pasan al final de la fila."""
        malas, buena = self.vender() | self.vender() | self.vender(), self.vender()
        self.env.cr.execute("UPDATE pos_order SET fecha = NULL WHERE id IN %s", [malas._ids])
        self.poner_en_fila(malas + buena)
        self.company.eicr_signature = self.nueva
        self.cron(max_documentos=3)
        self.assertEqual(self.hacienda.recibidos, [])
        self.assertEqual(set(malas.mapped('state_tributacion')), {'pendiente'})
        for orden in malas:
            self.assertIn('No se pudo generar el XML', orden.respuesta_tributacion)
        self.cron(max_documentos=3)
        self.assertEqual(self.hacienda.claves, [buena.number_electronic])

    def poner_en_fila(self, ordenes):
        """Dentro de una prueba todo se guarda con la misma hora, así que la espera se pone a mano."""
        for minuto, orden in enumerate(ordenes):
            self.env.cr.execute("UPDATE pos_order SET write_date = now() at time zone 'UTC' - interval '1 day' + %s * interval '1 minute' WHERE id = %s", [minuto, orden.id])
        self.env.clear()

    def test_el_tipo_de_documento_lo_decide_el_numero(self):
        """Entre la venta y la firma pueden cambiar los datos del cliente."""
        orden = self.vender(self.cliente)
        self.assertEqual(orden.name[8:10], '04')
        self.cliente.write({'vat': '9-9999-9999', 'identification_id': identificacion(self.env, '01')})
        otra = self.vender(self.cliente)
        self.assertEqual(otra.name[8:10], '01')
        self.company.eicr_signature = self.nueva
        self.cron()
        self.assertEqual((raiz(orden.xml_comprobante), raiz(otra.xml_comprobante)), ('TiqueteElectronico', 'FacturaElectronica'))
        self.assertNotIn(b'<Receptor>', base64.b64decode(orden.xml_comprobante))
        self.assertIn(b'<Receptor>', base64.b64decode(otra.xml_comprobante))

        self.company.eicr_signature = self.vencida
        orden = self.vender(self.cliente)
        self.cliente.identification_id = identificacion(self.env, '05')
        self.company.eicr_signature = self.nueva
        self.cron()
        self.assertFalse(orden.xml_comprobante)
        self.assertIn('no tiene una identificación válida', orden.respuesta_tributacion)

    def regenerar(self, ordenes):
        """El asistente tal como se abre desde la lista de órdenes."""
        ordenes.write({'state_tributacion': 'rechazado'})
        asistente = self.env['pos.order.remake_xml'].with_context(active_model='pos.order', active_ids=ordenes.ids).create({'keep_clave': False})
        self.env.cr.commit()
        return asistente

    def test_regenerar_con_una_llave_vencida_avisa_y_no_cambia_la_orden(self):
        self.company.eicr_signature = self.nueva
        orden = self.vender()
        asistente = self.regenerar(orden)
        orden.invalidate_cache()    # leído de la base, como lo ve el usuario
        antes = (orden.number_electronic, orden.xml_comprobante)
        self.company.eicr_signature = self.vencida
        self.env.cr.commit()
        with self.assertRaises(UserError) as error:
            asistente.action_remake_xml_confirm()
        self.assertIn('Se regeneraron 0 de 1', error.exception.name)
        self.assertIn('no está vigente', error.exception.name)
        self.assertEqual((orden.number_electronic, orden.xml_comprobante), antes)
        self.assertEqual(orden.state_tributacion, 'rechazado')

    def test_confirmar_otra_vez_solo_regenera_las_que_fallaron(self):
        self.company.eicr_signature = self.nueva
        buena, mala = self.vender(), self.vender()
        asistente = self.regenerar(buena | mala)
        mala.fecha = False
        self.env.cr.commit()
        with self.assertRaises(UserError) as error:
            asistente.action_remake_xml_confirm()
        self.assertIn('Se regeneraron 1 de 2', error.exception.name)
        antes = (buena.number_electronic, buena.xml_comprobante)
        mala.fecha = '2026-01-02 10:00:00'
        self.env.cr.commit()
        asistente.action_remake_xml_confirm()
        self.assertEqual((buena.number_electronic, buena.xml_comprobante), antes, 'ya estaba lista: no puede cambiar de clave')
        self.assertEqual(mala.state_tributacion, 'pendiente')
        self.assertTrue(firma_valida(mala.xml_comprobante))
