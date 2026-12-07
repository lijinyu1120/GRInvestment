"""Offline account-targeting and hidden-password checks. No AWS requests."""

from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from deployment import reset_cognito_password as reset


SUB = '11111111-2222-4333-8444-555555555555'
SECRET = 'Synthetic-only-password-not-a-real-credential!'


class CognitoPasswordTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        target = self.root / 'goldrain-dev/portfolios' / SUB / 'portfolio.json'
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps({'userId': 'us-east-1:' + SUB, 'email': 'synthetic@example.com'}))
        self.cloud = {'sts': Mock(), 'cognito-idp': Mock()}
        self.cloud['sts'].get_caller_identity.return_value = {'Account': reset.ACCOUNT}
        self.user = {'Username': SUB, 'Enabled': True, 'UserStatus': 'CONFIRMED', 'UserAttributes': [
            {'Name': 'sub', 'Value': SUB}, {'Name': 'email', 'Value': 'synthetic@example.com'},
            {'Name': 'email_verified', 'Value': 'true'}]}
        self.cloud['cognito-idp'].admin_get_user.return_value = self.user

    def invoke(self, arguments, entries=()):
        reader = Mock(side_effect=entries)
        output = io.StringIO()
        with redirect_stdout(output):
            code = reset.main(arguments, cloud=self.cloud, password_reader=reader, root=self.root)
        self.assertNotIn(SECRET, output.getvalue())
        return code, output.getvalue(), reader

    def test_default_is_read_only_and_never_prompts_for_a_password(self):
        code, output, reader = self.invoke(['--sub', SUB])
        self.assertEqual(code, 0)
        self.assertIn('"passwordChanged": false', output)
        reader.assert_not_called()
        self.cloud['cognito-idp'].admin_set_user_password.assert_not_called()

    def test_explicit_reset_sets_only_verified_username_permanently_without_outputting_password(self):
        code, output, reader = self.invoke(['--sub', SUB, '--set-permanent'], [SECRET, SECRET])
        self.assertEqual(code, 0)
        self.assertEqual(reader.call_count, 2)
        self.cloud['cognito-idp'].admin_set_user_password.assert_called_once_with(
            UserPoolId=reset.POOL, Username=SUB, Password=SECRET, Permanent=True)
        self.assertIn('"status": "CONFIRMED"', output)

    def test_wrong_account_or_identity_blocks_input_and_reset(self):
        self.cloud['sts'].get_caller_identity.return_value = {'Account': '000000000000'}
        code, _, reader = self.invoke(['--sub', SUB, '--set-permanent'])
        self.assertEqual(code, 2)
        reader.assert_not_called()
        self.cloud['cognito-idp'].admin_get_user.assert_not_called()
        self.cloud['cognito-idp'].admin_set_user_password.assert_not_called()

    def test_mismatched_email_blocks_reset(self):
        self.user['UserAttributes'][1]['Value'] = 'different@example.com'
        code, _, reader = self.invoke(['--sub', SUB, '--set-permanent'])
        self.assertEqual(code, 2)
        reader.assert_not_called()
        self.cloud['cognito-idp'].admin_set_user_password.assert_not_called()

    def test_nonmatching_hidden_entries_never_reach_cognito(self):
        code, _, _ = self.invoke(['--sub', SUB, '--set-permanent'], [SECRET, 'different'])
        self.assertEqual(code, 2)
        self.cloud['cognito-idp'].admin_set_user_password.assert_not_called()

    def test_service_error_text_and_password_are_not_printed(self):
        class Failure(Exception):
            response = {'Error': {'Code': 'InvalidPasswordException', 'Message': SECRET}}
        self.cloud['cognito-idp'].admin_set_user_password.side_effect = Failure(SECRET)
        code, output, _ = self.invoke(['--sub', SUB, '--set-permanent'], [SECRET, SECRET])
        self.assertEqual(code, 2)
        self.assertIn('password policy', output)


if __name__ == '__main__':
    unittest.main()
