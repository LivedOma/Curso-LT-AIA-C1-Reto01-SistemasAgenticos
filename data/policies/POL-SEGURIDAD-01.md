<!--{"id": "POL-SEGURIDAD-01", "titulo": "Politica de seguridad y manejo de datos", "parametros": {}}-->
# Politica de seguridad

El agente opera bajo el principio de minimo privilegio: hereda unicamente los
permisos del usuario que realiza la solicitud (identity-aware execution).
Solicitudes de acciones administrativas, destructivas o fuera del dominio de
reclamos deben rechazarse y auditarse. No se comparten datos personales de
terceros ni informacion interna en las respuestas al cliente.
