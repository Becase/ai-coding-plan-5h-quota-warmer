"""Start a local test container and verify the image before publishing it."""
import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import time
import uuid
import urllib.request


def docker(*arguments, check=True):
    return subprocess.run(["docker", *arguments], text=True, encoding="utf-8", errors="replace", capture_output=True, check=check, timeout=30)


def wait_healthy(name):
    deadline = time.monotonic() + 30
    while True:
        result = docker("exec", name, "wget", "-qO-", "http://127.0.0.1:1688/healthz", check=False)
        if result.returncode == 0:
            assert json.loads(result.stdout)["status"] == "ok"
            return
        if time.monotonic() >= deadline or docker("inspect", "--format", "{{.State.Running}}", name).stdout.strip() != "true":
            raise RuntimeError("Container did not become healthy")
        time.sleep(0.25)


def api(name, endpoint, payload=None, method="GET"):
    port = docker("port", name, "1688/tcp").stdout.strip().rsplit(":", 1)[1]
    body = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request("http://127.0.0.1:" + port + "/api/" + endpoint, data=body, method=method,
                                     headers={"Authorization": "Bearer image-smoke-management-key", "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=10) as response:
        return json.load(response)


def set_paused(name, paused):
    config = api(name, "config")
    config["accounts"][0]["paused"] = paused
    result = api(name, "config", config, method="PUT")
    assert not result.get("config_persist_error"), result
    assert bool(result["config"]["accounts"][0].get("paused")) == paused


def verify_process_user(name):
    # docker exec inherits the image's bootstrap user, not the application's UID.
    process = docker("exec", name, "cat", "/proc/1/status").stdout
    uid = next(line.split()[1:] for line in process.splitlines() if line.startswith("Uid:"))
    assert uid == ["10001"] * 4, uid


def verify(image, platform):
    name = "quota-warmer-smoke-" + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix="quota-warmer-image-") as directory:
        config_dir = Path(directory, "config")
        config_dir.mkdir()
        config = config_dir / "config.yaml"
        config.write_text('''timezone: Asia/Shanghai
state_file: data/state.json
schedules: []
accounts:
  - provider: image-smoke
    api_url: http://127.0.0.1:9/v1
    api_format: openai
    api_key: image-smoke-api-key
    model: image-smoke-model
    prompt: hello
''', encoding="utf-8")
        config.chmod(0o644)
        data = Path(directory, "data")
        data.mkdir()
        legacy_time = "2026-11-27T21:30:00Z"
        Path(data, "state.json").write_text(json.dumps({
            "schema_version": 1, "last_run": legacy_time, "last_results": [
                {"provider": "image-smoke", "model": "legacy-model", "success": True}
            ], "logs": []
        }), encoding="utf-8")
        data_mount = f"type=bind,source={data.resolve()},target=/app/data"
        config_mount = f"type=bind,source={config_dir.resolve()},target=/app/config"
        common = ["--platform", platform, "--publish", "127.0.0.1::1688", "--mount", config_mount,
                  "--mount", data_mount, "--env", "QUOTA_WARMER_MANAGEMENT_KEY=image-smoke-management-key"]
        try:
            # Reproduce a bind directory created by root, with existing private state.
            docker("run", "--rm", "--platform", platform, "--user", "0", "--entrypoint", "sh", "--mount", data_mount, "--mount", config_mount, image,
                   "-ec", "mkdir -p /app/data/nested; printf keep > /app/data/nested/keep; ln -s /etc/passwd /app/data/escape; "
                   "printf keep-config > /app/config/keep; ln -s /etc/passwd /app/config/escape; "
                   "chown -R 0:0 /app/data /app/config; "
                   "find /app/data /app/config -type d -exec chmod 700 {} +; find /app/data /app/config -type f -exec chmod 600 {} +")
            docker("run", "--detach", "--name", name, *common, image)
            wait_healthy(name)
            meta = json.loads(docker("exec", name, "wget", "-qO-", "http://127.0.0.1:1688/api/meta").stdout)
            assert meta["management_enabled"] and not meta["cpa_enabled"]
            status = api(name, "status")
            assert status["account_count"] == 1 and not status.get("state_error"), status
            assert "image-smoke-api-key" not in json.dumps(status)
            assert status["last_results"][0]["finished_at"] == legacy_time
            verify_process_user(name)
            assert docker("exec", name, "cat", "/app/data/nested/keep").stdout == "keep"
            assert docker("exec", name, "cat", "/app/config/keep").stdout == "keep-config"
            assert docker("exec", name, "stat", "-c", "%u", "/etc/passwd").stdout.strip() == "0", "Initialization followed a symlink"
            docker("exec", name, "test", "-s", "/app/data/state.json")
            set_paused(name, True)
            assert "paused: true" in docker("exec", name, "cat", "/app/config/config.yaml").stdout
            assert docker("exec", name, "stat", "-c", "%a", "/app/config/config.yaml").stdout.strip() == "600"
            result = api(name, "run", {}, method="POST")
            assert not result["status"].get("state_error"), result
            finished_at = result["results"][0]["finished_at"]
            docker("restart", name)
            wait_healthy(name)
            status = api(name, "status")
            assert not status.get("state_error") and status["last_results"][0]["finished_at"] == finished_at, status
            assert status["config"]["accounts"][0]["paused"], "Restart lost paused configuration"
            assert api(name, "config")["accounts"][0]["api_key"], "Configuration save lost API key"
            verify_process_user(name)
            set_paused(name, False)
            docker("stop", name)
            # Explicit non-root users bypass bootstrap and still receive CLI arguments.
            docker("run", "--detach", "--name", name + "-nonroot", "--user", "10001:10001", *common,
                   image, "-config", "/app/config/config.yaml")
            wait_healthy(name + "-nonroot")
            verify_process_user(name + "-nonroot")
            assert not api(name + "-nonroot", "status").get("state_error")
            assert not api(name + "-nonroot", "config")["accounts"][0].get("paused"), "Recreated container lost resumed configuration"
            set_paused(name + "-nonroot", True)
            set_paused(name + "-nonroot", False)
            docker("stop", name + "-nonroot")
            denied = docker("run", "--rm", "--platform", platform, "--mount", data_mount + ",readonly", image, check=False)
            assert denied.returncode != 0 and "Cannot initialize /app/data permissions" in denied.stderr, denied
            denied = docker("run", "--rm", "--platform", platform, "--mount", config_mount + ",readonly", image, check=False)
            assert denied.returncode != 0 and "Cannot initialize /app/config permissions" in denied.stderr, denied
            print(f"Image directory permissions, pause/resume persistence, non-root saves, symlink safety and read-only failure checks passed: {platform}")
        except Exception:
            logs = docker("logs", name, check=False)
            print(logs.stdout + logs.stderr)
            raise
        finally:
            docker("rm", "--force", name, check=False)
            docker("rm", "--force", name + "-nonroot", check=False)
            # The fixture is owned by UID 10001; let the host remove its temporary tree.
            docker("run", "--rm", "--platform", platform, "--user", "0", "--entrypoint", "sh", "--mount", data_mount, "--mount", config_mount, image,
                   "-ec", "find /app/data /app/config -type d -exec chmod a+rwx {} +; find /app/data /app/config -type f -exec chmod a+rw {} +", check=False)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--platform", default="linux/amd64")
    arguments = parser.parse_args()
    verify(arguments.image, arguments.platform)
