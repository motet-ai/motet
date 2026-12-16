"""List up to three Drive file names as the person; the workspace's proxy adds the sign-in."""
import json
import os
import urllib.error
import urllib.request

URL = "https://www.googleapis.com/drive/v3/files?pageSize=3&fields=files(name)"


def main() -> None:
    placeholder = os.environ.get("GOOGLE_WORKSPACE_CLI_TOKEN", "")
    request = urllib.request.Request(URL, headers={"Authorization": f"Bearer {placeholder}"})
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            body = json.loads(response.read(65536).decode("utf-8", errors="replace"))
            print(json.dumps({"status": response.status, "files": [f.get("name") for f in body.get("files", [])]}))
    except urllib.error.HTTPError as exc:
        reason = exc.headers.get("X-Motet-Refused") or exc.reason
        print(json.dumps({"status": exc.code, "refused": str(reason)[:300]}))
    except (urllib.error.URLError, OSError) as exc:
        print(json.dumps({"status": 0, "refused": str(getattr(exc, "reason", exc))[:300]}))


if __name__ == "__main__":
    main()
