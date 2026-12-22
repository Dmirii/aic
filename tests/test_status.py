from __future__ import annotations

import json
import unittest

from app.status import public_status, ui_connector_visibility


class PublicStatusTests(unittest.TestCase):
    def test_public_projection_allows_only_coarse_connector_states(self) -> None:
        snapshot = {
            "generated_at": "2026-10-15T14:29:18+00:00",
            "service": {"status": "online", "host": "private-host-marker"},
            "model": {"status": "ready", "name": "private-model-marker"},
            "integrations": {
                "search": {
                    "enabled": True,
                    "connection": "online",
                    "requests_today": 7,
                    "query": "private-query-marker",
                },
                "yandex": {
                    "mail": {"configured": True, "running": True, "last_result": "checked", "address": "private-yandex-address"},
                    "disk": {"configured": True, "last_result": "temporarily_unavailable", "path": "private-yandex-path"},
                },
            },
            "remote_channels": {
                "telegram": {
                    "configured": True,
                    "running": True,
                    "last_result": "connected",
                    "user_id": 123456789,
                    "voice_diagnostic": {
                        "stage": "piper",
                        "code": "private-voice-diagnostic-marker",
                        "outcome": "text_fallback_sent",
                    },
                },
                "mailru": {
                    "configured": True,
                    "running": True,
                    "last_result": "temporarily_unavailable",
                    "address": "private-address-marker",
                },
            },
            "storage": {"messages": 99},
        }

        public = public_status(snapshot)

        self.assertEqual(
            set(public),
            {"format", "version", "updated_at", "service", "model", "connectors", "remote_controls"},
        )
        self.assertEqual(public["version"], 3)
        self.assertEqual(public["updated_at"], "2026-10-15T14:15+00:00")
        self.assertEqual(public["service"], "online")
        self.assertEqual(public["model"], "ready")
        self.assertEqual(
            public["connectors"],
            {
                "telegram": "online",
                "mailru": "offline",
                "web_search": "online",
                "yandex_mail": "online",
                "yandex_disk": "offline",
            },
        )
        self.assertEqual(public["remote_controls"], "disabled")
        encoded = json.dumps(public)
        for private_marker in (
            "private-host-marker",
            "private-model-marker",
            "private-query-marker",
            "private-address-marker",
            "private-yandex-address",
            "private-yandex-path",
            "private-voice-diagnostic-marker",
            "123456789",
            "requests_today",
            "messages",
        ):
            self.assertNotIn(private_marker, encoded)

    def test_yandex_mail_uses_the_common_email_running_state(self) -> None:
        snapshot = {
            "integrations": {
                "yandex": {
                    "mail": {"configured": True, "running": True, "last_result": "idle"},
                }
            }
        }
        self.assertEqual(public_status(snapshot)["connectors"]["yandex_mail"], "starting")
        snapshot["integrations"]["yandex"]["mail"]["running"] = False
        self.assertEqual(public_status(snapshot)["connectors"]["yandex_mail"], "offline")

    def test_public_projection_fails_closed_for_disabled_or_unhealthy_adapters(self) -> None:
        snapshot = {
            "generated_at": "2026-10-15T14:15:00+00:00",
            "service": {"status": "unknown"},
            "model": {"status": "unavailable"},
            "integrations": {"search": {"enabled": True, "connection": "offline"}},
            "remote_channels": {
                "telegram": {"configured": True, "running": False, "last_result": "connected"},
                "mailru": {"configured": False, "running": False, "last_result": "idle"},
            },
        }

        public = public_status(snapshot)

        self.assertEqual(public["service"], "offline")
        self.assertEqual(public["model"], "offline")
        self.assertEqual(
            public["connectors"],
            {
                "telegram": "offline",
                "mailru": "disabled",
                "web_search": "offline",
                "yandex_mail": "disabled",
                "yandex_disk": "disabled",
            },
        )

    def test_malformed_adapter_diagnostics_fail_closed(self) -> None:
        public = public_status(
            {
                "remote_channels": {
                    "telegram": {"configured": True, "running": True, "last_result": ["private-marker"]}
                }
            }
        )

        self.assertEqual(public["connectors"]["telegram"], "starting")
        self.assertNotIn("private-marker", json.dumps(public))

    def test_invalid_timestamp_is_not_copied(self) -> None:
        public = public_status({"generated_at": "not-a-time"})

        self.assertIsNone(public["updated_at"])
        self.assertEqual(public["connectors"]["web_search"], "disabled")


class ConnectorVisibilityTests(unittest.TestCase):
    def test_unconfigured_and_malformed_connectors_hide_functional_blocks(self) -> None:
        visibility = ui_connector_visibility(
            {
                "mailru": {"configured": "true"},
                "telegram": {"configured": False},
            },
            {"enabled": False},
            {"mail": None, "disk": {"configured": 1}},
        )
        self.assertEqual(
            visibility,
            {
                "mailru": False,
                "telegram": False,
                "yandex-mail": False,
                "yandex-disk": False,
                "websearch": False,
            },
        )
        self.assertEqual(
            ui_connector_visibility(None, "enabled", None),
            {
                "mailru": False,
                "telegram": False,
                "yandex-mail": False,
                "yandex-disk": False,
                "websearch": False,
            },
        )

    def test_configured_offline_and_error_connectors_remain_visible(self) -> None:
        visibility = ui_connector_visibility(
            {
                "mailru": {"configured": True, "running": False},
                "telegram": {"configured": True, "running": True, "last_result": "temporarily_unavailable"},
            },
            {"enabled": True, "connection": "offline"},
            {
                "mail": {"configured": True, "last_result": "temporarily_unavailable"},
                "disk": {"configured": True, "last_result": "idle"},
            },
        )
        self.assertEqual(
            visibility,
            {
                "mailru": True,
                "telegram": True,
                "yandex-mail": True,
                "yandex-disk": True,
                "websearch": True,
            },
        )

    def test_public_projection_does_not_copy_ui_visibility(self) -> None:
        public = public_status({"ui_connectors": {"private": "private-marker"}})
        self.assertNotIn("ui_connectors", public)
        self.assertNotIn("private-marker", json.dumps(public))


if __name__ == "__main__":
    unittest.main()
