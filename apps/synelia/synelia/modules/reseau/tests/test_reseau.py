"""Couverture du module Réseau : reseaux, IP, groupes de sécurité, load balancers, VPN."""

import ipaddress

from synelia_testing import (
    connexion_lab,
    exiger_lab_reel,
    ignorer_si_fip_epuise,
    sur_lab_reel,
)

ESPACE = "espace-demo-abj"
VM = "vm-demo-web"


def _neutron():
    """Connexion Neutron du lab réel, ou `None` hors lab : les assertions d'impact
    amont sont ignorées en simulé, exigées sur lab."""
    if not sur_lab_reel():
        return None
    c = connexion_lab()
    assert c is not None, "lab réel injoignable"
    return c


def _ids_reseaux_neutron(nom: str) -> set | None:
    """Ids Neutron portant `nom` (`None` hors lab) : comparaison par instantanés
    avant/après — le lab accumule des réseaux homonymes fuités d'anciennes passes
    (`net-prod` ×15), un `find_*` par nom y est ambigu et lève `DuplicateResource`."""
    c = _neutron()
    if c is None:
        return None
    return {n.id for n in c.network.networks(name=nom)}


def _affirmer_reseau_cree_neutron(nom: str, avant: set):
    apres = _ids_reseaux_neutron(nom)
    if apres is None:
        return
    assert len(apres - avant) == 1, (
        f"aucun réseau Neutron {nom!r} créé : création sans impact OpenStack"
    )


def _affirmer_reseau_supprime_neutron(nom: str, avant: set):
    apres = _ids_reseaux_neutron(nom)
    if apres is None:
        return
    assert apres == avant, (
        f"réseau Neutron {nom!r} toujours présent : suppression sans impact OpenStack"
    )


def _affirmer_fip_neutron(adresse: str):
    c = _neutron()
    if c is None:
        return
    fips = list(c.network.ips(floating_ip_address=adresse))
    assert fips, f"IP flottante Neutron {adresse!r} introuvable : allocation sans impact"


def _affirmer_fip_neutron_absente(adresse: str):
    c = _neutron()
    if c is None:
        return
    assert not list(c.network.ips(floating_ip_address=adresse)), (
        f"IP flottante Neutron {adresse!r} toujours présente : suppression sans impact"
    )


def _ids_groupes_neutron(nom: str) -> set | None:
    c = _neutron()
    if c is None:
        return None
    return {g.id for g in c.network.security_groups(name=nom)}


def _affirmer_groupe_neutron(nom: str, avant: set | None = None):
    if avant is None:
        c = _neutron()
        if c is None:
            return
        assert c.network.find_security_group(nom, ignore_missing=True) is not None, (
            f"groupe Neutron {nom!r} introuvable : création sans impact OpenStack"
        )
        return
    c = _neutron()
    if c is None:
        return
    apres = {g.id for g in c.network.security_groups(name=nom)}
    assert len(apres - avant) == 1, (
        f"aucun groupe Neutron {nom!r} créé : création sans impact OpenStack"
    )


def _affirmer_groupe_neutron_absent(nom: str, avant: set | None = None):
    c = _neutron()
    if c is None:
        return
    apres = {g.id for g in c.network.security_groups(name=nom)}
    if avant is None:
        assert not apres, (
            f"groupe Neutron {nom!r} toujours présent : suppression sans impact OpenStack"
        )
    else:
        assert apres == avant, (
            f"groupe Neutron {nom!r} toujours présent : suppression sans impact OpenStack"
        )


def _adresse_ip_valide(adresse: str) -> bool:
    """Une adresse allouée doit être une IPv4 valide, quel que soit l'amont : le simulé
    alloue dans `196.201.0.0/16`, le Neutron réel du lab dans `192.168.20.0/24`
    (`external-net`) — asserter le préfixe mock rendait le test faux sur le réel
    (TODO.md, 2026-09-18)."""
    try:
        ipaddress.ip_address(adresse)
    except ValueError:
        return False
    return True


async def _creer_reseau(client, nom="net-prod", cidr="10.151.0.0/16"):
    return await client.post(
        "/v1/reseaux", json={"nom": nom, "cidr": cidr, "espaceId": ESPACE, "dnsInterne": True}
    )


async def _creer_ip(client):
    return await client.post("/v1/ips", json={"espaceId": ESPACE, "site": "ABJ"})


async def _creer_groupe(client, nom="sg-web"):
    return await client.post(
        "/v1/groupes-securite",
        json={
            "espaceId": ESPACE,
            "nom": nom,
            "description": "Web",
            "defaultPolicy": {"ingress": "deny", "egress": "allow"},
        },
    )


async def _creer_lb(client, nom="lb-api", exposure="public"):
    return await client.post(
        "/v1/load-balancers",
        json={
            "espaceId": ESPACE,
            "nom": nom,
            "layer": "l7",
            "exposure": exposure,
            "algo": "round_robin",
            "listeners": [{"protocole": "http", "port": 80}],
        },
    )


async def _creer_tunnel(client, nom="vpn-site"):
    return await client.post(
        "/v1/vpn",
        json={
            "espaceId": ESPACE,
            "nom": nom,
            "type": "ipsec",
            "passerelleDistante": "203.0.113.10",
            "reseauxAnnonces": ["10.50.0.0/16"],
            "secretPartage": "cle-partagee-de-test",
        },
    )


# ── Réseaux ────────────────────────────────────────────────────────────────
async def test_cycle_reseau(client):
    avant = _ids_reseaux_neutron("net-prod") or set()
    r = await _creer_reseau(client)
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert r.json()["cidr"] == "10.151.0.0/16"
    _affirmer_reseau_cree_neutron("net-prod", avant)

    r = await client.get("/v1/reseaux")
    assert r.status_code == 200 and any(x["id"] == rid for x in r.json()["donnees"])

    r = await client.get(f"/v1/reseaux/{rid}")
    assert r.status_code == 200 and r.json()["nom"] == "net-prod"

    r = await client.patch(
        f"/v1/reseaux/{rid}",
        json={"nom": "net-prod-2", "cidr": "10.151.0.0/16", "espaceId": ESPACE},
    )
    assert r.status_code == 200 and r.json()["nom"] == "net-prod-2"

    # Le réseau amont garde sa plage : l'annoncer changée serait faux.
    corps = {"nom": "net-prod-2", "cidr": "10.152.0.0/16", "espaceId": ESPACE}
    r = await client.patch(f"/v1/reseaux/{rid}", json=corps)
    assert r.status_code == 422, r.text

    r = await client.delete(f"/v1/reseaux/{rid}", params={"confirmation": "net-prod-2"})
    assert r.status_code == 204
    # Le PATCH ne renomme que la ligne DB : côté Neutron le réseau s'appelle
    # toujours `net-prod` — on attend le retour à l'instantané d'avant création.
    _affirmer_reseau_supprime_neutron("net-prod", avant)


async def test_reseau_qui_en_recouvre_un_autre_du_meme_espace(client):
    assert (await _creer_reseau(client)).status_code == 201
    r = await _creer_reseau(client, nom="net-bis", cidr="10.151.4.0/24")
    assert r.status_code == 422 and "cidr" in r.json()["champs"], r.text


async def test_reseau_cidr_invalide(client):
    r = await _creer_reseau(client, cidr="pas-un-cidr")
    assert r.status_code == 422


async def test_reseau_nom_deja_pris(client):
    await _creer_reseau(client)
    r = await _creer_reseau(client, nom="net-prod")
    assert r.status_code == 409


async def test_reseau_fantome_supprime_hors_bande_404(client):
    # Preuve du reconcile-on-read : un réseau supprimé directement côté Neutron
    # (hors bande, sans passer par l'API) ne doit plus répondre 200 avec sa fiche
    # DB figée, mais 404 — sans lab réel, sans objet (le simulé ne connaît pas Neutron).
    exiger_lab_reel()
    c = connexion_lab()
    assert c is not None
    avant = {n.id for n in c.network.networks(name="net-fantome")}
    r = await _creer_reseau(client, nom="net-fantome")
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    nouveaux = {n.id for n in c.network.networks(name="net-fantome")} - avant
    assert len(nouveaux) == 1
    c.network.delete_network(nouveaux.pop(), ignore_missing=True)
    r = await client.get(f"/v1/reseaux/{rid}")
    assert r.status_code == 404, r.text
    assert r.json()["erreur"]["code"] == "introuvable"
    r = await client.delete(f"/v1/reseaux/{rid}", params={"confirmation": "net-fantome"})
    assert r.status_code == 204


# ── IP publiques ───────────────────────────────────────────────────────────
async def test_cycle_ip(client):
    ignorer_si_fip_epuise()
    r = await _creer_ip(client)
    assert r.status_code == 201, r.text
    ip = r.json()
    ipid = ip["id"]
    assert _adresse_ip_valide(ip["adresse"]), ip["adresse"]
    _affirmer_fip_neutron(ip["adresse"])

    r = await client.get("/v1/ips")
    assert r.status_code == 200 and any(x["id"] == ipid for x in r.json()["donnees"])

    # Ce qu'aucun socle ne pose est refusé, jamais inscrit sur la fiche.
    corps = {"espaceId": ESPACE, "site": "ABJ"}
    for ecart in ({"ptr": "www.example.com"}, {"antiDdos": True}, {"espaceId": "autre"}):
        r = await client.patch(f"/v1/ips/{ipid}", json={**corps, **ecart})
        assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte", ecart
    r = await client.patch(f"/v1/ips/{ipid}", json={**corps, "site": "GBM"})
    assert r.status_code == 422 and "site" in r.json()["champs"]
    assert (await client.patch(f"/v1/ips/{ipid}", json=corps)).json() == ip
    r = await client.post("/v1/ips", json={**corps, "ptr": "www.example.com"})
    assert r.status_code == 422

    r = await client.delete(f"/v1/ips/{ipid}", params={"confirmation": ip["adresse"]})
    assert r.status_code == 204
    _affirmer_fip_neutron_absente(ip["adresse"])


async def test_ip_allocation_incrementale(client):
    ignorer_si_fip_epuise()
    r1 = await _creer_ip(client)
    assert r1.status_code == 201
    a1 = r1.json()["adresse"]
    r2 = await _creer_ip(client)
    assert r2.status_code == 201
    a2 = r2.json()["adresse"]
    assert a1 != a2


async def test_attacher_detacher_ip(client):
    ignorer_si_fip_epuise()
    r = await _creer_ip(client)
    ipid = r.json()["id"]
    adresse = r.json()["adresse"]

    r = await client.put(f"/v1/ips/{ipid}/attachement", json={"cibleId": VM})
    assert r.status_code == 200, r.text
    assert r.json()["attachedTo"] == VM and r.json()["attachedLabel"] == "web-01"

    r = await client.get(f"/v1/vms/{VM}")
    assert r.status_code == 200
    ips_vm = r.json()["ips"]
    assert any(i["type"] == "publique" and i["adresse"] == adresse for i in ips_vm)
    assert any(i["type"] == "privee" for i in ips_vm)

    r = await client.put(f"/v1/ips/{ipid}/attachement", json={"cibleId": VM})
    assert r.status_code == 409

    r = await client.delete(f"/v1/ips/{ipid}/attachement")
    assert r.status_code == 200 and r.json().get("attachedTo") is None

    r = await client.get(f"/v1/vms/{VM}")
    assert r.status_code == 200
    assert not any(i["type"] == "publique" for i in r.json()["ips"])


async def test_attacher_ip_vm_introuvable(client):
    ignorer_si_fip_epuise()
    r = await _creer_ip(client)
    ipid = r.json()["id"]
    r = await client.put(f"/v1/ips/{ipid}/attachement", json={"cibleId": "vm-inconnu"})
    assert r.status_code == 404


async def test_attacher_ip_load_balancer(client):
    ignorer_si_fip_epuise()
    # Cible documentée par le contrat (« VM, load balancer ou passerelle ») mais qui échouait
    # jusqu'ici avec un 404 « Vm ... introuvable » : le routeur résolvait toujours la cible
    # comme une VM, quel que soit son type réel.
    r = await _creer_lb(client, nom="lb-ip-attach", exposure="interne")
    assert r.status_code == 202, r.text
    lb = next(
        x
        for x in (await client.get("/v1/load-balancers")).json()["donnees"]
        if x["nom"] == "lb-ip-attach"
    )

    r = await _creer_ip(client)
    ipid = r.json()["id"]

    r = await client.put(f"/v1/ips/{ipid}/attachement", json={"cibleId": lb["id"]})
    assert r.status_code == 200, r.text
    assert r.json()["attachedTo"] == lb["id"] and r.json()["attachedLabel"] == "lb-ip-attach"

    r = await client.delete(f"/v1/ips/{ipid}/attachement")
    assert r.status_code == 200 and r.json().get("attachedTo") is None


async def test_attacher_ip_passerelle_non_portee(client):
    ignorer_si_fip_epuise()
    # La passerelle (routeur) d'un Espace a déjà sa propre sortie externe et ne peut pas, à la
    # différence d'une VM ou d'un LB, recevoir une IP flottante supplémentaire côté Neutron
    # (constaté en direct sur le lab réel) — 422 explicite plutôt qu'un faux succès ou un 404
    # trompeur.
    r = await _creer_ip(client)
    ipid = r.json()["id"]
    r = await client.put(f"/v1/ips/{ipid}/attachement", json={"cibleId": ESPACE})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"


# ── Groupes de sécurité ────────────────────────────────────────────────────
async def test_cycle_groupe_securite(client):
    avant_sg = _ids_groupes_neutron("sg-web") or set()
    r = await _creer_groupe(client)
    assert r.status_code == 201, r.text
    gid = r.json()["id"]
    assert r.json()["defaultPolicy"]["ingress"] == "deny"
    _affirmer_groupe_neutron("sg-web", avant_sg)

    r = await client.get("/v1/groupes-securite")
    assert r.status_code == 200 and r.json()["pagination"]["total"] == 1

    regle_id = "rg-1001"
    r = await client.post(
        f"/v1/groupes-securite/{gid}/regles",
        json={
            "id": regle_id,
            "direction": "in",
            "protocole": "tcp",
            "ports": "443",
            "cible": "0.0.0.0/0",
            "description": "https",
        },
    )
    assert r.status_code == 201 and len(r.json()["rules"]) == 1

    r = await client.put(
        f"/v1/groupes-securite/{gid}/regles/{regle_id}",
        json={
            "id": regle_id,
            "direction": "in",
            "protocole": "tcp",
            "ports": "8443",
            "cible": "0.0.0.0/0",
        },
    )
    assert r.status_code == 200 and r.json()["rules"][0]["ports"] == "8443"

    r = await client.put(f"/v1/groupes-securite/{gid}/attachements", json={"cibles": [VM]})
    assert r.status_code == 200 and r.json()["attaches"] == 1

    r = await client.delete(f"/v1/groupes-securite/{gid}/regles/{regle_id}")
    assert r.status_code == 204
    r = await client.get(f"/v1/groupes-securite/{gid}")
    assert r.json()["rules"] == []

    # Un groupe encore attaché ne se supprime pas (Neutron le refuse réellement) : il faut
    # d'abord le détacher, comme pour un Espace non vide ou un volume attaché.
    r = await client.delete(f"/v1/groupes-securite/{gid}", params={"confirmation": "sg-web"})
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "groupe_attache"

    r = await client.put(f"/v1/groupes-securite/{gid}/attachements", json={"cibles": []})
    assert r.status_code == 200 and r.json()["attaches"] == 0

    r = await client.delete(f"/v1/groupes-securite/{gid}", params={"confirmation": "sg-web"})
    assert r.status_code == 204
    _affirmer_groupe_neutron_absent("sg-web", avant_sg)


async def test_groupe_fantome_supprime_hors_bande_404(client):
    # Même preuve pour les groupes (firewall) : supprimé côté Neutron hors bande →
    # 404 applicatif, pas 200 fantôme. Sans lab réel, sans objet.
    exiger_lab_reel()
    c = connexion_lab()
    assert c is not None
    avant = {g.id for g in c.network.security_groups(name="sg-fantome")}
    r = await _creer_groupe(client, nom="sg-fantome")
    assert r.status_code == 201, r.text
    gid = r.json()["id"]
    nouveaux = {g.id for g in c.network.security_groups(name="sg-fantome")} - avant
    assert len(nouveaux) == 1
    c.network.delete_security_group(nouveaux.pop(), ignore_missing=True)
    r = await client.get(f"/v1/groupes-securite/{gid}")
    assert r.status_code == 404, r.text
    assert r.json()["erreur"]["code"] == "introuvable"
    r = await client.delete(f"/v1/groupes-securite/{gid}", params={"confirmation": "sg-fantome"})
    assert r.status_code == 204


# Pas de test fantôme pour les IP (pool d'IP flottantes limité sur le lab : impossible
# d'en réserver une à supprimer hors bande). Octavia refonctionne depuis le fix
# o-hm0+endpoints du 2026-09-18 — les tests LB tournent pour de vrai ci-dessous.


# ── Load balancers ─────────────────────────────────────────────────────────
async def test_cycle_load_balancer(client):
    r = await _creer_lb(client)
    assert r.status_code == 202, r.text
    travail = r.json()
    assert travail["type"] == "lb.create" and travail["statut"] == "done"
    assert all(t["statut"] == "ok" for t in travail["taches"])

    lb = next(
        x
        for x in (await client.get("/v1/load-balancers")).json()["donnees"]
        if x["nom"] == "lb-api"
    )
    assert _adresse_ip_valide(lb["vip"]), lb["vip"]

    r = await client.get("/v1/load-balancers")
    lbid = next(x["id"] for x in r.json()["donnees"] if x["nom"] == "lb-api")

    r = await client.get(f"/v1/load-balancers/{lbid}")
    assert r.status_code == 200 and r.json()["exposure"] == "public"

    corps = {"espaceId": ESPACE, "nom": "lb-api-2", "layer": "l7", "exposure": "public"}
    r = await client.patch(f"/v1/load-balancers/{lbid}", json={**corps, "algo": "least_conn"})
    assert r.status_code == 200 and r.json()["algo"] == "least_conn", r.text

    # Modifier sans renommer : le nom du LB lui-même n'est pas « déjà pris ».
    r = await client.patch(f"/v1/load-balancers/{lbid}", json=corps)
    assert r.status_code == 200 and r.json()["algo"] == "least_conn", r.text

    # L'adresse est posée à la création : changer d'exposition n'aurait aucun effet.
    r = await client.patch(f"/v1/load-balancers/{lbid}", json={**corps, "exposure": "interne"})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"

    r = await client.put(
        f"/v1/load-balancers/{lbid}/pool",
        json={"cibles": [{"targetId": VM, "poids": 1}]},
    )
    assert r.status_code == 200 and r.json()["pool"][0]["targetId"] == VM

    r = await client.put(
        f"/v1/load-balancers/{lbid}/regles-l7",
        json={"regles": [{"hote": "api.example.com", "chemin": "/v1", "cible": "vm-demo-web"}]},
    )
    assert r.status_code == 200 and len(r.json()["reglesL7"]) == 1

    r = await client.get(f"/v1/load-balancers/{lbid}/metriques")
    assert r.status_code == 200, r.text
    series = {s["metrique"]: s for s in r.json()["series"]}
    assert set(series) == {"rps", "latence_p95", "erreurs_5xx", "connexions", "reseau_entrant"}
    assert all(len(s["points"]) == 24 for s in series.values())

    r = await client.delete(f"/v1/load-balancers/{lbid}", params={"confirmation": "lb-api-2"})
    assert r.status_code == 204


async def test_load_balancer_waf_non_porte(client):
    r = await client.post(
        "/v1/load-balancers",
        json={
            "espaceId": ESPACE,
            "nom": "lb-waf",
            "layer": "l7",
            "exposure": "public",
            "waf": {"actif": True, "ruleset": "owasp"},
        },
    )
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"


# ── VPN ────────────────────────────────────────────────────────────────────
async def test_cycle_vpn(client):
    r = await _creer_tunnel(client)
    assert r.status_code == 201, r.text
    tunnel = r.json()
    tid = tunnel["id"]
    assert tunnel["type"] == "ipsec" and tunnel["statut"] == "up"

    r = await client.get("/v1/vpn")
    assert r.status_code == 200 and r.json()["pagination"]["total"] == 1

    r = await client.get(f"/v1/vpn/{tid}")
    assert r.status_code == 200

    r = await client.patch(
        f"/v1/vpn/{tid}", json={"espaceId": ESPACE, "nom": "vpn-site-2", "type": "ipsec"}
    )
    assert r.status_code == 200 and r.json()["nom"] == "vpn-site-2"

    r = await client.post(f"/v1/vpn/{tid}/renegociation")
    assert r.status_code == 200 and r.json()["derniereNegociation"]

    r = await client.delete(f"/v1/vpn/{tid}", params={"confirmation": "vpn-site-2"})
    assert r.status_code == 204

    # L'accès nomade : un par Espace, et c'est lui qui porte les profils.
    corps = {"espaceId": ESPACE, "nom": "nomade", "type": "ssl"}
    r = await client.post("/v1/vpn", json=corps)
    assert r.status_code == 201 and r.json()["statut"] == "up", r.text
    tid = r.json()["id"]
    assert (await client.post("/v1/vpn", json={**corps, "nom": "nomade-2"})).status_code == 409
    r = await client.post(
        f"/v1/vpn/{tid}/profils", json={"nom": "alice", "utilisateur": "alice@corp"}
    )
    assert r.status_code == 201 and r.json()["configuration"]
    assert (await client.delete(f"/v1/vpn/{tid}/profils/alice")).status_code == 204
    r = await client.delete(f"/v1/vpn/{tid}", params={"confirmation": "nomade"})
    assert r.status_code == 204


def test_configuration_traefik() -> None:
    """Ce que relit un répartiteur Traefik : membres actifs, santé, affinité, règles L7."""
    from synelia.modules.reseau.traefik import configuration
    from synelia_contract import modeles as m

    lb = m.LoadBalancer.model_validate(
        {
            "id": "lb",
            "espaceId": ESPACE,
            "nom": "web",
            "layer": "l7",
            "exposure": "public",
            "vip": "",
            "algo": "weighted",
            "sticky": "cookie",
            "listeners": [{"protocole": "HTTPS", "port": 443}],
            "pool": [
                {"targetId": "a", "targetLabel": "a", "poids": 3, "sante": "ok"},
                {"targetId": "b", "targetLabel": "b", "poids": 1, "sante": "drain"},
                {"targetId": "c", "targetLabel": "c", "poids": 1, "sante": "ok"},
            ],
            "healthCheck": {
                "protocole": "http",
                "chemin": "/sante",
                "intervalleS": 10,
                "seuilKo": 3,
                "seuilOk": 2,
            },
            "metriques": {
                "rps": 0,
                "p50": 0,
                "p95": 0,
                "p99": 0,
                "taux4xx": 0,
                "taux5xx": 0,
                "connexions": 0,
            },
            "reglesL7": [
                {"hote": "api.example.ci", "cible": "a"},
                {"chemin": "/admin/*", "cible": "refus-403"},
                {"entete": "X-Canary: oui", "cible": "b"},
            ],
        }
    )
    conf = configuration(lb, {"a": "10.0.0.5", "b": "10.0.0.6"})  # c : adresse inconnue
    assert set(conf) == {"http"}
    pool = conf["http"]["services"]["pool"]["loadBalancer"]
    assert pool["servers"] == [{"url": "http://10.0.0.5:80", "weight": 3}]
    assert pool["healthCheck"]["path"] == "/sante" and pool["sticky"]["cookie"]
    regle = conf["http"]["routers"]["tcp-443-regle-0"]
    assert regle["rule"] == "Host(`api.example.ci`)" and regle["service"] == "regle-0"
    assert regle["tls"] == {"certResolver": "le"}
    refus = conf["http"]["routers"]["tcp-443-regle-1"]
    assert refus["rule"] == "PathPrefix(`/admin`)" and refus["priority"] < regle["priority"]
    assert refus["middlewares"] == ["refus-403"] and "refus-403" in conf["http"]["middlewares"]
    canari = conf["http"]["routers"]["tcp-443-regle-2"]
    assert canari["rule"] == "Header(`X-Canary`, `oui`)"
    assert canari["service"] == "pool"  # cible en drainage : le pool commun répond


async def test_configuration_traefik_exige_le_jeton(client):
    from types import SimpleNamespace

    from synelia.depot import Depot
    from synelia.deps.contexte import Contexte
    from synelia_contract import modeles as m
    from synelia_db.session import fabrique
    from synelia_kernel.config import reglages

    assert (await _creer_lb(client, nom="lb-traefik", exposure="interne")).status_code == 202
    lbid = next(
        x["id"]
        for x in (await client.get("/v1/load-balancers")).json()["donnees"]
        if x["nom"] == "lb-traefik"
    )
    async with fabrique()() as s:
        req = SimpleNamespace(headers={}, client=None, state=SimpleNamespace(correlation_id="-"))
        ctx = Contexte(request=req, session=s, reglages=reglages(), correlation_id="-")
        d = Depot("load_balancer", m.LoadBalancer, plateforme=True)
        org = (await d.ligne(ctx, lbid)).org_id
        await d.definir_secrets(ctx, lbid, {"traefik_jeton": "le-bon"})
        await s.commit()

    url = f"/v1/interne/lb/{org}/{lbid}/traefik"
    for jeton in ("", "Bearer autre"):
        r = await client.get(url, headers={"Authorization": jeton})
        assert r.status_code == 401, r.text
    r = await client.get(url, headers={"Authorization": "Bearer le-bon"})
    assert r.status_code == 200 and "pool" in r.json()["http"]["services"], r.text
    assert "/interne" not in (await client.get("/v1/openapi.json")).text


async def test_regle_au_port_impossible_refusee(client):
    corps = {"espaceId": ESPACE, "nom": "sg-ports"}
    gid = (await client.post("/v1/groupes-securite", json=corps)).json()["id"]
    regle = {"id": "r", "direction": "in", "protocole": "tcp", "cible": "0.0.0.0/0"}
    for ports in ("70000", "0", "90-80", "80,443", "http"):
        r = await client.post(f"/v1/groupes-securite/{gid}/regles", json={**regle, "ports": ports})
        assert r.status_code == 422 and "ports" in r.json()["champs"], (ports, r.text)
    r = await client.post(f"/v1/groupes-securite/{gid}/regles", json={**regle, "ports": "80-90"})
    assert r.status_code == 201, r.text
