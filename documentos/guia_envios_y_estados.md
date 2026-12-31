# Guía de estados de pedido y envíos - TiendaSur (documento ficticio)

El agente consulta el estado del pedido en el sistema de pedidos y responde usando únicamente el estado que figura ahí.

## Estados del pedido

Un pedido pasa por estos estados: PENDIENTE_PAGO cuando todavía no se acreditó el pago, EN_PREPARACION cuando el depósito arma el paquete, DESPACHADO cuando el paquete salió del depósito y fue entregado al correo, EN_REPARTO cuando el correo lo tiene en la última etapa de entrega, ENTREGADO cuando el cliente lo recibió y DEMORADO cuando superó el plazo prometido sin novedades.

## Plazos de entrega

El plazo estimado es de 3 a 5 días hábiles en el área metropolitana y de 5 a 8 días hábiles en el interior del país. El plazo se cuenta desde que el pedido pasa a EN_PREPARACION. Los pedidos con pago pendiente no tienen plazo hasta que se acredita el pago.

## Pedido demorado

Un pedido se considera demorado cuando pasó un día hábil del plazo máximo sin llegar a ENTREGADO. En ese caso el agente informa el último estado registrado, pasa el código de seguimiento del correo si el pedido está DESPACHADO y abre un reclamo con el correo. No se prometen fechas nuevas.

## Cobertura de envíos

TiendaSur envía solamente dentro del territorio argentino mediante correo privado. El retiro en sucursal está disponible en las sucursales de Buenos Aires, Córdoba y Rosario.

## Retiro de devoluciones

Para devoluciones aceptadas, el correo retira el paquete en el domicilio del cliente dentro de los 5 días hábiles posteriores a la aprobación. El cliente recibe un código de retiro por el mismo canal en que consultó.
