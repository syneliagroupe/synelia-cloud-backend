"""Configuration : chaque variable typée et validée au démarrage (pydantic-settings)."""

from __future__ import annotations

import os
from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _url_base_par_defaut() -> str:
    # Sur Vercel seul /tmp est inscriptible : la base SQLite y vit, éphémère par instance.
    if os.environ.get("VERCEL"):
        return "sqlite+aiosqlite:////tmp/synelia.sqlite3"
    return "sqlite+aiosqlite:///./synelia.sqlite3"


class Reglages(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SYNELIA_", env_file=".env", extra="ignore")

    env: Literal["local", "test", "preview", "production"] = "local"
    nom: str = "Synelia Cloud — API"
    version: str = "1.0.0"
    prefixe_api: str = "/v1"
    docs_actives: bool = True
    url_publique: str = "http://localhost:4000"
    url_frontend: str = "http://localhost:3000"
    cors_origines: list[str] = Field(default_factory=lambda: ["*"])

    database_url: str = Field(default_factory=_url_base_par_defaut)
    echo_sql: bool = False
    rls_active: bool = True

    # Jetons : EdDSA (Ed25519). Sans clé fournie, une clé est dérivée du secret (dev) ;
    # en production, SYNELIA_JWT_CLE_PRIVEE (PEM) est attendue.
    secret: str = "changez-moi-en-production"
    jwt_cle_privee: str | None = None
    jwt_emetteur: str = "https://api.synelia.cloud"
    acces_duree_s: int = 900
    rafraichissement_duree_s: int = 30 * 24 * 3600
    emprunt_duree_s: int = 1800

    cle_maitre: str | None = None  # base64 32 octets ; dérivée de `secret` sinon

    # Orchestration et amont
    temporal_adresse: str | None = None
    temporal_espace: str = "default"
    valkey_url: str | None = None
    fournisseur: Literal["simule", "openstack"] = "simule"
    # e2e : tout backend déclaré (Proxmox compris) tourne sur les pilotes simulés, avec les
    # capacités de son vrai type. Sans effet hors du mode simulé.
    simuler_socles: bool = False
    os_cloud: str | None = None
    os_auth_url: str | None = None
    os_application_credential_id: str | None = None
    os_application_credential_secret: str | None = None
    os_region: str = "RegionOne"
    os_endpoint_overrides: dict[str, str] = Field(default_factory=dict)
    # Magnum/CAPI : la création de cluster exige de poser des application credentials
    # imbriquées — interdit quand le backend s'authentifie déjà via une AC Keystone.
    # Quand ces champs sont renseignés, `MagnumOpenStack` utilise un mot de passe
    # (compte de service admin ou dédié) pour create/delete cluster uniquement.
    magnum_os_username: str | None = None
    magnum_os_password: str | None = None
    magnum_os_project_name: str = "admin"
    magnum_os_user_domain_name: str = "Default"
    magnum_os_project_domain_name: str = "Default"
    # k3s CAPI sur ctrl1 : repli kubeconfig par cluster (`{stack_id}-kubeconfig`).
    capi_management_ssh_host: str | None = None
    capi_management_ssh_user: str = "root"
    capi_management_ssh_password: str | None = None
    simulation_duree_etape_ms: int = 0

    # Zone VPS partagée (web_hebergement) : un unique Espace Cloud « plateforme » (org_id
    # NULL, jamais visible depuis /espaces côté client), réseau + load balancer Octavia
    # partagés par toutes les VM d'hébergement (routage L7 par Host()) — voir
    # `espaces.service.semer_zone_vps`/`depot_plateforme` et
    # `web_hebergement.service.zone_vps_secrets`. `vps_zone_org_id` ne sert plus qu'à sceller
    # l'organisation admin le temps d'un provisioning initial (repli sans bootstrap manuel,
    # cf. `semer_zone_vps`) ; une fois la ligne créée elle devient org-less, cette variable
    # n'est alors plus consultée.
    vps_zone_espace_id: str | None = None
    vps_zone_org_id: str | None = None
    # Backend (id de `/admin/backends`) où provisionner la zone la première fois ; vide : le
    # socle du processus. Sans effet sur une zone qui existe déjà.
    vps_zone_backend_id: str | None = None
    # LB Octavia partagé (lab) : non créé par `ExecuteurEspaceCreate`, posé à la main une fois.
    vps_zone_lb_id: str | None = None
    vps_zone_lb_listener_id: str | None = None
    # IP flottante du LB partagé, jointe par l'edge dev01 pour les domaines clients.
    vps_zone_lb_fip: str | None = None
    # Coût infra indicatif (FCFA / vCPU-mois) pour la marge par socle.
    cout_infra_vcpu_mois: int = 12000

    # Cycle mensuel et relances lancés par l'horloge du worker (`synelia.planification`) : écrit
    # aux clients, donc activé explicitement. `synelia planification` montre d'abord l'aperçu.
    facturation_auto: bool = False
    # Prix mensuel HT (FCFA) d'une instance de base managée, disque en sus, par palier :
    # `{"s1": 9000, "m1": 24000}`. Un palier absent est relevé sans être facturé. Une valeur posée
    # vaut pour tout mois pas encore facturé, jours déjà écoulés compris.
    prix_bases: dict[str, int] = Field(default_factory=dict)
    # Bloc émetteur du PDF de facture, une entrée par ligne : raison sociale, adresse, RCCM,
    # compte contribuable. Une facture remise à un client doit porter ces mentions.
    facture_emetteur: list[str] = Field(default_factory=lambda: ["Synelia Cloud"])

    # Passerelle OpenVPN créée avec chaque Espace (`espaces.openvpn`, étape `espace.create`).
    openvpn_actif: bool = True
    openvpn_image_id: str | None = None
    openvpn_flavor_id: str | None = None
    openvpn_dev01_firewall: bool = False
    openvpn_dev01_public_host: str | None = None
    openvpn_dev01_ssh_host: str = "dev01.ovh.smile.ci"
    openvpn_dev01_ssh_key_path: str | None = None
    openvpn_dev01_firewall_script: str | None = None

    # Web Cloud SFTP : port TCP public sur dev01 → VM:2222 (atmoz/sftp). Réutilise la clé SSH
    # dev01 d'OpenVPN ; peut aussi s'activer implicitement si `openvpn_dev01_firewall` est vrai.
    web_sftp_dev01_firewall: bool = False
    web_sftp_dev01_firewall_script: str | None = None

    # Audit : ancrage quotidien hors-rôle (SYNELIA_AUDIT_ANCRAGE_EMAIL), cf. `synelia.audit.ancrer`
    # et §3 de docs/PLAN-ARCHITECTURE-SUITE.md. Optionnelle : sans elle, seul le journal
    # structuré (`audit.ancrage`, logs Docker) sert d'ancrage — pas d'adresse inventée ici.
    audit_ancrage_email: str | None = None

    # Amorçage
    seed_admin_email: str | None = "admin@synelia.cloud"
    seed_admin_mot_de_passe: str | None = "Synelia!2026"
    seed_organisation: str = "Synelia (démo)"
    seed_demo: bool = True
    # Services managés (`/services`) ouverts à la commande, par slug du catalogue. Vide : tous
    # fermés, parce que souscrire n'installe rien. N'ouvrir un slug que si son installation est
    # réellement assurée. Sans objet dans la démo simulée, où tout est ouvert.
    services_ouverts: list[str] = Field(default_factory=list)
    # Démo multi-socle (`synelia.graine`) posée au démarrage d'une base neuve.
    graine_demo: bool = False

    # Enregistrements DNS posés à chaque commande de domaine (zone OVH) — apex vers l'entrée
    # publique du lab, wildcard vers le vhost edge (Octavia/Apache). Désactiver en vidant l'une
    # des deux valeurs.
    domaine_dns_entree_a: str | None = None
    domaine_dns_entree_wildcard_cname: str | None = "dev01.ovh.smile.ci"
    # Domaine par défaut des environnements et aperçus de branche (`<nom>.<domaine>`).
    domaine_apps_defaut: str = "synelia.app"

    @property
    def est_sqlite(self) -> bool:
        return self.database_url.startswith("sqlite")

    @property
    def est_postgres(self) -> bool:
        return "postgres" in self.database_url


@lru_cache
def reglages() -> Reglages:
    return Reglages()
