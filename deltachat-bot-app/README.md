## Delta Chat → Home Assistant command transport (AppDaemon)
Transport-only bot that forwards validated slash commands from Delta Chat to
Home Assistant via MQTT and delivers text responses back to Delta Chat.
All business logic is implemented in Home Assistant.

Based on Delta Chat JSON-RPC bindings: https://py.delta.chat/index.html

## Deployment

When deploying the application, the first step is to apply the required changes in the plugins section of the AppDaemon configuration (for MQTT support).

Next, create the `/homeassistant/deltachat_files` directory, which will store the local Delta Chat database files.

All app configuration is in the `apps.yaml`, there is no need of changing `deltachat_bot.py`.

So, then create a new bot email account that will be used by this Delta Chat bot instance, and add the credentials to the `addr:` and `mail_pw:` keys.

After that, add the clients to the `allowlist` and to `private_chatting_allowed` sections. If needed, a client can later be removed from `private_chatting_allowed`, restricting the bot to interacting with that client only in group chats.

After that, from the client device (for example, the client’s smartphone with the Delta Chat app), a `/setup` message must be sent to the bot’s email address.

If successful, a key exchange will take place and a new encrypted chat with the bot will be created. In this new chat, the encryption status can be verified using `/status`.

If this step is successful, you can proceed to configuring the Home Assistant automation layer responsible for interacting with the bot. See the examples.
