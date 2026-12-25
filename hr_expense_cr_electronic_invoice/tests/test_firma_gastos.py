# -*- coding: utf-8 -*-
import base64

from odoo.addons.cr_electronic_invoice.tests.comun import aislar, crear_diario, preparar_emisor, xml_de_proveedor
from odoo.addons.cr_electronic_invoice.tests.llaves import crear_llave, firma_valida
from odoo.tests.common import TransactionCase, at_install, post_install


@at_install(False)     # Odoo 11 solo corre las at_install en bases con datos de demostración
@post_install(True)
class TestFirmaGastos(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super(TestFirmaGastos, cls).setUpClass()
        cls.nueva, _ = crear_llave('nueva')
        cls.vencida, _ = crear_llave('anterior', desde=-400, hasta=-35)

    def setUp(self):
        super(TestFirmaGastos, self).setUp()
        self.hacienda = aislar(self)
        self.producto = self.env['product.product'].create({'name': 'Gasto', 'can_be_expensed': True})
        self.proveedor = self.env['res.partner'].create({'name': 'Proveedor'})
        self.claves = 0

    def compania(self, nombre, llave, cedula='3-101-999999'):
        company = self.env['res.company'].create({'name': nombre})
        preparar_emisor(company, llave, cedula)
        crear_diario(self.env, 'CMPRB', 'purchase', company_id=company.id)
        return company

    def gasto(self, company, con_receptor=True, **valores):
        self.claves += 1
        return self.env['hr.expense'].create(dict({
            'name': 'Gasto', 'company_id': company.id, 'state_tributacion': 'pendiente', 'unit_amount': 1000.0, 'product_id': self.producto.id,
            'partner_id': self.proveedor.id, 'employee_id': self.env['hr.employee'].create({'name': 'Persona', 'company_id': company.id}).id,
            'xml_supplier_approval': xml_de_proveedor(self.claves, con_receptor)}, **valores))

    def cron(self):
        self.env.cr.commit()        # el cron empieza con todo guardado
        self.env['eicr.hacienda']._validahacienda()
        self.assertTrue(self.hacienda.todo_firmado)

    def test_la_llave_vencida_de_una_compania_no_detiene_los_gastos_de_otra(self):
        con_problema, otra = self.compania('Vencida S.A.', self.vencida, '3-101-777777'), self.compania('Al día S.A.', self.nueva)
        detenidos = [self.gasto(con_problema) for _ in range(5)]     # más que los 4 documentos por vuelta
        bueno = self.gasto(otra)
        self.cron()
        self.assertEqual(self.hacienda.claves, [bueno.number_electronic])
        self.assertTrue(firma_valida(bueno.xml_comprobante))
        self.assertEqual(bueno.fname_xml_comprobante, 'MensajeReceptor_%s.xml' % bueno.number_electronic)
        self.assertEqual((bueno.state_tributacion, bueno.respuesta_tributacion), ('recibido', False))
        for gasto in detenidos:
            self.assertEqual(gasto.state_tributacion, 'pendiente')
            self.assertIn('no está vigente', gasto.respuesta_tributacion, 'el usuario tiene que ver por qué espera')

    def test_los_que_esperan_la_firma_no_ocupan_los_lugares_de_los_que_ya_la_tienen(self):
        con_problema, otra = self.compania('Vencida S.A.', self.vencida, '3-101-777777'), self.compania('Al día S.A.', self.nueva)
        bueno = self.gasto(otra)
        for _ in range(5):
            self.gasto(con_problema)
        self.cron()
        self.assertEqual(self.hacienda.claves, [bueno.number_electronic])

    def test_una_numeracion_que_no_sirve_no_gasta_numeros(self):
        for cedula, implementacion in (('3-101-777777', 'no_gap'), ('3-101-999999', 'standard')):      # la standard no devuelve los números
            company = self.compania('Al día S.A. ' + implementacion, self.nueva, cedula)
            secuencia = self.env['account.journal'].search([('company_id', '=', company.id), ('type', '=', 'purchase')]).sequence_id
            secuencia.write({'implementation': implementacion, 'padding': 4})       # los dígitos que trae Odoo
            gasto, siguiente = self.gasto(company), secuencia.number_next_actual
            self.cron()
            self.cron()
            self.assertEqual(secuencia.number_next_actual, siguiente)
            self.assertEqual(gasto.state_tributacion, 'pendiente')
            self.assertIn('10 dígitos', gasto.respuesta_tributacion)
            secuencia.padding = 10
            self.cron()
            self.assertEqual(self.hacienda.claves[-1], gasto.number_electronic)

    def test_un_gasto_con_datos_malos_no_detiene_a_los_demas(self):
        company = self.compania('Al día S.A.', self.nueva)
        malo = self.gasto(company, xml_supplier_approval=base64.b64encode(b'esto no es un XML'))
        bueno, sin_referencia = self.gasto(company, reference='F-1'), self.gasto(company, reference=False)
        self.cron()
        self.assertEqual(set(self.hacienda.claves), {bueno.number_electronic, sin_referencia.number_electronic})
        self.assertEqual(malo.state_tributacion, 'pendiente')
        self.assertIn('No se pudo generar el XML', malo.respuesta_tributacion)

    def test_lo_que_no_se_puede_aceptar_no_aplica(self):
        company = self.compania('Al día S.A.', self.nueva)
        sin_receptor, sin_xml = self.gasto(company, con_receptor=False), self.gasto(company, xml_supplier_approval=False)
        self.cron()
        self.assertEqual((sin_receptor.state_tributacion, sin_xml.state_tributacion), ('na', 'na'))
        self.assertEqual(self.hacienda.recibidos, [])
