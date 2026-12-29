"""Dispatch registered resource workflows and return their declared outputs."""
import io
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, build_opener
import uuid
import zipfile

import dispatch_forgecrux as transport

transport.WORKFLOW = "resource-dispatch.yaml"


def parameters(spec, env):
    values = {}
    for name, definition in spec.get("runtime_inputs", {}).items():
        raw = env.get("FORGECRUX_INPUT_" + name.upper(), "")
        kind = definition.get("type", "string")
        if kind == "boolean":
            if raw.lower() not in ("true", "false"):
                raise RuntimeError("Runtime boolean input is unresolved: " + name)
            value = raw.lower() == "true"
        elif kind == "number":
            try:
                value = json.loads(raw)
            except ValueError:
                raise RuntimeError("Runtime numeric input is unresolved: " + name) from None
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise RuntimeError("Invalid numeric runtime input: " + name)
        else:
            value = raw
        if isinstance(value, str) and ("${{" in value or "\x00" in value or len(value) > 4096):
            raise RuntimeError("Customer workflow input is unresolved or invalid: " + name)
        if definition.get("required") and value == "":
            raise RuntimeError("Missing required customer workflow input: " + name)
        values[name] = value
    return values


def result(client, run_id, identity, expected_outputs):
    artifacts = client.request("GET", f"repos/{transport.EXECUTOR}/actions/runs/{run_id}/artifacts?per_page=100")
    found = [item for item in artifacts["artifacts"] if item["name"] == "resource-result-" + identity["request_id"]]
    if len(found) != 1:
        raise RuntimeError("The correlated executor result artifact is missing or ambiguous")
    endpoint = f"https://api.github.com/repos/{transport.EXECUTOR}/actions/artifacts/{int(found[0]['id'])}/zip"
    request = Request(endpoint, headers={"Authorization": "Bearer " + client.token,
                                       "Accept": "application/vnd.github+json"})
    try:
        try:
            build_opener(transport.NoRedirect).open(request, timeout=30)
            raise RuntimeError("Expected a signed artifact download redirect")
        except HTTPError as error:
            if error.code != 302:
                raise RuntimeError("Executor result download was rejected") from None
            location = error.headers.get("Location", "")
        parsed = urlparse(location)
        if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(
                (".blob.core.windows.net", ".actions.githubusercontent.com", ".githubusercontent.com")):
            raise RuntimeError("Unexpected executor artifact download destination")
        # Never forward the GitHub credential to the artifact storage host.
        with build_opener(transport.NoRedirect).open(location, timeout=30) as response:
            archive = response.read(1024 * 1024 + 1)
        if len(archive) > 1024 * 1024:
            raise RuntimeError("Executor result artifact is too large")
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            if bundle.namelist() != ["resource-result.json"] or bundle.getinfo("resource-result.json").file_size > 65536:
                raise RuntimeError("Invalid executor result artifact")
            payload = json.loads(bundle.read("resource-result.json"))
    except (HTTPError, URLError, TimeoutError, zipfile.BadZipFile, ValueError):
        raise RuntimeError("Could not read the correlated executor result; response withheld") from None
    if any(payload.get(key) != value for key, value in identity.items()):
        raise RuntimeError("Executor result does not match this request")
    outputs = payload.get("outputs", {})
    if not isinstance(outputs, dict) or set(outputs) - set(expected_outputs):
        raise RuntimeError("Executor returned undeclared workflow outputs")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", key) or not isinstance(value, str)
           or len(value) > 4096 or "\n" in value or "\r" in value for key, value in outputs.items()):
        raise RuntimeError("Invalid executor workflow output")
    return outputs


def main(env=None, client_factory=transport.Client):
    env = os.environ if env is None else env
    spec = json.loads(Path(".github/forgecrux-dispatch.json").read_text())[env["FORGECRUX_INVOCATION_ID"]]
    repository, sha, branch = env["GITHUB_REPOSITORY"], env["GITHUB_SHA"], env["GITHUB_REF_NAME"]
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) or not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("Invalid application source identity")
    if not branch or "\n" in branch or "\r" in branch:
        raise RuntimeError("Invalid application branch")
    token = env.get("FORGECRUX_DISPATCH_TOKEN")
    if not token:
        raise RuntimeError("Onboarding must configure FORGECRUX_DISPATCH_TOKEN")
    inputs = dict(source_repository=repository, source_sha=sha, source_branch=branch,
        organization_id=env["ORGANIZATION_ID"], request_id=str(uuid.uuid4()),
        invocation_id=env["FORGECRUX_INVOCATION_ID"], mode=env.get("DISPATCH_MODE", "deploy"),
        source_token_encrypted=env["SOURCE_TOKEN_ENCRYPTED"],
        flow_change_id=env.get("FLOW_CHANGE_ID", ""), parameters_json=json.dumps(parameters(spec, env)))
    client = client_factory(token)
    run_id = transport.dispatch(client, inputs)
    url = f"https://github.com/{transport.EXECUTOR}/actions/runs/{run_id}"
    print("ForgeCrux run: " + url, flush=True)
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write("[View the private ForgeCrux execution](" + url + ")\n")
    outcome = transport.wait_for_run(client, run_id, timeout=3000)
    if outcome:
        return outcome
    identity = {key: inputs[key] for key in ("request_id", "invocation_id")}
    identity.update(repository=repository, sha=sha)
    outputs = result(client, run_id, identity, spec.get("outputs", []))
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            for key, value in dict(outputs, run_id=str(run_id), run_url=url).items():
                output.write(key + "=" + value + "\n")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, ValueError, KeyError, OSError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
