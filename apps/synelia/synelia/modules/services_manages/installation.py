"""Installation réelle des services managés, par les installateurs du Web Cloud.

Un service installé n'est pas une seconde façon d'installer : c'est un site (`web_site`) ou un
drive (`web_drive`) ordinaire sur l'hébergement web du domaine commandé, visible et gérable
aussi depuis le Web Cloud. La souscription garde seulement lequel, dans ses secrets."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from synelia_contract import modeles as m
from synelia_db.modeles import Travail
from synelia_kernel import erreurs

from synelia.deps.contexte import Contexte
from synelia.modules.web_drive import service as drive
from synelia.modules.web_hebergement import service as web

# slug → (type de site, premier label de l'hôte). Drive a son propre objet. `matomo` n'est pas
# libre : `application_pour_site` reconnaît l'application à ce label.
_SITES = {
    "wordpress": ("wordpress", "blog"),
    "prestashop": ("prestashop", "boutique"),
    "analytics-web": ("php", "matomo"),
}
INSTALLABLES = frozenset({*_SITES, "drive-pro"})
# Les images suivent leur branche stable : seule l'application installée connaît sa version.
_VERSION = {
    "wordpress": ("WP", """php -r 'include "wp-includes/version.php"; echo $wp_version;'"""),
    "prestashop": ("PS", "printenv PS_VERSION"),
    "analytics-web": ("Matomo", "printenv MATOMO_VERSION"),
    "drive-pro": ("Nextcloud", "printenv NEXTCLOUD_VERSION"),
}
_PALIER_DRIVE = {"starter": "starter", "business": "business", "entreprise": "business"}

ETAPES = [
    {"nom": "Installer l'application sur l'hébergement web", "dureeS": 60},
    {"nom": "Router le domaine vers l'application", "dureeS": 10},
    {"nom": "Vérifier que l'application répond", "dureeS": 90},
]


def _executeurs(type_: str) -> tuple[Any, Any, int]:
    """(installe, retire, étape de l'installateur qui route le domaine)."""
    if type_ == "web_drive":
        return drive.ExecuteurDriveActivate(), drive.ExecuteurDriveDesactiver(), 1
    return web.ExecuteurSiteInstaller(), web.ExecuteurSiteSupprimer(), 2


async def preparer(
    ctx: Contexte,
    corps: m.SouscriptionService,
    hebergement: m.Hebergement,
    palier: dict[str, Any],
) -> tuple[str, m.SiteWeb | m.Drive]:
    """Inscrit le site ou le drive à installer ; refuse un hôte déjà occupé."""
    domaine = corps.domaine or ""
    if corps.catalogSlug == "drive-pro":
        await drive.depot.exiger_nom_libre(ctx, domaine)
        d = drive.construire_drive(domaine, _PALIER_DRIVE[corps.palier], corps.sieges)
        d.prixSiege = palier["prixSiege"]
        await drive.depot.creer(ctx, d)
        return "web_drive", d
    type_, label = _SITES[corps.catalogSlug]
    hote = f"{label}.{domaine}"
    if await web.depot_sites.tous(ctx, filtre=lambda s: s.hote == hote and s.statut != "suspendu"):
        raise erreurs.conflit(f"« {hote} » porte déjà une application.")
    creation = m.SiteWebCreation.model_validate({"hote": hote, "type": type_, "ssl": True})
    site = web.construire_site(ctx, hebergement.id, creation)
    await web.depot_sites.creer(ctx, site)
    return "web_site", site


async def enfant(ctx: Contexte, secrets: dict[str, str]) -> m.SiteWeb | m.Drive | None:
    """Le site ou le drive de cette souscription ; `None` s'il a été retiré depuis le Web Cloud,
    ou pour une souscription d'avant l'installation réelle."""
    type_, _, id_ = secrets.get("installation", "").partition(":")
    if not id_:
        return None
    return await (drive.depot if type_ == "web_drive" else web.depot_sites).trouver(ctx, id_)


async def _deleguer(ctx: Contexte, travail: Travail, id_: str, appel: Any, *args: Any) -> Any:
    """Joue une méthode d'exécuteur du Web Cloud sur l'enfant, en partageant le contexte."""
    vue = SimpleNamespace(cible_id=id_, contexte=travail.contexte)
    try:
        return await appel(ctx, vue, *args)
    finally:
        travail.contexte = vue.contexte


async def etape(ctx: Contexte, travail: Travail, installation: str, index: int) -> str | None:
    type_, _, id_ = installation.partition(":")
    installer, _, route = _executeurs(type_)
    if index < 2:
        return await _deleguer(ctx, travail, id_, installer.etape, (0, route)[index], "")
    if type_ == "web_drive":
        hote = (await drive.depot.obtenir(ctx, id_)).hote
        hebergement_id = (await drive.depot.secrets(ctx, id_))["hebergement_id"]
    else:
        site = await web.depot_sites.obtenir(ctx, id_)
        hote, hebergement_id = site.hote, site.hebergementId
    await web.attendre_reponse(ctx, hebergement_id, hote)
    # Ici et non dans `terminer` : une publication ratée doit être défaite comme le reste.
    await _deleguer(ctx, travail, id_, installer.terminer)
    return f"{hote} répond"


async def version(ctx: Contexte, slug: str, installe: m.SiteWeb | m.Drive) -> str | None:
    """« WP 6.9 », lu dans le conteneur ; `None` s'il ne répond pas (simple affichage)."""
    if isinstance(installe, m.Drive):
        hebergement_id = (await drive.depot.secrets(ctx, installe.id))["hebergement_id"]
    else:
        hebergement_id = installe.hebergementId
    nom, commande = _VERSION[slug]
    try:
        vps = await web.acces_vps(ctx, hebergement_id)
        lue = (await vps.executer(web.commande_dans_site(installe.id, commande))).strip()
    except Exception:  # noqa: BLE001 — SSH, agent invité ou conteneur
        return None
    return f"{nom} {lue}" if lue and len(lue) < 20 else None


async def defaire(ctx: Contexte, travail: Travail, installation: str, index: int) -> None:
    type_, _, id_ = installation.partition(":")
    await _deleguer(ctx, travail, id_, _executeurs(type_)[0].compenser, index)


async def retirer(ctx: Contexte, travail: Travail, installation: str) -> None:
    type_, _, id_ = installation.partition(":")
    await _deleguer(ctx, travail, id_, _executeurs(type_)[1].terminer)


async def identifiants(ctx: Contexte, installe: m.SiteWeb | m.Drive) -> dict[str, str] | None:
    """Le compte administrateur né de l'installation, si l'application en crée un."""
    if isinstance(installe, m.Drive):
        s = await drive.depot.secrets(ctx, installe.id)
        mdp, utilisateur, chemin = s.get("admin_mdp"), s.get("admin_utilisateur", "admin"), ""
    elif installe.type == "prestashop":
        mdp = (await web.depot_sites.secrets(ctx, installe.id)).get("mot_de_passe")
        utilisateur = f"admin@{installe.hote}"
        chemin = f"{web.dossier_admin_prestashop(installe.id)}/"
    else:
        return None
    if not mdp:
        return None
    return {
        "utilisateur": utilisateur,
        "motDePasse": mdp,
        "url": f"https://{installe.hote}/{chemin}",
    }
