"""
Delta Chat → Home Assistant command transport (AppDaemon).

Transport-only bot that forwards validated slash commands from Delta Chat to
Home Assistant via MQTT and delivers text responses back to Delta Chat.
All business logic is implemented in Home Assistant.

Based on Delta Chat JSON-RPC bindings: https://py.delta.chat/index.html
"""

import appdaemon.plugins.hass.hassapi as hass
import os
import time
import threading
import humanize
import random
import string
import json
import queue
import re

from deltachat_rpc_client import DeltaChat, EventType, Rpc, SpecialContactId
from deltachat_rpc_client.rpc import JsonRpcError
from deltachat_rpc_client._utils import AttrDict
from datetime import datetime, timezone

# MQTT
MQTT_FR_HA = "deltachatbot/fr_ha"
MQTT_TO_HA = "deltachatbot/to_ha"

# Path aliases (HA Core uses /config, AppDaemon addon often uses /homeassistant)
PATH_ALIASES = [("/config/", "/homeassistant/")]

class DeltaChatBot(hass.Hass):

    def initialize(self):
        
        # Reading parameters
        self.addr = (self.args.get("addr") or "").strip()
        self.mail_pw = (self.args.get("mail_pw") or "").strip()
        
        # Persistent root (your working path)
        self.storage_path = self.args.get("storage_path") or "/homeassistant/deltachat_files"
        os.makedirs(self.storage_path, exist_ok=True)
        
        # Anti-spam / human-like sending
        self.send_delay_min = float(self.args.get("send_delay_min", 0))
        self.send_delay_max = float(self.args.get("send_delay_max", 0))
        self.random_suffix_enabled = bool(self.args.get("random_suffix_enabled", False))
        self.random_suffix_length_min = int(self.args.get("random_suffix_length_min", 0))
        self.random_suffix_length_max = int(self.args.get("random_suffix_length_max", 0))
        self.random_suffix_charset = self.args.get(
            "random_suffix_charset",
            "abcdefghijklmnopqrstuvwxyz0123456789",
        )

        # Allowlist
        self.allowlist = set(
            addr.lower() for addr in self.args.get("allowlist", [])
        )
        self.log(f"Allowlist loaded: {self.allowlist}")
        
        self.private_chatting_allowed = set(
            addr.lower() for addr in self.args.get("private_chatting_allowed", [])
        )
        self.log(f"Private chatting allowed for: {self.private_chatting_allowed}")

        self._stop = threading.Event()
        self._thr = threading.Thread(target=self._worker, name="deltachat-bot", daemon=True)
        self._thr.start()

        self.log(f"DeltaChatBot started.")
        
        # Queue
        self._outbox = queue.Queue()
        
        # MQTT
        # Use AppDaemon MQTT plugin API (not Home Assistant service)
        self.mqtt = self.get_plugin_api("MQTT")
        # Subscribe to the topic
        self.mqtt.mqtt_subscribe(MQTT_FR_HA)
        # Listen only to this topic
        self.mqtt.listen_event(self._on_mqtt_message, "MQTT_MESSAGE", topic=MQTT_FR_HA)
        self.log(f"MQTT subscribed: {MQTT_FR_HA}")
        
        # Logging
        self.log_core_info = bool(self.args.get("log_core_info", False))
        self.log_core_warning = bool(self.args.get("log_core_warning", True))
        self.log_core_error = bool(self.args.get("log_core_error", True))

    def terminate(self):
        self.log("DeltaChatBot stopping...")
        self._stop.set()
        try:
            self._thr.join(timeout=3)
        except Exception:
            pass
        self.log("DeltaChatBot stopped.")

    # ---------- Bot helpers ----------

    def _random_suffix(self) -> str:
        if not self.random_suffix_enabled:
            return ""
    
        min_len = self.random_suffix_length_min
        max_len = self.random_suffix_length_max
    
        if max_len <= 0 or max_len < min_len:
            return ""
    
        length = random.randint(min_len, max_len)
    
        charset = self.random_suffix_charset or (string.ascii_lowercase + string.digits)
        return "".join(random.choice(charset) for _ in range(length))

    # Add suffix line to the message (random string, as anti-spam behavior)
    def _prepare_outgoing_text(self, text: str) -> str:
        suffix = self._random_suffix()
        if not suffix:
            return text
        return f"{text}\n\n:{suffix}:"

    def _get_enc_info(self, chat) -> str:
        try:
            return chat.get_encryption_info()
        except Exception as e:
            return f"<failed to get encryption info: {e!r}>"

    #test
    def _get_full_snapshot(self, chat) -> str:
        try:
            return chat.get_full_snapshot()
        except Exception as e:
            return f"<failed to get full snapshot: {e!r}>"

    def _chat_is_encrypted(self, chat) -> bool:
        try:
            fs = chat.get_full_snapshot()
            if isinstance(fs, dict):
                v = fs.get("is_encrypted")
                if isinstance(v, bool):
                    return v
        except Exception as e:
            self.log(f"Failed to read chat full_snapshot encryption flag: {e!r}", level="WARNING")
        return False

    def _send_delay(self):
        if self.send_delay_max <= 0 or self.send_delay_max < self.send_delay_min:
            return
    
        delay = random.uniform(self.send_delay_min, self.send_delay_max)
        self.log(f"Delaying send for {delay:.1f}s")
        time.sleep(delay)
        
    def _get_sender_addr(self, snapshot) -> str | None:
        try:
            cid = snapshot.get("from_id", None)
            if not isinstance(cid, int):
                return None
    
            c = self.account.get_contact_by_id(cid)
            cs = c.get_snapshot()
    
            addr = cs.get("address")
            return addr.lower() if isinstance(addr, str) and addr else None
    
        except Exception as e:
            self.log(f"Failed to get sender addr: {e!r}", level="WARNING")
            return None

    def _is_allowed_sender(self, snapshot) -> bool:
        addr = self._get_sender_addr(snapshot)
        return addr in self.allowlist if addr else False

    def _get_chat_flags(self, chat) -> dict:
        flags = {
            "is_encrypted": False,
            "chat_type": None,
            "is_private": False,
            "is_group": False,
        }
        try:
            fs = chat.get_full_snapshot()
            if isinstance(fs, dict):
                if isinstance(fs.get("is_encrypted"), bool):
                    flags["is_encrypted"] = fs["is_encrypted"]
    
                ct = fs.get("chat_type")
                if isinstance(ct, str):
                    flags["chat_type"] = ct
                    flags["is_private"] = (ct == "Single")
                    flags["is_group"] = (ct == "Group")
        except Exception as e:
            self.log(f"Failed to read chat flags: {e!r}", level="WARNING")
    
        return flags

    def _send_text_safe(self, snapshot, text: str) -> None:
        """
        Send text; if chat is a contact request, accept and retry.
        Skip device chat errors.
        """
        chat = snapshot.chat
        
        def _do_send():
            self._send_delay()
            final_text = self._prepare_outgoing_text(text)
            chat.send_text(final_text)

        try:
            _do_send()
            return
        except JsonRpcError as e:
            payload = e.error if hasattr(e, "error") else None
            msg = payload.get("message", "") if isinstance(payload, dict) else str(e)

            if "device chat" in msg.lower():
                self.log(f"Skipping device chat #{chat.id}")
                return

            if "contact request chat should be accepted" in msg.lower():
                sender = self._get_sender_addr(snapshot)
                if sender not in self.allowlist:
                    self.log(f"Ignoring contact request from non-allowlisted sender: {sender}")
                    return
    
                self.log(f"Accepting contact request chat #{chat.id} from {sender}")
                chat.accept()
                _do_send()
                return
            raise
          
    def _on_mqtt_message(self, event_name, data, kwargs):
        try:
            topic = data.get("topic")
            if topic != MQTT_FR_HA:
                return
    
            payload = data.get("payload")
            if payload is None:
                return
    
            if not isinstance(payload, str):
                payload = str(payload)
    
            payload = payload.strip()
            if not payload:
                return
    
            try:
                obj = json.loads(payload)
            except Exception:
                self.log(f"MQTT payload is not valid JSON: {payload[:200]}", level="WARNING")
                return

            text = obj.get("text")
            if isinstance(text, str):
                text = text.strip()
            else:
                text = ""
            
            file_path = obj.get("file") or obj.get("file_path") or ""
            if isinstance(file_path, str):
                file_path = file_path.strip()
            else:
                file_path = ""
            
            # Require at least text or file
            if not text and not file_path:
                self.log(f"MQTT JSON missing content (need text or file): {obj}", level="WARNING")
                return
            
            addr = (obj.get("addr") or "").strip().lower()
            chat_id = obj.get("chat_id")
            
            if isinstance(chat_id, str) and chat_id.isdigit():
                chat_id = int(chat_id)
            
            has_chat_id = isinstance(chat_id, int)
            has_addr = bool(addr)
            
            if not has_chat_id and not has_addr:
                self.log(f"MQTT JSON missing destination (need chat_id or addr): {obj}", level="WARNING")
                return
            
            # Allowlist check only if addr present
            if has_addr and self.allowlist and addr not in self.allowlist:
                self.log(f"MQTT target addr not in allowlist, ignoring: {addr}", level="WARNING")
                return
            
            # Enqueue job
            job_payload = {"addr": addr, "chat_id": chat_id, "text": text, "file": file_path}
            
            if has_chat_id:
                self._outbox.put(("send_msg_to_chat_id", job_payload))
                self.log(f"Enqueued outgoing msg to chat_id={chat_id} (addr={addr or 'n/a'})")
            else:
                self._outbox.put(("send_msg_to_addr", job_payload))
                self.log(f"Enqueued outgoing msg to addr='{addr}' (no chat_id)")
    
        except Exception as e:
            self.log(f"MQTT handler error: {e!r}", level="ERROR")

    def _is_simple_command(self, text: str) -> bool:
        """Return True if text is a single-word slash command like /report."""
        if not text:
            return False
        return bool(re.fullmatch(r"/[A-Za-z0-9_]+", text))

    # Path normalize from aliases (HA Core uses /config, AppDaemon addon uses /homeassistant)
    def _normalize_path(self, p: str) -> str:
        if not isinstance(p, str):
            return ""
        p = p.strip()
        if not p:
            return ""
    
        for src, dst in PATH_ALIASES:
            if src and dst and p.startswith(src):
                return dst + p[len(src):]
        return p

    def _send_msg_to_addr(self, account, addr: str, text: str, file_path: str | None) -> None:
        """Send a message to an existing contact and existing 1:1 chat (worker-thread only)."""
        try:
            # Look up an existing (known, unblocked) contact by email address.
            contact = account.get_contact_by_addr(addr)
            if not contact:
                self.log(f"Contact not found, ignoring send to: '{addr}'", level="WARNING")
                return
    
            # Get an existing 1:1 chat if it exists (do not create new chat).
            chat = account.get_chat_by_contact(contact)
            if not chat:
                self.log(f"Chat not found for contact, ignoring send to: '{addr}'", level="WARNING")
                return

            # Filepath normalize (/config --> /homeassistant)
            file_path = (file_path or "").strip()
            if file_path:
                file_path = self._normalize_path(file_path)

            self._send_delay()
            final_text = self._prepare_outgoing_text(text) if text else None
    
            if file_path:
                if not os.path.isfile(file_path):
                    self.log(f"File not found: '{file_path}'", level="WARNING")
                    return
                fname = os.path.basename(file_path) if file_path else None
                chat.send_message(text=final_text, file=file_path, filename=fname)
            else:
                chat.send_text(final_text or "")
    
            self.log(f"Sent MQTT->DC message to '{addr}'")
    
        except JsonRpcError as e:
            payload = e.error if hasattr(e, "error") else None
            msg = payload.get("message", "") if isinstance(payload, dict) else str(e)
            self.log(f"DeltaChat send error to '{addr}': '{msg}'", level="ERROR")
        except Exception as e:
            self.log(f"DeltaChat send exception to '{addr}': {e!r}", level="ERROR")

    def _send_msg_to_chat_id(self, account, chat_id: int, text: str, file_path: str | None) -> None:
        """Send a message to an existing chat by chat_id (group or 1:1)."""
        try:
            chat = account.get_chat_by_id(chat_id)
            if not chat:
                self.log(f"Chat not found by id, ignoring send to chat_id={chat_id}", level="WARNING")
                return

            # Filepath normalize (/config --> /homeassistant)
            file_path = (file_path or "").strip()
            if file_path:
                file_path = self._normalize_path(file_path)

            self._send_delay()
            final_text = self._prepare_outgoing_text(text) if text else None
    
            if file_path:
                if not os.path.isfile(file_path):
                    self.log(f"File not found: '{file_path}'", level="WARNING")
                    return
                fname = os.path.basename(file_path) if file_path else None
                chat.send_message(text=final_text, file=file_path, filename=fname)
            else:
                chat.send_text(final_text or "")
    
            self.log(f"Sent MQTT->DC message to chat_id={chat_id}")
    
        except JsonRpcError as e:
            payload = e.error if hasattr(e, "error") else None
            msg = payload.get("message", "") if isinstance(payload, dict) else str(e)
            self.log(f"DeltaChat send error to chat_id={chat_id}: '{msg}'", level="ERROR")
        except Exception as e:
            self.log(f"DeltaChat send exception to chat_id={chat_id}: {e!r}", level="ERROR")

    def _process_pending_messages(self, account, device_chat_id):
        """
        Drain pending messages (used both at startup and on INCOMING_MSG).
        """
        for message in account.get_next_messages():
            snapshot = message.get_snapshot()

            sender = self._get_sender_addr(snapshot)

            # Skip device chat
            if device_chat_id is not None and snapshot.chat_id == device_chat_id:
                snapshot.message.mark_seen()
                continue

            # Ignore our own messages, bot/info messages
            if snapshot.from_id == SpecialContactId.SELF or snapshot.is_bot or snapshot.is_info:
                snapshot.message.mark_seen()
                continue

            # If sender is not in allowlist - ignoring
            if sender not in self.allowlist:
                self.log(f"Ignoring non-allowlisted sender: '{sender}'")
                snapshot.message.mark_seen()
                continue

            text = (snapshot.text or "").strip()
            self.log(f"Message text = '{text}'")
            self.log(f"From = '{sender}', in allowlist: {sender in self.allowlist if sender else False}, chat_id={snapshot.chat_id}")

            flags = self._get_chat_flags(snapshot.chat)
            
            is_encrypted = flags["is_encrypted"]
            is_private = flags["is_private"]
            is_group = flags["is_group"]
            
            self.log(f"Type = {flags['chat_type']}, encrypted = {is_encrypted}")
            
            # 1) Unencrypted chats: allow only /setup and /status
            if not is_encrypted:
                if text not in ("/setup", "/status"):
                    self.log(f"Ignoring in UNENCRYPTED chat: chat_id={snapshot.chat_id}, from = {sender}, text = '{text}'", level="WARNING")
                    snapshot.message.mark_seen()
                    continue
            
            # 2) Encrypted chats: /setup is forbidden everywhere
            if is_encrypted and text == "/setup":
                self.log(f"Ignoring /setup in ENCRYPTED chats: chat_id={snapshot.chat_id}, from = {sender}", level="WARNING")
                snapshot.message.mark_seen()
                continue
            
            # 3) Encrypted private chats:
            #    deny private chatting by default, except allowed addresses
            if is_encrypted and is_private:
                if sender not in self.private_chatting_allowed:
                    if text != "/status":
                        self.log(f"Private chatting is not allowed for this sender: chat_id={snapshot.chat_id}, from = {sender}, text = '{text}'", level="WARNING")
                        snapshot.message.mark_seen()
                        continue

            # Get enryption status
            if text == "/status":
                enc = self._get_enc_info(snapshot.chat)
                self._send_text_safe(snapshot, f"Encryption status:\n{enc}")
                snapshot.message.mark_seen()
                continue

            # Get full snapshot
            if text == "/fullsnap":
                fullsnap = self._get_full_snapshot(snapshot.chat)
                self._send_text_safe(snapshot, f"Full snaphot:\n{fullsnap}")
                snapshot.message.mark_seen()
                continue

            # Send QR data to use to create encrypted chat for a new contact
            if text == "/setup":
                qrdata = account.get_qr_code()
                self._send_text_safe(
                    snapshot,
                    "Setup-Contact QR data (open the link or make a QR code from this text and scan it in Delta Chat):\n\n" + qrdata,
                )
                snapshot.message.mark_seen()
                continue

            # Forward any other single-word slash command to Home Assistant via MQTT
            if self._is_simple_command(text):
                payload = {
                    "addr": sender,
                    "chat_id": snapshot.chat_id,
                    "command": text,
                    "ts": datetime.now(timezone.utc).isoformat(),
                }
            
                try:
                    self.call_service(
                        "mqtt/publish",
                        topic=MQTT_TO_HA,
                        payload=json.dumps(payload, ensure_ascii=False),
                        retain=False,
                    )
                    self.log(f"Forwarded command to HA: '{text}' from '{sender}'")
                except Exception as e:
                    self.log(f"Failed to publish command to HA: {e!r}", level="ERROR")
            
                snapshot.message.mark_seen()
                continue

            # Skip all other messages as useless
            self.log(f"Ignoring useless message: '{text}' from '{sender}'")
            snapshot.message.mark_seen()

    # ---------- Main worker ----------

    def _worker(self):
        """
        Dedicated thread with restart loop:
          - Start Rpc()
          - Run bot loop
          - On any failure, log and restart with backoff
        """
        backoff_steps = [2, 5, 10, 30]
        attempt = 0
    
        while not self._stop.is_set():
            try:
                os.chdir(self.storage_path)
                os.environ.pop("DC_ACCOUNTS_PATH", None)
    
                with Rpc() as rpc:
                    dc = DeltaChat(rpc)
                    info = dc.get_system_info()
                    self.log(f"Delta Chat core version: {info.get('deltachat_core_version')}")
    
                    accounts = dc.get_all_accounts()
                    account = accounts[0] if accounts else dc.add_account()
                    self.account = account
                    event_q = rpc.get_queue(account.id)

                    # IMPORTANT: keep disabled for E2EE
                    # account.set_config("bot", "1")
                    
                    def _set_if_present(account, key, value):
                        if value not in (None, ""):
                            account.set_config(key, str(value))
                            self.log(f"Using custom account parameter - {key}: {value}")
    
                    if not account.is_configured():
                        if not self.addr or not self.mail_pw:
                            self.log("ERROR: Account not configured and addr/mail_pw missing in apps.yaml")
                            return
    
                        self.log("Configuring account...")
                        account.set_config("addr", self.addr)
                        account.set_config("mail_pw", self.mail_pw)
                        
                        # IMAP parameters (optional)
                        _set_if_present(account, "mail_server", self.args.get("mail_imap"))
                        _set_if_present(account, "mail_port", self.args.get("mail_imap_port"))
                        _set_if_present(account, "mail_security", self.args.get("mail_imap_security")) # Socket security: Automatic=0, Ssl=1 (default), Starttls=2, Plain=3
                        # SMTP parameters (optional)
                        _set_if_present(account, "send_server", self.args.get("mail_smtp"))
                        _set_if_present(account, "send_port", self.args.get("mail_smtp_port"))
                        _set_if_present(account, "send_security", self.args.get("mail_smtp_security")) # Socket security: Automatic=0, Ssl=1 (default), Starttls=2, Plain=3
                        
                        account.set_config("mdns_enabled", "0") # Disable MDN (read receipts) so that providers don’t block “service” emails
                        
                        account.configure()
                        self.log("Account configured.")
                    else:
                        self.log("Account already configured.")

                    account.start_io()
                    self.log("IO started.")
    
                    # Reset backoff after a successful start
                    attempt = 0
    
                    try:
                        device_chat_id = account.get_device_chat().id
                    except Exception:
                        device_chat_id = None
    
                    # Drain old messages
                    self._process_pending_messages(account, device_chat_id)
    
                    # Event loop
                    while not self._stop.is_set():

                        # 1) Process outgoing MQTT → DeltaChat queue
                        try:
                            while True:
                                # Drain outgoing queue (worker thread only)
                                qsize = self._outbox.qsize()
                                if qsize:
                                    self.log(f"Outbox has {qsize} job(s) pending")

                                job, payload = self._outbox.get_nowait()
                                self.log(f"Dequeued job: {job} -> chat_id={payload.get('chat_id')} addr = '{payload.get('addr')}'")

                                if job == "send_msg_to_chat_id":
                                    self._send_msg_to_chat_id(
                                        account,
                                        payload["chat_id"],
                                        payload.get("text", ""),
                                        payload.get("file"),
                                    )
                                elif job == "send_msg_to_addr":
                                    self._send_msg_to_addr(
                                        account,
                                        payload["addr"],
                                        payload.get("text", ""),
                                        payload.get("file"),
                                    )

                                else:
                                    self.log(f"Unknown outbox job: {job}", level="WARNING")
                                    
                        except queue.Empty:
                            pass

                        # 2) Wait for Delta Chat events
                        try:
                            raw_event = event_q.get(timeout=1)
                        except queue.Empty:
                            continue

                        event = AttrDict(raw_event)
    
                        # 3) Handle Delta Chat events
                        kind = raw_event.get("kind")
                        if kind == EventType.INCOMING_MSG:
                            self._process_pending_messages(account, device_chat_id)
                        elif kind == EventType.INFO:
                            if self.log_core_info:
                                msg = str(event.get("msg", "")).strip()
                                if msg:
                                    self.log(msg)
                        elif kind == EventType.WARNING:
                            if self.log_core_warning:
                                msg = str(event.get("msg", "")).strip()
                                if msg:
                                    self.log(f"WARNING: {msg}")
                        elif kind == EventType.ERROR:
                            if self.log_core_error:
                                msg = str(event.get("msg", "")).strip()
                                if msg:
                                    self.log(f"ERROR: {msg}")

            except Exception as e:
                # Anything that escapes means Rpc/core died or something unexpected happened.
                delay = backoff_steps[min(attempt, len(backoff_steps) - 1)]
                attempt += 1
                self.log(f"DeltaChat worker error: {e!r}. Restarting in {delay}s...")
    
                # Sleep in small chunks so terminate() reacts quickly
                for _ in range(delay * 10):
                    if self._stop.is_set():
                        break
                    time.sleep(0.1)

