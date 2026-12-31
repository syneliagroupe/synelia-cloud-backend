"""Bases managées : cycle de vie, identifiants, réplicas, restauration."""

import base64
import re
import subprocess

import pytest
from synelia.modules.bases import installation as inst
from synelia.modules.bases import service
from synelia_kernel import erreurs
from synelia_openstack.compute import ComputeSimule
from synelia_testing import connexion_lab, corriger_amont, sur_lab_reel


async def _espace(client_org) -> str:
    existants = (await client_org.get("/v1/espaces")).json()["donnees"]
    for e in existants:
        if e["code"] == "demo-abj":
            return e["id"]
    r = await client_org.post(
        "/v1/espaces",
        json={
            "code": "demo-abj",
            "offerId": "offre-espace-pro",
            "site": "ABJ",
            "cidr": "10.10.0.0/16",
            "quota": {"vcpu": 16, "ramGo": 64, "stockageTo": 2},
        },
    )
    assert r.status_code == 202, r.text
    return (await client_org.get("/v1/espaces")).json()["donnees"][0]["id"]


async def test_cycle_base(client_org):
    espace_id = await _espace(client_org)
    corps = {
        "espaceId": espace_id,
        "nom": "app-prod",
        "moteur": "postgresql",
        "version": "16",
        "palier": "m1",
        "ha": True,
        "tailleGo": 50,
        "pitr": True,
        "replicas": 1,
    }
    r = await client_org.post("/v1/bases", json=corps)
    assert r.status_code == 202, r.text
    travail = r.json()
    assert travail["type"] == "base.create" and travail["statut"] == "done"

    r = await client_org.get("/v1/bases")
    assert r.status_code == 200
    bases = r.json()["donnees"]
    assert len(bases) == 1 and bases[0]["nom"] == "app-prod"
    bid = bases[0]["id"]
    # Impact Nova réel : `base.create` provisionne `db-<8 premiers de l'id>`.
    # Instantané impossible avant création (l'id n'existe pas encore) : on exige
    # au moins un serveur au préfixe exact, introuvable en fumée simulée.
    if sur_lab_reel():
        c = connexion_lab()
        assert c is not None, "lab réel injoignable"
        trouves = list(c.compute.servers(name=f"db-{bid[:8]}", all_projects=True))
        assert trouves, f"aucun serveur Nova db-{bid[:8]} : base sans impact OpenStack"

    r = await client_org.get(f"/v1/bases/{bid}/identifiants")
    assert r.status_code == 200
    ident = r.json()
    # Le host est désormais l'IP privée réelle de la VM amont (aucune IP flottante :
    # la base reste sur le réseau privé de l'Espace Cloud), plus de nom DNS interne fabriqué.
    assert ident["host"].count(".") == 3 and ident["utilisateur"] == "synelia_postgresql"

    r = await client_org.post(f"/v1/bases/{bid}/identifiants/rotation", json={})
    assert r.status_code == 200
    rotation = r.json()
    assert rotation["motDePasse"]

    r = await client_org.get(f"/v1/bases/{bid}/metriques", params={"fenetre": "7j"})
    assert r.status_code == 200
    series = r.json()["series"]
    assert {s["metrique"] for s in series} == {"cpu", "ram", "disque", "connexions"}
    assert all(s["fenetre"] == "7j" and len(s["points"]) == 7 for s in series)

    # Une fenêtre inconnue retombe sur la valeur par défaut plutôt que de planter.
    r = await client_org.get(f"/v1/bases/{bid}/metriques", params={"fenetre": "n_importe_quoi"})
    assert r.status_code == 200
    assert all(s["fenetre"] == "24h" for s in r.json()["series"])

    r = await client_org.post(f"/v1/bases/{bid}/replicas", json={"site": "ABJ"})
    assert r.status_code == 202 and r.json()["statut"] == "done"

    r = await client_org.post(
        f"/v1/bases/{bid}/restauration",
        json={"instant": "2026-01-01T10:00:00Z", "nomCible": "app-prod-restore"},
    )
    assert r.status_code == 202 and r.json()["statut"] == "done"

    r = await client_org.delete(f"/v1/bases/{bid}", params={"confirmation": "mauvais"})
    assert r.status_code == 422

    r = await client_org.delete(f"/v1/bases/{bid}", params={"confirmation": "app-prod"})
    assert r.status_code == 202 and r.json()["statut"] == "done"

    # La base restaurée est une autre base, que la suppression de l'originale ne touche pas.
    r = await client_org.get("/v1/bases")
    assert [(b["nom"], b["statut"]) for b in r.json()["donnees"]] == [
        ("app-prod-restore", "running")
    ]


async def test_rotation_identifiants_refuse_franchement_en_amont_reel(client_org, monkeypatch):
    """Fournisseur réel (`ComputeOpenStack`) : aucun canal d'exécution distante (SSH/exec)
    vers la VM Docker de la base n'existe encore — la rotation ne doit pas renvoyer un 200
    qui ferait croire que l'ancien mot de passe (potentiellement fuité) vient d'être révoqué
    auprès du moteur. Elle doit refuser franchement (424), et ne rien changer en base."""
    from synelia.modules.bases import service as bases_service
    from synelia_openstack.compute import ComputeOpenStack

    espace_id = await _espace(client_org)
    r = await client_org.post(
        "/v1/bases",
        json={
            "espaceId": espace_id,
            "nom": "rotation-honnete",
            "moteur": "postgresql",
            "version": "16",
            "palier": "s1",
        },
    )
    assert r.status_code == 202, r.text
    bases = (await client_org.get("/v1/bases")).json()["donnees"]
    bid = next(b["id"] for b in bases if b["nom"] == "rotation-honnete")

    secrets_avant = (await client_org.get(f"/v1/bases/{bid}/identifiants")).json()

    monkeypatch.setattr(bases_service, "amont", lambda: ComputeOpenStack())
    r = await client_org.post(f"/v1/bases/{bid}/identifiants/rotation", json={})
    assert r.status_code == 424, r.text
    assert r.json()["erreur"]["code"] == "amont_indisponible"

    secrets_apres = (await client_org.get(f"/v1/bases/{bid}/identifiants")).json()
    assert secrets_apres["utilisateur"] == secrets_avant["utilisateur"]


async def test_replica_provisionne_un_serveur_reel(client_org, monkeypatch):
    """Ajouter un réplica doit vraiment provisionner un second serveur amont — pas seulement
    incrémenter `replicas` sans aucune ressource derrière (bug de l'audit exhaustif du
    2026-09-26 : `ExecuteurBaseReplica.terminer` ne faisait que `base.replicas + 1`, aucun
    Nova/serveur créé, VM count identique avant/après). On vérifie l'appel réel à
    `creer_serveur` (nom distinct de l'instance primaire) et son nettoyage à la suppression
    (sinon fuite de VM orpheline — cf. `ExecuteurBaseDelete`)."""
    from synelia.modules.bases import service as bases_service

    espace_id = await _espace(client_org)
    corps = {
        "espaceId": espace_id,
        "nom": "app-replica-test",
        "moteur": "postgresql",
        "version": "16",
        "palier": "s1",
        "ha": False,
        "tailleGo": 20,
        "pitr": False,
        "replicas": 0,
    }
    r = await client_org.post("/v1/bases", json=corps)
    assert r.status_code == 202, r.text
    bid = (await client_org.get("/v1/bases")).json()["donnees"][0]["id"]

    appels: list[dict] = []
    supprimes: list[str] = []
    corriger_amont(
        monkeypatch,
        bases_service,
        "ComputeSimule",
        "ComputeOpenStack",
        "creer_serveur",
        lambda self, **kw: (
            appels.append(kw)
            or {"id": f"srv-repl-{len(appels)}", "statut": "ACTIVE", "ip_privee": "10.0.0.9"}
        ),
    )
    corriger_amont(
        monkeypatch,
        bases_service,
        "ComputeSimule",
        "ComputeOpenStack",
        "supprimer_serveur",
        lambda self, serveur_id: supprimes.append(serveur_id),
    )

    r = await client_org.post(f"/v1/bases/{bid}/replicas", json={"site": "ABJ"})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    assert len(appels) == 1, "aucun serveur amont réel provisionné pour le réplica"
    assert appels[0]["nom"].startswith(f"db-{bid[:8]}-rl-")

    r = await client_org.get(f"/v1/bases/{bid}")
    assert r.status_code == 200 and r.json()["replicas"] == 1

    r = await client_org.delete(f"/v1/bases/{bid}", params={"confirmation": "app-replica-test"})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    assert "srv-repl-1" in supprimes, "le serveur du réplica doit être nettoyé à la suppression"


async def test_restauration_refuse_si_pitr_desactive(client_org):
    """`POST /bases/{id}/restauration` ne doit pas laisser croire qu'un instantané existe
    et qu'une restauration est possible si le PITR n'a jamais été activé sur la base — il
    n'y a alors rien de réel à restaurer."""
    espace_id = await _espace(client_org)
    r = await client_org.post(
        "/v1/bases",
        json={
            "espaceId": espace_id,
            "nom": "sans-pitr",
            "moteur": "postgresql",
            "version": "16",
            "palier": "s1",
            "pitr": False,
        },
    )
    assert r.status_code == 202, r.text
    bid = (await client_org.get("/v1/bases")).json()["donnees"][0]["id"]

    r = await client_org.post(
        f"/v1/bases/{bid}/restauration",
        json={"instant": "2026-01-01T10:00:00Z", "nomCible": "sans-pitr-restore"},
    )
    assert r.status_code == 409, r.text
    assert r.json()["erreur"]["code"] == "pitr_desactive"


class FauxHote:
    """Un socle Proxmox dont chaque VM répond comme `base.sh etat`. `echecs` : opération →
    raison de l'échec ; `refus` : méthodes que la plateforme refuse."""

    def __init__(self) -> None:
        self.crees, self.scripts, self.ouverts, self.supprimes, self.tailles = [], [], [], [], []
        self.op: dict[str, tuple[str, str]] = {}  # hôte → (opération, son identifiant)
        self.echecs: dict[str, str] = {}
        self.refus: set[str] = set()
        self.service = "ok"

    def _refuser(self, quoi):
        if quoi in self.refus:
            raise erreurs.amont_indisponible("proxmox", f"{quoi} refusé")

    async def creer(self, nom, gabarit, reseau_id, etiquettes, source=None):
        self._refuser("creer")
        n = len(self.crees) + 1
        self.crees.append((nom, gabarit.vcpu, gabarit.ram_go, source))
        return {"hote_id": f"pve/30{n}", "ip_privee": f"10.20.0.{n}"}

    async def executer(self, hote_id, script):
        self._refuser("executer")
        if script == inst.ETAT:
            operation, op = self.op[hote_id]
            raison = self.echecs.get(operation, "")
            etat = "echec" if raison else "ok"
            return (
                f"SYNELIA-BASE ts=9999999999 op={op} etat={etat} service={self.service} "
                f"depuis=1767261600 raison={raison}\n"
            )
        self.scripts.append(script)
        self.op[hote_id] = (
            re.findall(r"base\.sh faire (\w+)", script)[-1],
            re.search(r"^OP=(\S+?)'?$", script, re.M)[1],
        )
        return ""

    async def ouvrir(self, hote_id, source, port):
        self.ouverts.append((hote_id, source, port))

    async def redimensionner(self, hote_id, gabarit):
        self._refuser("redimensionner")
        self.tailles.append((hote_id, gabarit.vcpu, gabarit.ram_go, gabarit.disque_go))

    async def supprimer(self, hote_id):
        self.supprimes.append(hote_id)


@pytest.fixture
def pve(monkeypatch):
    faux = FauxHote()

    async def _hote(ctx, espace_id):
        return faux

    def _nova(*a, **k):
        raise AssertionError("Nova appelé pour un Espace Proxmox")

    monkeypatch.setattr(service, "hote", _hote)
    monkeypatch.setattr(service, "amont", _nova)
    monkeypatch.setattr(service, "_PAUSE_S", 0)
    return faux


async def _creer(client_org, **autres) -> tuple[dict, dict]:
    """La demande de création et la base qui en sort."""
    corps = {
        "espaceId": await _espace(client_org),
        "nom": "pve-db",
        "moteur": "mariadb",
        "version": "11.4",
        "palier": "s2",
        "pitr": True,
        **autres,
    }
    r = await client_org.post("/v1/bases", json=corps)
    assert r.status_code == 202, r.text
    return corps, await _base(client_org, corps["nom"])


async def _base(client_org, nom: str) -> dict:
    return next(b for b in (await client_org.get("/v1/bases")).json()["donnees"] if b["nom"] == nom)


async def _dernier_travail(client_org, type_: str) -> dict:
    ts = (await client_org.get("/v1/travaux?parPage=100")).json()["donnees"]
    return next(t for t in ts if t["type"] == type_)


async def test_base_sur_proxmox_pilotee_par_l_agent(client_org, pve):
    """Espace sur Proxmox : une VM clonée, le moteur lancé par l'agent invité, le port ouvert
    aux seules sources autorisées ; plus jamais un serveur Nova à côté."""
    _, base = await _creer(client_org, sourcesAutorisees=["10.10.1.0/24"], replicas=1)
    assert base["statut"] == "running" and base["replicas"] == 1
    assert pve.crees[0] == (f"db-{base['id'][:8]}", 2, 4, None)
    assert "MOTEUR=mariadb\nVERSION=11.4" in pve.scripts[0]
    # Le réplica : ouvert aux mêmes sources, et la primaire ouverte à lui seul.
    assert pve.ouverts == [
        ("pve/301", "10.10.1.0/24", 3306),
        ("pve/302", "10.10.1.0/24", 3306),
        ("pve/301", "10.20.0.2/32", 3306),
        ("pve/302", "10.20.0.1/32", 3306),
    ]
    assert "faire repliquer 10.20.0.1" in pve.scripts[1] and "ROLE=replica" in pve.scripts[1]
    ident = (await client_org.get(f"/v1/bases/{base['id']}/identifiants")).json()
    assert ident["host"] == "10.20.0.1"

    r = await client_org.post(f"/v1/bases/{base['id']}/identifiants/rotation", json={})
    assert r.status_code == 424  # l'ancien mot de passe resterait valide sur le moteur

    r = await client_org.delete(f"/v1/bases/{base['id']}", params={"confirmation": "pve-db"})
    assert r.status_code == 202, r.text
    assert sorted(pve.supprimes) == ["pve/301", "pve/302"]


@pytest.mark.parametrize("panne", ["creer", "executer", "moteur"])
async def test_creation_en_echec_ne_laisse_ni_vm_ni_base_en_service(client_org, pve, panne):
    if panne == "moteur":
        pve.echecs["installer"] = "L'image mariadb:11.4 n'a pas pu être téléchargée."
    else:
        pve.refus.add(panne)
    _, base = await _creer(client_org)
    assert base["statut"] == "degraded"
    t = await _dernier_travail(client_org, "base.create")
    assert t["statut"] == "rolled_back"
    assert ("téléchargée" if panne == "moteur" else "refusé") in t["erreur"]["message"]
    assert pve.supprimes == ([] if panne == "creer" else ["pve/301"])


async def test_replica_refuse_par_le_moteur_laisse_la_primaire(client_org, pve):
    _, base = await _creer(client_org)
    pve.echecs["repliquer"] = "La copie depuis la primaire a échoué."
    r = await client_org.post(f"/v1/bases/{base['id']}/replicas", json={})
    assert r.json()["statut"] == "rolled_back" and "copie" in r.json()["erreur"]["message"]
    apres = await _base(client_org, "pve-db")
    assert apres["statut"] == "running" and apres["replicas"] == 0
    assert pve.supprimes == ["pve/302"]
    r = await client_org.post(f"/v1/bases/{base['id']}/replicas", json={"site": "ailleurs"})
    assert r.status_code == 422


async def test_restauration_sur_une_nouvelle_instance(client_org, pve):
    _, base = await _creer(client_org)
    url = f"/v1/bases/{base['id']}/restauration"
    corps = {"instant": "2026-06-01T10:00:00Z", "nomCible": "pve-db-juin"}
    r = await client_org.post(url, json=corps)
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    nouvelle = await _base(client_org, "pve-db-juin")
    assert r.json()["cibleId"] == nouvelle["id"] != base["id"]
    assert nouvelle["statut"] == "running" and nouvelle["host"] == "10.20.0.2"
    assert pve.crees[1][3] == "pve/301"  # copie de la VM d'origine
    assert "faire restaurer 1780308000" in pve.scripts[1]
    # La copie contient la base SQL d'origine, avec ses identifiants.
    ident = (await client_org.get(f"/v1/bases/{nouvelle['id']}/identifiants")).json()
    assert ident["base"] == "pve-db"
    ids = [re.search(r"^SERVEUR_ID=(\d+)", s, re.M)[1] for s in pve.scripts]
    assert ids[0] != ids[1]
    assert (await _base(client_org, "pve-db"))["host"] == base["host"]

    # Nom pris, instant à venir : refusés tout de suite. Avant la première sauvegarde : rien créé.
    assert (await client_org.post(url, json=corps)).status_code == 409
    r = await client_org.post(url, json={"instant": "2999-01-01T00:00:00Z", "nomCible": "x-1"})
    assert r.status_code == 422
    r = await client_org.post(url, json={"instant": "2020-01-01T00:00:00Z", "nomCible": "x-2"})
    assert (
        r.json()["statut"] == "rolled_back"
        and "01/01/2026 10:00:00" in r.json()["erreur"]["message"]
    )
    assert len(pve.crees) == 2


async def test_restauration_en_echec_supprime_la_copie(client_org, pve):
    _, base = await _creer(client_org)
    pve.echecs["restaurer"] = "Le rejeu des journaux a échoué."
    corps = {"instant": "2026-06-01T10:00:00Z", "nomCible": "ratee"}
    r = await client_org.post(f"/v1/bases/{base['id']}/restauration", json=corps)
    assert r.json()["statut"] == "rolled_back" and "rejeu" in r.json()["erreur"]["message"]
    assert pve.supprimes == ["pve/302"]
    assert (await _base(client_org, "ratee"))["statut"] == "degraded"
    assert (await _base(client_org, "pve-db"))["statut"] == "running"


async def test_changer_taille_et_version_agit_sur_les_vm(client_org, pve):
    corps, base = await _creer(client_org, replicas=1)
    url = f"/v1/bases/{base['id']}"
    neuf = {**corps, "version": "11.8", "palier": "m1", "tailleGo": 40}
    del neuf["replicas"]
    r = await client_org.patch(url, json=neuf)
    assert r.status_code == 200, r.text
    # Réplica d'abord, primaire ensuite ; la version passe par le moteur, puis le réplica recopie.
    assert pve.tailles == [("pve/302", 2, 8, 40), ("pve/301", 2, 8, 40)]
    assert [s.splitlines()[-1].split("faire ")[1] for s in pve.scripts[2:]] == [
        "appliquer",
        "repliquer 10.20.0.1",
    ]
    assert "VERSION=11.8" in pve.scripts[2] and "MAJEURE=1" in pve.scripts[2]
    b = await _base(client_org, "pve-db")
    assert (b["version"], b["palier"], b["tailleGo"], b["statut"]) == ("11.8", "m1", 40, "running")
    assert b["connexions"]["max"] == 100

    for refus in (
        {"nom": "autre"},
        {"moteur": "mysql"},
        {"tailleGo": 10},
        {"version": "10.11"},
        {"version": "11.8; reboot"},
        {"palier": "inconnu"},
        {"ha": True},
        {"replicas": 3},
    ):
        r = await client_org.patch(url, json={**neuf, **refus})
        assert r.status_code == 422, (refus, r.text)
    assert len(pve.scripts) == 4 and len(pve.tailles) == 2


@pytest.mark.parametrize(("service_apres", "statut"), [("ok", "running"), ("ko", "degraded")])
async def test_version_en_echec_garde_l_ancienne(client_org, pve, service_apres, statut):
    corps, base = await _creer(client_org)
    pve.echecs["appliquer"] = "la version 11.4 est rétablie, sans perte."
    pve.service = service_apres
    r = await client_org.patch(f"/v1/bases/{base['id']}", json={**corps, "version": "11.8"})
    assert r.status_code == 200, r.text
    b = await _base(client_org, "pve-db")
    assert b["version"] == "11.4" and b["statut"] == statut
    t = await _dernier_travail(client_org, "base.update")
    assert t["statut"] == "rolled_back" and "rétablie" in t["erreur"]["message"]


async def test_taille_refusee_par_la_plateforme(client_org, pve):
    corps, base = await _creer(client_org)
    pve.refus.add("redimensionner")
    r = await client_org.patch(f"/v1/bases/{base['id']}", json={**corps, "palier": "l1"})
    assert r.status_code == 200, r.text
    b = await _base(client_org, "pve-db")
    assert b["palier"] == "s2" and b["statut"] == "running"
    assert (await _dernier_travail(client_org, "base.update"))["statut"] == "rolled_back"


async def test_openstack_attend_le_battement_de_la_console(client_org, monkeypatch):
    """Sans agent invité : l'état se lit sur la console série, et seuls palier et disque changent."""

    class Nova(ComputeSimule):
        est_reel = True

        def __init__(self) -> None:
            super().__init__()
            self.demandes, self.copies, self.vues, self.redim = [], [], 0, []

        def creer_serveur(self, **kw):
            self.demandes.append(kw)
            return {"id": f"srv-{len(self.demandes)}", "ip_privee": "10.0.0.5"}

        def journaux(self, serveur_id, lignes=20):
            self.vues += 1
            if self.vues == 1:
                return ["[    1.0] démarrage"]
            script = _script_cloud_init(self.demandes[int(serveur_id[-1]) - 1]["cloud_init"])
            op = re.search(r"^OP=(\S+)", script.replace("'", ""), re.M)[1]
            return [
                f"SYNELIA-BASE ts=9999999999 op={op} etat=ok service=ok depuis=1767261600 raison="
            ]

        def instantane(self, serveur_id, nom, identifiants=None):
            self.copies.append(serveur_id)
            return "img-1"

        def supprimer_image(self, image_id, identifiants=None):
            self.copies.remove("srv-1")

        def redimensionner(self, serveur_id, gabarit_id):
            self.redim.append((serveur_id, gabarit_id))

        def gabarits(self):
            # Deux disques pour s2, pas de machine m2.
            tailles = [(2, 4, 80), (2, 4, 20), (1, 2, 20), (2, 8, 40), (4, 8, 40), (8, 32, 10)]
            return [
                {"id": f"{v}-{r}-{d}", "nom": "x", "vcpu": v, "ramGo": r, "diskGo": d}
                for v, r, d in tailles
            ]

    nova = Nova()
    monkeypatch.setattr(service, "amont", lambda: nova)
    monkeypatch.setattr(service, "_PAUSE_S", 0)
    corps, base = await _creer(client_org, moteur="postgresql", version="16")
    assert base["statut"] == "running" and nova.vues == 2
    assert nova.demandes[0]["gabarit_id"] == "2-4-20"
    assert "CONSOLE=1" in _script_cloud_init(nova.demandes[0]["cloud_init"])

    r = await client_org.post(
        f"/v1/bases/{base['id']}/restauration",
        json={"instant": "2026-06-01T10:00:00Z", "nomCible": "os-juin"},
    )
    assert r.json()["statut"] == "done", r.text
    assert nova.demandes[1]["image_id"] == "img-1" and nova.copies == []

    url = f"/v1/bases/{base['id']}"
    assert (await client_org.patch(url, json={**corps, "version": "17"})).status_code == 422
    # Ce que le socle n'a pas se refuse dès la demande, à la création comme au changement.
    for refus, dit in (
        ({"palier": "m2"}, "4 vCPU et 16 Go"),
        ({"palier": "l1"}, "10 Go de disque"),
    ):
        r = await client_org.patch(url, json={**corps, **refus})
        assert r.status_code == 422 and dit in r.text, r.text
        r = await client_org.post("/v1/bases", json={**corps, "nom": "refusee", **refus})
        assert r.status_code == 422 and dit in r.text, r.text
    assert "refusee" not in (await client_org.get("/v1/bases")).text
    assert len(nova.demandes) == 2 and nova.redim == []
    r = await client_org.patch(url, json={**corps, "palier": "m1"})
    assert r.status_code == 200 and nova.redim == [("srv-1", "2-8-40")], r.text
    assert (await _base(client_org, "pve-db"))["palier"] == "m1"
    # Le disque suit le gabarit : rien à faire s'il contient déjà la taille, refus au-delà.
    corps["palier"] = "m1"
    for taille, dit in ((30, None), (60, "40 Go de disque")):
        r = await client_org.patch(url, json={**corps, "tailleGo": taille})
        assert r.status_code == (422 if dit else 200) and (dit or "") in r.text, r.text
    assert len(nova.redim) == 1 and (await _base(client_org, "pve-db"))["tailleGo"] == 30


def _script_cloud_init(cloud_init: str) -> str:
    return base64.b64decode(re.search(r"echo (\S+) \| base64", cloud_init)[1]).decode()


def test_reglages_sans_injection_et_etat_relu():
    """Un nom de base ne sort jamais de sa valeur, quel qu'il soit."""
    piege = "x'; touch /tmp/pirate; echo '$(id)`id`"
    r = inst.Reglages("postgresql", "16", 5432, "u", "p'w", piege, "op1", pitr=True)
    lu = subprocess.run(  # noqa: S603
        ["/bin/bash", "-c", r.env() + 'printf %s "$BASE"'],
        capture_output=True,
        text=True,
        check=True,
    )
    assert lu.stdout == piege
    subprocess.run(["/bin/bash", "-n"], input=inst.amorce(r, "installer"), text=True, check=True)  # noqa: S603
    e = inst.lire_etat(
        "bruit\nSYNELIA-BASE ts=1 op=a etat=attente service=ko depuis= raison=\r\n"
        "SYNELIA-BASE ts=2 op=a etat=echec service=ok depuis=5 raison=Plus de place.\r\n"
    )
    assert e == inst.Etat(2, "a", "echec", True, 5, "Plus de place.")
    assert inst.recule("16.4", "15") and not inst.recule("16.4", "16")
    assert inst.est_majeure("mysql", "8.0", "8.4") and not inst.est_majeure("redis", "7.2", "7.4")


async def test_creation_refuse_une_version_mal_ecrite(client_org):
    corps = {
        "espaceId": await _espace(client_org),
        "nom": "version-libre",
        "moteur": "postgresql",
        "version": "16 --privileged",
        "palier": "s1",
    }
    r = await client_org.post("/v1/bases", json=corps)
    assert r.status_code == 422 and "version" in r.json()["champs"], r.text
