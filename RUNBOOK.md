# Operación del router

## Cambiar tiers sin sorpresas

1. Editar únicamente `models.yaml`; conservar una copia privada previa.
2. La clave de cada backend debe ser su ID exacto en el proveedor.
3. Asignar `tiers.opus`, `tiers.sonnet` y `tiers.haiku` a backends existentes.
4. Mantener la sección `vision` salvo que se quiera cambiar visión explícitamente. Al cambiarla, emparejar por clase de modelo (full con full, flash con flash) y usar como respaldo solo modelos que vean imágenes: `deepseek-v4-pro` es de solo texto.
5. Conservar fallbacks unidireccionales: `opus → haiku`, `sonnet → haiku`.
6. Validar y probar antes de tocar el servicio:

```bash
cd ~/llmrouter
./llmrouter check
./llmrouter test
```

En una pausa entre solicitudes:

```bash
./llmrouter restart
./llmrouter status
```

La validación del controlador sucede antes del reinicio. El proceso genera
archivos privados al arrancar. systemd da hasta 120 segundos al proceso para
cerrar las solicitudes; no es un hot reload ni garantiza cero interrupciones
para streams más largos. No existe un segundo proceso Moon Bridge que reiniciar.

## Errores frecuentes

| Síntoma | Acción |
|---------|--------|
| `429`, código `1308` | Cuota de Z.AI agotada. El cooldown local evita insistir durante cinco minutos; los fallbacks de tier quedan dentro de Z.AI y no rescatan. Esperar el reset remoto. |
| `402`, `billing_error` | Sin saldo en DeepSeek. Solo se nota cuando Z.AI falla, porque el respaldo de visión tampoco responde. Confirmar con `GET https://api.deepseek.com/user/balance` y cargar saldo. |
| `unknown variant mcp_tool_use` | Verificar que el proceso cargó el código actualizado; la prueba de integración reproduce este caso. |
| Thinking multi-turn | Revisar `logs/deepseek_thinking.log`; no borrar historial. Caché acotada y retries compatibles están activos. |
| Imágenes rechazadas | Verificar backend de visión y journal; no activar sondas que registren URLs firmadas. |
| `1261`, `Prompt exceeds max length` | El contexto supera la ventana del modelo. Z.AI y DeepSeek tienen 1M, así que el respaldo lo rechaza igual: compactar explícitamente la conversación; no se recorta automáticamente. |
| Respuestas que "no pueden ver" una imagen | Un pedido con imágenes llegó a `deepseek-v4-pro`, que es de solo texto. Revisar que ninguna cadena de `vision` lo use como respaldo. |
| `models.yaml` inválido | Corregir sin editar archivos generados; `llmrouter check` no modifica el servicio. |
| Puerto ocupado | Revisar `ss -ltnp`; no matar procesos ajenos por número de puerto. |
| Proxy caído | `systemctl --user status llmrouter`; systemd reinicia fallos inesperados automáticamente. |

## Logs y pruebas

```bash
journalctl --user -u llmrouter.service -n 80 --no-pager
./llmrouter test                 # offline; no cuota
./llmrouter test --live          # tres inferencias reales; no ejecutar en bucle
```

No enviar logs o YAML sin revisar/redactar secretos. El chequeo de estado no
usa `/health`, porque puede consumir cuota llamando a proveedores.

## Recuperación

Si un cambio de configuración falla, restaurar la copia privada de `models.yaml`,
validar con `llmrouter check` y reiniciar. Si falla un cambio de código, restaurar
la versión de código validada junto con sus archivos de dependencias; no hacer
upgrades de LiteLLM durante una incidencia. Conservar las credenciales existentes.

En la migración a un único proxy se archivan los artefactos locales de Moon Bridge
en `data/retired-moonbridge-*`, con acceso privado, después de detener su proceso.
Se conserva el respaldo para recuperación; no se toca `~/.codex`.

Para diagnosticar un arranque fallido sin systemd, detener primero el servicio y
ejecutar `.venv/bin/python routerctl.py run` en primer plano. Al terminar, cerrar
ese proceso y volver a `llmrouter start`; nunca levantar ambos en el mismo puerto.
