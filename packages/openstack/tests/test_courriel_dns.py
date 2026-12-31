"""SPF, DKIM et DMARC relus dans un vrai échange DNS, servi ici en local."""

import socketserver
import threading

import dns.flags
import dns.message
import dns.rcode
import dns.rrset
import pytest
from synelia_openstack import courriel_dns


@pytest.fixture
def zone(monkeypatch):
    """`zone[nom] = [textes]` ; une valeur `None` fait échouer le serveur pour ce nom."""
    noms: dict[str, list[str] | None] = {}

    class Serveur(socketserver.BaseRequestHandler):
        def handle(self):
            donnees, prise = self.request
            question = dns.message.from_wire(donnees)
            nom = question.question[0].name
            rep = dns.message.make_response(question)
            rep.flags |= dns.flags.RA
            textes = noms.get(nom.to_text(omit_final_dot=True), [])
            if textes is None:
                rep.set_rcode(dns.rcode.SERVFAIL)
            elif not textes:
                rep.set_rcode(dns.rcode.NXDOMAIN)
            else:
                rep.answer.append(
                    dns.rrset.from_text(nom, 60, "IN", "TXT", *(f'"{t}"' for t in textes))
                )
            prise.sendto(rep.to_wire(), self.client_address)

    with socketserver.ThreadingUDPServer(("127.0.0.1", 0), Serveur) as s:
        threading.Thread(target=s.serve_forever, daemon=True).start()
        monkeypatch.setenv(courriel_dns.ENV_RESOLVEUR, f"127.0.0.1:{s.server_address[1]}")
        yield noms
        s.shutdown()


@pytest.mark.parametrize(
    ("textes", "attendu"),
    [
        ([], "absent"),
        (["google-site-verification=abc"], "absent"),
        (["v=spf1 mx include:spf.synelia.cloud -all"], "valide"),
        (["v=spf1 include:tiers.ci ~all"], "valide"),  # par un enregistrement inclus
        (["v=spf1 redirect=tiers.ci"], "valide"),
        (["v=spf1 include:boucle.ci -all"], "invalide"),
        (["v=spf1 include:spf.synelia.cloud -all", "v=spf1 mx -all"], "invalide"),
    ],
)
def test_spf(zone, textes, attendu):
    zone["a.ci"] = textes
    zone["tiers.ci"] = ["v=spf1 include:spf.synelia.cloud ~all"]
    zone["boucle.ci"] = ["v=spf1 include:a.ci include:boucle.ci -all"]
    assert courriel_dns.verifier("a.ci")["spf"] == attendu


def test_dkim_et_dmarc(zone):
    assert courriel_dns.verifier("a.ci") == {"spf": "absent", "dkim": "absent", "dmarc": ""}
    zone["synelia._domainkey.a.ci"] = ["v=DKIM1; k=rsa; p=MIIBIjANBg"]
    zone["_dmarc.a.ci"] = ["v=DMARC1; p=Quarantine; rua=mailto:d@a.ci"]
    assert courriel_dns.verifier("a.ci") | {"spf": ""} == {
        "spf": "",
        "dkim": "valide",
        "dmarc": "p=quarantine",
    }
    assert courriel_dns.verifier("envoi.a.ci")["dmarc"] == "p=quarantine"  # hérité du domaine
    zone["synelia._domainkey.a.ci"] = ["v=DKIM1; p="]  # clé révoquée
    assert courriel_dns.verifier("a.ci")["dkim"] == "absent"


def test_panne_du_dns_n_est_pas_une_absence(zone):
    zone["a.ci"] = None
    with pytest.raises(courriel_dns.DNSException):
        courriel_dns.verifier("a.ci")
