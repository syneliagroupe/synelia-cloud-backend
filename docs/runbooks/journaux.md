# Journaux des applications

L'écran « Observabilité » lit VictoriaLogs (`SYNELIA_VICTORIALOGS_URL`) et n'affiche que les lignes
de l'organisation. Il lui faut quatre champs par ligne ; une ligne sans `org` n'est montrée à
aucun client.

| Champ | Valeur |
|---|---|
| `org` | identifiant de l'organisation |
| `ressource` | identifiant de la ressource dans le portail (service de projet, machine…) |
| `level` | `error`, `warn`, `info` ou `debug` |
| `source` | nom du conteneur ou du programme |

## Applications sur le cluster PaaS

Le portail pose sur chaque pod les étiquettes `synelia.cloud/org` et `synelia.cloud/ressource`.
[`journaux-vector.yaml`](journaux-vector.yaml) en tire les champs et envoie à VictoriaLogs.

```
cd docs/runbooks
export SYNELIA_VICTORIALOGS_URL=http://<victorialogs>:9428
vector test journaux-vector.yaml
{ printf 'role: Agent\nenv: [{name: SYNELIA_VICTORIALOGS_URL, value: "%s"}]\n' "$SYNELIA_VICTORIALOGS_URL"
  printf 'customConfig:\n  data_dir: /vector-data-dir\n'
  sed 's/^/  /' journaux-vector.yaml; } > /tmp/valeurs.yaml
helm repo add vector https://helm.vector.dev
helm upgrade --install journaux vector/vector -n journaux --create-namespace -f /tmp/valeurs.yaml
```

- Un service déployé avant ces étiquettes les reçoit à son prochain déploiement. Une base sans
  volume n'est pas étiquetée : son pod serait recréé, donc ses données perdues.
- Un collecteur déjà en place (OpenTelemetry…) convient aussi : reprendre les mêmes champs, tirés
  des étiquettes du pod et jamais du contenu de la ligne, que l'application écrit elle-même.

Essayé avec de vrais Vector et VictoriaLogs hors cluster ; la pose sur un cluster ne l'a pas été.

Contrôle : `curl <victorialogs>/select/logsql/query -d 'query=org:* | stats by (org) count()'`.

## Ce qui n'est pas collecté

- **Machines des clients et hôtes Docker des projets.** Un agent installé là obéit à qui
  administre la machine : il pourrait se dire d'une autre organisation. La collecte passerait par
  un point d'entrée qui pose `org` d'après une clé propre à la machine ; il n'existe pas. Le
  portail montre pour une VM la fin de sa console, pour un service ses dernières lignes, lues sur
  place.
- **Les journaux de la plateforme** (API, worker) : ils ne portent pas `org`, donc aucun client ne
  les voit.
