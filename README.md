# fe-hacienda-cr-odoo
Facturación Electrónica de Costa Rica para Odoo

## La llave criptográfica

Se carga en el perfil de la compañía, junto con su PIN. Sirven los dos formatos que ha entregado Hacienda: el nuevo
(cifrado con AES-256) y el anterior. El servidor necesita `java` y `openssl`.

Si la llave no puede firmar (está vencida, el PIN no la abre o el archivo está dañado), ningún comprobante sale sin firma:

| Documento | Qué pasa | Qué hacer |
|---|---|---|
| Factura, nota de crédito o aceptación de una factura de proveedor | No se valida, y el mensaje dice la causa | Cargar la llave nueva y validar |
| Venta del punto de venta, y su factura si el cajero la pidió | Se guarda como *Pendiente*, con la causa a la vista | Cargar la llave nueva: el cron firma y envía lo que está esperando |
| Gasto | Queda *Pendiente*, con la causa en el gasto | Igual que la venta |

En cada vuelta el cron (*Valida Facturas Hacienda*) firma hasta 4 documentos de cada tipo, empezando por los que llevan más
tiempo esperando, y envía hasta 4. Lo que falla vuelve a intentarse, después de los demás.

Lo que Hacienda ya rechazó no se reenvía solo: hay que usar *Regenerar XML*. El tipo de documento lo decide el número: el que
se numeró como tiquete sigue siendo un tiquete aunque el cliente ya tenga cédula. Para que una factura cambie de tipo hay que
desmarcar *Mantener Clave*, y así toma un número nuevo.

## Pruebas

```
odoo -d <base de pruebas> -u cr_electronic_invoice --test-enable --stop-after-init
```

Corren las de este módulo y las de los que dependen de él y estén instalados, con o sin datos de demostración. No usan
internet ni una llave real: las llaves de prueba se crean con `openssl` en el momento. Revise que el registro diga
`Ran N tests`: si Odoo no encuentra las pruebas también termina con código 0.
