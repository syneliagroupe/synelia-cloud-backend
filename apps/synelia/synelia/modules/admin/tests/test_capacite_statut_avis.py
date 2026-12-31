"""Capacité par socle, page de statut et avis aux organisations : ce qui s'affiche est vrai."""

from datetime import timedelta

import pytest
from synelia import cibles
from synelia.deps.contexte import Contexte
from synelia.modules.admin import service
from synelia_contract import modeles as m
from synelia_db.modeles import Membership, Organisation, Ressource, Utilisateur
from synelia_db.session import fabrique
from synelia_kernel import courriel, erreurs
from synelia_kernel.config import reglages
from synelia_kernel.dates import maintenant
from synelia_kernel.ids import nouvel_id


def _ctx(s) -> Contexte:
    return Contexte(request=None, session=s, reglages=reglages(), correlation_id="t")


async def _proxmox(client, *, capacite=True, connexion=True) -> str:
    """Un socle Proxmox de 100 vCPU à Grand-Bassam, à côté du `backend-abj` amorcé."""
    b0 = (await client.get("/v1/admin/backends")).json()["donnees"][0]
    quota = {"vcpu": 100, "ramGo": 1000, "stockageTo": 100} if capacite else {}
    async with fabrique()() as s:
        ctx = _ctx(s)
        await cibles.depot_backend.creer(
            ctx,
            m.Backend.model_validate(
                {
                    **b0,
                    "id": "b-pve",
                    "code": "pve",
                    "type": "proxmox",
                    "site": "GBM",
                    "capacite": {"vcpu": 0, "ramGo": 0, "stockageTo": 0, **quota},
                }
            ),
        )
        if connexion:
            await cibles.depot_backend.definir_secrets(
                ctx,
                "b-pve",
                {"url": "https://pve", "jeton_id": "j", "jeton_secret": "s", "noeud": "pve1"},
            )
        await s.commit()
    return "b-pve"


async def test_occupation_et_projection_par_socle(client):
    await _proxmox(client)
    avant = {b["id"]: b for b in (await client.get("/v1/admin/capacite")).json()["backends"]}
    async with fabrique()() as s:
        ctx = _ctx(s)
        await cibles.depot_placement.creer(
            ctx, m.Placement(id="pl", espaceId="esp-pve", backendId="b-pve", percent=100)
        )
        vieux = maintenant() - timedelta(days=60)
        # 20 vCPU depuis deux mois, 10 de plus ce mois-ci ; 5 supprimés ce mois-ci.
        for vcpu, cree, supprime in (
            (20, vieux, None),
            (10, maintenant(), None),
            (5, vieux, maintenant()),
        ):
            s.add(
                Ressource(
                    id=nouvel_id(),
                    org_id=client.org_id,
                    type="vm",
                    parent_id="esp-pve",
                    nom="x",
                    donnees={"vcpu": vcpu, "ramGo": 10, "diskGo": 0},
                    cree_le=cree,
                    supprime_le=supprime,
                )
            )
        await s.commit()

    r = (await client.get("/v1/admin/capacite")).json()
    apres = {b["id"]: b for b in r["backends"]}
    assert apres["b-pve"]["usage"]["vcpuPct"] == 30
    # +5 vCPU nets sur 30 jours (25 → 30), prolongés.
    assert apres["b-pve"]["saturation"] == {"j30": 35, "j60": 40, "j90": 45}
    assert apres["backend-abj"]["usage"] == avant["backend-abj"]["usage"]
    assert {p["backendId"] for p in r["projection"]} == {"b-pve", "backend-abj"}
    site = {x["site"]: x["utilise"]["vcpu"] for x in r["capaciteParSite"]}
    assert site["GBM"] == 30
    public = {x["site"]: x for x in (await client.get("/v1/public/capacite")).json()}
    assert public["GBM"]["chargePct"] == 30


async def test_capacite_proxmox_relevee_au_test_sans_ecraser_la_saisie(client, monkeypatch):
    from synelia_fournisseurs.proxmox import SocleProxmox

    def api(self, methode, chemin, **params):
        if chemin == "/version":
            return {"version": "9.3"}
        if chemin.startswith("/cluster/sdn/zones/"):
            return {"type": "simple"}
        assert chemin == "/cluster/resources"
        if params["type"] == "storage":
            return [
                {"storage": "local-lvm", "node": n, "maxdisk": 2 * 2**40} for n in ("pve1", "pve2")
            ]
        return [{"node": n, "maxcpu": 64, "maxmem": 256 * 2**30} for n in ("pve1", "pve2")]

    monkeypatch.setattr(SocleProxmox, "_api", api)
    bid = await _proxmox(client, capacite=False)
    # Capacité inconnue : pas de projection inventée.
    b = (await client.get(f"/v1/admin/backends/{bid}")).json()
    assert "saturation" not in b
    assert (await client.post(f"/v1/admin/backends/{bid}/test")).json()["ok"] is True
    b = (await client.get(f"/v1/admin/backends/{bid}")).json()
    assert b["hosts"] == 1 and b["capacite"]["vcpu"] == 64 and b["capacite"]["ramGo"] == 256

    saisie = {"capacite": {"vcpu": 128, "ramGo": 512, "stockageTo": 4}}
    await client.patch(f"/v1/admin/backends/{bid}", json=saisie)
    await client.post(f"/v1/admin/backends/{bid}/test")
    b = (await client.get(f"/v1/admin/backends/{bid}")).json()
    assert b["capacite"]["vcpu"] == 128


async def _etats(client) -> dict[str, str]:
    r = await client.get("/v1/public/statut")
    assert r.status_code == 200, r.text
    return r.json()["services"][0]["etats"]


@pytest.fixture
def simule():
    from synelia_testing import sur_lab_reel

    if sur_lab_reel():
        pytest.skip("suppose l'absence d'OpenStack réel")


async def test_statut_plateforme_simulee(client, simule):
    """Démo publique : aucun cloud réel, les socles imités répondent."""
    assert await _etats(client) == {"ABJ": "operationnel"}


async def test_statut_plateforme_toute_proxmox(client, simule, monkeypatch):
    await _proxmox(client)

    async def ok(_ctx, _b):
        return {"ok": True}

    async def ko(_ctx, _b):
        raise erreurs.amont_indisponible("proxmox")

    monkeypatch.setattr(cibles, "tester_backend", ok)
    assert await _etats(client) == {"GBM": "operationnel"}
    i = {
        x["nom"]: x["statut"] for x in (await client.get("/v1/admin/sante")).json()["integrations"]
    }
    assert i["Proxmox"] == "ok" and i["OpenStack"] == "degrade"

    monkeypatch.setattr(cibles, "tester_backend", ko)
    assert await _etats(client) == {"GBM": "panne"}
    i = {
        x["nom"]: x["statut"] for x in (await client.get("/v1/admin/sante")).json()["integrations"]
    }
    assert i["Proxmox"] == "panne"

    await client.patch("/v1/admin/backends/b-pve", json={"statut": "maintenance"})
    assert await _etats(client) == {"GBM": "maintenance"}


async def test_etat_par_site_combine_les_socles(client, monkeypatch):
    def b(id_, site, statut="en_ligne"):
        return m.Backend(
            id=id_,
            code=id_,
            type="proxmox",
            site=site,
            hosts=1,
            statut=statut,
            usage=m.Usage(vcpuPct=0, ramPct=0, stockagePct=0),
            capacite=m.Quota(vcpu=1, ramGo=1, stockageTo=1),
            souverain=True,
        )

    async def etat(*sondes):
        async def faux(_ctx):
            return list(sondes)

        monkeypatch.setattr(service, "sonder_socles", faux)
        return await service.etat_par_site(None)

    assert await etat((b("a", "ABJ"), True), (b("b", "ABJ"), False)) == {"ABJ": "degrade"}
    assert await etat((b("a", "ABJ"), True), (b("b", "GBM"), False)) == {
        "ABJ": "operationnel",
        "GBM": "panne",
    }
    assert await etat((b("a", "ABJ", "maintenance"), True), (b("b", "ABJ"), False)) == {
        "ABJ": "panne"
    }


async def test_incident_ne_touche_que_ses_sites(client, simule):
    r = await client.post(
        "/v1/admin/statut/incidents",
        json={
            "titre": "Réseau GBM",
            "gravite": "majeur",
            "services": ["Compute (VMs)"],
            "sites": ["GBM"],
            "message": "x",
        },
    )
    assert r.status_code == 201, r.text
    assert (await _etats(client))["ABJ"] == "operationnel"


# ── avis aux organisations ───────────────────────────────────────────────


@pytest.fixture
def boite(monkeypatch):
    """Compte SMTP fictif : les courriels s'arrêtent ici, aucun ne part."""
    envoyes: list[tuple[str, str, str]] = []

    def capter(destinataire, sujet, texte, html):
        if destinataire.startswith("casse"):
            raise OSError("boîte en panne")
        envoyes.append((destinataire, sujet, html))

    monkeypatch.setenv(courriel.ENV_HOTE, "smtp.invalid")
    monkeypatch.setenv(courriel.ENV_UTILISATEUR, "test@invalid")
    monkeypatch.setattr(courriel, "_envoyer_bloquant", capter)
    return envoyes


async def _organisation() -> str:
    org = nouvel_id()
    async with fabrique()() as s:
        s.add(Organisation(id=org, nom=f"Org {org[:6]}"))
        await s.flush()
        for nom, role, statut in (
            ("admin", "org_admin", "actif"),
            ("casse", "org_admin", "actif"),
            ("parti", "org_admin", "suspendu"),
            ("lecteur", "viewer", "actif"),
        ):
            u = Utilisateur(id=nouvel_id(), email=f"{nom}-{org[:6]}@demo.ci", nom="<b>Awa</b>")
            s.add(u)
            await s.flush()
            s.add(Membership(utilisateur_id=u.id, org_id=org, role=role, statut=statut))
        await s.commit()
    return org


def _avis(**autres):
    return {
        "sujet": "Maintenance",
        "message": "Dimanche 2 h.",
        "canaux": ["email"],
        "roles": ["org_admin"],
        **autres,
    }


async def test_avis_envoye_aux_membres_vises(client, boite):
    url = f"/v1/admin/organisations/{await _organisation()}/notification"
    r = await client.post(url, json=_avis())
    assert r.status_code == 200, r.text
    # La boîte en panne n'empêche pas l'autre et n'est pas comptée.
    assert r.json() == {"destinataires": 1}
    [(a, sujet, html)] = boite
    assert a.startswith("admin-") and sujet == "Maintenance" and "Dimanche 2 h." in html
    assert "<b>Awa</b>" not in html  # le nom d'un utilisateur n'est jamais du HTML


async def test_avis_refuse_ce_qui_ne_partirait_pas(client, boite, monkeypatch):
    url = f"/v1/admin/organisations/{await _organisation()}/notification"
    r = await client.post(url, json=_avis(canaux=["email", "sms"]))
    assert r.status_code == 422 and not boite, r.text
    monkeypatch.delenv(courriel.ENV_HOTE)
    r = await client.post(url, json=_avis())
    assert r.status_code == 424 and not boite, r.text


async def test_alerte_de_socle_une_fois_puis_retour(client, monkeypatch):
    from synelia.modules.admin import service
    from synelia_fournisseurs.proxmox import SocleProxmox

    await _proxmox(client)
    envois: list[tuple[int, str, list[str]]] = []

    async def courriels(destinataires, sujet, paragraphes, **_):
        envois.append((len(destinataires), sujet, paragraphes))
        return set()

    monkeypatch.setattr(service, "envoyer_courriels", courriels)

    async def passe(incidents) -> list[str]:
        def lire(_self):
            if isinstance(incidents, Exception):
                raise incidents
            return incidents

        monkeypatch.setattr(SocleProxmox, "incidents", lire)
        async with fabrique()() as s:
            ctx = _ctx(s)
            await service.relever_incidents(ctx, await cibles.depot_backend.obtenir(ctx, "b-pve"))
        return sorted(a["message"] for a in (await client.get("/v1/admin/sante")).json()["alertes"])

    assert await passe({}) == [] and envois == []
    assert await passe({"copie:a:b": "copies"}) == ["copies"]
    assert await passe({"copie:a:b": "copies"}) == ["copies"]
    assert len(envois) == 1 and envois[0][0] >= 1 and envois[0][2] == ["copies"]
    # Injoignable : l'alerte ouverte le reste.
    assert len(await passe(erreurs.amont_indisponible("proxmox"))) == 2
    assert await passe({}) == []
    assert len(envois) == 3 and len(envois[2][2]) == 2 and "Retour" in envois[2][1]
