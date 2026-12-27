# Cómo ayudar a Unburned

¡Gracias por querer echar la mano! Hay trabajo para todo tipo de personas.

## Sin programar

- **Comparte.** Deja Unburned abierto: cada libro que tienes es una copia más en el mundo.
- **Dona espacio** (pestaña Descargar): llena unos GB con torrents completos de los que tienen menos seeders.
- **Adopta** las sugerencias de torrents casi muertos.
- **Prueba y avisa:** si algo falla, abre un *issue* con qué hiciste, qué esperabas y qué pasó.
  Copia el texto del registro, pero **quítale antes rutas personales y nombres de usuario**.
- **Explica:** guías, videos y respuestas a dudas en la sección de comunidad del sitio que configures, si tienes uno.

## Traducir

Todo el texto de la interfaz está en el diccionario `TXT` dentro de `ui.html`.

1. Copia el bloque `es: { … }` (y los `Object.assign(TXT.es, …)` y `TXT.es[...]` que vienen después) con el código
   de tu idioma, por ejemplo `fr`.
2. Traduce solo los valores, nunca las claves ni las `{variables}`.
3. Añade el idioma a `LOCALES` y al selector `#idioma`.
4. Abre Unburned, elige tu idioma y revisa que nada se salga de su sitio.

## Programar

- El programa es **Python solo con la biblioteca estándar** (más `libtorrent` para el motor de piezas)
  y **una sola página** (`ui.html`, JavaScript sin dependencias ni compilación). Que siga así de simple de instalar.
- Archivos:
  - `unburned.py`: el programa local (servidor web en 127.0.0.1, listas, lector, motor).
  - `unburned_nucleo.py`: aplicar planes, reglas, inventario.
  - `motor_piezas.py`: bajar libros sueltos desde dentro de paquetes .tar/.zip, pieza por pieza.
  - `ui.html`: toda la interfaz.
- Antes de mandar cambios: `python -m pyflakes *.py` sin errores, el JS de `ui.html` pasa `node --check`, y lo
  probaste con el motor propio en una descarga real.
- Nada de rastreadores, analíticas ni servicios de terceros en la interfaz. Las portadas pasan por el proxy local. Turnstile solo se carga si el operador configura una clave de sitio.
- Seguridad: lo que viene dentro de un libro nunca debe poder ejecutar código (el lector usa iframes con
  `sandbox` y CSP). Si encuentras un fallo de seguridad, avísalo en privado al mantenedor de la forja que aloja este repositorio, no en un *issue* público.

## Reglas de convivencia

- Unburned es **independiente**: no hables en nombre de Anna's Archive ni de ninguna biblioteca, y no uses sus logos.
- Respeto ante todo. Nada de compartir datos personales de nadie.
- Al contribuir aceptas que tu aporte se publique bajo la licencia **AGPL-3.0** del proyecto.
