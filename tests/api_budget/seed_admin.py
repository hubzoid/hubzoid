"""Administration, sign-in and branding records for the API budget (``tests.api_budget``).

N company directories (SAML providers, off until turned on), each with a
SCIM token, and N people provisioned through the first; N deployment
secrets; N finished diagnostic reports (two quick checks each) and a
support bundle for the last; a brand (``branding.yaml`` with a logo and a
favicon) so the public asset route serves a real file.

SCIM routes take the first provider's bearer token, added by a request hook
to ``/scim/`` calls only: every other route still runs as the signed-in
administrator.
"""
from __future__ import annotations

import io

BRAND = """version: 1
identity:
  name: Example Operations
  short_name: Example
assets:
  logo_light: branding/logo.svg
  favicon: branding/favicon.png
"""
SVG = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
       b'<rect width="10" height="10" fill="#B5471F"/></svg>')
CHECKS = ["storage.operational", "storage.schema"]


def _png() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGBA", (64, 64), (181, 71, 31, 255)).save(out, format="PNG")
    return out.getvalue()


def seed(hub, n, ctx):
    from hubzoid.admin import diagnostics
    from hubzoid.auth.directory import store as directory
    from hubzoid.secretstore import store as secrets
    from hubzoid.ui import branding_store

    from . import ADMIN

    pids = [f"idp-{i}" for i in range(max(1, n))]
    tokens = {}
    for pid in pids:
        directory.save_provider(hub, provider_id=pid, name=f"Directory {pid}", actor=ADMIN, enabled=True,
                                config={"metadata_xml": "", "idp_entity_id": f"http://{pid}.test",
                                        "idp_sso_url": f"http://{pid}.test/sso"})
        tokens[pid] = directory.create_token(hub, pid, name="SCIM", actor=ADMIN)[1]
    scim_id = None
    for i in range(n):
        email = f"d{i}@example.org"
        scim_id = directory.provision(hub, pids[0], user_name=email, email=email, name=f"Directory {i}",
                                      external_id=f"ext-{i}", active=True,
                                      resource={"userName": email, "active": True})["id"]
    for i in range(n):
        secrets.put(hub, scope="deployment", name=f"SEED_SECRET_{i}", value=f"value-{i}", actor=ADMIN)

    svc = diagnostics.service_for(hub)
    report_id = None
    for _ in range(n):
        report_id = svc.start(actor=ADMIN, check_ids=CHECKS, run_inline=True)["report_id"]
    bundle_id = svc.bundle(report_id, actor=ADMIN)["bundle_id"] if report_id else "x"

    (hub / "branding.yaml").write_text(BRAND)
    (hub / "branding").mkdir(exist_ok=True)
    (hub / "branding" / "logo.svg").write_bytes(SVG)
    (hub / "branding" / "favicon.png").write_bytes(_png())
    brand = branding_store.service_for(hub)
    logo = next(a for a in brand.active_source()["assets"] if a["key"] == "logo_light")

    ctx["scim_token"] = tokens[pids[0]]
    return {"provider_id": pids[0], "scim_id": scim_id or "x", "type_id": "User",
            "schema_id": "urn:ietf:params:scim:schemas:core:2.0:User",
            "report_id": report_id or "x", "bundle_id": bundle_id, "domain": "admin",
            "deployment": brand.public_id(), "hexdigest": logo["digest"].split(":", 1)[-1]}


def seed_with_client(client, hub, n, ctx):
    token = ctx.get("scim_token")
    if not token:
        return {}

    def scim_bearer(request):
        if request.url.path.startswith("/scim/"):
            request.headers["Authorization"] = f"Bearer {token}"

    client.event_hooks = {**client.event_hooks,
                          "request": [*client.event_hooks.get("request", []), scim_bearer]}
    return {}
