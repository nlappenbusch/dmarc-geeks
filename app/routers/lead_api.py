"""Öffentliche Lead-API für externe Marketing-Sites (z. B. lappenbusch.ch).

Endpunkte (CORS nur für die Origins in LEAD_API_ORIGINS):
  GET  /api/public/m365-check?domain=…   Mail-Security + Microsoft-365-Erkennung
  GET  /api/public/lookalike?domain=…    registrierte Tippfehler-/Doppelgänger-Domains
  POST /api/public/lead                  Lead erfassen (Formular nach dem Check)

Lead-Qualität: Test-/Reserved-Domains werden verworfen, Freemail und
Grosskonzerne werden niedrig bewertet. Jeder Lead bekommt einen Score (0-100),
der im Betreff der Operator-Mail steht.
"""
from __future__ import annotations

import concurrent.futures as cf
import logging
import re
from typing import Optional

import dns.resolver
import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..database import get_db
from ..dns_utils import full_dns_check, score_check
from ..models import LeadSnapshot
from ..rate_limit import TokenBucket

log = logging.getLogger(__name__)
router = APIRouter()

# Checks sind teuer (viele DNS-Abfragen): 20 pro 10 min und IP
check_limiter = TokenBucket(capacity=20, refill_per_second=20 / 600)
# Lead-Formular: 5 pro 10 min und IP
lead_limiter = TokenBucket(capacity=5, refill_per_second=5 / 600)

LEAD_API_ORIGINS = [
    "https://lappenbusch.ch",
    "https://www.lappenbusch.ch",
    "https://lappenbusch.com",
    "https://www.lappenbusch.com",
    "https://nils-lappenbusch.de",
    "https://www.nils-lappenbusch.de",
    "http://localhost:4321",
]

# ---------------------------------------------------------------- Qualität

RESERVED_SUFFIXES = (".example", ".test", ".invalid", ".localhost", ".local")
RESERVED_EXACT = {"example.com", "example.org", "example.net", "example.ch",
                  "example.de", "test.com", "test.ch", "test.de", "domain.com",
                  "domain.ch", "localhost"}
FREEMAIL = {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com", "hotmail.ch",
            "live.com", "msn.com", "yahoo.com", "yahoo.de", "icloud.com", "me.com",
            "gmx.ch", "gmx.de", "gmx.net", "web.de", "bluewin.ch", "hispeed.ch",
            "sunrise.ch", "proton.me", "protonmail.com", "t-online.de", "freenet.de",
            "aol.com", "mail.ch", "yandex.com"}
# Konzerne kaufen nicht bei Einzelberatern über ein Webformular
ENTERPRISE = {"ubs.com", "credit-suisse.com", "nestle.com", "novartis.com", "roche.com",
              "swisscom.com", "swisscom.ch", "google.com", "microsoft.com", "apple.com",
              "amazon.com", "admin.ch", "post.ch", "sbb.ch", "zurich.com", "abb.com",
              "siemens.com", "sap.com", "deutsche-bank.de", "allianz.de", "migros.ch",
              "coop.ch", "raiffeisen.ch", "zkb.ch", "swissre.com", "axa.ch"}
DOMAIN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9-]{1,63}\.)+[a-z]{2,24}$")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@([a-z0-9-]+\.)+[a-z]{2,24}$", re.I)


def normalize_domain(raw: Optional[str]) -> str:
    d = (raw or "").strip().lower()
    d = re.sub(r"^https?://", "", d)
    d = d.split("/", 1)[0].split("@")[-1].rstrip(".")
    if d.startswith("www."):
        d = d[4:]
    return d


def is_junk_domain(d: str) -> bool:
    if not d or not DOMAIN_RE.match(d):
        return True
    if d in RESERVED_EXACT or d.endswith(RESERVED_SUFFIXES):
        return True
    return d.split(".")[0] in {"example", "test", "beispiel", "muster", "asdf", "foo"}


def lead_quality(email: str, domain: str, company: str, message: str) -> tuple[int, list[str]]:
    """0-100: wie wahrscheinlich wird daraus ein zahlender KMU-Kunde?"""
    notes: list[str] = []
    score = 50
    mail_dom = email.split("@")[-1].lower()
    if mail_dom in FREEMAIL:
        score -= 20; notes.append("Freemail-Adresse")
    elif mail_dom == domain or mail_dom.endswith("." + domain) or domain.endswith("." + mail_dom):
        score += 25; notes.append("Firmen-Mail passt zur geprüften Domain")
    else:
        score += 5; notes.append("Firmen-Mail, andere Domain als geprüft")
    if domain in ENTERPRISE or mail_dom in ENTERPRISE:
        score -= 30; notes.append("Grosskonzern")
    if domain.endswith(".ch") or domain.endswith(".li"):
        score += 10; notes.append("Schweiz/FL")
    elif domain.endswith(".de") or domain.endswith(".at"):
        score += 5; notes.append("DE/AT")
    if company:
        score += 5
    if len(message or "") > 40:
        score += 10; notes.append("hat Nachricht geschrieben")
    return max(0, min(100, score)), notes


def _ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for", "")
    return xff.split(",")[0].strip() if xff else (request.client.host if request.client else "-")


def _too_many() -> JSONResponse:
    return JSONResponse({"error": "rate_limited",
                         "message": "Zu viele Abfragen. Bitte in ein paar Minuten nochmals."},
                        status_code=429)


# ---------------------------------------------------------------- M365-Check

def _cname(name: str) -> Optional[str]:
    try:
        ans = dns.resolver.resolve(name, "CNAME", lifetime=3)
        return str(ans[0].target).rstrip(".").lower()
    except Exception:  # noqa: BLE001
        return None


def microsoft_tenant(domain: str) -> dict:
    """Öffentlich sichtbare Microsoft-365-Merkmale einer Domain."""
    out: dict = {"uses_m365": False, "namespace": None, "federation": None,
                 "tenant_id": None, "autodiscover": None, "entra_join": None}
    try:
        with httpx.Client(timeout=5) as c:
            r = c.get("https://login.microsoftonline.com/getuserrealm.srf",
                      params={"login": f"info@{domain}", "json": "1"})
            if r.status_code == 200:
                j = r.json()
                ns = j.get("NameSpaceType")
                if ns in ("Managed", "Federated"):
                    out["uses_m365"] = True
                    out["namespace"] = ns
                    if ns == "Federated":
                        out["federation"] = j.get("AuthURL", "").split("/")[2] if j.get("AuthURL") else "ja"
            r = c.get(f"https://login.microsoftonline.com/{domain}/v2.0/.well-known/openid-configuration")
            if r.status_code == 200:
                m = re.search(r"/([0-9a-f-]{36})/", r.json().get("token_endpoint", ""))
                if m:
                    out["tenant_id"] = m.group(1)
                    out["uses_m365"] = True
    except Exception:  # noqa: BLE001
        log.info("tenant lookup failed for %s", domain, exc_info=True)
    out["autodiscover"] = _cname(f"autodiscover.{domain}")
    out["entra_join"] = _cname(f"enterpriseregistration.{domain}")
    return out


def m365_findings(dns_res: dict, sc: dict, ms: dict) -> list[dict]:
    """Konkrete Befunde in Klartext, schlimmste zuerst."""
    f: list[dict] = []
    mx_hosts = " ".join(str(h).lower() for h in (dns_res.get("mx") or {}).get("hosts", []) or [])
    mx_raw = str(dns_res.get("mx") or {}).lower()
    via_eop = "mail.protection.outlook.com" in mx_raw
    checks = sc.get("checks", {})
    if checks.get("dmarc", {}).get("status") == "fail":
        f.append({"level": "fail", "title": "Kein DMARC: Ihre Domain kann gefälscht werden",
                  "text": "Betrüger können Mails mit Ihrem Absender verschicken, etwa gefälschte Zahlungs- oder Lohnänderungs-Aufträge."})
    elif (dns_res.get("dmarc") or {}).get("policy", "").lower() == "none":
        f.append({"level": "warn", "title": "DMARC nur im Beobachtungsmodus (p=none)",
                  "text": "Gefälschte Mails werden noch zugestellt. Ziel ist p=reject, nach einigen Wochen Auswertung."})
    if checks.get("spf", {}).get("status") in ("fail", "warn"):
        f.append({"level": checks["spf"]["status"], "title": "SPF fehlt oder ist fehlerhaft",
                  "text": re.sub("<[^>]+>|&amp;", "", checks["spf"].get("label", ""))})
    if checks.get("dkim", {}).get("status") == "fail":
        f.append({"level": "warn" if ms.get("uses_m365") else "fail",
                  "title": "Keine DKIM-Signatur gefunden",
                  "text": "In Microsoft 365 ist DKIM oft nicht aktiviert. Ohne DKIM landen Ihre Mails eher im Spam."})
    if ms.get("uses_m365") and not via_eop and mx_hosts:
        f.append({"level": "info", "title": "Mail läuft nicht direkt über Microsoft 365",
                  "text": "Ein Gateway oder Filter ist vorgeschaltet. Das ist häufig gewollt, muss aber sauber mit SPF, DKIM und Connectoren abgestimmt sein."})
    if ms.get("namespace") == "Federated":
        f.append({"level": "info", "title": "Anmeldung über eigene Föderation (z. B. ADFS)",
                  "text": "Eine eigene Anmelde-Infrastruktur ist zusätzlicher Betriebsaufwand und Angriffsfläche. Oft lässt sie sich ablösen."})
    if ms.get("uses_m365") and not ms.get("autodiscover"):
        f.append({"level": "info", "title": "Kein Autodiscover-Eintrag",
                  "text": "Outlook findet das Postfach eventuell nicht automatisch."})
    if not (dns_res.get("mta_sts") or {}).get("present"):
        f.append({"level": "info", "title": "Kein MTA-STS",
                  "text": "Transportverschlüsselung zu Ihrer Domain ist nicht erzwungen."})
    order = {"fail": 0, "warn": 1, "info": 2}
    return sorted(f, key=lambda x: order.get(x["level"], 3))


@router.get("/api/public/m365-check")
def m365_check(request: Request, domain: str = ""):
    dom = normalize_domain(domain)
    if is_junk_domain(dom):
        return JSONResponse({"error": "invalid_domain",
                             "message": "Bitte eine echte Firmen-Domain eingeben, z. B. firma.ch"},
                            status_code=400)
    if not check_limiter.take(f"chk:{_ip(request)}"):
        return _too_many()
    res = full_dns_check(dom)
    sc = score_check(res)
    ms = microsoft_tenant(dom)
    return {
        "domain": dom,
        "grade": sc.get("grade"), "grade_label": sc.get("grade_label"),
        "score": sc.get("total"),
        "microsoft": {k: ms[k] for k in ("uses_m365", "namespace", "federation", "autodiscover", "entra_join")},
        "findings": m365_findings(res, sc, ms),
        "checks": {k: {"status": v["status"], "label": re.sub("<[^>]+>|&amp;", "&", v["label"])}
                   for k, v in sc.get("checks", {}).items()},
    }


# ---------------------------------------------------------------- Lookalike

KEYB = {"a": "qsz", "b": "vn", "c": "xv", "d": "sf", "e": "wr", "f": "dg", "g": "fh",
        "h": "gj", "i": "uo", "j": "hk", "k": "jl", "l": "k", "m": "n", "n": "bm",
        "o": "ip", "p": "o", "q": "wa", "r": "et", "s": "ad", "t": "rz", "u": "zi",
        "v": "cb", "w": "qe", "x": "yc", "y": "x", "z": "tu"}
HOMO = {"o": ["0"], "l": ["1", "i"], "i": ["l", "1"], "m": ["rn"], "e": ["3"], "a": ["4"],
        "s": ["5"], "g": ["q"], "w": ["vv"]}
ALT_TLDS = ["ch", "com", "de", "net", "info", "co", "eu", "li", "at", "org", "biz", "online", "swiss"]


def variants(domain: str) -> list[tuple[str, str]]:
    name, _, tld = domain.rpartition(".")
    if "." in name:  # nur die registrierbare Ebene variieren
        name = name.rsplit(".", 1)[-1]
    out: dict[str, str] = {}

    def add(n: str, t: str, kind: str):
        n = n.strip("-")
        if n:
            cand = f"{n}.{t}"
            if cand != domain and DOMAIN_RE.match(cand):
                out.setdefault(cand, kind)

    for t in ALT_TLDS:
        if t != tld:
            add(name, t, "andere Endung")
    for i in range(len(name)):
        add(name[:i] + name[i + 1:], tld, "Buchstabe fehlt")
        add(name[:i] + name[i] + name[i:], tld, "Buchstabe doppelt")
        if i < len(name) - 1:
            add(name[:i] + name[i + 1] + name[i] + name[i + 2:], tld, "Buchstaben vertauscht")
        for r in KEYB.get(name[i], ""):
            add(name[:i] + r + name[i + 1:], tld, "Tippfehler")
        for h in HOMO.get(name[i], []):
            add(name[:i] + h + name[i + 1:], tld, "verwechselbares Zeichen")
    if "-" in name:
        add(name.replace("-", ""), tld, "ohne Bindestrich")
    elif len(name) > 5:
        for i in range(3, len(name) - 2):
            add(name[:i] + "-" + name[i:], tld, "mit Bindestrich")
    for extra in ("-ag", "-gmbh", "-mail", "-login", "-support", "-rechnung"):
        add(name + extra, tld, "Zusatz")
    return list(out.items())[:220]


def _resolve(d: str) -> Optional[dict]:
    r = dns.resolver.Resolver()
    r.lifetime = 2.5
    r.timeout = 2.5
    try:
        r.resolve(d, "NS")
    except Exception:  # noqa: BLE001
        return None  # nicht registriert (oder kein DNS)
    info = {"domain": d, "mx": False, "web": False}
    try:
        r.resolve(d, "MX"); info["mx"] = True
    except Exception:  # noqa: BLE001
        pass
    try:
        r.resolve(d, "A"); info["web"] = True
    except Exception:  # noqa: BLE001
        pass
    return info


@router.get("/api/public/lookalike")
def lookalike(request: Request, domain: str = ""):
    dom = normalize_domain(domain)
    if is_junk_domain(dom):
        return JSONResponse({"error": "invalid_domain",
                             "message": "Bitte eine echte Firmen-Domain eingeben, z. B. firma.ch"},
                            status_code=400)
    if not check_limiter.take(f"chk:{_ip(request)}", cost=3):
        return _too_many()
    cands = variants(dom)
    kinds = dict(cands)
    hits: list[dict] = []
    with cf.ThreadPoolExecutor(max_workers=32) as ex:
        for res in ex.map(_resolve, [c for c, _ in cands]):
            if res:
                res["kind"] = kinds[res["domain"]]
                res["risk"] = "hoch" if res["mx"] else ("mittel" if res["web"] else "gering")
                hits.append(res)
    order = {"hoch": 0, "mittel": 1, "gering": 2}
    hits.sort(key=lambda h: (order[h["risk"]], h["domain"]))
    return {"domain": dom, "checked": len(cands), "registered": hits,
            "mail_capable": sum(1 for h in hits if h["mx"])}


# ---------------------------------------------------------------- Lead

class LeadIn(BaseModel):
    email: str = Field(max_length=320)
    name: str = Field(default="", max_length=120)
    company: str = Field(default="", max_length=200)
    phone: str = Field(default="", max_length=60)
    domain: str = Field(default="", max_length=253)
    tool: str = Field(default="kontakt", max_length=40)
    message: str = Field(default="", max_length=3000)
    summary: str = Field(default="", max_length=2000)
    page: str = Field(default="", max_length=300)
    consent: bool = False
    website: str = Field(default="", max_length=200)  # Honeypot, muss leer bleiben


@router.post("/api/public/lead")
def lead(request: Request, body: LeadIn, db: Session = Depends(get_db)):
    ip = _ip(request)
    if body.website:  # Bot: still "ok" antworten
        return {"ok": True}
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        return JSONResponse({"error": "invalid_email", "message": "Bitte eine gültige E-Mail-Adresse angeben."}, status_code=400)
    if not body.consent:
        return JSONResponse({"error": "consent", "message": "Bitte die Einwilligung bestätigen."}, status_code=400)
    if not lead_limiter.take(f"lead:{ip}"):
        return _too_many()
    domain = normalize_domain(body.domain) or email.split("@")[-1]
    if is_junk_domain(domain) or is_junk_domain(email.split("@")[-1]):
        return {"ok": True}  # Test-Eingaben nicht als Lead zählen
    score, notes = lead_quality(email, domain, body.company, body.message)
    tool = re.sub(r"[^a-z0-9-]", "", body.tool.lower())[:40] or "kontakt"

    try:
        row = db.execute(select(LeadSnapshot).where(
            LeadSnapshot.email == email, LeadSnapshot.domain == domain)).scalars().first()
        if row is None:
            row = LeadSnapshot(email=email, domain=domain, company=body.company or None,
                               first_name=(body.name or None), source=f"lappenbusch:{tool}",
                               score=score, requester_ip=ip,
                               notes=(body.summary + "\n\n" + body.message).strip()[:4000] or None)
            db.add(row)
        else:
            row.source = f"lappenbusch:{tool}"
            row.notes = ((row.notes or "") + "\n---\n" + body.summary + "\n" + body.message).strip()[:8000]
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        log.warning("lead store failed", exc_info=True)

    try:
        from .. import mail as mail_mod
        from ..config import get_settings
        from .marketing import _operator_recipients
        heat = "🔥" if score >= 75 else ("👍" if score >= 50 else "🧊")
        text = (
            f"Neuer Lead über lappenbusch.ch ({tool})\n\n"
            f"Qualität:  {score}/100 {heat}  ({', '.join(notes)})\n"
            f"Name:      {body.name or '-'}\n"
            f"Firma:     {body.company or '-'}\n"
            f"E-Mail:    {email}\n"
            f"Telefon:   {body.phone or '-'}\n"
            f"Domain:    {domain}\n"
            f"Seite:     {body.page or '-'}\n"
            f"IP:        {ip}\n\n"
            f"Nachricht:\n{body.message or '-'}\n\n"
            f"Check-Ergebnis:\n{body.summary or '-'}\n\n"
            f"Antworten geht direkt an den Interessenten.\n"
        )
        mail_mod.send_mail(to=_operator_recipients(get_settings()),
                           subject=f"[Lead {score} {heat}] {body.company or domain} – {tool}",
                           text=text, reply_to=email)
    except Exception:  # noqa: BLE001
        log.warning("lead notify failed", exc_info=True)
    return {"ok": True}
