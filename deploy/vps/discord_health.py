"""Host-side service health alerts for the live Standin VPS."""
import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

RUNTIME = Path("/opt/standin/runtime")
STATE = Path("/var/lib/standin-health/status.json")
HEALTH = "https://api.standinpose.com/healthz"
THRESHOLD = 3
LABELS = {
    "SERVICE": "공개 API",
    "INFERENCE": "추론 서버",
    "CONVERTER": "파일 변환 서버",
    "POSTGRES": "데이터베이스",
    "DOCKER": "컨테이너 상태 조회",
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(url, payload=None):
    headers = {"User-Agent": "StandinHealth/1.0", "Cache-Control": "no-cache"}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload, ensure_ascii=False).encode()
    request = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.build_opener(NoRedirect).open(request, timeout=7) as response:
        if not 200 <= response.status < 300:
            raise RuntimeError("Unsuccessful status")
        return json.loads(response.read(65536)) if payload is None else None


def settings():
    lines = (RUNTIME / "bff.secrets.env").read_text().splitlines()
    url = next(line.split("=", 1)[1] for line in lines if line.startswith("DISCORD_WEBHOOK_ALERT="))
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.netloc not in ("discord.com", "discordapp.com")
            or not re.fullmatch(r"/api/(?:v[0-9]+/)?webhooks/[0-9]+/[A-Za-z0-9._-]+", parts.path)
            or parts.query or parts.fragment):
        raise ValueError("Unexpected webhook configuration")
    config = json.loads((RUNTIME / "compose.json").read_text())
    mention = config["services"]["bff"]["environment"].get("DISCORD_ALERT_MENTION")
    return url, mention == "@here"


def check_services():
    # Unknown inference status when the API is unreachable is not a recovery.
    result = {"SERVICE": False, "INFERENCE": None}
    try:
        status = fetch(HEALTH)
        if isinstance(status, dict) and status.get("ok") is True and type(status.get("inference")) is bool:
            result.update(SERVICE=True, INFERENCE=status["inference"])
    except (OSError, ValueError, RuntimeError, EOFError, http.client.HTTPException):
        pass
    # Read only the health field. Never log container environments or application data.
    result.update(DOCKER=None, CONVERTER=None, POSTGRES=None)
    names = {"POSTGRES": "standin-vps-postgres-1", "CONVERTER": "standin-vps-converter-1"}
    try:
        process = subprocess.run(
            ["/usr/bin/docker", "inspect", "--type", "container", "--format",
             "{{.Name}} {{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}",
             *names.values()], capture_output=True, text=True, timeout=5)
        lines = [line.split() for line in process.stdout.splitlines()]
        observed = {row[0].lstrip("/"): row[1:] for row in lines if row}
        if process.returncode and not observed:
            result["DOCKER"] = False
        else:
            result["DOCKER"] = True
            for key, name in names.items():
                result[key] = observed.get(name) == ["true", "healthy"]
    except (OSError, subprocess.TimeoutExpired):
        result["DOCKER"] = False
    return result


def evaluate(previous, checks, now):
    updated = {}
    events = []
    for key, ok in checks.items():
        old = previous.get(key, {})
        down = old.get("down", False)
        if ok is None:
            updated[key] = old if down else {}
            continue
        if ok:
            updated[key] = {}
            if down:
                events.append((key, True, max(0, now - old["since"])))
            continue
        fails = min(THRESHOLD, old.get("fails", 0) + 1)
        since = old.get("since", now)
        updated[key] = {"fails": fails, "since": since, "down": down or fails >= THRESHOLD}
        if fails >= THRESHOLD and not down:
            events.append((key, False, 0))
    return updated, events


def discord_payload(events, mention):
    # Only page on a new outage, including when several checks fail together.
    page = mention and any(not recovered for _, recovered, _ in events)
    message = {"embeds": [], "allowed_mentions": {"parse": ["everyone"] if page else []}}
    if page:
        message["content"] = "@here"
    for key, recovered, duration in events:
        code = key + ("_RECOVERED" if recovered else "_DOWN")
        if key == "SERVICE" and not recovered:
            code = "SERVICE_UNREACHABLE"
        description = (f"{LABELS[key]} 정상 응답을 확인했습니다. 장애 감지 후 약 {duration}초 경과."
                       if recovered else f"{LABELS[key]} 상태 확인이 {THRESHOLD}회 연속 실패했습니다.")
        message["embeds"].append({
            "title": ("🟢 복구 · " if recovered else "🔴 P1 · ") + code,
            "description": description,
            "color": 0x2F9E44 if recovered else 0xE03131,
            "footer": {"text": "Standin · Contabo · api.standinpose.com"},
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
    return message


def run_once(path, url, mention, checks):
    previous = json.loads(path.read_text())["services"] if path.exists() else {}
    now = int(time.time())
    updated, events = evaluate(previous, checks, now)
    if events:
        # Commit a transition only after Discord acknowledges the webhook.
        fetch(url, discord_payload(events, mention))
    status = {"checked_at": now, "checks": checks, "services": updated}
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(status))
    temp.replace(path)
    if events:
        print("Delivered:", [(key, "recovered" if ok else "down") for key, ok, _ in events])


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read-only probe with no notifications or state changes")
    args = parser.parse_args()
    url, mention = settings()
    checks = check_services()
    if args.check:
        hook = fetch(url)
        valid = bool(hook.get("channel_id")) and hook.get("id") == urlsplit(url).path.split("/")[-2]
        print(json.dumps({"webhook_valid": valid, "mention_on_down": mention, "checks": checks}))
        return 0 if valid and all(checks.values()) else 1
    run_once(STATE, url, mention, checks)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        # urllib exception messages may include the secret URL.
        print("Health monitor failed:", type(error).__name__, getattr(error, "code", ""), file=sys.stderr)
        sys.exit(1)
