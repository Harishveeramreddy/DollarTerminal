"""Unit tests for Upstox TOTP auto-login. No network, no real secrets.

The pure logic (TOTP, retries, idempotency, config validation, redaction)
is importable without the full app dependency stack, so these tests also
run under plain unittest.
"""

from __future__ import annotations

import asyncio
import base64
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from backend.services.upstox_auto_login import (
    IST,
    AutoLoginConfigError,
    AutoLoginSettings,
    AutoLoginTarget,
    decode_totp_secret,
    error_category,
    generate_totp,
    hotp,
    parse_bool,
    register_auto_login_job,
    request_token_with_retries,
    resolve_auto_login_values,
    run_auto_login,
    send_alert,
    token_still_valid,
    validate_pin,
)
from backend.utils.production_config import validate_production_config
from backend.utils.redaction import redact_params, redact_secrets

# RFC 4226/6238 test secret: ASCII "12345678901234567890".
RFC_SECRET_BYTES = b"12345678901234567890"
RFC_SECRET_B32 = base64.b32encode(RFC_SECRET_BYTES).decode()
FAKE_PIN = "123456"


def make_settings(**overrides) -> AutoLoginSettings:
    values = {
        "enabled": True,
        "require_proxy": True,
        "alert_webhook_url": "",
    }
    values.update(overrides)
    return AutoLoginSettings(**values)


def make_target(**overrides) -> AutoLoginTarget:
    values = {
        "user_id": 1,
        "username": "alice",
        "api_key": "fake-api-key",
        "pin": FAKE_PIN,
        "totp_secret": RFC_SECRET_B32,
        "config_is_active": True,
        "other_broker_active": False,
        "existing_token_updated_at": None,
        "existing_token_revoked": True,
    }
    values.update(overrides)
    return AutoLoginTarget(**values)


class TotpTests(unittest.TestCase):
    def test_rfc4226_hotp_vectors(self):
        expected = [
            "755224", "287082", "359152", "969429", "338314",
            "254676", "287922", "162583", "399871", "520489",
        ]
        for counter, code in enumerate(expected):
            self.assertEqual(hotp(RFC_SECRET_BYTES, counter), code)

    def test_rfc6238_totp_vectors(self):
        # SHA-1, 8-digit vectors from RFC 6238 Appendix B.
        vectors = {
            59: "94287082",
            1111111109: "07081804",
            1111111111: "14050471",
            1234567890: "89005924",
            2000000000: "69279037",
        }
        for ts, code in vectors.items():
            self.assertEqual(
                generate_totp(RFC_SECRET_B32, timestamp=ts, digits=8), code
            )

    def test_secret_normalization_spaces_case_padding(self):
        messy = "  " + RFC_SECRET_B32.lower().rstrip("=") + "  "
        spaced = " ".join(messy[i:i + 4] for i in range(0, len(messy), 4))
        self.assertEqual(decode_totp_secret(spaced), RFC_SECRET_BYTES)
        self.assertEqual(
            generate_totp(spaced, timestamp=59),
            generate_totp(RFC_SECRET_B32, timestamp=59),
        )

    def test_invalid_secret_rejected_without_echo(self):
        with self.assertRaises(Exception) as ctx:
            decode_totp_secret("not!base32!")
        self.assertNotIn("not!base32!", str(ctx.exception))


class RetryTests(unittest.TestCase):
    def test_credential_rejection_never_retried(self):
        calls = []

        def attempt(totp):
            calls.append(totp)
            return {"access_token": None, "error": "bad pin",
                    "status_code": 401, "retryable": False}

        result, attempts = request_token_with_retries(
            attempt, totp_secret=RFC_SECRET_B32,
            now_fn=lambda: 1000.0, sleep_fn=lambda s: None,
        )
        self.assertEqual(attempts, 1)
        self.assertEqual(len(calls), 1)
        self.assertIsNone(result["access_token"])

    def test_transient_retries_use_fresh_totp_window(self):
        clock = {"now": 1005.0}  # inside a 30s window
        seen_codes = []
        sleeps = []

        def attempt(totp):
            seen_codes.append(totp)
            if len(seen_codes) < 3:
                return {"access_token": None, "error": "boom",
                        "status_code": 503, "retryable": True}
            return {"access_token": "tok", "error": None,
                    "status_code": 200, "retryable": False}

        def sleep(seconds):
            sleeps.append(seconds)
            clock["now"] += seconds

        result, attempts = request_token_with_retries(
            attempt, totp_secret=RFC_SECRET_B32,
            now_fn=lambda: clock["now"], sleep_fn=sleep,
        )
        self.assertEqual(result["access_token"], "tok")
        self.assertEqual(attempts, 3)
        self.assertEqual(len(set(seen_codes)), 3)  # never reuse a code
        self.assertTrue(all(s > 0 for s in sleeps))

    def test_retry_cap(self):
        def attempt(totp):
            return {"access_token": None, "error": "down",
                    "status_code": None, "retryable": True}

        _, attempts = request_token_with_retries(
            attempt, totp_secret=RFC_SECRET_B32,
            now_fn=lambda: 0.0, sleep_fn=lambda s: None,
        )
        self.assertEqual(attempts, 3)

    def test_error_categories(self):
        self.assertEqual(error_category(None, "x"), "network_error")
        self.assertEqual(error_category(401, "x"), "credential_rejected")
        self.assertEqual(error_category(429, "x"), "rate_limited")
        self.assertEqual(error_category(502, "x"), "broker_unavailable")


class IdempotencyTests(unittest.TestCase):
    def test_token_stored_today_after_expiry_time_is_valid(self):
        now_ist = datetime(2026, 12, 17, 8, 50, tzinfo=IST)
        stored = datetime(2026, 12, 17, 8, 0, tzinfo=IST)
        self.assertTrue(token_still_valid(stored, now_ist))

    def test_token_stored_before_0330_today_is_expired(self):
        now_ist = datetime(2026, 12, 17, 8, 50, tzinfo=IST)
        stored = datetime(2026, 12, 17, 1, 0, tzinfo=IST)
        self.assertFalse(token_still_valid(stored, now_ist))

    def test_yesterdays_token_is_expired(self):
        now_ist = datetime(2026, 12, 17, 8, 50, tzinfo=IST)
        stored = now_ist - timedelta(days=1)
        self.assertFalse(token_still_valid(stored, now_ist))
        self.assertFalse(token_still_valid(None, now_ist))


class ConfigTests(unittest.TestCase):
    def test_parse_bool(self):
        self.assertTrue(parse_bool("true"))
        self.assertTrue(parse_bool("1"))
        self.assertFalse(parse_bool("false"))
        self.assertFalse(parse_bool(None))
        self.assertTrue(parse_bool(None, default=True))

    def test_settings_from_env_defaults_disabled(self):
        settings = AutoLoginSettings.from_env({})
        self.assertFalse(settings.enabled)
        self.assertTrue(settings.require_proxy)

    def test_target_validate_rejects_bad_pin_and_missing_proxy(self):
        with self.assertRaises(AutoLoginConfigError):
            make_target(pin="123").validate(
                global_proxy_configured=True, require_proxy=True
            )
        with self.assertRaises(AutoLoginConfigError):
            make_target().validate(
                global_proxy_configured=False, require_proxy=True
            )
        # Shared proxy satisfies the requirement; so does the
        # local-testing escape hatch.
        make_target().validate(
            global_proxy_configured=True, require_proxy=True
        )
        make_target().validate(
            global_proxy_configured=False, require_proxy=False
        )

    def test_validate_pin(self):
        self.assertEqual(validate_pin(" 123456 "), "123456")
        with self.assertRaises(AutoLoginConfigError):
            validate_pin("12345a")

    def test_production_validation(self):
        good = {
            "app_env": "production",
            "app_secret_key": "x" * 32,
            "encryption_pepper": "y" * 32,
            "database_url": "postgresql+asyncpg://u:p@db.internal:5432/app",
        }
        self.assertEqual(validate_production_config(good), [])

        bad = dict(good, app_secret_key="", database_url="postgresql://u:p@localhost/db")
        errors = validate_production_config(bad)
        self.assertEqual(len(errors), 2)
        self.assertTrue(all("localhost" not in e for e in errors))

        placeholder = dict(good, encryption_pepper="change-me-please-now")
        self.assertEqual(len(validate_production_config(placeholder)), 1)

        dev = dict(bad, app_env="development")
        self.assertEqual(validate_production_config(dev), [])


class RedactionTests(unittest.TestCase):
    def test_redact_params(self):
        redacted = redact_params(
            {"code": "abc", "state": "jwt", "broker": "upstox", "pin": "123456"}
        )
        self.assertEqual(redacted["code"], "[REDACTED]")
        self.assertEqual(redacted["state"], "[REDACTED]")
        self.assertEqual(redacted["pin"], "[REDACTED]")
        self.assertEqual(redacted["broker"], "upstox")

    def test_redact_secrets(self):
        text = redact_secrets("pin 123456 secret XYZ failed", ["123456", "XYZ"])
        self.assertNotIn("123456", text)
        self.assertNotIn("XYZ", text)


class AlertTests(unittest.TestCase):
    def test_alert_payload_is_redacted(self):
        captured = {}

        class FakeResponse:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def opener(request, timeout=None):
            captured["url"] = request.full_url
            captured["body"] = request.data.decode()
            return FakeResponse()

        settings = make_settings(alert_webhook_url="https://example.invalid/hook")
        result = SimpleNamespace(
            status="failed", attempts=1, user_id=7, username="alice",
            error_category="credential_rejected", verified=None,
        )
        self.assertTrue(send_alert(settings, result, opener=opener))
        self.assertNotIn(FAKE_PIN, captured["body"])
        self.assertNotIn(RFC_SECRET_B32, captured["body"])
        self.assertIn("credential_rejected", captured["body"])
        self.assertIn('"username": "alice"', captured["body"])


class SchedulerRegistrationTests(unittest.TestCase):
    def test_disabled_registers_nothing(self):
        scheduler = SimpleNamespace(add_job=lambda **kw: self.fail("must not add"))
        self.assertFalse(
            register_auto_login_job(scheduler, make_settings(enabled=False))
        )


class ResolveAutoLoginValuesTests(unittest.TestCase):
    def _resolve(self, existing=None, **overrides):
        values = {
            "broker_name": "upstox", "pin": None, "totp_secret": None,
            "auto_login_enabled": None,
            "clear_pin": False, "clear_totp_secret": False,
            "existing": existing,
            "encrypt_fn": lambda v: f"enc({v})",
        }
        values.update(overrides)
        return resolve_auto_login_values(**values)

    def test_enable_requires_pin_and_totp(self):
        with self.assertRaises(AutoLoginConfigError):
            self._resolve(auto_login_enabled=True)
        with self.assertRaises(AutoLoginConfigError):
            self._resolve(auto_login_enabled=True, pin=FAKE_PIN)
        values = self._resolve(
            auto_login_enabled=True, pin=FAKE_PIN, totp_secret=RFC_SECRET_B32,
        )
        self.assertTrue(values["auto_login_enabled"])
        self.assertEqual(values["encrypted_pin"], f"enc({FAKE_PIN})")
        self.assertNotIn("encrypted_" + "proxy" + "_url", values)

    def test_empty_keeps_existing_and_clear_disables(self):
        existing = SimpleNamespace(
            auto_login_enabled=True, encrypted_pin="enc-pin",
            encrypted_totp_secret="enc-totp",
        )
        kept = self._resolve(existing=existing)
        self.assertEqual(kept["encrypted_pin"], "enc-pin")
        self.assertTrue(kept["auto_login_enabled"])
        cleared = self._resolve(existing=existing, clear_pin=True)
        self.assertIsNone(cleared["encrypted_pin"])
        self.assertFalse(cleared["auto_login_enabled"])

    def test_non_upstox_rejected_and_bad_values_rejected(self):
        self.assertEqual(
            self._resolve(broker_name="zerodha"), {}
        )
        with self.assertRaises(AutoLoginConfigError):
            self._resolve(broker_name="zerodha", pin=FAKE_PIN)
        with self.assertRaises(AutoLoginConfigError):
            self._resolve(pin="12")
        with self.assertRaises(AutoLoginConfigError) as ctx:
            self._resolve(totp_secret="not!base32!")
        self.assertNotIn("not!base32!", str(ctx.exception))


class RunAutoLoginTests(unittest.TestCase):
    def _run(self, settings, targets, **kwargs):
        async def select(db, selector):
            if selector:
                return [t for t in targets
                        if selector in (str(t.user_id), t.username)]
            return list(targets)

        kwargs.setdefault("global_proxy_configured", True)
        kwargs.setdefault("alert_fn", lambda result: True)
        kwargs.setdefault("sleep_fn", lambda s: None)
        kwargs.setdefault("inter_user_delay", 0)
        kwargs.setdefault("select_targets_fn", select)
        return asyncio.run(run_auto_login(object(), settings, **kwargs))

    def test_kill_switch_blocks_login(self):
        summary = self._run(make_settings(enabled=False), [make_target()])
        self.assertEqual(summary.status, "disabled")
        self.assertEqual(summary.results, [])

    def test_no_enabled_users_skips(self):
        summary = self._run(make_settings(), [])
        self.assertEqual(summary.status, "skipped")
        self.assertTrue(summary.ok)

    def test_dry_run_validates_all_without_attempt(self):
        summary = self._run(
            make_settings(enabled=False),
            [make_target(), make_target(user_id=2, username="bob", pin="12")],
            dry_run=True,
            attempt_fn=lambda tgt, totp: self.fail("dry-run must not call"),
        )
        self.assertEqual(summary.status, "partial")
        self.assertEqual([r.status for r in summary.results],
                         ["dry_run", "failed"])
        self.assertFalse(summary.ok)  # partial failure -> nonzero exit

    def test_skips_user_with_todays_token_only(self):
        now = datetime(2026, 12, 17, 8, 50, tzinfo=IST)
        fresh = make_target(
            existing_token_updated_at=datetime(2026, 12, 17, 8, 0, tzinfo=IST),
            existing_token_revoked=False,
        )
        stale = make_target(user_id=2, username="bob")
        persisted = []

        async def persist(db, **kwargs):
            persisted.append(kwargs["user_id"])

        summary = self._run(
            make_settings(), [fresh, stale], now=now, persist_fn=persist,
            attempt_fn=lambda tgt, totp: {
                "access_token": "tok", "broker_user_id": "U",
                "error": None, "status_code": 200, "retryable": False,
            },
            verify_fn=lambda tgt, token: {"ok": True, "error": None,
                                          "status_code": 200},
        )
        self.assertEqual([r.status for r in summary.results],
                         ["skipped", "success"])
        self.assertEqual(persisted, [2])

    def test_multi_user_failure_isolation_and_active_preservation(self):
        alice = make_target()  # upstox active
        bob = make_target(user_id=2, username="bob", pin="654321",
                          config_is_active=False, other_broker_active=True)
        carol = make_target(user_id=3, username="carol",
                            config_is_active=False, other_broker_active=False)
        persisted = {}
        recorded = []

        async def persist(db, **kwargs):
            persisted[kwargs["user_id"]] = kwargs

        async def record_failure(db, **kwargs):
            recorded.append(kwargs["username"])

        def attempt(tgt, totp):
            if tgt.username == "bob":
                return {"access_token": None,
                        "error": f"bad pin {tgt.pin}",
                        "status_code": 401, "retryable": False}
            return {"access_token": f"tok-{tgt.user_id}",
                    "broker_user_id": "U", "error": None,
                    "status_code": 200, "retryable": False}

        summary = self._run(
            make_settings(), [alice, bob, carol], persist_fn=persist,
            record_failure_fn=record_failure, attempt_fn=attempt,
            verify_fn=lambda tgt, token: {"ok": True, "error": None,
                                          "status_code": 200},
        )
        self.assertEqual(summary.status, "partial")
        self.assertEqual([r.status for r in summary.results],
                         ["success", "failed", "success"])
        self.assertEqual(recorded, ["bob"])
        self.assertNotIn("654321", summary.results[1].message)
        # Alice: already active -> activate. Carol: nothing active ->
        # activate. (Bob failed; had he succeeded, activate_broker=False
        # because another broker is active for him.)
        self.assertTrue(persisted[1]["activate_broker"])
        self.assertTrue(persisted[3]["activate_broker"])
        self.assertFalse(bob.activate_broker)
        # Master contract only on first success.
        self.assertTrue(persisted[1]["start_master_contract"])
        self.assertFalse(persisted[3]["start_master_contract"])

    def test_selector_processes_one_user(self):
        targets = [make_target(), make_target(user_id=2, username="bob")]

        async def persist(db, **kwargs):
            pass

        summary = self._run(
            make_settings(), targets, selector="2", persist_fn=persist,
            attempt_fn=lambda tgt, totp: {
                "access_token": "tok", "broker_user_id": "U",
                "error": None, "status_code": 200, "retryable": False,
            },
            verify_fn=lambda tgt, token: {"ok": True, "error": None,
                                          "status_code": 200},
        )
        self.assertEqual(len(summary.results), 1)
        self.assertEqual(summary.results[0].username, "bob")
        self.assertEqual(summary.status, "success")


class SchemaAndMigrationTests(unittest.TestCase):
    def test_response_schema_has_no_secret_fields(self):
        import pathlib
        text = pathlib.Path("backend/schemas/broker.py").read_text()
        response = text.split("class BrokerConfigResponse")[1].split("class ")[0]
        for forbidden in ("    pin:", "    totp_secret:", "encrypted_"):
            self.assertNotIn(forbidden, response)
        for flag in ("has_pin", "has_totp_secret", "auto_login_enabled"):
            self.assertIn(flag, response)

    def test_migration_and_model_columns_present(self):
        import pathlib
        migration = pathlib.Path(
            "alembic/versions/20261217_broker_auto_login.py"
        ).read_text()
        self.assertIn('down_revision: Union[str, None] = "20260513_signal_mode"',
                      migration)
        model = pathlib.Path("backend/models/broker_config.py").read_text()
        startup = pathlib.Path("backend/utils/schema_migrations.py").read_text()
        for column in ("auto_login_enabled", "encrypted_pin",
                       "encrypted_totp_secret"):
            self.assertIn(column, migration)
            self.assertIn(column, model)
            self.assertIn(column, startup)

    def test_no_per_user_proxy_fields_remain(self):
        import pathlib
        forbidden = ("encrypted_" + "proxy" + "_url",
                     "has_" + "proxy" + "_url",
                     "clear_" + "proxy" + "_url",
                     "    " + "proxy" + "_url")
        for path in ("backend/models/broker_config.py",
                     "backend/schemas/broker.py",
                     "backend/routers/broker_config.py",
                     "backend/services/upstox_auto_login.py",
                     "backend/utils/schema_migrations.py",
                     "alembic/versions/20261217_broker_auto_login.py",
                     "frontend/src/types/broker.ts",
                     "frontend/src/api/broker.ts",
                     "frontend/src/pages/BrokerConfig.tsx",
                     "docs/upstox-auto-login.md"):
            text = pathlib.Path(path).read_text()
            for term in forbidden:
                self.assertNotIn(term, text, f"{term} in {path}")

    def test_no_per_user_env_secrets_remain(self):
        import pathlib
        for path in ("backend/config.py", ".env.example", "render.yaml",
                     "docs/upstox-auto-login.md"):
            text = pathlib.Path(path).read_text()
            self.assertNotIn("UPSTOX_PIN", text, path)
            self.assertNotIn("UPSTOX_TOTP_SECRET", text, path)


if __name__ == "__main__":
    unittest.main()
