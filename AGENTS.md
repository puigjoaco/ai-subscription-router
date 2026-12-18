# AI Subscription Router

Publica en `origin` (`puigjoaco/ai-subscription-router`) y recibe las actualizaciones del original por `upstream`. Donde choque con las reglas generales, rigen las generales.

- En Codex usa primero el cupo incluido de todas las cuentas utilizables, incluso en conversaciones con afinidad. Solo cuando se agote o no esté disponible, usa créditos de una cuenta que tenga permiso. Una lectura incierta no libera una reserva. Distingue la pausa automática del permiso de gasto y conserva los ajustes de cada cuenta.
- Antes de configurar o verificar proveedores, lee `docs/t3-router-providers.md` y los pasos 7 y 9 del `README.md`. Antigravity usa su conexión oficial directa, nunca el gateway. Él inicia su sesión en T3. Documenta en la guía de reinstalación el cambio mínimo necesario.
- No agregues reglas de KWin que afecten a `google-chrome`: Codex maneja ese navegador.
- Mantén `scripts/claude-gateway.py` en su ruta: lo usa el particular general `systemd-wait.md`.
- Antes de desplegar o cerrar un cambio, lee `reglas/despliegue.md`.
