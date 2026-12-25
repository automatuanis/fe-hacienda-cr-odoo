# -*- coding: utf-8 -*-
"""Llaves criptográficas de prueba, hechas con openssl en el momento. Nunca se guarda una llave en el repositorio."""
import base64
import hashlib
import os
import subprocess
import tempfile
from datetime import datetime, timedelta

from lxml import etree

DS = "{http://www.w3.org/2000/09/xmldsig#}"
PIN = "pin-de-prueba-7391"
CIFRADO = {
    # como las entrega Hacienda hoy, y como las entregaba antes
    "nueva": ["-keypbe", "AES-256-CBC", "-certpbe", "AES-256-CBC", "-macalg", "sha256"],
    "anterior": ["-keypbe", "PBE-SHA1-3DES", "-certpbe", "PBE-SHA1-RC2-40", "-macalg", "sha1"],
}
CONFIGURACION = """
[ca]
default_ca = prueba
[prueba]
database = indice
serial = serie
new_certs_dir = .
default_md = sha256
policy = reglas
[reglas]
commonName = supplied
"""


def crear_llave(formato, desde=-30, hasta=365, pin=PIN):
    """Devuelve (PKCS#12, certificado), los dos en base64. desde y hasta: días de vigencia contados desde hoy."""

    def fecha(dias):
        return (datetime.utcnow() + timedelta(days=dias)).strftime("%y%m%d%H%M%SZ")

    with tempfile.TemporaryDirectory() as carpeta:

        def openssl(*argumentos):
            subprocess.run(["openssl"] + list(argumentos), cwd=carpeta, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        for nombre, texto in (("ca.conf", CONFIGURACION), ("indice", ""), ("serie", "01\n")):
            with open(os.path.join(carpeta, nombre), "w") as archivo:
                archivo.write(texto)
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-keyout", "llave.pem", "-out", "solicitud.pem", "-subj", "/CN=PRUEBA")
        openssl("ca", "-batch", "-notext", "-config", "ca.conf", "-selfsign", "-keyfile", "llave.pem", "-in", "solicitud.pem",
                "-startdate", fecha(desde), "-enddate", fecha(hasta), "-out", "cert.pem")
        exportar = ["pkcs12", "-export", "-inkey", "llave.pem", "-in", "cert.pem", "-passout", "pass:" + pin, "-out", "llave.p12"] + CIFRADO[formato]
        try:
            openssl(*exportar)
        except subprocess.CalledProcessError:  # OpenSSL 3 solo hace las anteriores con -legacy; OpenSSL 1.1 no conoce esa opción
            openssl(*(exportar + ["-legacy"]))
        openssl("x509", "-in", "cert.pem", "-outform", "DER", "-out", "cert.der")
        leidos = []
        for nombre in ("llave.p12", "cert.der"):
            with open(os.path.join(carpeta, nombre), "rb") as archivo:
                leidos.append(base64.b64encode(archivo.read()))
        return tuple(leidos)


def firma(xml_base64):
    """(certificado, valor) de la firma de un comprobante, o None si no tiene."""
    valor = etree.fromstring(base64.b64decode(xml_base64)).find(".//%sSignatureValue" % DS)
    if valor is None:
        return None
    certificado = valor.getparent().find(".//%sX509Certificate" % DS)
    return "".join(certificado.text.split()).encode(), "".join(valor.text.split())


def firma_valida(xml_base64):
    """Comprueba la firma como lo hace quien la recibe, con openssl y sin usar el firmador.

    Son dos cosas: que el resumen firmado sea el de este documento, y que lo haya firmado la llave del certificado."""
    documento = etree.fromstring(base64.b64decode(xml_base64))
    bloque = documento.find(".//%sSignature" % DS)
    firmado = bloque.find(DS + "SignedInfo")

    def valor(ruta):
        return base64.b64decode(bloque.find(ruta).text)

    canonico = etree.tostring(firmado, method="c14n")
    with tempfile.TemporaryDirectory() as carpeta:
        for nombre, contenido in (("cert.der", valor(".//%sX509Certificate" % DS)), ("valor", valor(DS + "SignatureValue")), ("texto", canonico)):
            with open(os.path.join(carpeta, nombre), "wb") as archivo:
                archivo.write(contenido)
        publica = subprocess.run(["openssl", "x509", "-inform", "DER", "-in", "cert.der", "-pubkey", "-noout"], cwd=carpeta, stdout=subprocess.PIPE, check=True).stdout
        with open(os.path.join(carpeta, "publica.pem"), "wb") as archivo:
            archivo.write(publica)
        de_la_llave = subprocess.run(["openssl", "dgst", "-sha256", "-verify", "publica.pem", "-signature", "valor", "texto"],
                                     cwd=carpeta, stdout=subprocess.PIPE, stderr=subprocess.PIPE).returncode == 0

    referencia = [r for r in firmado.findall(DS + "Reference") if r.get("URI") == ""][0]
    esperado = base64.b64decode(referencia.find(DS + "DigestValue").text)
    bloque.getparent().remove(bloque)
    del_documento = hashlib.sha256(etree.tostring(documento, method="c14n")).digest() == esperado
    return de_la_llave and del_documento
