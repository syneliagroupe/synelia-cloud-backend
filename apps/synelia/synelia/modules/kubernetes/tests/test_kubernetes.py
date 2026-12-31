"""Module /kubernetes : cycle de vie d'un cluster (création, kubeconfig, mise à jour, pools, modules, versions)."""

from synelia_testing import corriger_amont


async def _espace_demo(client) -> str:
    r = await client.get("/v1/espaces")
    assert r.status_code == 200
    demo = next(e for e in r.json()["donnees"] if e["code"] == "demo-abj")
    quota = {"vcpu": 256, "ramGo": 512, "stockageTo": 16}  # les nœuds des clusters comptent
    assert (await client.put(f"/v1/espaces/{demo['id']}/quota", json=quota)).status_code == 200
    return demo["id"]


def _corps_cluster(espace_id: str, nom: str = "k8s-test") -> dict:
    return {
        "espaceId": espace_id,
        "nom": nom,
        "version": "1.32.2",
        "site": "ABJ",
        "controlPlane": {"mode": "single"},
        "pools": [{"nom": "workers", "nodes": 2, "flavor": "k8s.worker", "type": "standard"}],
        "modules": ["ingress-nginx", "cert-manager"],
    }


async def _creer_cluster(client, espace_id: str, nom: str = "k8s-test") -> str:
    from synelia_testing import sur_lab_reel

    if sur_lab_reel():
        from synelia.modules.kubernetes import service as _svc
        from synelia_openstack.magnum import MagnumOpenStack

        assert isinstance(_svc.amont(), MagnumOpenStack), (
            "lab réel mais amont simulé : test en fumée"
        )
    r = await client.post("/v1/kubernetes", json=_corps_cluster(espace_id, nom))
    assert r.status_code == 202, r.text
    assert r.json()["statut"] == "done"
    r2 = await client.get("/v1/kubernetes")
    clusters = r2.json()["donnees"]
    cluster = next(c for c in clusters if c["nom"] == nom)
    assert cluster["statut"] == "running"
    return cluster["id"]


async def test_versions_et_modules(client):
    r = await client.get("/v1/kubernetes/versions")
    assert r.status_code == 200
    versions = r.json()
    assert ["1.31.4", "1.32.2", "1.33.0"] == [v["version"] for v in versions]
    assert any(v["statut"] == "recommandee" for v in versions)

    r = await client.get("/v1/kubernetes/modules")
    assert r.status_code == 200
    slugs = {item["slug"] for item in r.json()}
    assert {"cni", "ingress-nginx", "monitoring", "cert-manager", "autoscaler"} <= slugs


async def test_cycle_cluster(client):
    espace_id = await _espace_demo(client)
    cid = await _creer_cluster(client, espace_id, "k8s-prod")

    r = await client.get(f"/v1/kubernetes/{cid}")
    assert r.status_code == 200
    cluster = r.json()
    assert cluster["espaceId"] == espace_id
    assert cluster["version"] == "1.32.2"
    assert cluster["controlPlane"]["mode"] == "single"
    assert cluster["pools"][0]["nom"] == "workers"

    r = await client.get(f"/v1/kubernetes/{cid}/kubeconfig")
    assert r.status_code == 200
    kube = r.json()
    assert kube["utilisateur"] == "admin"
    assert f"https://{cid}.k8s.synelia.cloud:6443" in kube["contenu"]

    r = await client.post(f"/v1/kubernetes/{cid}/mise-a-jour", json={"version": "1.33.0"})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/kubernetes/{cid}")
    assert r.json()["version"] == "1.33.0"


async def test_creer_cluster_nom_deja_pris(client):
    espace_id = await _espace_demo(client)
    nom = "k8s-dup"
    await _creer_cluster(client, espace_id, nom)
    r = await client.post("/v1/kubernetes", json=_corps_cluster(espace_id, nom))
    assert r.status_code == 409 and r.json()["erreur"]["code"] == "nom_deja_pris"


async def test_pools_cycle(client):
    espace_id = await _espace_demo(client)
    cid = await _creer_cluster(client, espace_id, "k8s-pools")

    corps = {"nom": "gpu", "nodes": 1, "flavor": "large", "type": "gpu"}
    r = await client.post(f"/v1/kubernetes/{cid}/pools", json=corps)
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/kubernetes/{cid}/pools")
    noms = [p["nom"] for p in r.json()]
    assert "gpu" in noms

    r = await client.patch(f"/v1/kubernetes/{cid}/pools/gpu", json={**corps, "nodes": 3})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/kubernetes/{cid}/pools")
    gpu = next(p for p in r.json() if p["nom"] == "gpu")
    assert gpu["nodes"] == 3

    r = await client.delete(f"/v1/kubernetes/{cid}/pools/gpu", params={"confirmation": "mauvais"})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "confirmation_invalide"
    r = await client.delete(f"/v1/kubernetes/{cid}/pools/gpu", params={"confirmation": "gpu"})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/kubernetes/{cid}/pools")
    assert all(p["nom"] != "gpu" for p in r.json())


async def test_modules_cluster(client):
    espace_id = await _espace_demo(client)
    cid = await _creer_cluster(client, espace_id, "k8s-modules")
    r = await client.put(
        f"/v1/kubernetes/{cid}/modules", json={"modules": ["monitoring", "autoscaler"]}
    )
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/kubernetes/{cid}")
    assert set(r.json()["modules"]) == {"monitoring", "autoscaler"}


async def test_supprimer_cluster_confirmation(client):
    espace_id = await _espace_demo(client)
    cid = await _creer_cluster(client, espace_id, "k8s-a-supprimer")
    r = await client.delete(f"/v1/kubernetes/{cid}", params={"confirmation": "mauvais"})
    assert r.status_code == 422
    r = await client.delete(f"/v1/kubernetes/{cid}", params={"confirmation": "k8s-a-supprimer"})
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get("/v1/kubernetes")
    assert all(c["nom"] != "k8s-a-supprimer" for c in r.json()["donnees"])


def test_mapper_statut_magnum():
    from synelia.modules.kubernetes.service import _mapper_statut_magnum

    assert _mapper_statut_magnum("CREATE_IN_PROGRESS") == "provisioning"
    assert _mapper_statut_magnum("CREATE_COMPLETE") == "running"
    assert _mapper_statut_magnum("CREATE_FAILED") == "degraded"
    assert _mapper_statut_magnum("UPDATE_IN_PROGRESS") == "updating"
    assert _mapper_statut_magnum("UPDATE_COMPLETE") == "running"
    assert _mapper_statut_magnum("UPDATE_FAILED") == "degraded"
    # `DELETE_COMPLETE` = Magnum ne connaît plus du tout le cluster (jamais créé pour de vrai,
    # ou supprimé hors bande) : `degraded` est l'état sincère, pas `None` (qui laissait la
    # ressource figée `provisioning` indéfiniment — bug réel trouvé sur `paas-shared-cluster2`).
    assert _mapper_statut_magnum("DELETE_COMPLETE") == "degraded"


async def test_reconciliation_statut_cluster(client, monkeypatch):
    # `POST /kubernetes` marque son travail `done` en ~2 s sans attendre l'aboutissement réel
    # côté Magnum (correct : un provisioning réel prend plusieurs minutes) — mais rien ne
    # rafraîchissait plus jamais l'état depuis l'amont ensuite : `GET /kubernetes/{id}` restait
    # figé sur `provisioning` indéfiniment. On force ici un statut amont non terminal à la
    # création (comme un vrai `CREATE_IN_PROGRESS` juste après soumission à Magnum), puis on
    # vérifie qu'une lecture ultérieure, une fois l'amont « terminé », rafraîchit bien la DB.
    # `corriger_amont` patch SIMULÉ + RÉEL : sur lab, `amont()` renvoie `MagnumOpenStack`,
    # un patch du seul `MagnumSimule` serait sans effet (faux-positif).
    from synelia.modules.kubernetes import service as k8s_service

    original_creer = k8s_service.MagnumSimule.creer_cluster

    def _creer_cluster_en_cours(self, **kw):
        r = original_creer(self, **kw)
        r["statut"] = "CREATE_IN_PROGRESS"
        return r

    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "creer_cluster",
        _creer_cluster_en_cours,
    )
    # Sans ce patch, le stub par défaut (`cluster_statut` → `CREATE_COMPLETE`) ferait basculer
    # le cluster dès la première lecture qui suit la création — on veut d'abord observer qu'il
    # reste `provisioning` tant que l'amont l'est réellement.
    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "cluster_statut",
        lambda self, cluster_id: "CREATE_IN_PROGRESS",
    )
    # Bornes du sondage de la dernière étape (`ExecuteurK8sCreate.etape`, index final) réduites
    # à quelques dizaines de ms : sans cela, `cluster_statut` restant `CREATE_IN_PROGRESS` en
    # permanence ici ferait attendre le test toute la fenêtre réelle (`_DELAI_CREATION_MAX_S`).
    monkeypatch.setattr(k8s_service, "_DELAI_CREATION_MAX_S", 0.05)
    monkeypatch.setattr(k8s_service, "_DELAI_CREATION_SONDE_S", 0.01)

    espace_id = await _espace_demo(client)
    r = await client.post("/v1/kubernetes", json=_corps_cluster(espace_id, "k8s-reconcile"))
    assert r.status_code == 202, r.text

    r = await client.get("/v1/kubernetes")
    cluster = next(c for c in r.json()["donnees"] if c["nom"] == "k8s-reconcile")
    assert cluster["statut"] == "provisioning"
    cid = cluster["id"]

    # Toujours en cours côté amont : une relecture ne doit rien changer.
    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "cluster_statut",
        lambda self, cluster_id: "CREATE_IN_PROGRESS",
    )
    r = await client.get(f"/v1/kubernetes/{cid}")
    assert r.status_code == 200 and r.json()["statut"] == "provisioning"

    # L'amont a maintenant terminé : la lecture doit rafraîchir le statut en base.
    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "cluster_statut",
        lambda self, cluster_id: "CREATE_COMPLETE",
    )
    r = await client.get(f"/v1/kubernetes/{cid}")
    assert r.status_code == 200 and r.json()["statut"] == "running"

    # La ressource a bien été persistée à jour, pas seulement renvoyée une fois.
    r = await client.get("/v1/kubernetes", params={"statut": "running"})
    assert any(c["id"] == cid for c in r.json()["donnees"])


async def test_reconciliation_cluster_jamais_abouti_cote_amont(client, monkeypatch):
    # Bug réel trouvé en direct (démo 2026-09-08) : `paas-shared-cluster2` était resté
    # `provisioning` 3 jours, deux `GET` consécutifs renvoyant le même statut figé en ~60 ms —
    # son `magnum_cluster_id` (secret) ne correspondait à aucun cluster Magnum réel (create
    # jamais abouti, avant le fix CAPI du 2026-09-07). `MagnumOpenStack.cluster_statut()` rend
    # alors `DELETE_COMPLETE` (Magnum ne connaît plus la ressource) : avant ce correctif,
    # `_mapper_statut_magnum` ne traduisait pas cette valeur (`None`), donc `reconcilier_statut`
    # ne touchait jamais la ligne malgré l'appel Magnum réel à chaque lecture.
    from synelia.modules.kubernetes import service as k8s_service

    original_creer = k8s_service.MagnumSimule.creer_cluster

    def _creer_cluster_en_cours(self, **kw):
        r = original_creer(self, **kw)
        r["statut"] = "CREATE_IN_PROGRESS"
        return r

    # Comme `test_reconciliation_statut_cluster` : sans ce patch de `creer_cluster`, le stub
    # par défaut renvoie `CREATE_COMPLETE` à la création, et `ExecuteurK8sCreate.terminer` (qui
    # se fie au statut retourné par la soumission, pas encore à `cluster_statut`) marquerait la
    # ressource `running` immédiatement — on ne pourrait alors jamais observer le `provisioning`
    # figé que ce test reproduit.
    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "creer_cluster",
        _creer_cluster_en_cours,
    )
    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "cluster_statut",
        lambda self, cluster_id: "CREATE_IN_PROGRESS",
    )
    # Même motif que `test_reconciliation_statut_cluster` : borner le sondage de la dernière
    # étape à quelques dizaines de ms plutôt que la fenêtre réelle (`_DELAI_CREATION_MAX_S`).
    monkeypatch.setattr(k8s_service, "_DELAI_CREATION_MAX_S", 0.05)
    monkeypatch.setattr(k8s_service, "_DELAI_CREATION_SONDE_S", 0.01)
    espace_id = await _espace_demo(client)
    r = await client.post("/v1/kubernetes", json=_corps_cluster(espace_id, "k8s-jamais-abouti"))
    assert r.status_code == 202, r.text
    r = await client.get("/v1/kubernetes")
    cluster = next(c for c in r.json()["donnees"] if c["nom"] == "k8s-jamais-abouti")
    assert cluster["statut"] == "provisioning"
    cid = cluster["id"]

    # L'amont ne connaît plus (ou n'a jamais connu) ce cluster : reconciliation attendue vers
    # un statut sincère (`degraded`), pas un `provisioning` figé indéfiniment.
    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "cluster_statut",
        lambda self, cluster_id: "DELETE_COMPLETE",
    )
    r = await client.get(f"/v1/kubernetes/{cid}")
    assert r.status_code == 200 and r.json()["statut"] == "degraded"

    # Persisté, pas seulement renvoyé une fois.
    r = await client.get("/v1/kubernetes", params={"statut": "degraded"})
    assert any(c["id"] == cid for c in r.json()["donnees"])


async def test_creation_travail_echoue_si_magnum_echoue_dans_la_fenetre(client, monkeypatch):
    # Bug réel (audit infra réelle du 2026-09-26) : `POST /kubernetes` marquait ses 5 tâches
    # `ok` et le travail `done` en ~1 s sans jamais reconsulter Magnum, y compris quand la
    # création amont échoue vite (ex. le 403 Keystone d'imbrication d'Application Credential,
    # limitation de plateforme déjà connue) — un appelant qui ne lisait que le travail concluait
    # à tort au succès ; seule une lecture ultérieure du cluster (`reconcilier_statut`)
    # révélait `degraded`. La dernière étape sonde désormais Magnum (bornée à
    # `_DELAI_CREATION_MAX_S`) avant de conclure : un échec observé pendant cette fenêtre doit
    # se refléter *directement* dans le travail (`rolled_back`), pas seulement dans le cluster.
    from synelia.modules.kubernetes import service as k8s_service

    original_creer = k8s_service.MagnumSimule.creer_cluster

    def _creer_cluster_en_cours(self, **kw):
        r = original_creer(self, **kw)
        r["statut"] = "CREATE_IN_PROGRESS"
        return r

    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "creer_cluster",
        _creer_cluster_en_cours,
    )
    # Le tout premier sondage (dans la fenêtre) constate déjà l'échec : pas besoin d'attendre
    # la borne, ni de la réduire, pour que ce test reste rapide.
    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "cluster_statut",
        lambda self, cluster_id: "CREATE_FAILED",
    )

    espace_id = await _espace_demo(client)
    r = await client.post("/v1/kubernetes", json=_corps_cluster(espace_id, "k8s-echec-rapide"))
    assert r.status_code == 202, r.text
    travail = r.json()
    assert travail["statut"] == "rolled_back", travail
    assert travail["taches"][1]["statut"] == "failed"

    r = await client.get("/v1/kubernetes")
    cluster = next(c for c in r.json()["donnees"] if c["nom"] == "k8s-echec-rapide")
    assert cluster["statut"] == "degraded"


async def test_creation_travail_reste_en_cours_si_magnum_toujours_pending(client, monkeypatch):
    # Complément du test ci-dessus : si Magnum est encore `CREATE_IN_PROGRESS` à l'expiration de
    # la fenêtre bornée (provisioning réel plausible — un vrai Heat/CAPI prend plusieurs
    # minutes), le travail ne doit ni faussement réussir (`done`) ni faussement échouer
    # (`rolled_back`) : il reste `running`, sa dernière tâche n'est pas `ok`.
    from synelia.modules.kubernetes import service as k8s_service

    original_creer = k8s_service.MagnumSimule.creer_cluster

    def _creer_cluster_en_cours(self, **kw):
        r = original_creer(self, **kw)
        r["statut"] = "CREATE_IN_PROGRESS"
        return r

    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "creer_cluster",
        _creer_cluster_en_cours,
    )
    corriger_amont(
        monkeypatch,
        k8s_service,
        "MagnumSimule",
        "MagnumOpenStack",
        "cluster_statut",
        lambda self, cluster_id: "CREATE_IN_PROGRESS",
    )
    monkeypatch.setattr(k8s_service, "_DELAI_CREATION_MAX_S", 0.05)
    monkeypatch.setattr(k8s_service, "_DELAI_CREATION_SONDE_S", 0.01)

    espace_id = await _espace_demo(client)
    r = await client.post("/v1/kubernetes", json=_corps_cluster(espace_id, "k8s-encore-pending"))
    assert r.status_code == 202, r.text
    travail = r.json()
    assert travail["statut"] == "running", travail
    assert travail["taches"][-1]["statut"] != "ok"

    r = await client.get(f"/v1/travaux/{travail['id']}")
    assert r.status_code == 200 and r.json()["statut"] == "running"

    r = await client.get("/v1/kubernetes")
    cluster = next(c for c in r.json()["donnees"] if c["nom"] == "k8s-encore-pending")
    assert cluster["statut"] == "provisioning"


async def test_lister_filtres(client):
    espace_id = await _espace_demo(client)
    await _creer_cluster(client, espace_id, "k8s-filtre")
    r = await client.get("/v1/kubernetes", params={"espaceId": espace_id, "statut": "running"})
    assert r.status_code == 200
    assert any(c["nom"] == "k8s-filtre" for c in r.json()["donnees"])


async def test_pools_depot_unique(client):
    """Régression : tous les pools (créés avec le cluster ou après) vivent dans depot_pool.

    Bug fixé : pools initiaux vivaient uniquement dans ClusterK8s.pools, pas accessibles via
    PATCH/DELETE. Pools ajoutés après vivaient dans depot_pool mais ne survivaient pas à un
    rechargement. Désormais tous passent par depot_pool (source de vérité unique)."""
    espace_id = await _espace_demo(client)
    cid = await _creer_cluster(client, espace_id, "k8s-pool-depot")

    # 1. Pools initiaux doivent être visibles et modifiables
    r = await client.get(f"/v1/kubernetes/{cid}/pools")
    assert r.status_code == 200
    pools_initiales = r.json()
    assert len(pools_initiales) == 1
    assert pools_initiales[0]["nom"] == "workers"

    # PATCH un pool créé avec le cluster : avant le fix, cela retournait 404 parce que
    # _pool() ne cherchait que dans depot_pool
    r = await client.patch(
        f"/v1/kubernetes/{cid}/pools/workers",
        json={**pools_initiales[0], "nodes": 5},
    )
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/kubernetes/{cid}/pools")
    workers = next(p for p in r.json() if p["nom"] == "workers")
    assert workers["nodes"] == 5

    # 2. Pool ajouté après : doit survivre un rechargement
    corps_gpu = {"nom": "gpu", "nodes": 1, "flavor": "large", "type": "gpu"}
    r = await client.post(f"/v1/kubernetes/{cid}/pools", json=corps_gpu)
    assert r.status_code == 202 and r.json()["statut"] == "done"

    r = await client.get(f"/v1/kubernetes/{cid}/pools")
    pools_apres_ajout = r.json()
    assert len(pools_apres_ajout) == 2
    assert any(p["nom"] == "gpu" for p in pools_apres_ajout)

    # Recharger le cluster entier : le pool "gpu" doit toujours être là (ne pas disparaître)
    r = await client.get(f"/v1/kubernetes/{cid}")
    cluster = r.json()
    assert len(cluster["pools"]) == 2
    assert any(p["nom"] == "gpu" for p in cluster["pools"])

    # 3. DELETE un pool créé initialement : avant le fix, peut-être n'aurait-il pas marché
    r = await client.delete(
        f"/v1/kubernetes/{cid}/pools/workers", params={"confirmation": "workers"}
    )
    assert r.status_code == 202 and r.json()["statut"] == "done"
    r = await client.get(f"/v1/kubernetes/{cid}/pools")
    assert len(r.json()) == 1
    assert all(p["nom"] != "workers" for p in r.json())


async def test_attendre_issue_ignore_un_inconnu_trop_tot(monkeypatch):
    from synelia.modules.kubernetes import service as k8s_service

    lus = iter(["DELETE_COMPLETE", "CREATE_COMPLETE"])

    class Pilote:
        async def statut(self, _mid):
            return next(lus)

    monkeypatch.setattr(k8s_service, "_DELAI_CREATION_SONDE_S", 0.01)
    assert await k8s_service._attendre_issue_creation(Pilote(), "x") == "CREATE_COMPLETE"


# ── ce que le socle fait réellement, et ce que le portail refuse ─────────────
class _Socle:
    """Un socle réel imité : garde les appels, et refuse l'opération nommée dans `refus`."""

    type, est_reel, pools_libres = "proxmox", True, True

    def __init__(self) -> None:
        self.appels: list[tuple] = []
        self.refus = ""

    def exiger(self, *_a) -> None: ...

    def __getattr__(self, nom):
        async def appel(*a):
            self.appels.append((nom, *a))
            if nom == self.refus:
                from synelia_kernel import erreurs

                raise erreurs.amont_indisponible("proxmox", "le socle refuse")
            return {
                "creer": {"id": "pve/100", "statut": "CREATE_COMPLETE"},
                "statut": "CREATE_COMPLETE",
                "noeuds": [
                    {"id": "a", "statut": "ACTIVE", "vcpu": 2, "cpu": 10, "ram": 40, "reseau": 1},
                    {"id": "b", "statut": "ACTIVE", "vcpu": 2, "cpu": 30, "ram": 20, "reseau": 2},
                ],
            }.get(nom)

        return appel

    def noms(self) -> list[str]:
        return [a[0] for a in self.appels if a[0] != "statut"]


async def _sur_socle(client, monkeypatch, nom: str) -> tuple[_Socle, str]:
    from importlib import import_module

    from synelia_openstack.compute import GABARITS

    socle = _Socle()

    async def pilote(_ctx, _espace):
        return socle

    for x in ("service", "router"):
        monkeypatch.setattr(import_module(f"synelia.modules.kubernetes.{x}"), "pilote_k8s", pilote)
    corps = _corps_cluster(await _espace_demo(client), nom)
    corps["pools"] = [
        {"nom": "web", "nodes": 2, "flavor": "8 vCPU · 16 Go", "type": "standard"},
        {
            "nom": "lot",
            "nodes": 1,
            "flavor": GABARITS[0]["id"],
            "type": "standard",
            "autoscale": {"min": 1, "max": 3},
        },
    ]
    r = await client.post("/v1/kubernetes", json=corps)
    assert r.status_code == 202 and r.json()["statut"] == "done", r.text
    clusters = (await client.get("/v1/kubernetes")).json()["donnees"]
    cid = next(c["id"] for c in clusters if c["nom"] == nom)
    return socle, cid


async def test_le_socle_recoit_chaque_operation(client, monkeypatch):
    socle, cid = await _sur_socle(client, monkeypatch, "k8s-socle")
    assert socle.noms() == ["creer", "regler_pool", "regler_modules"]
    spec = socle.appels[0][1]
    assert spec.version == "1.32.2" and [p.nom for p in spec.pools] == ["web"]
    assert (spec.pools[0].vcpu, spec.pools[0].ram_go) == (8, 16)
    pools = (await client.get(f"/v1/kubernetes/{cid}/pools")).json()
    assert all("autoscale" not in p for p in pools)  # aucun socle n'ajuste seul un pool

    socle.appels.clear()
    web = next(p for p in pools if p["nom"] == "web")
    r = await client.patch(f"/v1/kubernetes/{cid}/pools/web", json={**web, "nodes": 4})
    assert r.json()["statut"] == "done", r.text
    nom, mid, _, pool, connus = socle.appels[0]
    assert (nom, mid, pool.noeuds, sorted(connus)) == ("regler_pool", "pve/100", 4, ["lot", "web"])
    r = await client.delete(f"/v1/kubernetes/{cid}/pools/lot", params={"confirmation": "lot"})
    assert r.json()["statut"] == "done" and socle.noms()[-1] == "supprimer_pool"

    socle.appels.clear()
    r = await client.post(f"/v1/kubernetes/{cid}/mise-a-jour", json={"version": "1.33.0"})
    assert r.json()["statut"] == "done", r.text
    etapes = ["sauvegarder", "monter_maitres", "monter_noeuds"]
    assert [x for x in socle.noms() if x in etapes] == etapes

    r = await client.put(
        f"/v1/kubernetes/{cid}/modules", json={"modules": ["cert-manager 1.21.3", "traefik"]}
    )
    assert r.json()["statut"] == "done", r.text
    assert socle.appels[-1][2:] == (["cert-manager", "traefik"], ["ingress-nginx"])

    r = await client.get(f"/v1/kubernetes/{cid}/metriques")
    valeurs = {s["metrique"]: s["points"][0]["valeur"] for s in r.json()["series"]}
    assert valeurs == {"cpu": 20, "ram": 30, "reseau_entrant": 3} and len(r.json()["noeuds"]) == 2
    r = await client.get(f"/v1/kubernetes/{cid}/kubeconfig")
    assert r.status_code == 424 and "KUBECONFIG-TOKEN" not in r.text


async def test_un_refus_du_socle_laisse_la_fiche_intacte(client, monkeypatch):
    socle, cid = await _sur_socle(client, monkeypatch, "k8s-refus")
    avant = (await client.get(f"/v1/kubernetes/{cid}")).json()
    base = f"/v1/kubernetes/{cid}"
    web = next(p for p in avant["pools"] if p["nom"] == "web")
    for refus, methode, chemin, corps in (
        ("monter_noeuds", "POST", "/mise-a-jour", {"version": "1.33.0"}),
        ("regler_pool", "PATCH", "/pools/web", {**web, "nodes": 9}),
        ("regler_pool", "POST", "/pools", {**web, "nom": "neuf"}),
        ("supprimer_pool", "DELETE", "/pools/web?confirmation=web", None),
        ("regler_modules", "PUT", "/modules", {"modules": []}),
    ):
        socle.refus = refus
        r = await client.request(methode, base + chemin, json=corps)
        assert r.status_code == 202 and r.json()["statut"] == "failed", (refus, r.text)
        assert "le socle refuse" in r.json()["erreur"]["message"]
        apres = (await client.get(base)).json()
        assert apres["pools"] == avant["pools"] and apres["version"] == avant["version"]
        assert apres["modules"] == avant["modules"] and apres["statut"] == "running"


async def test_module_en_echec_ne_detruit_pas_le_cluster_neuf(client, monkeypatch):
    origine = _Socle.__init__

    def init(self):
        origine(self)
        self.refus = "regler_modules"

    monkeypatch.setattr(_Socle, "__init__", init)
    socle, cid = await _sur_socle(client, monkeypatch, "k8s-sans-module")
    assert "supprimer" not in socle.noms()
    assert (await client.get(f"/v1/kubernetes/{cid}")).json()["modules"] == []


async def test_demandes_refusees_avant_tout_travail(client, monkeypatch):
    socle, cid = await _sur_socle(client, monkeypatch, "k8s-gardes")
    base = f"/v1/kubernetes/{cid}"
    web = {"nom": "web", "nodes": 2, "flavor": "8 vCPU · 16 Go", "type": "standard"}
    socle.appels.clear()
    for methode, chemin, corps, code, champ in (
        ("POST", "/mise-a-jour", {"version": "1.31.4"}, 422, "version"),  # retour en arrière
        ("POST", "/mise-a-jour", {"version": "1.34.0"}, 422, "version"),  # saute une mineure
        ("POST", "/mise-a-jour", {"version": "latest; reboot"}, 422, "version"),
        (
            "POST",
            "/mise-a-jour",
            {"version": "1.33.0", "fenetre": "2099-01-01T00:00:00Z"},
            422,
            "fenetre",
        ),
        ("PUT", "/modules", {"modules": ["rook-ceph 1.15.2"]}, 422, "modules"),
        ("POST", "/pools", {**web, "nom": "WEB"}, 409, None),
        ("POST", "/pools", {**web, "nom": "x", "nodes": 500}, 422, "nodes"),
        ("POST", "/pools", {**web, "nom": "x", "flavor": "énorme"}, 422, "flavor"),
        ("POST", "/pools", {**web, "nom": "x", "labels": ["a=$(id)"]}, 422, "labels"),
        (
            "POST",
            "/pools",
            {**web, "nom": "x", "labels": ["node-role.kubernetes.io/x=1"]},
            422,
            "labels",
        ),
        ("PATCH", "/pools/web", {**web, "nom": "autre"}, 422, "nom"),
    ):
        r = await client.request(methode, base + chemin, json=corps)
        assert r.status_code == code, (chemin, corps, r.text)
        assert champ is None or champ in r.json()["champs"]
    assert socle.noms() == []

    socle.pools_libres = False  # Magnum : la forme d'un groupe de nœuds est fixée à sa création
    r = await client.patch(f"{base}/pools/web", json={**web, "flavor": "4 vCPU · 8 Go"})
    assert r.status_code == 422 and r.json()["erreur"]["code"] == "non_porte"


async def test_une_operation_a_la_fois(client, monkeypatch):
    from synelia.modules.kubernetes import service

    _, cid = await _sur_socle(client, monkeypatch, "k8s-occupe")

    async def occupe(_ctx, _id):
        class T:
            label = "Montée de version"

        return T()

    monkeypatch.setattr(service, "_travail_actif", occupe)
    for methode, chemin, corps in (
        ("POST", "/mise-a-jour", {"version": "1.33.0"}),
        ("PUT", "/modules", {"modules": []}),
        ("DELETE", "?confirmation=k8s-occupe", None),
    ):
        r = await client.request(methode, f"/v1/kubernetes/{cid}{chemin}", json=corps)
        assert r.status_code == 409 and r.json()["erreur"]["code"] == "operation_en_cours"
