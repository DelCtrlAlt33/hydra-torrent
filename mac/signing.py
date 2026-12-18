"""Signs and notarizes the Mac app. Both only happen where the keys are, which
is the release build; without them everything else still builds and runs.

HYDRA_SIGN_IDENTITY  the certificate's name in the keychain
HYDRA_NOTARY_KEY     path to Apple's .p8 key, with HYDRA_NOTARY_KEY_ID and HYDRA_NOTARY_ISSUER"""
import json
import os
import subprocess
import sys

IDENTITY = os.environ.get('HYDRA_SIGN_IDENTITY') or None
NOTARY_KEY = os.environ.get('HYDRA_NOTARY_KEY') or None


def sign(path):
    if IDENTITY:
        subprocess.run(['codesign', '--force', '--timestamp', '--sign', IDENTITY, path], check=True)


def notarize(upload, staple):
    """Sends `upload` (a zip or dmg) to Apple and fixes the approval to `staple`,
    so it opens on a Mac that is offline too."""
    if not (IDENTITY and NOTARY_KEY):
        return
    key = ['--key', NOTARY_KEY, '--key-id', os.environ['HYDRA_NOTARY_KEY_ID'],
           '--issuer', os.environ['HYDRA_NOTARY_ISSUER']]
    out = subprocess.run(['xcrun', 'notarytool', 'submit', upload, *key, '--wait', '--timeout', '20m',
                          '--output-format', 'json'], capture_output=True, text=True)
    try:
        answer = json.loads(out.stdout)
    except ValueError:
        sys.exit(f'Apple gave no answer: {out.stdout} {out.stderr}')
    print('Apple:', answer.get('status'), answer.get('message', ''))
    if answer.get('status') != 'Accepted':
        if answer.get('id'):
            subprocess.run(['xcrun', 'notarytool', 'log', answer['id'], *key])
        sys.exit('Apple did not approve it')
    subprocess.run(['xcrun', 'stapler', 'staple', staple], check=True)
