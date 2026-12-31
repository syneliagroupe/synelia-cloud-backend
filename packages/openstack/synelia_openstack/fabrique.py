"""Quel OpenStack appeler, et avec quelle connexion.

Un seul OpenStack se règle par l'environnement (`SYNELIA_OS_*`) : celui du processus. Les autres
sont déclarés par l'administrateur avec leur propre connexion (`ConfigOpenStack`) ; `sur(conf)`
désigne celui que visent les appels faits dans le bloc. La cible suit la tâche asyncio et les
fils ouverts par `asyncio.to_thread`, jamais les autres requêtes.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any

from synelia_kernel.config import reglages

_instances: dict[type, Any] = {}

# Sans timeout explicite, keystoneauth1/requests attend indéfiniment une réponse : une seule
# connexion TCP bloquée (constaté en direct — un `stop_server` resté accroché a gelé tout le
# process, toutes les requêtes HTTP confondues, jusqu'au redémarrage manuel du conteneur) peut
# alors figer tout le processus (un seul worker, les appels amont sont synchrones). Chaque appel
# HTTP individuel vers l'amont (Nova/Neutron/Cinder/Keystone) est déjà bref : `wait_for_server` et
# consorts répètent de courtes requêtes en boucle, pas une seule requête tenue ouverte longtemps.
_TIMEOUT_API_S = 45


@dataclass(frozen=True)
class ConfigOpenStack:
    """La connexion d'administration d'un OpenStack déclaré sur sa ligne Backend."""

    auth_url: str
    application_credential_id: str
    application_credential_secret: str = field(repr=False)
    region: str = "RegionOne"
    verifier_tls: bool = True


_vise: ContextVar[ConfigOpenStack | None] = ContextVar("openstack_vise", default=None)


@contextmanager
def sur(conf: ConfigOpenStack | None) -> Iterator[None]:
    """Vise cet OpenStack dans le bloc ; `None` : celui du processus."""
    jeton = _vise.set(conf)
    try:
        yield
    finally:
        _vise.reset(jeton)


class Epingle:
    """Un pilote dont chaque méthode vise toujours le même OpenStack, d'où qu'on l'appelle."""

    def __init__(self, pilote: Any, conf: ConfigOpenStack | None) -> None:
        self._pilote, self.conf = pilote, conf

    def __getattr__(self, nom: str) -> Any:
        attr = getattr(self._pilote, nom)
        if not callable(attr):
            return attr

        def appel(*args: Any, **kw: Any) -> Any:
            with sur(self.conf):
                return attr(*args, **kw)

        return appel


def cible_visee() -> ConfigOpenStack | None:
    """La connexion propre de l'OpenStack visé ; `None` : celui du processus."""
    return _vise.get()


def epingler(pilote: Any) -> Any:
    """Ce pilote, tenu à l'OpenStack visé en ce moment."""
    return Epingle(pilote, _vise.get())


def mode() -> str:
    if _vise.get() is not None:
        return "openstack"
    r = reglages()
    if r.fournisseur == "openstack" and (r.os_cloud or r.os_auth_url):
        return "openstack"
    return "simule"


def fournisseur[T](simule: type[T], reel: type[T]) -> T:
    """Choisit l'implémentation selon la configuration ; une instance par classe."""
    cls = reel if mode() == "openstack" else simule
    if cls not in _instances:
        _instances[cls] = cls()
    return _instances[cls]


def _ouvrir(**options: Any) -> Any:
    # `load_envvars=False` : jamais les OS_* du shell, une credential ne doit pas recevoir de scope.
    import openstack  # type: ignore[import-not-found]  # paresseux : openstacksdk est un extra
    from urllib3.util import Retry

    c = openstack.connect(
        load_yaml_config=False, load_envvars=False, api_timeout=_TIMEOUT_API_S, **options
    )
    # Une lecture perdue se relit : sans cela, une seule réponse trop lente pendant les minutes
    # d'attente d'un serveur défait toute la création (constaté sur une restauration de base).
    # Jamais une écriture : rejouée, elle créerait deux fois.
    for adaptateur in c.session.session.adapters.values():
        adaptateur.max_retries = Retry(total=1, status=0, redirect=False, allowed_methods={"GET"})
    return c


def cible_auth() -> dict[str, Any]:
    """`auth_url`, région et TLS de l'OpenStack visé, pour ouvrir une session sous un autre compte."""
    if conf := _vise.get():
        return {
            "auth_url": conf.auth_url,
            "region_name": conf.region,
            "verify": conf.verifier_tls,
        }
    r = reglages()
    return {"auth_url": r.os_auth_url, "region_name": r.os_region}


def _surcharger(conn: Any) -> Any:
    """Adresses de service imposées par l'environnement : celles du seul OpenStack du processus."""
    if _vise.get() is None:
        for service, url in reglages().os_endpoint_overrides.items():
            conn.config.config[f"{service}_endpoint_override"] = url
    return conn


def connexion() -> Any:
    """Connexion d'administration à l'OpenStack visé."""
    return _connexion(_vise.get())


@lru_cache
def _connexion(conf: ConfigOpenStack | None) -> Any:
    r = reglages()
    if conf is None and r.os_cloud:
        import openstack  # type: ignore[import-not-found]

        return _surcharger(
            openstack.connect(cloud=r.os_cloud, region_name=r.os_region, api_timeout=_TIMEOUT_API_S)
        )
    if conf is not None:
        ident, secret = conf.application_credential_id, conf.application_credential_secret
    else:
        ident, secret = r.os_application_credential_id, r.os_application_credential_secret
    return _surcharger(
        _ouvrir(
            auth_type="v3applicationcredential",
            application_credential_id=ident,
            application_credential_secret=secret,
            **cible_auth(),
        )
    )


def connexion_magnum() -> Any:
    """OpenStack pour Magnum (create/delete cluster) — mot de passe si configuré.

    Un OpenStack déclaré n'a que son *application credential* : Magnum crée des trusts, il la
    faut donc sans restriction (`--unrestricted`, cf. docs/runbooks/lab-openstack.md)."""
    r = reglages()
    if _vise.get() is None and r.magnum_os_username and r.magnum_os_password:
        return _connexion_magnum()
    return connexion()


@lru_cache
def _connexion_magnum() -> Any:
    r = reglages()
    return _surcharger(
        _ouvrir(
            auth_type="password",
            username=r.magnum_os_username,
            password=r.magnum_os_password,
            project_name=r.magnum_os_project_name,
            user_domain_name=r.magnum_os_user_domain_name,
            project_domain_name=r.magnum_os_project_domain_name,
            interface="internal",
            **cible_auth(),
        )
    )


def connexion_avec(application_credential_id: str, secret: str) -> Any:
    """Connexion scellée au projet d'un Espace Cloud, par son *application credential*."""
    return _surcharger(
        _ouvrir(
            auth_type="v3applicationcredential",
            application_credential_id=application_credential_id,
            application_credential_secret=secret,
            **cible_auth(),
        )
    )


# Service Keystone -> capacités du portail qui en dépendent.
_SERVICES = {
    "load-balancer": ("lb", "lb.algo_avance"),
    # Nom officiel du type : `has_service` ne connaît pas l'alias `container-infra`.
    "container-infrastructure-management": ("k8s",),
    "block-storage": ("volume_detache",),
}
_SANS_RESEAU_EXTERNE = ("ip_dediee", "ip_a_chaud", "vpn")


def releve() -> dict[str, Any]:
    """Ce que cet OpenStack offre vraiment : ses services absents, traduits en capacités, et le
    nombre de gabarits publics. Lève si la connexion est refusée."""
    c = connexion()
    absentes = [
        cap for service, caps in _SERVICES.items() if not c.has_service(service) for cap in caps
    ]
    if next(iter(c.network.networks(is_router_external=True)), None) is None:
        absentes += _SANS_RESEAU_EXTERNE
    gabarits = sum(1 for f in c.compute.flavors() if f.is_public)
    return {"absentes": absentes, "gabarits": gabarits}
