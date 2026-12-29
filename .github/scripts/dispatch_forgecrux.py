"""Dispatch the private ForgeCrux executor without sharing platform credentials.

Run in GitHub Actions, or from a trusted backend with the same environment.
Requires only the Python standard library. Never prints API bodies or tokens.
"""
import json
import os
import re
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import uuid

EXECUTOR = "ForgeCrux/pipeline-template"
WORKFLOW = "cloud-run-dispatch.yaml"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class Client:
    def __init__(self, token):
        self.token = token

    def request(self, method, path, payload=None):
        request = Request("https://api.github.com/" + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            method=method, headers={
                "Authorization": "Bearer " + self.token,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2026-03-10",
                "Content-Type": "application/json",
                "User-Agent": "ForgeCrux-cross-org-reference",
            })
        try:
            with build_opener(NoRedirect).open(request, timeout=30) as response:
                body = response.read()
                return json.loads(body) if body else {}
        except HTTPError as error:
            raise RuntimeError(
                f"GitHub API {method} failed (HTTP {error.code}). "
                "Check Actions read/write access on ForgeCrux/pipeline-template; response withheld."
            ) from None
        except (URLError, TimeoutError):
            raise RuntimeError("GitHub API could not be reached; credentials and response withheld") from None


def dispatch(client, inputs, ref="main", *, pause=time.sleep):
    endpoint = f"repos/{EXECUTOR}/actions/workflows/{WORKFLOW}"
    result = client.request("POST", endpoint + "/dispatches", {"ref": ref, "inputs": inputs})
    if result.get("workflow_run_id"):
        return int(result["workflow_run_id"])
    # Older API responses may be empty. Correlate a unique request UUID, never
    # select the latest run (another caller may dispatch at the same time).
    marker = "[" + inputs["request_id"] + "]"
    for _ in range(30):
        runs = client.request("GET", endpoint + "/runs?event=workflow_dispatch&per_page=50")
        matches = [run for run in runs.get("workflow_runs", [])
                   if run.get("display_title", "").endswith(marker) and run.get("head_branch") == ref]
        if len(matches) == 1:
            return int(matches[0]["id"])
        if len(matches) > 1:
            raise RuntimeError("Duplicate request UUID found; refusing to select an unrelated run")
        pause(2)
    raise RuntimeError("Dispatch accepted but its run is not visible yet; inspect the executor Actions page")


def wait_for_run(client, run_id, *, timeout=2100, pause=time.sleep, clock=time.monotonic):
    deadline = clock() + timeout
    while clock() < deadline:
        run = client.request("GET", f"repos/{EXECUTOR}/actions/runs/{run_id}")
        if run.get("status") == "completed":
            conclusion = run.get("conclusion")
            print("ForgeCrux result: " + str(conclusion), flush=True)
            return 0 if conclusion == "success" else 1
        pause(5)
    raise RuntimeError("Timed out waiting for ForgeCrux; the remote run may still be executing")


def main(environment=None, client_factory=Client):
    env = os.environ if environment is None else environment
    token = env.get("FORGECRUX_DISPATCH_TOKEN", "")
    if not token:
        raise RuntimeError(
            "Configure FORGECRUX_DISPATCH_TOKEN with Actions read/write access limited to "
            "ForgeCrux/pipeline-template, or invoke this script from the ForgeSphere backend. "
            "The caller's GITHUB_TOKEN cannot access the private cross-organization executor."
        )
    repository = env.get("GITHUB_REPOSITORY", "")
    sha = env.get("GITHUB_SHA", "")
    branch = env.get("GITHUB_REF_NAME", "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise RuntimeError("GITHUB_REPOSITORY must be owner/name")
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise RuntimeError("GITHUB_SHA must identify the exact application commit")
    if not branch or "\n" in branch or "\r" in branch:
        raise RuntimeError("GITHUB_REF_NAME must be a branch name")
    inputs = dict(source_repository=repository, source_sha=sha, source_branch=branch,
                  mode=env.get("DISPATCH_MODE", "verify"), request_id=str(uuid.uuid4()),
                  flow_change_id=env.get("FLOW_CHANGE_ID", ""),
                  organization_id=env.get("ORGANIZATION_ID", ""))
    if env.get("SOURCE_TOKEN_ENCRYPTED"):
        inputs["source_token_encrypted"] = env["SOURCE_TOKEN_ENCRYPTED"]
    client = client_factory(token)
    run_id = dispatch(client, inputs)
    url = f"https://github.com/{EXECUTOR}/actions/runs/{run_id}"
    print("ForgeCrux run: " + url, flush=True)
    if env.get("GITHUB_OUTPUT"):
        with open(env["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"run_id={run_id}\nrun_url={url}\n")
    if env.get("GITHUB_STEP_SUMMARY"):
        with open(env["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
            summary.write(f"[View the ForgeCrux execution]({url})\n")
    return wait_for_run(client, run_id)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, ValueError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
