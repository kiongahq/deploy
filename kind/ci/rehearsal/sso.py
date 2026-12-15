"""Drive real Dex authorization code + PKCE via a loopback port-forward."""
import sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit

GATEWAY = "https://kionga.127.0.0.1.sslip.io"
DEX = "https://127.0.0.1:15556"
ISSUER = "https://dex.kionga-system.svc:5556"
EMAIL = "stage@example.test"


def verify_identity(profile):
    if not (profile.get("subject") and profile.get("email") == EMAIL and
            profile.get("mode") == "oidc" and profile.get("roles") == ["user"]):
        raise ValueError("unexpected OIDC identity or role")


def destination(base, location):
    target = urlsplit(urljoin(base, location))
    if target.scheme != "https" or "https://" + target.netloc not in (DEX, ISSUER, GATEWAY):
        raise ValueError("unexpected redirect origin")
    # Dex absolute URLs use its in-cluster hostname. Keep browser traffic on
    # the loopback tunnel; the gateway exchanges the code over the Service.
    return target.geturl().replace(ISSUER + "/", DEX + "/", 1)


def main(folder):
    import requests
    from bs4 import BeautifulSoup
    client = requests.Session()
    client.trust_env = False
    client.verify = str(folder / "ca.crt")

    def send(path, data=None):
        try:
            headers = {"Origin": DEX if path.startswith(DEX + "/") else GATEWAY} if data is not None else {}
            return client.request("POST" if data is not None else "GET", path, data=data, headers=headers,
                                  allow_redirects=False, timeout=20)
        except requests.RequestException as exc:
            raise RuntimeError(type(exc).__name__ + " during SSO") from None

    def expect(path, status, data=None):
        response = send(GATEWAY + path, data)
        if response.status_code != status:
            raise ValueError(f"{path}: expected {status}, got {response.status_code}")
        return response

    expect("/api/v1/me", 401)
    response = expect("/auth/sso/login?return_to=%2Fconsole", 302)
    submitted = False
    for _ in range(12):
        if response.is_redirect:
            target = destination(response.url, response.headers["Location"])
            if target.startswith(GATEWAY + "/auth/callback?") and submitted:
                if send(target).status_code != 302:
                    raise ValueError("gateway rejected the Dex callback")
                break
            if not target.startswith(DEX + "/"):
                raise ValueError("unexpected login redirect")
            response = send(target)
        elif response.status_code == 200 and not submitted:
            page = BeautifulSoup(response.content, "html.parser")
            form = page.find("form")
            if not form or not form.find("input", attrs={"name": "password"}):
                raise ValueError("Dex did not serve a password form")
            action = destination(response.url, form.get("action") or response.url)
            if not action.startswith(DEX + "/"):
                raise ValueError("wrong form origin")
            data = {field["name"]: field.get("value", "") for field in form.select("input[name]")}
            data.update(login=EMAIL, password=(folder / "dex-password").read_text().strip())
            response = send(action, data)
            submitted = True
        else:
            raise ValueError(f"unexpected Dex response: {response.status_code}")
    else:
        raise ValueError("too many login redirects")
    verify_identity(expect("/api/v1/me", 200).json())
    expect("/api/v1/admin/users", 403)
    expect("/auth/logout", 302, {})
    expect("/api/v1/me", 401)
    print("PASS Dex OIDC: identity, user role, admin denial, logout and anonymous denial")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
