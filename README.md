# Delta Chat ↔ Home Assistant Command Bridge

## Overview

This project implements a **transport-only Delta Chat bot** running inside
AppDaemon. The bot acts as a secure and resilient bridge between Delta Chat users
and Home Assistant by forwarding validated commands via MQTT and delivering
responses back to Delta Chat.

The bot intentionally contains **no business logic**.  
All automation logic, state handling, and authorization decisions are implemented
exclusively in Home Assistant.

This separation keeps the bot simple, auditable, and suitable for
long-running, production-grade deployments.

---

## Key Features
- Delta Chat command interface for Home Assistant
- Transport-only architecture (no automation logic in the bot)
- MQTT-based communication (loose coupling, high resilience)
- Allowlist-based access control
- Encrypted chat enforcement
- Text and file delivery support
- Safe single-threaded usage of Delta Chat JSON-RPC
- Designed for autonomous and offline-capable operation

---

## Architecture

```text
Delta Chat client
    ↓
Delta Chat core (JSON-RPC)
    ↓
AppDaemon (this bot)
    ↓
Mosquitto MQTT broker
    ↓
Home Assistant (MQTT triggers & scripts)
    ↓
Mosquitto MQTT broker
    ↓
AppDaemon (this bot)
    ↓
Delta Chat client
```

The bot functions purely as a **transport and validation layer**.

---

## Message Handling Rules

### Locally Handled Commands

The following commands are processed directly by the bot:

- `/setup`  
  Returns Setup-Contact QR data for establishing encrypted chats.

- `/status`  
  Returns encryption and chat status information.

---

### Forwarded Commands

Any message that:
- starts with `/`
- consists of exactly one word
- matches the pattern `[A-Za-z0-9_]`

is treated as a command and forwarded to Home Assistant via MQTT.

Examples:
- `/report`
- `/alarms_on`
- `/heater_preset_away`

---

## MQTT Interface

All communication between the bot and Home Assistant is performed via MQTT.

### Delta Chat → Home Assistant

**Topic**
```text
deltachatbot/to_ha
```

**Purpose**  
Forward validated Delta Chat commands to Home Assistant.

**Payload**
```json
{
  "addr": "user@example.org",
  "chat_id": 123,
  "command": "/report",
  "ts": "2025-12-29T20:14:54.123456+00:00"
}
```

**Fields**

| Field   | Description |
|--------|-------------|
| `addr` | Sender email address (lowercase). |
| `chat_id` | Delta Chat chat identifier (private or group). |
| `command` | Single-word slash command. |
| `ts` | UTC timestamp (ISO 8601). |

Only valid commands are forwarded.

---

### Home Assistant → Delta Chat

**Topic**
```text
deltachatbot/fr_ha
```

**Purpose**  
Deliver text messages and/or files from Home Assistant to Delta Chat.

The payload must include:
- a destination (`chat_id` or `addr`)
- and content (`text` and/or `file`)

#### Send Text to a Chat

```json
{
  "chat_id": 123,
  "text": "Hello from Home Assistant"
}
```

#### Send Text to a Contact by Address

```json
{
  "addr": "user@example.org",
  "text": "Hello"
}
```

#### Send a File (Optional Text)

```json
{
  "chat_id": 123,
  "text": "Snapshot",
  "file": "/config/www/snapshot.jpg"
}
```

**Notes**
- Either `chat_id` or `addr` must be provided.
- At least one of `text` or `file` must be present.
- Keys `file` and `file_path` are both accepted.
- Paths starting with `/config/` are normalized internally.

---

## AppDaemon MQTT Plugin Configuration Notes

This document explains the required AppDaemon plugin configuration and the
application-specific options used by the Delta Chat ↔ Home Assistant command
bridge.

This file is intended to be included separately into the main documentation.

---

## AppDaemon Plugins Configuration

The bot requires two AppDaemon plugins:
- `HASS` for interaction with Home Assistant (state access, services if needed)
- `MQTT` for direct communication with the MQTT broker

The MQTT plugin is critical for resilient operation, as it allows the bot to
publish and subscribe to MQTT topics **without relying on the Home Assistant
WebSocket/API**.

### Example `appdaemon.yaml` Plugin Configuration

```yaml
plugins:
  HASS:
    type: hass
    token: !env_var SUPERVISOR_TOKEN

  MQTT:
    type: mqtt
    namespace: mqtt
    client_host: core-mosquitto
    client_topics: NONE
    client_user: !secret mqtt_usr
    client_password: !secret mqtt_pwd
```

### Plugin Options Explained

#### `HASS` Plugin

- `type: hass`  
  Enables the Home Assistant plugin.

- `token: !env_var SUPERVISOR_TOKEN`  
  Uses the Supervisor-provided long-lived access token. This is the recommended
  and secure way to authenticate AppDaemon when running as a Home Assistant
  add-on.

---

#### `MQTT` Plugin

- `type: mqtt`  
  Enables the MQTT plugin.

- `namespace: mqtt`  
  Assigns the MQTT plugin to a dedicated namespace.  
  The bot accesses the plugin using:
  ```python
  self.get_plugin_api("MQTT")
  ```

- `client_host: core-mosquitto`  
  Hostname of the MQTT broker when using the Home Assistant Mosquitto add-on.

- `client_topics: NONE`  
  Disables automatic subscription to all topics (`#`).  
  This is intentional. The bot subscribes only to explicitly defined topics
  within the application code to reduce unnecessary traffic and processing.

- `client_user`, `client_password`  
  MQTT credentials as defined in Home Assistant secrets.  
  Required when the Mosquitto broker uses authentication.


## Summary

- The HASS plugin provides optional access to Home Assistant internals
- The MQTT plugin is mandatory and used as the primary transport
- Automatic MQTT subscriptions are intentionally disabled
- All security and access control is enforced at the application level

## Why MQTT Plugin Is Required

Using the MQTT plugin directly (instead of calling Home Assistant services to
publish MQTT messages) provides the following benefits:

- Decouples the bot from Home Assistant WebSocket availability
- Prevents cascading failures when Home Assistant restarts or returns HTTP 502
- Allows the bot to continue forwarding commands during HA downtime
- Improves overall system resilience

For this reason, all MQTT communication in the bot is performed via the
AppDaemon MQTT plugin API.

---

## Threading Model

To remain safe with Delta Chat JSON-RPC:

- **Main AppDaemon thread**
  - Receives MQTT messages
  - Validates and enqueues outgoing messages

- **Dedicated worker thread**
  - Owns the Delta Chat JSON-RPC connection
  - Processes incoming Delta Chat events
  - Sends messages and files
  - Drains the outgoing message queue

All Delta Chat API calls are executed from a single thread.

---

## Security Model

- Only allowlisted sender addresses are accepted
- Messages from unknown senders are ignored
- In **unencrypted chats**, only `/setup` and `/status` are allowed
- In **encrypted private chats**, free chatting is disabled by default
- No automatic contact or chat creation is performed

All higher-level authorization is expected to be handled in Home Assistant.

---

## Configuration

### AppDaemon Dependency Management (Offline-Ready Setup)

By design, AppDaemon downloads external Python dependencies from the internet
every time the add-on is restarted.  
This behavior is **not suitable for autonomous or failure-resilient systems**.

To ensure offline-capable and deterministic operation:

1. All external Python dependencies are explicitly listed in `requirements.txt`
   within the AppDaemon app directory.

2. A helper script is provided to download all required Python wheels manually:

```bash
/homeassistant/www/wheels_download.sh
```

When executed, this script downloads all required wheels into:

```text
/homeassistant/appdaemon_wheels
```

3. AppDaemon is configured to always install dependencies from the local wheel
   cache by adding the following to the add-on configuration (UI):

```yaml
init_commands:
  - >-
    for f in $(find /homeassistant/appdaemon_apps -name requirements.txt); do
    python3 -m pip install --no-index
    --find-links=/homeassistant/appdaemon_wheels -r "$f"; done
```

This ensures:
- no internet access is required at runtime
- consistent dependency versions
- predictable startup behavior

---

### Path Normalization (`PATH_ALIASES`)

Home Assistant Core and the AppDaemon add-on use different filesystem roots:

- Home Assistant Core uses `/config`
- AppDaemon add-on typically uses `/homeassistant`

To allow Home Assistant to reference files using `/config/...` paths while
AppDaemon accesses them correctly, the bot performs path normalization using
explicit aliases:

```python
PATH_ALIASES = [("/config/", "/homeassistant/")]
```

This mechanism ensures that file paths provided by Home Assistant (for example
snapshots or media files) remain valid when used by AppDaemon.

---

## Deployment Requirements

- AppDaemon with MQTT plugin enabled
- Mosquitto MQTT broker
- Delta Chat account configured and operational
- Home Assistant with MQTT triggers and scripts

---

## Design Rationale

- **MQTT instead of Home Assistant API**  
  Reduces coupling and avoids dependency on WebSocket stability.

- **Transport-only bot**  
  Keeps the integration simple and auditable.

- **Single source of truth**  
  All automation logic resides in Home Assistant.

---

## Dependencies

- Delta Chat JSON-RPC bindings  
  https://py.delta.chat/index.html
  
---

## Application Configuration Options (`apps.yaml`)

The following options are defined per AppDaemon application instance and are
typically configured in `apps.yaml`.

### Delta Chat Account Settings

- `addr`  
  Email address used by the Delta Chat account.

- `mail_pw`  
  Password for the Delta Chat email account.

- `storage_path`  
  Filesystem path used to store Delta Chat account data and state.
  Defaults to:
  ```
  /homeassistant/deltachat_files
  ```

---

### Access Control

- `allowlist`  
  List of allowed sender email addresses.  
  Messages from senders not in this list are ignored.

- `private_chatting_allowed`  
  List of addresses allowed to send arbitrary commands in encrypted private
  chats.  
  All other private encrypted chats are restricted to control commands only.

---

### Anti-Spam / Rate Limiting

- `send_delay_min`  
  Minimum delay (seconds) before sending a message.

- `send_delay_max`  
  Maximum delay (seconds) before sending a message.

- `random_suffix_enabled`  
  Enables random suffix injection to outgoing messages.

- `random_suffix_length_min`  
  Minimum length of the random suffix.

- `random_suffix_length_max`  
  Maximum length of the random suffix.

- `random_suffix_charset`  
  Character set used to generate the random suffix.

These options are useful to mimic human-like behavior and reduce the likelihood
of provider-side spam filtering.

---

### Logging Controls

- `log_core_info`  
  Enables logging of informational messages from the Delta Chat core.

- `log_core_warning`  
  Enables logging of warning messages from the Delta Chat core.

- `log_core_error`  
  Enables logging of error messages from the Delta Chat core.
