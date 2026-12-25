# -*- coding: utf-8 -*-
import base64
import os
import re
import subprocess
import tempfile
from collections import namedtuple
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from lxml import etree

from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, at_install, post_install

from .comun import silenciar
from .llaves import PIN, crear_llave, firma, firma_valida

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin")
Compania = namedtuple("Compania", "name vat eicr_signature eicr_pin")


def comprobante(clave="1"):
    xml = '<?xml version="1.0" encoding="UTF-8"?>\n<TiqueteElectronico xmlns="https://example.invalid/v4.4"><Clave>%s</Clave><Nombre>Ñandú &amp; Cía</Nombre></TiqueteElectronico>'
    return base64.b64encode((xml % clave).encode("utf-8"))


def texto(xml_base64, etiqueta):
    return etree.fromstring(base64.b64decode(xml_base64)).findtext("{https://example.invalid/v4.4}" + etiqueta)


@at_install(False)     # Odoo 11 solo corre las at_install en bases con datos de demostración
@post_install(True)
class TestFirma(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super(TestFirma, cls).setUpClass()
        cls.nueva, cls.cert_nueva = crear_llave("nueva")
        cls.anterior, cls.cert_anterior = crear_llave("anterior")
        cls.vencida, _ = crear_llave("anterior", desde=-400, hasta=-35)

    def setUp(self):
        super(TestFirma, self).setUp()
        silenciar(self)

    def firmar(self, llave, pin=PIN, xml=None):
        return self.env["eicr.tools"]._firmar_xml(xml or comprobante(), Compania("Prueba S.A.", "3101000000", llave, pin))

    def causa(self, llave, pin=PIN):
        with self.assertRaises(UserError) as error:
            self.firmar(llave, pin)
        return error.exception.name

    def test_firma_con_la_llave_anterior(self):
        self.assertEqual(firma(self.firmar(self.anterior))[0], self.cert_anterior)

    def test_firma_con_la_llave_nueva(self):
        self.assertEqual(firma(self.firmar(self.nueva))[0], self.cert_nueva)

    def test_la_firma_es_valida(self):
        for llave in (self.anterior, self.nueva):
            firmado = self.firmar(llave)
            self.assertTrue(firma_valida(firmado))
            alterado = base64.b64encode(base64.b64decode(firmado).replace(b"<Clave>1<", b"<Clave>2<"))
            self.assertNotEqual(alterado, base64.b64encode(base64.b64decode(firmado)))
            self.assertFalse(firma_valida(alterado), "un documento cambiado después de firmar no puede pasar")

    def test_el_contenido_no_cambia(self):
        firmado = self.firmar(self.nueva, xml=comprobante("506"))
        self.assertEqual((texto(firmado, "Clave"), texto(firmado, "Nombre")), ("506", "Ñandú & Cía"))

    def test_una_llave_vencida_no_devuelve_un_xml_sin_firma(self):
        causa = self.causa(self.vencida)
        self.assertIn("no está vigente", causa)
        self.assertRegex(causa, r"vale del \d+/\d\d/\d{4} al \d+/\d\d/\d{4}")
        self.assertIn("no se envía", causa)

    def test_pin_equivocado(self):
        for llave in (self.anterior, self.nueva):
            causa = self.causa(llave, "pin-equivocado")
            self.assertIn("El PIN no abre la llave", causa)
            self.assertNotIn("pin-equivocado", causa)

    def test_sin_pin(self):
        self.assertIn("El PIN no abre la llave", self.causa(self.nueva, False))

    def test_un_archivo_que_no_es_una_llave(self):
        self.assertIn("no es un archivo .p12 válido", self.causa(base64.b64encode(b"hola")))

    def test_sin_llave(self):
        self.assertIn("Agregue la firma digital", self.causa(False))

    def test_no_quedan_archivos(self):
        antes = os.listdir(BIN)
        with tempfile.TemporaryDirectory() as carpeta, patch.object(tempfile, "tempdir", carpeta):
            self.firmar(self.nueva)
            self.causa(self.vencida)
            self.causa(self.nueva, "pin-equivocado")
            self.assertEqual(os.listdir(carpeta), [])
        self.assertEqual(os.listdir(BIN), antes, "la llave del cliente no puede quedar en el módulo")

    def test_el_pin_no_aparece_en_la_lista_de_procesos(self):
        for llave in (self.anterior, self.nueva):
            ordenes, original = [], subprocess.run

            def run(orden, **opciones):
                ordenes.append(orden)
                return original(orden, **opciones)

            with patch.object(subprocess, "run", run):
                self.firmar(llave)
            self.assertEqual([o[0] for o in ordenes], ["openssl", "openssl", "java"])
            self.assertNotIn(PIN, " ".join(parte for orden in ordenes for parte in orden))

    def test_la_llave_nunca_queda_sin_cifrar(self):
        abiertas, original = [], subprocess.run

        def run(orden, **opciones):
            proceso = original(orden, **opciones)
            carpeta = os.path.dirname(orden[orden.index("-in") + 1] if "-in" in orden else orden[-1])
            self.assertEqual(os.stat(carpeta).st_mode & 0o777, 0o700)
            for nombre in os.listdir(carpeta):
                with open(os.path.join(carpeta, nombre), "rb") as archivo:
                    abiertas.extend(re.findall(rb"BEGIN (?:RSA )?PRIVATE KEY", archivo.read()))
            return proceso

        with patch.object(subprocess, "run", run):
            self.firmar(self.nueva)
        self.assertEqual(abiertas, [])

    def sin_programa(self, programa):
        original = subprocess.run

        def run(orden, **opciones):
            if orden[0] == programa:
                raise FileNotFoundError(programa)
            return original(orden, **opciones)

        return patch.object(subprocess, "run", run)

    def test_si_openssl_falla_no_se_firma(self):
        """No se le pasa la llave original al firmador: recibiría el PIN como argumento, a la vista en la lista de procesos."""
        no_esta, no_responde, original = FileNotFoundError("openssl"), subprocess.TimeoutExpired("openssl", 60), subprocess.run
        for paso, error in (("-in", no_esta), ("-in", no_responde), ("-export", no_responde), ("-export", None)):
            ordenes = []

            def run(orden, **opciones):
                ordenes.append(orden)
                if paso not in orden:
                    return original(orden, **opciones)
                if error:
                    raise error
                return subprocess.CompletedProcess(orden, 1, b"", b"No space left on device")

            with patch.object(subprocess, "run", run):
                self.assertIn("openssl", self.causa(self.anterior))
            self.assertEqual({orden[0] for orden in ordenes}, {"openssl"})

    def test_sin_java(self):
        with self.sin_programa("java"):
            self.assertIn("No se pudo ejecutar el firmador", self.causa(self.nueva))

    def test_dos_firmas_a_la_vez_no_se_mezclan(self):
        claves = [str(n) for n in range(8)]
        with ThreadPoolExecutor(4) as hilos:
            firmados = list(hilos.map(lambda clave: self.firmar(self.nueva, xml=comprobante(clave)), claves))
        self.assertEqual([texto(f, "Clave") for f in firmados], claves)
        self.assertEqual(len({firma(f)[1] for f in firmados}), len(claves))

    def test_probar_la_llave(self):
        tools = self.env["eicr.tools"]
        self.assertFalse(tools._llave_no_firma(Compania("Prueba S.A.", "3101000000", self.nueva, PIN)))
        self.assertIn("no está vigente", tools._llave_no_firma(Compania("Prueba S.A.", "3101000000", self.vencida, PIN)))
