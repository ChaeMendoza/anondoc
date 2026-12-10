"""Minimal container healthcheck entrypoint (compatible with Docker and Podman Compose)."""
import os
import sys
import urllib.request


def main() -> int:
    port = (os.getenv("ANONDOC_PORT") or "8000").strip()
    url = f"http://127.0.0.1:{port}/api/v1/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:  # nosec B310
            return 0 if getattr(resp, "status", 0) == 200 else 1
    except Exception:  # noqa: BLE001
        return 1


if __name__ == "__main__":
    sys.exit(main())
