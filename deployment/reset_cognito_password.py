"""Inspect a local investor's Cognito account or explicitly set a permanent password.

Passwords are accepted only through hidden terminal input and sent directly to
Cognito with the AWS SDK. They are never command arguments, files or output.
"""

import argparse
import getpass
import json
import logging
from pathlib import Path
import re
import warnings

try:
    from .deploy_scraper import _load_sdk, ACCOUNT, REGION
except ImportError:
    from deploy_scraper import _load_sdk, ACCOUNT, REGION


ROOT = Path(__file__).resolve().parents[1]
POOL = 'us-east-1_7SLl7qkYW'
UUID = re.compile(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z')


class PasswordResetError(RuntimeError):
    pass


def clients():
    boto3, config_type, ca_file = _load_sdk()
    session = boto3.Session(region_name=REGION)
    config = config_type(connect_timeout=3, read_timeout=15, retries={'total_max_attempts': 1})
    return {name: session.client(name, config=config, verify=str(ca_file))
            for name in ('sts', 'cognito-idp')}


def verify_target(cloud, sub, root=ROOT):
    if not UUID.fullmatch(sub):
        raise PasswordResetError('Use the exact lowercase Cognito sub of a local investor.')
    if cloud['sts'].get_caller_identity().get('Account') != ACCOUNT:
        raise PasswordResetError('The active AWS credentials belong to an unexpected account.')
    source = Path(root) / 'goldrain-dev/portfolios' / sub / 'portfolio.json'
    record = json.loads(source.read_text())
    if record.get('userId') not in (sub, f'{REGION}:{sub}'):
        raise PasswordResetError('The local portfolio does not match the selected sub.')
    user = cloud['cognito-idp'].admin_get_user(UserPoolId=POOL, Username=sub)
    attrs = {a['Name']: a['Value'] for a in user.get('UserAttributes', [])}
    if (attrs.get('sub') != sub or not isinstance(record.get('email'), str)
            or str(attrs.get('email', '')).strip().casefold() != record['email'].strip().casefold()):
        raise PasswordResetError('Cognito identity/email does not match the local investor.')
    if (not user.get('Enabled') or attrs.get('email_verified') != 'true'
            or user.get('UserStatus') not in ('CONFIRMED', 'FORCE_CHANGE_PASSWORD', 'RESET_REQUIRED')):
        raise PasswordResetError('This is not an enabled, email-verified native account eligible for this reset.')
    return user


def set_permanent_password(cloud, sub, user, password_reader=getpass.getpass):
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            password = password_reader('New permanent password (hidden): ')
            repeated = password_reader('Repeat new password (hidden): ')
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        raise PasswordResetError('Hidden input was unavailable or cancelled; no password was changed.') from None
    if not password or password != repeated:
        raise PasswordResetError('The two entries must be nonempty and identical; no password was changed.')
    cloud['cognito-idp'].admin_set_user_password(
        UserPoolId=POOL, Username=user['Username'], Password=password, Permanent=True)
    del password, repeated
    try:
        after = cloud['cognito-idp'].admin_get_user(UserPoolId=POOL, Username=user['Username'])
        attrs = {a['Name']: a['Value'] for a in after.get('UserAttributes', [])}
        if attrs.get('sub') != sub or after.get('UserStatus') != 'CONFIRMED':
            raise ValueError
    except Exception:
        raise PasswordResetError('The password was set, but account verification failed. Try signing in before retrying the reset.') from None
    return {'sub': sub, 'status': 'CONFIRMED', 'permanentPasswordSet': True}


def main(argv=None, cloud=None, password_reader=getpass.getpass, root=ROOT):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--sub', required=True)
    parser.add_argument('--set-permanent', action='store_true', help='Change only this verified account password using hidden input.')
    args = parser.parse_args(argv)
    # SDK debug logs can include request bodies. Keep password-bearing calls quiet.
    for name in ('boto3', 'botocore', 'urllib3'):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        cloud = clients() if cloud is None else cloud
        user = verify_target(cloud, args.sub, root)
        print('Verified Cognito target:', args.sub)
        if not args.set_permanent:
            print(json.dumps({'enabled': user['Enabled'], 'status': user['UserStatus'], 'passwordChanged': False}))
            return 0
        result = set_permanent_password(cloud, args.sub, user, password_reader)
        print(json.dumps(result))
        print('Use the new password to sign in on the website.')
        return 0
    except PasswordResetError as error:
        print('Stopped: ' + str(error))
    except Exception as error:
        code = getattr(error, 'response', {}).get('Error', {}).get('Code')
        hints = {
            'InvalidPasswordException': 'Cognito rejected the password policy. Choose a compliant new password.',
            'PasswordHistoryPolicyViolationException': 'Choose a password that has not recently been used.',
            'AccessDeniedException': 'The AWS operator needs permission to set this Cognito password.',
            'UserNotFoundException': 'The selected Cognito account was not found.',
            'TooManyRequestsException': 'Cognito rate-limited this request; wait before retrying.',
        }
        print('Stopped: ' + hints.get(code, 'Account verification or password update failed; no private error details were printed.'))
    return 2


if __name__ == '__main__':
    raise SystemExit(main())
