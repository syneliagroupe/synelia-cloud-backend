"""Ce qu'un client peut demander dans le mauvais ordre ou deux fois à la fois : la fiche et le
socle ne doivent jamais se contredire."""

from __future__ import annotations

import pytest
from synelia_db.modeles import Travail
from synelia_db.session import fabrique
from synelia_kernel.ids import nouvel_id

QUOTA = {"vcpu": 8, "ramGo": 32, "stockageTo": 1}


async def _id(client, chemin: str, champ: str, valeur: str) -> str:
    lignes = (await client.get(chemin)).json()["donnees"]
    return next(x["id"] for x in lignes if x[champ] == valeur)


@pytest.fixture
async def espace(client_org) -> str:
    corps = {"code": "coherence", "offerId": "offre-espace-pro", "site": "ABJ"}
    r = await client_org.post("/v1/espaces", json={**corps, "cidr": "10.61.0.0/24", "quota": QUOTA})
    assert r.json()["statut"] == "done", r.text
    return await _id(client_org, "/v1/espaces", "code", "coherence")


async def _vm(client, espace: str, nom: str) -> str:
    corps = {"espaceId": espace, "nom": nom, "imageId": "ubuntu-24.04"}
    r = await client.post("/v1/vms", json={**corps, "vcpu": 2, "ramGo": 4, "diskGo": 40})
    assert r.status_code == 202, r.text
    return await _id(client, "/v1/vms", "nom", nom)


async def _volume(client, espace: str, nom: str, **plus) -> str:
    corps = {"espaceId": espace, "nom": nom, "tailleGo": 10, "classe": "ssd", **plus}
    r = await client.post("/v1/volumes", json=corps)
    assert r.status_code == 202, r.text
    return await _id(client, "/v1/volumes", "nom", nom)


async def _en_vol(type_: str, cible_type: str, cible_id: str, **plus) -> str:
    id_ = nouvel_id()
    async with fabrique()() as s:
        s.add(
            Travail(
                id=id_,
                type=type_,
                label=type_,
                statut="running",
                cible_type=cible_type,
                cible_id=cible_id,
                **plus,
            )
        )
        await s.commit()
    return id_


def _code(r) -> tuple[int, str]:
    return r.status_code, r.json()["erreur"]["code"]


async def test_une_operation_a_la_fois_par_machine(client_org, espace):
    vm = await _vm(client_org, espace, "seule")
    autre = await _vm(client_org, espace, "voisine")
    await _en_vol("vm.resize", "vm", vm)
    r = await client_org.post(f"/v1/vms/{vm}/arret")
    assert _code(r) == (409, "operation_en_cours")
    r = await client_org.delete(f"/v1/vms/{vm}", params={"confirmation": "seule"})
    assert _code(r) == (409, "operation_en_cours")
    assert (await client_org.post(f"/v1/vms/{autre}/arret")).status_code == 202
    # Un volume qu'on attache occupe aussi la machine.
    await _en_vol("volume.attach", "volume", "v-1", contexte={"vm_id": autre})
    r = await client_org.delete(f"/v1/vms/{autre}", params={"confirmation": "voisine"})
    assert _code(r) == (409, "operation_en_cours")


async def test_supprimer_une_machine_ne_perd_pas_ses_volumes(client_org, espace):
    vm = await _vm(client_org, espace, "porteuse")
    vol = await _volume(client_org, espace, "donnees", attacherA=vm)
    r = await client_org.delete(f"/v1/vms/{vm}", params={"confirmation": "porteuse"})
    assert _code(r) == (409, "volumes_attaches") and "donnees" in r.text
    assert (await client_org.delete(f"/v1/volumes/{vol}/attachement")).status_code == 202
    r = await client_org.delete(f"/v1/vms/{vm}", params={"confirmation": "porteuse"})
    assert r.status_code == 202 and r.json()["statut"] == "done"


async def test_la_fiche_d_un_volume_ne_ment_pas(client_org, espace):
    vol = await _volume(client_org, espace, "fiche")
    corps = {"espaceId": espace, "nom": "fiche", "tailleGo": 500, "classe": "nvme"}
    r = await client_org.patch(f"/v1/volumes/{vol}", json=corps)
    assert r.status_code == 422
    corps |= {"tailleGo": 10, "classe": "ssd", "nom": "renomme"}
    r = await client_org.patch(f"/v1/volumes/{vol}", json=corps)
    assert r.status_code == 200 and r.json()["nom"] == "renomme" and r.json()["tailleGo"] == 10


async def test_le_quota_compte_tout(client_org, espace):
    corps = {"espaceId": espace, "nom": "v", "tailleGo": 5000, "classe": "ssd"}
    assert _code(await client_org.post("/v1/volumes", json=corps)) == (402, "quota_depasse")
    base = {"espaceId": espace, "nom": "b", "moteur": "postgresql", "version": "16"}
    r = await client_org.post("/v1/bases", json={**base, "palier": "xl1"})
    assert _code(r) == (402, "quota_depasse")
    r = await client_org.post("/v1/bases", json={**base, "palier": "m2"})
    assert r.status_code == 202, r.text
    usage = (await client_org.get(f"/v1/espaces/{espace}")).json()["usage"]
    assert (usage["vcpu"], usage["ramGo"]) == (4, 16)
    # Par gabarit, la taille ne vient pas du corps : elle compte quand même.
    gabarits = (await client_org.get("/v1/catalogue/gabarits")).json()
    grand = next(g["id"] for g in gabarits if g["vcpu"] >= 8)
    vm = {"espaceId": espace, "nom": "g", "imageId": "ubuntu-24.04", "gabarit": grand}
    assert _code(await client_org.post("/v1/vms", json=vm)) == (402, "quota_depasse")
    # Et le quota ne se contourne pas par la fiche de l'Espace.
    r = await client_org.patch(f"/v1/espaces/{espace}", json={"quota": {**QUOTA, "vcpu": 99}})
    assert r.status_code == 422


async def test_un_espace_occupe_ou_pas_pret_se_refuse(client_org, espace):
    base = {"espaceId": espace, "nom": "b2", "moteur": "postgresql", "version": "16"}
    assert (await client_org.post("/v1/bases", json={**base, "palier": "s1"})).status_code == 202
    r = await client_org.delete(f"/v1/espaces/{espace}", params={"confirmation": "coherence"})
    assert _code(r) == (409, "espace_non_vide") and "bases managées" in r.text
    await _en_vol("espace.delete", "espace", espace)
    corps = {"espaceId": espace, "nom": "trop-tard", "tailleGo": 10, "classe": "ssd"}
    assert _code(await client_org.post("/v1/volumes", json=corps)) == (409, "espace_indisponible")


async def test_un_groupe_suit_ses_machines(client_org, espace):
    c = client_org
    r = await c.post(
        "/v1/espaces",
        json={
            "code": "voisin",
            "offerId": "offre-espace-pro",
            "site": "ABJ",
            "cidr": "10.62.0.0/24",
            "quota": QUOTA,
        },
    )
    voisin = await _id(c, "/v1/espaces", "code", "voisin")
    ailleurs = await _vm(c, voisin, "ailleurs")
    base = {"espaceId": espace, "nom": "sg-front"}
    r = await c.post("/v1/groupes-securite", json={**base, "defaultPolicy": {"egress": "deny"}})
    assert _code(r) == (422, "non_porte")
    r = await c.post("/v1/groupes-securite", json=base)
    assert r.json()["defaultPolicy"] == {"ingress": "deny", "egress": "allow"}
    gid = r.json()["id"]

    # Le même identifiant deux fois, comme la console après un rechargement ; un groupe pour cible.
    regle = {"id": "rule-s1", "direction": "in", "protocole": "tcp", "ports": "80"}
    for cible in ("0.0.0.0/0", "sg-front"):
        r = await c.post(f"/v1/groupes-securite/{gid}/regles", json={**regle, "cible": cible})
        assert r.status_code == 201, r.text
    assert len({x["id"] for x in r.json()["rules"]}) == 2
    r = await c.post(f"/v1/groupes-securite/{gid}/regles", json={**regle, "cible": "partout"})
    assert r.status_code == 422

    corps = {"espaceId": espace, "nom": "web", "imageId": "ubuntu-24.04", "vcpu": 2, "ramGo": 4}
    corps |= {"diskGo": 40, "groupesSecurite": [gid]}
    r = await c.post("/v1/vms", json={**corps, "espaceId": voisin})
    assert r.status_code == 422
    r = await c.post("/v1/vms", json=corps)
    assert r.json()["statut"] == "done", r.text
    vm = await _id(c, "/v1/vms", "nom", "web")

    async def attaches() -> int:
        return (await c.get(f"/v1/groupes-securite/{gid}")).json()["attaches"]

    assert await attaches() == 1
    r = await c.delete(f"/v1/groupes-securite/{gid}", params={"confirmation": "sg-front"})
    assert _code(r) == (409, "groupe_attache")
    for cibles, n in (([], 0), ([vm], 1)):  # retiré puis remis
        await c.put(f"/v1/groupes-securite/{gid}/attachements", json={"cibles": cibles})
        assert await attaches() == n
    assert (await c.get(f"/v1/groupes-securite/{gid}")).json()["machines"] == [vm]
    r = await c.put(f"/v1/groupes-securite/{gid}/attachements", json={"cibles": [ailleurs]})
    assert r.status_code == 422

    lb = {"espaceId": espace, "nom": "lb", "layer": "l4", "exposure": "interne"}
    r = await c.post("/v1/load-balancers", json={**lb, "cibles": [{"targetId": ailleurs}]})
    assert r.status_code == 422
    r = await c.post("/v1/load-balancers", json={**lb, "cibles": [{"targetId": vm}]})
    assert r.status_code == 202, r.text
    lb_id = await _id(c, "/v1/load-balancers", "nom", "lb")
    assert len((await c.get(f"/v1/load-balancers/{lb_id}")).json()["pool"]) == 1

    r = await c.delete(f"/v1/vms/{vm}", params={"confirmation": "web"})
    assert r.status_code == 202, r.text
    assert await attaches() == 0
    assert (await c.get(f"/v1/load-balancers/{lb_id}")).json()["pool"] == []
