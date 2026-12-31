"""Tenancy : organisation → domaine Keystone, Espace → projet + réseau + quotas + application credential."""

from __future__ import annotations

import ipaddress
import time
from typing import Any

from synelia_kernel.ids import jeton_opaque, nouvel_id


class IdentiteSimule:
    """Aucun amont : renvoie des identifiants plausibles, instantanément."""

    def creer_domaine(self, nom: str) -> str:
        return f"dom-{nouvel_id()[:8]}"

    def creer_projet(self, domaine_id: str, nom: str) -> str:
        return f"proj-{nouvel_id()[:8]}"

    def poser_quotas(self, projet_id: str, vcpu: int, ram_go: int, stockage_to: float) -> None:
        return None

    def creer_reseau(self, projet_id: str, nom: str, cidr: str) -> dict[str, Any]:
        ipaddress.ip_network(cidr)
        return {
            "reseau_id": f"net-{nouvel_id()[:8]}",
            "sous_reseau_id": f"sub-{nouvel_id()[:8]}",
            "routeur_id": f"rtr-{nouvel_id()[:8]}",
        }

    def supprimer_reseau(self, reseau_id: str, routeur_id: str) -> None:
        return None

    def creer_reseau_secondaire(self, projet_id: str | None, nom: str, cidr: str) -> dict[str, Any]:
        """Réseau interne supplémentaire au sein d'un projet déjà existant (pas de routeur)."""
        ipaddress.ip_network(cidr)
        return {"reseau_id": f"net-{nouvel_id()[:8]}", "sous_reseau_id": f"sub-{nouvel_id()[:8]}"}

    def supprimer_reseau_secondaire(self, reseau_id: str) -> None:
        return None

    def details_reseau_secondaire(self, reseau_id: str) -> dict[str, Any] | None:
        """État réel du réseau — `None` en simulation (rien à interroger)."""
        return None

    def creer_ip_flottante(self, projet_id: str | None) -> dict[str, Any]:
        return {"id": f"fip-{nouvel_id()[:8]}", "adresse": None}

    def supprimer_ip_flottante(self, ip_id: str) -> None:
        return None

    def associer_ip_flottante(self, ip_id: str, serveur_id: str) -> str | None:
        return None

    def dissocier_ip_flottante(self, ip_id: str) -> None:
        return None

    def details_ip_flottante(self, ip_id: str) -> dict[str, Any] | None:
        """État réel de l'IP flottante — `None` en simulation (rien à interroger)."""
        return None

    def creer_application_credential(
        self, projet_id: str, domaine_id: str | None = None
    ) -> dict[str, str]:
        return {"id": f"ac-{nouvel_id()[:8]}", "secret": jeton_opaque(24)}

    def supprimer_projet(self, projet_id: str) -> None:
        return None


def insister(appel: Any, *args: Any, delai_s: float = 180, **kw: Any) -> None:
    """Rejoue un refus « encore utilisé » : un load balancer supprimé juste avant garde son port
    le temps qu'Octavia le défasse."""
    fin = time.monotonic() + delai_s
    while True:
        try:
            appel(*args, **kw)
            return
        except Exception as exc:
            if type(exc).__name__ != "ConflictException" or time.monotonic() > fin:
                raise
            time.sleep(5)


class IdentiteOpenStack(IdentiteSimule):
    """openstacksdk : Keystone + Neutron + quotas Nova/Cinder/Neutron."""

    def _conn(self):
        from synelia_openstack.fabrique import connexion

        return connexion()

    def creer_domaine(self, nom: str) -> str:
        c = self._conn()
        d = c.identity.find_domain(nom) or c.identity.create_domain(name=nom, enabled=True)
        return d.id

    def creer_projet(self, domaine_id: str, nom: str) -> str:
        c = self._conn()
        p = c.identity.find_project(nom, domain_id=domaine_id) or c.identity.create_project(
            name=nom, domain_id=domaine_id, enabled=True
        )
        return p.id

    def poser_quotas(self, projet_id: str, vcpu: int, ram_go: int, stockage_to: float) -> None:
        c = self._conn()
        c.set_compute_quotas(projet_id, cores=vcpu, ram=ram_go * 1024, instances=max(10, vcpu))
        c.set_volume_quotas(projet_id, gigabytes=int(stockage_to * 1024), volumes=max(20, vcpu * 2))

    def _reseau_externe(self, c) -> Any:  # type: ignore[no-untyped-def]
        return next((n for n in c.network.networks(is_router_external=True)), None)

    def creer_reseau(self, projet_id: str, nom: str, cidr: str) -> dict[str, Any]:
        """Idempotent par nom, comme `creer_domaine`/`creer_projet` ci-dessus : un rejeu de
        l'amorçage (ex. `espaces.service._provisionner_zone_vps`, base de test éphémère où le
        projet Keystone est retrouvé mais la ligne locale qui suivait son réseau a disparu) doit
        retrouver le même réseau/routeur plutôt que d'en créer un homonyme de plus — c'est
        exactement ce qui épuisait le pool de passerelles d'`external-net` (une par routeur créé)
        à chaque exécution de la suite pytest contre le lab réel."""
        c = self._conn()
        net = next(
            (n for n in c.network.networks(project_id=projet_id) if n.name == nom), None
        ) or c.network.create_network(name=nom, project_id=projet_id)
        sub = next(
            (s for s in c.network.subnets(network_id=net.id) if s.name == f"{nom}-sub"), None
        ) or c.network.create_subnet(
            name=f"{nom}-sub", network_id=net.id, ip_version=4, cidr=cidr, project_id=projet_id
        )
        rtr = next(
            (r for r in c.network.routers(project_id=projet_id) if r.name == f"{nom}-rtr"), None
        )
        if rtr is None:
            ext = self._reseau_externe(c)
            rtr = c.network.create_router(
                name=f"{nom}-rtr",
                project_id=projet_id,
                external_gateway_info={"network_id": ext.id} if ext else None,
            )
        # Un passage interrompu a pu laisser le routeur sans ce réseau.
        if not list(c.network.ports(device_id=rtr.id, network_id=net.id)):
            c.network.add_interface_to_router(rtr, subnet_id=sub.id)
        return {"reseau_id": net.id, "sous_reseau_id": sub.id, "routeur_id": rtr.id}

    def supprimer_reseau(self, reseau_id: str, routeur_id: str) -> None:
        self.supprimer_routeur(routeur_id)
        insister(self._conn().network.delete_network, reseau_id, ignore_missing=True)

    def supprimer_routeur(self, routeur_id: str) -> None:
        c = self._conn()
        rtr = c.network.find_router(routeur_id, ignore_missing=True)
        if rtr is not None:
            for port in list(c.network.ports(device_id=rtr.id)):
                if port.device_owner and "router_interface" in port.device_owner:
                    insister(
                        c.network.remove_interface_from_router,
                        rtr,
                        subnet_id=port.fixed_ips[0]["subnet_id"],
                    )
            c.network.delete_router(rtr, ignore_missing=True)

    def creer_reseau_secondaire(self, projet_id: str | None, nom: str, cidr: str) -> dict[str, Any]:
        """Réseau interne supplémentaire au sein d'un projet déjà existant : network + subnet
        seulement, pas de routeur (ce n'est pas une nouvelle sortie externe, juste un réseau
        privé de plus dans un projet qui en a déjà un via `creer_reseau`)."""
        c = self._conn()
        net = c.network.create_network(name=nom, project_id=projet_id)
        sub = c.network.create_subnet(
            name=f"{nom}-sub", network_id=net.id, ip_version=4, cidr=cidr, project_id=projet_id
        )
        return {"reseau_id": net.id, "sous_reseau_id": sub.id}

    def supprimer_reseau_secondaire(self, reseau_id: str) -> None:
        self._conn().network.delete_network(reseau_id, ignore_missing=True)

    def details_reseau_secondaire(self, reseau_id: str) -> dict[str, Any] | None:
        """Réseau Neutron réel — `None` s'il a disparu hors bande (ligne fantôme)."""
        net = self._conn().network.find_network(reseau_id, ignore_missing=True)
        if net is None:
            return None
        return {"id": net.id, "statut": net.status}

    def creer_ip_flottante(self, projet_id: str | None) -> dict[str, Any]:
        from synelia_openstack.erreurs import traduire

        c = self._conn()
        ext = self._reseau_externe(c)
        if ext is None:
            from synelia_kernel import erreurs

            raise erreurs.amont_indisponible("réseau externe")
        try:
            fip = c.network.create_ip(floating_network_id=ext.id, project_id=projet_id)
        except Exception as exc:
            # Sans traduction, le 409 Neutron (« No more IP addresses ») remontait en
            # 500 `erreur_interne` opaque (constaté en direct pendant la batterie demo).
            raise traduire(exc, "IP flottante") from None
        return {"id": fip.id, "adresse": fip.floating_ip_address}

    def supprimer_ip_flottante(self, ip_id: str) -> None:
        self._conn().network.delete_ip(ip_id, ignore_missing=True)

    def associer_ip_flottante(self, ip_id: str, serveur_id: str) -> str | None:
        """Associe une IP flottante déjà allouée à la carte principale du serveur. Neutron liste
        les ports sans ordre : prendre le premier la posait parfois sur une carte secondaire,
        qu'on ne pouvait alors plus retirer."""
        from synelia_openstack.compute import ComputeOpenStack

        c = self._conn()
        ports = list(c.network.ports(device_id=serveur_id))
        if not ports:
            return None
        ip = ComputeOpenStack().ip_privee_serveur(serveur_id)
        port = next(
            (p for p in ports if any(f["ip_address"] == ip for f in p.fixed_ips or [])), ports[0]
        )
        fip = c.network.update_ip(ip_id, port_id=port.id)
        return fip.floating_ip_address

    def dissocier_ip_flottante(self, ip_id: str) -> None:
        self._conn().network.update_ip(ip_id, port_id=None)

    def details_ip_flottante(self, ip_id: str) -> dict[str, Any] | None:
        """IP flottante Neutron réelle (adresse, port d'attache, statut) — `None`
        si elle a disparu hors bande (ligne fantôme)."""
        try:
            fip = self._conn().network.get_ip(ip_id)
        except Exception as exc:  # noqa: BLE001 — seul le 404 vaut fantôme, le reste remonte
            if "NotFound" in type(exc).__name__:
                return None
            raise
        return {
            "id": fip.id,
            "adresse": fip.floating_ip_address,
            "port_id": fip.port_id,
            "statut": fip.status,
        }

    def creer_application_credential(
        self, projet_id: str, domaine_id: str | None = None
    ) -> dict[str, str]:
        """Un utilisateur de service par projet (jamais d'humain dans Keystone), rôle `member`,
        puis une *application credential* scellée au projet : c'est elle que le backend utilisera."""
        from synelia_openstack.fabrique import _ouvrir, cible_auth

        c = self._conn()
        projet = c.identity.get_project(projet_id)
        dom = domaine_id or projet.domain_id
        nom = f"svc-{projet_id[:8]}"
        mdp = jeton_opaque(24)
        # Recréer l'utilisateur de service plutôt que `update_user(password=…)` : sur ce lab
        # Keystone, un user déjà existant après de nombreux rejeux pytest refusait ensuite
        # l'auth v3password (401 sur /application_credentials) malgré le reset de mot de passe.
        user = c.identity.find_user(nom, domain_id=dom)
        if user is not None:
            c.identity.delete_user(user.id, ignore_missing=True)
        user = c.identity.create_user(
            name=nom, password=mdp, domain_id=dom, enabled=True, description="service Synelia"
        )
        role = c.identity.find_role("member") or c.identity.find_role("Member")
        c.identity.assign_project_role_to_user(projet, user, role)
        scope = _ouvrir(
            auth_type="v3password",
            username=nom,
            password=mdp,
            user_domain_id=dom,
            project_id=projet_id,
            **cible_auth(),
        )
        # Nom unique : évite le 409 Duplicate sur rejeu seed/pytest, et évite de lister/
        # supprimer les AC (certains déploiements Keystone renvoient 401 sur ce list).
        ac_name = f"synelia-{projet_id[:8]}-{nouvel_id()[:8]}"
        ac = scope.identity.create_application_credential(user=user.id, name=ac_name)
        return {"id": ac.id, "secret": ac.secret, "utilisateur_id": user.id}

    def supprimer_projet(self, projet_id: str) -> None:
        """Keystone ne supprime que le projet : son réseau, son groupe de sécurité `default` et le
        compte de service resteraient, sans propriétaire."""
        c = self._conn()
        projet = c.identity.find_project(projet_id, ignore_missing=True)
        if projet is None:
            return
        for r in list(c.network.routers(project_id=projet_id)):
            self.supprimer_routeur(r.id)
        for n in list(c.network.networks(project_id=projet_id)):
            insister(c.network.delete_network, n.id, ignore_missing=True)
        compte = c.identity.find_user(f"svc-{projet_id[:8]}", domain_id=projet.domain_id)
        if compte is not None:
            c.identity.delete_user(compte, ignore_missing=True)
        c.identity.delete_project(projet_id, ignore_missing=True)
        # En dernier : Neutron recrée `default` à la première lecture faite sous un projet vivant.
        for g in list(c.network.security_groups(project_id=projet_id)):
            c.network.delete_security_group(g, ignore_missing=True)
