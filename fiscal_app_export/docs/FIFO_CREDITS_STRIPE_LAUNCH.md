# Preparación de Stripe para créditos FIFO

La configuración de producción parte con las ventas desactivadas. Activar ventas requiere autorización para el lanzamiento. Los datos de prueba y de producción se administran por separado.

## Preparación

1. Confirmar que el servicio de producción arranca con la revisión de conciliación `c5d6e7f8a9b0`. La aplicación debe conservar acceso al libro de movimientos y a la tabla de resoluciones.
2. Confirmar los paquetes e importes que se ofrecerán. Revisar la presentación del precio y el tratamiento de impuestos y facturación con quien lleve la contabilidad. Esta integración no calcula impuestos ni emite facturas por sí misma.
3. En Stripe, verificar el estado de la cuenta y la configuración del Checkout alojado. Preparar una clave restringida para crear sesiones de Checkout. Guardarla como variable sellada `STRIPE_CREDITS_LIVE_SECRET` en la aplicación de producción. Mantener `FIFO_CREDITS_LIVE_ENABLED` desactivada durante esta preparación.
4. Configurar el destino activo `https://marianosevilla.com/api/webhooks/stripe-credits-live` con los eventos `checkout.session.completed`, `checkout.session.async_payment_succeeded` y `charge.refunded`. Guardar su secreto de firma como `STRIPE_CREDITS_LIVE_WEBHOOK_SECRET`. El destino de prueba conserva su nombre y su propio secreto.
5. Provisionar `FIFO_CREDITS_REPORT_KEY` como secreto de producción. Custodiar una copia recuperable en el gestor de secretos aprobado. La clave cifra los PDF y es necesaria para volver a abrirlos.

## Lanzamiento en enero

- Cuando se autorice, establecer `FIFO_CREDITS_ENABLED=true` y `FIFO_CREDITS_LIVE_ENABLED=true`. Mantener `FIFO_CREDITS_TEST_MODE` desactivada y `FIFO_CREDITS_SALES_PAUSED` desactivada.
- Verificar por separado la apertura de Checkout y la acreditación debida al webhook. Para una compra básica, comprobar una sola anotación de 110 créditos por 15,90 € y repetir la entrega del evento. Confirmar el saldo y la generación y descarga de un informe.
- Si hay que pausar **nuevas ventas**, establecer `FIFO_CREDITS_SALES_PAUSED=true`. Mantener la firma del webhook y los ajustes de análisis activos para atender pagos iniciados y créditos ya comprados. Revisar por separado las sesiones de Checkout que ya estén abiertas.
- Una incidencia de entrega se resuelve en créditos por el procedimiento de soporte. Un evento de devolución monetaria que ya se produjo en Stripe congela el saldo y queda para revisión. La aplicación no inicia reembolsos monetarios.

Referencias de Stripe

- [Lista de puesta en producción](https://docs.stripe.com/get-started/checklist/go-live)
- [Acreditación de compras en Checkout](https://docs.stripe.com/checkout/fulfillment)
- [Claves y permisos](https://docs.stripe.com/keys)
