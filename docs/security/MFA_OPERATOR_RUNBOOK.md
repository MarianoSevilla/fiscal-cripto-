# MFA de administradores: procedimiento del operador

Ámbito: segundo factor (TOTP) de las cuentas con `role = 'admin'`, revocación de
sesiones y suspensión del privilegio de propietario (PR 1, revisión Alembic
`d6e7f8a9b0c1`). Este documento describe cómo se opera; no concede permisos
para ejecutar nada en producción, que sigue sujeto a la autorización del
propietario.

## 1. Requisitos

- Migración `d6e7f8a9b0c1` aplicada de forma explícita (no se aplica al arrancar).
- `MFA_ENCRYPTION_KEY`: clave Fernet propia, distinta de `SECRET_KEY`. Si falta,
  no es válida o coincide con `SECRET_KEY`, la MFA se deniega (503) y ningún
  administrador inscrito obtiene acceso privilegiado.
- `MFA_ENFORCEMENT`: desactivado solo si está ausente o vale exactamente `false`.
  Activado, un administrador sin factor inscrito no tiene acceso privilegiado.
- `OWNER_USER_ID`: id numérico de la cuenta propietaria. El privilegio de
  propietario exige siempre MFA superada en la sesión, con independencia de
  `MFA_ENFORCEMENT`.

## 2. Emisión privada de códigos de autorización

El código de autorización (`grant`) es de un solo uso, caduca a los 15 minutos
y solo se guarda su hash. Es necesario para el primer alta y para cambiar de
dispositivo.

1. Verificar la identidad del administrador por un canal independiente de la
   aplicación y del correo de la cuenta (por ejemplo, una llamada a un número
   ya conocido). Sin esa verificación no se emite ningún código.
2. Ejecutar el comando en una terminal interactiva y privada del operador:

   ```
   flask mfa-issue-code --user-id <id>
   ```

   El comando se niega a imprimir el código si la salida no es una terminal
   (tuberías, capturas de logs, tareas de despliegue o CI). Alternativa sin
   terminal: `--output-file <ruta>` crea un archivo nuevo con permisos `0600`
   y nunca sobrescribe uno existente; el código no aparece en la salida.
3. Entregar el código al administrador por un canal privado distinto del
   usado para la verificación, y borrar cualquier archivo intermedio.
4. Emitir un código nuevo invalida el anterior y cualquier alta en curso.

Nunca: ejecutar el comando en CI, hooks de despliegue o sesiones compartidas;
pegar el código en tickets, GitHub, chats de grupo o correos; reutilizarlo.

### Cuentas que solo inician sesión con Google

Google no ofrece por defecto a la aplicación una prueba verificable de una
reautenticación reciente: `prompt=login` y `max_age` no figuran en su
documentación de OpenID Connect, y el claim `auth_time` solo se emite si se
habilita en la configuración del proyecto y se solicita expresamente
(<https://developers.google.com/identity/openid-connect/openid-connect>). Un
inicio de sesión reciente en la aplicación tampoco lo demuestra. Por eso estas
cuentas no tienen reautenticación propia: el código se emite **para un inicio
de sesión concreto**.

1. El administrador inicia sesión con Google y abre `/mfa`. La página muestra
   la «Referencia de esta sesión» (`XXXX-XXXX`). No es un secreto.
2. El operador verifica la identidad por el canal independiente, recibe la
   referencia y emite:

   ```
   flask mfa-issue-code --user-id <id> --session-ref XXXX-XXXX
   ```

3. El código solo sirve en ese inicio de sesión. Si el administrador cierra
   sesión o la sesión caduca, la referencia cambia y hace falta otro código.

El comando rechaza emitir un código sin `--session-ref` para una cuenta sin
contraseña. Las cuentas con contraseña pueden recibir también un código ligado
a la sesión; además deben volver a escribir su contraseña.

El inicio de sesión ordinario con Google no cambia.

## 3. Alta, sustitución y recuperación

- Alta: código de autorización + contraseña (o código ligado a la sesión en
  cuentas Google) + primer código de la aplicación. Al activarse se revocan
  todas las sesiones anteriores y se emite una nueva para ese inicio de sesión.
- Sustitución de dispositivo: lo anterior + un código válido del dispositivo
  actual.
- Códigos de recuperación (10, un solo uso): abren una sesión; nunca cambian el
  factor. Se muestran una sola vez.
- El alta queda ligada al código de autorización, al inicio de sesión y a la
  versión de sesión con que empezó. Una revocación, suspensión, reset o nueva
  emisión del código durante el alta la invalida.

## 4. Comandos del operador

| Comando | Efecto |
|---|---|
| `flask mfa-issue-code --user-id N [--session-ref R] [--output-file F]` | Emite un código de autorización. |
| `flask mfa-reset --user-id N` | Elimina factor y códigos de recuperación; revoca sesiones. |
| `flask revoke-sessions --user-id N` | Invalida todas las sesiones abiertas de la cuenta. |
| `flask owner-suspend --user-id N` | Suspende el privilegio de propietario y revoca sesiones. |
| `flask owner-reactivate --user-id N` | Levanta la suspensión; no resucita sesiones antiguas. |

No existe ruta web para eliminar la MFA.

## 5. Registros

`security_events` escribe un objeto JSON por línea con un vocabulario cerrado
(evento, resultado, id numérico de usuario y endpoint). No admite campos
libres: emails, códigos, secretos, tokens, URL ni identificadores de sesión no
pueden llegar al registro por esa vía.

La redirección a `/mfa` no lleva parámetros: el destino se guarda en la sesión
firmada, solo la ruta, sin cadena de consulta y nunca para rutas con variables
(tokens, ids). `/mfa` y su API responden con `Cache-Control: no-store` y
`Referrer-Policy: no-referrer`.

## 6. Rollback de la migración

`downgrade` a `c5d6e7f8a9b0` elimina de forma irreversible factores, códigos de
recuperación, suspensiones y versiones de sesión.

Antes del downgrade (obligatorio):

1. Copia de seguridad restaurable de la base de datos, tomada inmediatamente
   antes y **verificada restaurándola** en una instancia desechable aislada
   (procedimiento de `SEC5_PRIV_BACKUP_RECOVERY_RUNBOOK_20261103.md`). Es la
   única forma de recuperar los factores, códigos y suspensiones eliminados; sin
   copia verificada no se ejecuta el downgrade.
2. Cortar el tráfico de la aplicación durante la operación.

Antes de reabrir el tráfico tras el downgrade (obligatorio):

3. **Rotar `SECRET_KEY`.** Sin las columnas de versión, la identidad de sesión
   vuelve a calcularse con versión 0: una cookie emitida con versión 0 y revocada
   después (cierre de sesión de administrador, `revoke-sessions`, cambio o
   recuperación de contraseña, suspensión, alta o reset de MFA) recuperaría su
   validez mientras siga dentro de sus plazos de caducidad. Una `SECRET_KEY`
   nueva invalida todas las cookies firmadas anteriores; todos los usuarios
   vuelven a iniciar sesión. La nueva clave debe seguir siendo distinta de
   `MFA_ENCRYPTION_KEY`.
4. Comprobar el arranque (`startup_schema_gate`) y el acceso ordinario.

Consecuencias comprobadas en PostgreSQL 18 (`tests/qa_identity_mfa_pg18.py`):

- las cookies con versión de sesión mayor que 0 dejan de ser válidas;
- las cookies con versión 0 siguen siendo válidas mientras no se rote
  `SECRET_KEY`, y dejan de serlo tras rotarla;
- la aplicación arranca y funciona con el esquema anterior (sin MFA; con
  `MFA_ENFORCEMENT` activado, los administradores quedan sin acceso privilegiado);
- tras volver a `d6e7f8a9b0c1`, todos los administradores deben inscribirse de nuevo.

## 7. QA reproducible

- SQLite, incluida en la regresión: `tests/test_identity_mfa.py`.
- PostgreSQL 18, concurrencia y rollback: `tests/qa_identity_mfa_pg18.py`
  (job `postgres-bootstrap`). La aplicación se ejecuta con un LOGIN restringido.
  Crea bases y rol con nombres únicos por ejecución, aborta si ya existen,
  verifica la identidad del clúster antes de cualquier operación destructiva y
  elimina solo lo que creó.
- Navegador: `tests/qa_identity_mfa_browser.py` (job `browser-navigation`).

### QA local

Solo contra un clúster PostgreSQL 18 nuevo y desechable, nunca contra uno
existente:

1. `initdb` en un directorio temporal nuevo, contraseña aleatoria, escucha solo
   en `127.0.0.1` y socket dentro del directorio temporal; comprobar antes que
   el puerto está libre.
2. Tras arrancar, verificar que el PID que escucha es el de `postmaster.pid`,
   que `data_directory` es el directorio temporal y que `system_identifier`
   coincide con `pg_controldata` del clúster nuevo; abortar ante cualquier
   discrepancia.
3. Ejecutar con entorno vacío (`env -i`) y solo:
   `FLASK_ENV=testing IDENTITY_MFA_PG18=1 PG18_TEST_PORT=<puerto>
   PG18_TEST_PASSWORD=<aleatoria> PG18_EXPECTED_SYSTEM_IDENTIFIER=<id>`.
4. Detener la instancia en un `trap` de salida (también si el arranque falla o
   agota el tiempo) y comprobar que el puerto y el PID han desaparecido.

Navegador en local: `FLASK_ENV=testing IDENTITY_MFA_BROWSER_LOCAL=1` con
Playwright 1.57.0 y su Chromium.
