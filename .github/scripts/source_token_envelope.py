"""Delegate a caller-job source token using PyNaCl sealed boxes.

Only ciphertext is dispatched. The executor checks the application identity and
age after decryption. GitHub revokes the underlying token when its caller job
ends, so that job must wait for the remote execution.
"""
import argparse
import base64
import json
import os
from pathlib import Path
import time
from urllib.parse import quote, quote_plus


def seal(public_key, token, repository, sha, branch, *, now=None):
    from nacl.public import PublicKey, SealedBox
    if not token or not repository or not sha or not branch:
        raise ValueError("Missing source delegation metadata")
    payload = dict(version=1, token=token, repository=repository, sha=sha, branch=branch,
                   issued_at=int(time.time() if now is None else now))
    box = SealedBox(PublicKey(base64.b64decode(public_key, validate=True)))
    return base64.b64encode(box.encrypt(json.dumps(payload).encode())).decode()


def unseal(private_key, ciphertext, repository, sha, branch, *, now=None):
    from nacl.public import PrivateKey, SealedBox
    try:
        box = SealedBox(PrivateKey(base64.b64decode(private_key, validate=True)))
        payload = json.loads(box.decrypt(base64.b64decode(ciphertext, validate=True)))
        current = int(time.time() if now is None else now)
        if (payload.get("version") != 1 or payload.get("repository") != repository
                or payload.get("sha") != sha or payload.get("branch") != branch
                or not isinstance(payload.get("token"), str) or not payload["token"]
                or "\n" in payload["token"] or "\r" in payload["token"]
                or not -30 <= current - int(payload["issued_at"]) <= 3600):
            raise ValueError()
        return payload["token"]
    except Exception:
        # Decryption errors must never echo a token, key, or untrusted payload.
        raise ValueError("Invalid, expired, or mismatched source-token envelope") from None


def register_token(token):
    values = sorted({token, quote(token, safe=""), quote_plus(token),
                     base64.b64encode(token.encode()).decode()})
    path = Path(os.environ["RUNNER_TEMP"]) / "pipeline-secret-masks.jsonl"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as output:
        output.write(json.dumps(values) + "\n")
    for value in values:
        print("::add-mask::" + value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A"), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("seal", "unseal"))
    parser.add_argument("--public-key", type=Path)
    args = parser.parse_args()
    try:
        if args.mode == "seal":
            public = json.loads(args.public_key.read_text(encoding="utf-8"))["public_key"]
            value = seal(public, os.environ["SOURCE_READ_TOKEN"], os.environ["GITHUB_REPOSITORY"],
                         os.environ["GITHUB_SHA"], os.environ["GITHUB_REF_NAME"])
            name = "encrypted_token"
        else:
            value = unseal(os.environ["SOURCE_TOKEN_DECRYPTION_KEY"], os.environ["SOURCE_TOKEN_ENCRYPTED"],
                           os.environ["SOURCE_REPOSITORY"], os.environ["SOURCE_SHA"], os.environ["SOURCE_REF_NAME"])
            register_token(value)
            name = "token"
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(name + "=" + value + "\n")
    except Exception:
        raise SystemExit("Source-token delegation failed; credential and payload details withheld") from None


if __name__ == "__main__":
    main()
