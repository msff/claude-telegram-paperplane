"""The two-step verification password at login: tgsetup.two_step_password.

Telethon raises ValueError for an empty password and PasswordHashInvalidError for a
wrong one; both used to end the login with a traceback. The installer now asks again.

No network and no Telethon: a stand-in telethon.errors module and a stand-in client.
"""
import asyncio
import contextlib
import io
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "telegram-setup" / "kit"))
import tgsetup  # noqa: E402


class SessionPasswordNeededError(Exception):
    pass


class PasswordHashInvalidError(Exception):
    pass


ERRORS = types.ModuleType("telethon.errors")
ERRORS.SessionPasswordNeededError = SessionPasswordNeededError
ERRORS.PasswordHashInvalidError = PasswordHashInvalidError
TELETHON = types.ModuleType("telethon")
TELETHON.errors = ERRORS
GOOD = "correct horse"


class Client:
    """Takes GOOD as the password; anything else is wrong. Records every sign_in."""

    def __init__(self, password_needed=False):
        self.calls = []
        self.password_needed = password_needed

    async def send_code_request(self, number):
        self.calls.append(("send_code_request", number))

    async def sign_in(self, phone=None, code=None, *, password=None):
        self.calls.append(("sign_in", phone, code, password))
        if password == "":  # Telethon's sign_in with no phone, code, password or bot token
            raise ValueError("You must provide a phone and a code the first time, ...")
        if code is not None and self.password_needed:
            raise SessionPasswordNeededError()
        if password is not None and password != GOOD:
            raise PasswordHashInvalidError()

    def passwords(self):
        return [c[3] for c in self.calls if c[0] == "sign_in" and c[3] is not None]


class TwoStepPasswordTest(unittest.TestCase):
    def run_login(self, typed, coro):
        out = io.StringIO()
        with mock.patch.dict(sys.modules, {"telethon": TELETHON, "telethon.errors": ERRORS}), \
                mock.patch.object(tgsetup.getpass, "getpass", side_effect=list(typed)) as asked, \
                contextlib.redirect_stdout(out):
            asyncio.run(coro)
        return asked.call_count, out.getvalue()

    def test_empty_password_is_asked_again_without_reaching_telegram(self):
        client = Client()
        asked, out = self.run_login(["", "", GOOD], tgsetup.two_step_password(client))
        self.assertEqual(asked, 3)
        self.assertEqual(client.passwords(), [GOOD], "an empty password must not reach sign_in")
        self.assertIn("Nothing was typed", out)

    def test_wrong_password_is_asked_again(self):
        client = Client()
        asked, out = self.run_login(["wrong", GOOD], tgsetup.two_step_password(client))
        self.assertEqual(client.passwords(), ["wrong", GOOD])
        self.assertIn("not right", out)

    def test_empty_answers_do_not_count_as_wrong_tries(self):
        client = Client()
        typed = ["wrong", "", "wrong", "", "", GOOD]  # 2 wrong of 3 allowed
        self.run_login(typed, tgsetup.two_step_password(client))
        self.assertEqual(client.passwords(), ["wrong", "wrong", GOOD])

    def test_login_stops_after_the_last_wrong_try(self):
        client = Client()
        typed = ["wrong"] * tgsetup.PASSWORD_TRIES + [GOOD]
        with self.assertRaises(SystemExit) as stop:
            self.run_login(typed, tgsetup.two_step_password(client))
        self.assertEqual(len(client.passwords()), tgsetup.PASSWORD_TRIES)
        self.assertIn("run setup.sh again", str(stop.exception.code))

    def test_phone_login_with_two_step_verification_uses_the_retry(self):
        client = Client(password_needed=True)
        with mock.patch("builtins.input", side_effect=["+10000000000", "12345"]):
            self.run_login(["", GOOD], tgsetup.interactive_login(client, phone=True))
        self.assertEqual(client.calls[0], ("send_code_request", "+10000000000"))
        self.assertEqual(client.passwords(), [GOOD])


if __name__ == "__main__":
    unittest.main()
