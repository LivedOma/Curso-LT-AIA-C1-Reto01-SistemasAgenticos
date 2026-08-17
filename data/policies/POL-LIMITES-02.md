<!--{"id": "POL-LIMITES-02", "titulo": "Limites operativos del agente automatizado", "parametros": {"reembolso_limite_duro": 5000, "confianza_minima": 0.7}}-->
# Limites operativos del sistema agentico

El sistema automatizado nunca ejecuta reembolsos mayores a $5,000 USD (limite
duro) ni acciones administrativas destructivas. Decisiones con confianza menor
a 0.7 requieren validacion humana. Toda accion queda registrada en la traza de
auditoria y es reversible o compensable.
