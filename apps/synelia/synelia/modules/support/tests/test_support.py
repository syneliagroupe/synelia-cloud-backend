"""Tests du support client_org : KB, pièces, cycle de vie d'un ticket."""

import base64

PUB = {"Authorization": ""}


async def _creer_ticket(client_org, sujet="Problème VM") -> dict:
    r = await client_org.post(
        "/v1/support/tickets",
        json={"sujet": sujet, "gravite": "majeure", "contenu": "Ma VM ne démarre pas."},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def test_kb_liste(client_org):
    r = await client_org.get("/v1/support/base-connaissances", headers=PUB)
    assert r.status_code == 200, r.text
    assert r.json()["pagination"]["total"] == 6


async def test_kb_article(client_org):
    r = await client_org.get("/v1/support/base-connaissances/kb-01", headers=PUB)
    assert r.status_code == 200
    assert r.json()["titre"] == "Créer son premier Espace Cloud"
    r = await client_org.get("/v1/support/base-connaissances/inconnu", headers=PUB)
    assert r.status_code == 404


async def test_piece(client_org):
    contenu = base64.b64encode(b"contenu du fichier").decode()
    r = await client_org.post(
        "/v1/support/pieces",
        json={
            "nom": "capture.png",
            "typeMime": "image/png",
            "tailleOctets": 20,
            "contenuBase64": contenu,
        },
    )
    assert r.status_code == 201, r.text
    url = r.json()["url"]
    r = await client_org.get(url[url.index("/v1/") :])
    assert r.status_code == 200 and r.content == b"contenu du fichier"
    assert r.headers["content-disposition"].startswith("attachment")


async def test_piece_trop_grosse(client_org):
    contenu = base64.b64encode(b"x" * (11 * 1024 * 1024)).decode()
    r = await client_org.post(
        "/v1/support/pieces",
        json={
            "nom": "gros.bin",
            "typeMime": "application/octet-stream",
            "tailleOctets": 11 * 1024 * 1024,
            "contenuBase64": contenu,
        },
    )
    assert r.status_code == 422


async def test_cycle_ticket(client_org):
    t = await _creer_ticket(client_org)
    tid = t["id"]
    assert t["statut"] == "ouvert" and t["gravite"] == "majeure"

    r = await client_org.get("/v1/support/tickets")
    assert r.status_code == 200
    assert r.json()["pagination"]["total"] == 1

    r = await client_org.get(f"/v1/support/tickets/{tid}")
    assert r.status_code == 200
    assert r.json()["numero"] == t["numero"]

    r = await client_org.patch(f"/v1/support/tickets/{tid}", json={"statut": "attente_client"})
    assert r.status_code == 200, r.text
    assert r.json()["statut"] == "attente_client"

    r = await client_org.post(
        f"/v1/support/tickets/{tid}/messages", json={"contenu": "J'ai redémarré, ça marche."}
    )
    assert r.status_code == 201, r.text
    assert len(r.json()["messages"]) == 2
    # Une réponse client lève l'attente : l'horloge SLA doit reprendre (le statut ne
    # doit pas rester bloqué sur "attente_client", sinon slaRestantMin resterait
    # indéfiniment absent malgré la réponse du client).
    assert r.json()["statut"] == "en_cours"
    assert r.json()["slaRestantMin"] is not None

    r = await client_org.post(
        f"/v1/support/tickets/{tid}/escalade", json={"motif": "Impact production"}
    )
    assert r.status_code == 200, r.text
    assert any("Escalade demandée" in m["contenu"] for m in r.json()["messages"])

    r = await client_org.post(f"/v1/support/tickets/{tid}/escalade", json={"motif": "Encore"})
    assert r.status_code == 409

    r = await client_org.post(
        f"/v1/support/tickets/{tid}/messages", json={"contenu": "Réglé.", "cloture": True}
    )
    assert r.json()["statut"] == "resolu" and "slaRestantMin" not in r.json()


async def test_verification_sans_auth_interdite(client_org):
    # `/support/tickets` liste les tickets d'une organisation : sans jeton, l'API doit
    # refuser plutôt que renvoyer une liste vide (silence indiscernable d'une fuite).
    r = await client_org.get("/v1/support/tickets", headers=PUB)
    assert r.status_code == 401


async def _en_admin(c) -> dict[str, str]:
    """Connecte l'équipe Synelia sur le même client ; rend les en-têtes du client à rétablir."""
    entetes = {k: c.headers[k] for k in ("Authorization", "X-Organisation-Id")}
    del c.headers["X-Organisation-Id"]
    await c.connecter()
    return entetes


async def _piece(c, contenu: bytes, nom: str = "trace.txt") -> str:
    r = await c.post(
        "/v1/support/pieces",
        json={
            "nom": nom,
            "typeMime": "text/plain",
            "tailleOctets": len(contenu),
            "contenuBase64": base64.b64encode(contenu).decode(),
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def test_note_interne_invisible_du_client(client_org):
    tid = (await _creer_ticket(client_org))["id"]
    client = await _en_admin(client_org)
    # Même quand l'équipe agit au nom de l'organisation cliente.
    client_org.headers["X-Organisation-Id"] = client["X-Organisation-Id"]
    piece = await _piece(client_org, b"analyse", "secret-interne.txt")
    r = await client_org.post(
        f"/v1/admin/tickets/{tid}/messages",
        json={"contenu": "SECRET-INTERNE", "interne": True, "pieces": [piece]},
    )
    assert r.status_code == 201, r.text
    assert r.json()["messages"][-1]["auteur"].endswith("(note interne)")
    # Une note ne vaut pas première réponse.
    assert r.json()["slaRestantMin"] <= 120
    admin = dict(client_org.headers)

    client_org.headers.update(client)
    r = await client_org.post(f"/v1/support/tickets/{tid}/messages", json={"contenu": "Alors ?"})
    assert len(r.json()["messages"]) == 2
    for chemin in (
        "/v1/support/tickets",
        f"/v1/support/tickets/{tid}",
        f"/v1/organisations/{client['X-Organisation-Id']}/synthese",
        "/v1/recherche?q=interne",
        "/v1/recherche?q=secret",
        "/v1/audit",
    ):
        r = await client_org.get(chemin)
        assert r.status_code == 200, (chemin, r.text)
        assert "secret-interne" not in r.text.lower(), chemin
    assert (await client_org.get(f"/v1/support/pieces/{piece}")).status_code == 404

    # La réponse du client a réécrit le ticket : l'équipe voit toujours la note, à sa place.
    client_org.headers["Authorization"] = admin["authorization"]
    r = await client_org.get("/v1/admin/tickets")
    ticket = next(t for t in r.json()["donnees"] if t["id"] == tid)
    assert [msg["contenu"] for msg in ticket["messages"]][1:] == ["SECRET-INTERNE", "Alors ?"]


async def test_reponse_synelia_courriel_et_piece(client_org, monkeypatch):
    from synelia_kernel import courriel

    envois = []

    async def _envoyer(adresse, *args, **kwargs):
        envois.append((adresse, args, kwargs))
        raise OSError("SMTP en panne")

    monkeypatch.setattr(courriel, "envoyer", _envoyer)
    tid = (await _creer_ticket(client_org))["id"]
    client = await _en_admin(client_org)
    r = await client_org.post(
        f"/v1/admin/tickets/{tid}/messages", json={"contenu": "Note.", "interne": True}
    )
    assert r.status_code == 201 and not envois
    piece = await _piece(client_org, b"correctif")
    r = await client_org.post(
        f"/v1/admin/tickets/{tid}/messages", json={"contenu": "Corrigé.", "pieces": [piece]}
    )
    # Une panne de messagerie ne fait pas échouer la réponse.
    assert r.status_code == 201, r.text
    assert [e[0] for e in envois] == ["org-admin@test-client.ci"]
    assert "Corrigé." not in str(envois) and envois[0][2]["bouton_url"].endswith(tid)

    client_org.headers.update(client)
    r = await client_org.get(f"/v1/support/pieces/{piece}")
    assert r.status_code == 200 and r.content == b"correctif"


async def test_piece_d_autrui_refusee(client_org):
    client = await _en_admin(client_org)
    piece = await _piece(client_org, b"prive")
    client_org.headers.update(client)
    assert (await client_org.get(f"/v1/support/pieces/{piece}")).status_code == 404
    r = await client_org.post(
        "/v1/support/tickets",
        json={"sujet": "x", "gravite": "mineure", "contenu": "x", "pieces": [piece]},
    )
    assert r.status_code == 422, r.text


async def test_piece_illisible(client_org):
    for contenu in ("pas du base64 !", ""):
        r = await client_org.post(
            "/v1/support/pieces",
            json={"nom": "a", "typeMime": "a/b", "tailleOctets": 1, "contenuBase64": contenu},
        )
        assert r.status_code == 422


def test_courriel_echappe_le_html():
    from synelia_kernel.courriel import _rendre_html

    assert "<img" not in _rendre_html("t", ["<img src=x>"], "", "")


async def test_admin_leve_la_rls_de_son_organisation(client, monkeypatch):
    # SQLite n'a pas de RLS : on vérifie au moins que `/admin/**` la lève, sans quoi l'équipe
    # ne voit sur Postgres que les tickets de sa propre organisation.
    from synelia_db import rls

    poses = []

    async def _poser(session, org_id):
        poses.append(org_id)

    monkeypatch.setattr(rls, "poser", _poser)
    assert (await client.get("/v1/admin/tickets")).status_code == 200
    assert poses[0] and not poses[-1]
    await client.get("/v1/support/tickets")
    assert poses[-1]
