"""Un Espace placé sur un backend Proxmox est piloté par Proxmox ; les autres suivent le défaut."""

import asyncio
from types import SimpleNamespace

import pytest
from synelia_contract import modeles as m
from synelia_db import rls
from synelia_db.modeles import Organisation
from synelia_db.session import fabrique
from synelia_kernel import erreurs
from synelia_kernel.config import reglages
from synelia_kernel.ids import nouvel_id

from synelia.cibles import cible_espace, depot_backend, depot_placement, exiger_plage_libre
from synelia.depot import Depot
from synelia.deps.contexte import Contexte


def _ctx(session) -> Contexte:
    req = SimpleNamespace(headers={}, client=None, state=SimpleNamespace(correlation_id="-"))
    return Contexte(request=req, session=session, reglages=reglages(), correlation_id="-")


async def test_espace_place_sur_proxmox(client):
    b0 = (await client.get("/v1/admin/backends")).json()["donnees"][0]
    async with fabrique()() as s:
        ctx = _ctx(s)
        pve = m.Backend.model_validate(
            {**b0, "id": "backend-pve", "code": "pve-abj", "type": "proxmox"}
        )
        await depot_backend.creer(ctx, pve)
        await depot_backend.definir_secrets(
            ctx,
            pve.id,
            {
                "url": "https://pve:8006/api2/json",
                "jeton_id": "synelia@pve!portail",
                "jeton_secret": "s",
                "noeud": "pve1",
            },
        )
        await s.commit()

    pl = {"id": "x", "espaceId": "espace-vide", "backendId": "backend-pve", "percent": 100}
    r = await client.put("/v1/admin/placements", json={"placements": [pl]})
    assert r.status_code == 200, r.text

    async with fabrique()() as s:
        c = await cible_espace(_ctx(s), "espace-vide")
        assert c.type == "proxmox" and c.config.noeud == "pve1" and c.config.gabarits
        assert (await cible_espace(_ctx(s), "espace-non-place")).type == "simule"

    # Un Espace, un backend : la répartition en pourcentages est refusée.
    moitie = [{**pl, "percent": 50}, {**pl, "id": "y", "backendId": b0["id"], "percent": 50}]
    r = await client.put("/v1/admin/placements", json={"placements": moitie})
    assert r.status_code == 422, r.text


class _Deux:
    """Une seule application, deux sessions : le super admin et l'organisation cliente."""

    def __init__(self, c) -> None:
        self.c, self.org = c, dict(c.headers)

    async def admin(self):
        jeton = self.c.headers.get("Authorization")
        self.c.headers.pop("X-Organisation-Id", None)
        await self.c.connecter()
        self.admin_h, self.c.headers["Authorization"] = dict(self.c.headers), jeton
        return self

    def __getattr__(self, verbe):
        async def appel(chemin, qui="admin", **kw):
            h = self.admin_h if qui == "admin" else self.org
            return await getattr(self.c, verbe)(chemin, headers=h, **kw)

        return appel


async def test_socle_declare_affecte_et_plages(client_org):
    c = await _Deux(client_org).admin()
    corps = {
        "code": "pve-lab",
        "type": "proxmox",
        "site": "ABJ",
        "connexion": {
            "url": "https://pve:8006/api2/json",
            "jetonId": "synelia@pve!portail",
            "jetonSecret": "ne-sort-jamais",
            "noeud": "pve1",
            "stockageSauvegarde": "pbs",
        },
    }
    r = await c.post("/v1/admin/backends", json=corps)
    assert r.status_code == 201, r.text
    b = r.json()
    assert "ne-sort-jamais" not in r.text and b["connexion"]["noeud"] == "pve1"
    assert b["connexion"]["stockageSauvegarde"] == "pbs"
    assert b["isolation"] == "applicative" and "vm.console" not in b["capacites"]
    assert (await c.post("/v1/admin/backends", json=corps)).status_code == 409

    # Déclaré fermé à tous : l'organisation ne le voit pas, puis le voit une fois ouvert.
    r = await c.get("/v1/catalogue/socles", qui="org")
    assert r.status_code == 200, r.text
    assert all(s["id"] != b["id"] for s in r.json())
    r = await c.put(f"/v1/admin/backends/{b['id']}/affectation", json={"mode": "toutes"})
    assert r.status_code == 200, r.text
    # Affecté mais pas essayé : toujours invisible (`test_essai_socle.py` mène l'essai).
    r = await c.get("/v1/catalogue/socles", qui="org")
    assert all(s["id"] != b["id"] for s in r.json())
    async with fabrique()() as sess:
        ouverte = {"miseEnService": {"statut": "ouverte"}}
        await depot_backend.modifier(_ctx(sess), b["id"], ouverte)
        await sess.commit()
    r = await c.patch(
        f"/v1/admin/backends/{b['id']}", json={"capacitesDesactivees": ["vm.instantane"]}
    )
    assert r.status_code == 200, r.text

    # Pont public sans plage déclarée : la passerelle VPN n'aurait pas d'adresse, refus d'entrée.
    async def pont_public(nom: str) -> None:
        async with fabrique()() as sess:
            await depot_backend.definir_secrets(_ctx(sess), b["id"], {"pont_public": nom})
            await sess.commit()

    await pont_public("vmbr1")
    r = await c.post(
        "/v1/espaces",
        qui="org",
        json={
            "code": "sans-plage",
            "offerId": "offre-espace-pro",
            "site": "ABJ",
            "cidr": "10.41.0.0/24",
            "quota": {"vcpu": 4, "ramGo": 8, "stockageTo": 1},
            "backendId": b["id"],
        },
    )
    assert r.status_code == 409 and "plage d'IP publiques" in r.text, r.text
    espaces = (await c.get("/v1/espaces", qui="org")).json()["donnees"]
    assert all(x["code"] != "sans-plage" for x in espaces)
    await pont_public("")

    r = await c.post(f"/v1/admin/backends/{b['id']}/plages-ip", json={"cidr": "196.201.10.0/28"})
    assert r.status_code == 201 and r.json()["total"] == 13, r.text
    plage = r.json()["id"]
    r = await c.post(f"/v1/admin/backends/{b['id']}/plages-ip", json={"cidr": "196.201.10.8/29"})
    assert r.status_code == 409

    socles = {s["id"]: s for s in (await c.get("/v1/catalogue/socles", qui="org")).json()}
    s = socles[b["id"]]
    assert s["ipPubliquesLibres"] == 13 and "vm.instantane" not in s["capacites"]

    # Le site d'un Espace est celui de son socle : un écart est refusé et n'enregistre rien.
    for choix in ({"backendId": b["id"]}, {}):
        r = await c.post(
            "/v1/espaces",
            qui="org",
            json={
                "code": "mauvais-site",
                "offerId": "offre-espace-pro",
                "site": "GBM",
                "cidr": "10.41.0.0/24",
                "quota": {"vcpu": 4, "ramGo": 8, "stockageTo": 1},
                **choix,
            },
        )
        assert r.status_code == 422 and "site" in r.json()["champs"], r.text
    espaces = (await c.get("/v1/espaces", qui="org")).json()["donnees"]
    assert all(x["code"] != "mauvais-site" for x in espaces)

    # Un Espace créé sur ce socle porte son type et son isolation.
    r = await c.post(
        "/v1/espaces",
        qui="org",
        json={
            "code": "sur-pve",
            "offerId": "offre-espace-pro",
            "site": "ABJ",
            "cidr": "10.40.0.0/24",
            "quota": {"vcpu": 4, "ramGo": 8, "stockageTo": 1},
            "backendId": b["id"],
        },
    )
    assert r.status_code == 202, r.text
    espaces = (await c.get("/v1/espaces", qui="org")).json()["donnees"]
    e = next(x for x in espaces if x["code"] == "sur-pve")
    assert e["backendType"] == "proxmox" and e["isolation"] == "applicative"

    # Deux réseaux d'un même Proxmox ne se recouvrent pas : refus immédiat, avec une plage libre.
    async with fabrique()() as sess:
        ctx = _ctx(sess)
        ctx.reglages = ctx.reglages.model_copy(update={"simuler_socles": False})
        for cidr in ("10.40.0.0/24", "10.0.0.0/8"):
            with pytest.raises(erreurs.AppError) as exc:
                await exiger_plage_libre(ctx, e["id"], cidr, neuf=False)
            assert exc.value.statut == 422 and "Essayez 10." in str(exc.value)
        await exiger_plage_libre(ctx, e["id"], "10.42.0.0/24", neuf=False)
        await exiger_plage_libre(ctx, e["id"], "10.40.0.0/24", neuf=True)

    # Plage proposée : stable, libre, hors de ce que l'organisation et le socle occupent déjà.
    url = f"/v1/espaces/plage-libre?backendId={b['id']}"
    r = await c.get(url, qui="org")
    assert r.status_code == 200, r.text
    proposee = r.json()["cidr"]
    assert proposee.endswith("/22")
    async with fabrique()() as sess:
        ctx = _ctx(sess)
        ctx.reglages = ctx.reglages.model_copy(update={"simuler_socles": False})
        await exiger_plage_libre(ctx, e["id"], proposee, neuf=False)
    # Un autre client du même Proxmox prend cette plage : une autre est proposée.
    async with fabrique()() as sess, rls.sans_org(sess):
        ctx, autre = _ctx(sess), nouvel_id()
        sess.add(Organisation(id=autre, nom="Voisin"))
        await sess.flush()
        voisin = m.EspaceCloud.model_validate({**e, "id": nouvel_id(), "cidr": proposee})
        await Depot("espace", m.EspaceCloud).creer(ctx, voisin, org_id=autre)
        placement = m.Placement(id=nouvel_id(), espaceId=voisin.id, backendId=b["id"], percent=100)
        await depot_placement.creer(ctx, placement)
        await sess.commit()
    assert (await c.get(url, qui="org")).json()["cidr"] != proposee
    assert (await c.get(f"{url}x", qui="org")).status_code == 422

    # IP publique sur Proxmox : tirée des plages du socle, la passerelle (.1) jamais donnée.
    await pont_public("vmbr1")
    demandes = [  # simultanées : jamais deux fois la même
        c.post("/v1/ips", qui="org", json={"espaceId": e["id"], "site": "ABJ"}) for _ in range(2)
    ]
    adresses = []
    for r in await asyncio.gather(*demandes):
        assert r.status_code == 201, r.text
        adresses.append(r.json()["adresse"])
    assert sorted(adresses) == ["196.201.10.2", "196.201.10.3"]
    plages = (await c.get(f"/v1/admin/backends/{b['id']}/plages-ip")).json()
    assert plages[0]["attribuees"] == 2
    r = await c.delete(
        f"/v1/admin/backends/{b['id']}/plages-ip/{plage}",
        params={"confirmation": "196.201.10.0/28"},
    )
    assert r.status_code == 409, r.text  # des adresses sont encore attribuées


def test_taille_libre_et_ip_a_chaud():
    from synelia_fournisseurs.registre import capacites_du_type

    from synelia.modules.vms.router import _gabarit_pour_specs

    px, os_ = capacites_du_type("proxmox"), capacites_du_type("openstack")
    assert "taille_libre" in px and "taille_libre" not in os_
    assert "ip_a_chaud" in os_ and "ip_a_chaud" in capacites_du_type("simule")
    assert "ip_a_chaud" not in px  # l'IP publique Proxmox redémarre la VM
    assert _gabarit_pour_specs(3, 5, 37, {}, libre=True) is None


async def test_simuler_socles_imite_proxmox(client):
    """e2e : `SYNELIA_SIMULER_SOCLES` fait tourner un Espace Proxmox sur les pilotes simulés,
    avec les capacités de Proxmox — pas de LB, IP qui redémarre, taille libre."""
    from synelia_fournisseurs import PiloteReseau, PiloteVm, pilote

    b0 = (await client.get("/v1/admin/backends")).json()["donnees"][0]
    async with fabrique()() as s:
        ctx = _ctx(s)
        await depot_backend.creer(
            ctx,
            m.Backend.model_validate({**b0, "id": "b-pve", "code": "pve-e2e", "type": "proxmox"}),
        )
        await s.commit()
    pl = {"id": "x", "espaceId": "espace-vide", "backendId": "b-pve", "percent": 100}
    assert (await client.put("/v1/admin/placements", json={"placements": [pl]})).status_code == 200

    async with fabrique()() as s:
        ctx = _ctx(s)
        ctx.reglages = ctx.reglages.model_copy(update={"simuler_socles": True})
        c = await cible_espace(ctx, "espace-vide")
        assert c.type == "simule"
        assert "taille_libre" in pilote(c, PiloteVm).capacites
        r = pilote(c, PiloteReseau).capacites
        assert "lb" in r and "lb.algo_avance" not in r and "ip_a_chaud" not in r  # Traefik
        assert "ip_dediee" not in r  # imité, mais sans pont public : même règle que le vrai
        from synelia_fournisseurs import PiloteEspace, PiloteKubernetes

        assert "k8s" in pilote(c, PiloteKubernetes).capacites  # k3s sur VM clonées
        assert "vpn" not in pilote(c, PiloteEspace).capacites  # pas de pont public
        # Pas de volume détaché sur Proxmox : il naît attaché à une VM.
        import pytest
        from synelia_kernel import erreurs

        from synelia.modules.stockage.service import exiger_attache_si_besoin

        with pytest.raises(erreurs.AppError) as e:
            await exiger_attache_si_besoin(ctx, "espace-vide", None)
        assert e.value.statut == 422
        await exiger_attache_si_besoin(ctx, "espace-vide", "vm-1")
        # Sans placement : le simulé imite OpenStack, donc pas de taille libre.
        assert (
            "taille_libre"
            not in pilote(await cible_espace(ctx, "espace-non-place"), PiloteVm).capacites
        )


async def test_reservation_ip_attend_la_precedente(client):
    """La seconde réservation attend que la première soit validée, et voit son adresse même si
    elle appartient à une autre organisation."""
    from synelia.cibles import adresse_libre, depot_plage_ip
    from synelia.depot import Depot

    bid = (await client.get("/v1/admin/backends")).json()["donnees"][0]["id"]
    pl = {"id": "x", "espaceId": "espace-vide", "backendId": bid, "percent": 100}
    assert (await client.put("/v1/admin/placements", json={"placements": [pl]})).status_code == 200
    async with fabrique()() as s:
        plage = m.PlageIp.model_validate(
            {
                "id": "pl",
                "backendId": bid,
                "cidr": "198.51.100.0/29",
                "total": 5,
                "attribuees": 0,
            }
        )
        await depot_plage_ip.creer(_ctx(s), plage, parent_id=bid)
        await s.commit()

    async def reserver(org: str) -> str:
        rls.org_id_transaction.set(org)  # sur Postgres : la RLS ne montre que cette organisation
        async with fabrique()() as s:
            ctx = _ctx(s)
            adresse = (await adresse_libre(ctx, "espace-vide") or "").partition("/")[0]
            await asyncio.sleep(0.2)  # laisse à l'autre le temps de lire avant l'inscription
            ip = m.IpPublique(id=f"ip-{org}", espaceId="espace-vide", adresse=adresse)
            await Depot("ip_publique", m.IpPublique).creer(ctx, ip, org_id=org)
            await s.commit()
            return adresse

    tirees = await asyncio.gather(reserver("org-a"), reserver("org-b"))
    assert sorted(tirees) == ["198.51.100.2", "198.51.100.3"]
