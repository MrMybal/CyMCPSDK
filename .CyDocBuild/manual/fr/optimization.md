---
id: optimization
title: Outils à la demande, ressources et grep
description: Garder toutes les commandes accessibles en réduisant les catalogues et les résultats transmis.
section: Développer avec le SDK
order: 24
sourceRevision: 4
parent: integration
previous: local-engines#service
next: runtime-options#options
---

## Découvrir sans perdre de fonctions {#tools}

Le [stockage disque, les mesures, les abonnements et les fenêtres de contexte API](doc:runtime-options)
complètent ces fonctions par des options indépendantes, désactivées par défaut.

`Registry` reste la référence. Les appels SDK directs et les outils MCP classiques gardent leurs
noms, arguments, schémas de sortie et droits. `describe()` renvoie toujours le catalogue complet.
Les instantanés immuables `catalogue()` et `summaries()` (sans schémas) sont réutilisés jusqu'à un
`add`, `replace` ou `remove` ; `describe(name)` charge une définition complète précise.

`ToolGateway` expose cinq outils standard à la place de toutes les définitions :

| Outil | Fonction |
| --- | --- |
| `cy_tools_search` | Rechercher noms/descriptions ; sans query, parcourir toutes les commandes. Suivre nextCursor avec la même query. |
| `cy_tools_describe` | Obtenir un schéma d'entrée/sortie complet. |
| `cy_tools_call` | Appeler la commande d'origine avec ses arguments et le contexte de l'appelant. |
| `cy_resources_read` | Lire une ressource, un manifeste ou un morceau. |
| `cy_resources_grep` | Rechercher dans les ressources texte sans charger tout leur contenu. |

Recherche et description n'exécutent aucune commande. L'appel valide les schémas d'origine
et applique leur politique, y compris l'autorisation totale explicite. Aucune commande n'est
définitivement masquée. Un changement de registre invalide les curseurs de recherche.

```cpp
#include <cymcp/mcp.hpp>
#include <cymcp/resources.hpp>

auto commands = std::make_shared<cymcp::Registry>(host_policy);
// Enregistrer toutes les opérations de l'application dans commands.
cymcp::ToolGateway gateway(commands);
cymcp::McpServerOptions options;
options.resources = gateway.resources();
cymcp::McpServer server(*gateway.tools(), "My application", options);
// Garder gateway/commands vivants pendant le service. Pour une API : config.tools = gateway.tools().
```

Les transports API et Codex choisissent ce mode à leur construction au-delà de 32 outils.
`settings.tool_discovery_threshold` règle le seuil ; `settings.deferred_tools=false` conserve les
définitions complètes. Les options C++ exposent tool_discovery_threshold (maximum de size_t
pour désactiver). Une passerelle explicite fonctionne avec tout transport acceptant les outils.
Les autres agents natifs gardent leur configuration MCP ; aucune injection CLI non supportée
n'est simulée.

## Parcourir les catégories {#categories}

Appeler `cy_tools_search({"view":"categories"})` pour obtenir les noms et nombres
de fonctions, ainsi que `total_categories` et `total_functions`. Suivre `nextCursor`
avec les mêmes filtres. `category:"inventory"` liste uniquement les fonctions de
cette catégorie ; `query` filtre aussi leurs noms et descriptions.

La catégorie est le préfixe avant le premier point : `inventory.stock.get` rejoint
`inventory`. Les noms sans préfixe non vide rejoignent `general`. Les filtres sont
exacts et respectent la casse. Les comptes suivent les changements du registre et
décrivent les fonctions enregistrées, pas leur autorisation d'exécution.

## Composer les appels avec Code Mode embarqué {#code-mode}

Activer `CYMCP_BUILD_CODE_MODE=ON` et lier `CyMCP::CodeMode`. Fournir un
`CodeModeGateway` au fournisseur ou serveur MCP à la place du gateway ordinaire.
Il ajoute `cy_tools_execute({code,input?})` aux cinq outils de découverte.
QuickJS-NG est compilé dans l'application : aucun Node.js, shell ou exécutable
JavaScript auxiliaire à installer. Core et Code Mode fonctionnent sous Windows,
Linux et Android.

```js
const schema = tools.describe('get_counter');
const current = await tools.call('get_counter', {});
return {value: current.value};
```

Le corps de fonction async dispose de `input`, `tools.search`, `tools.describe`,
`await tools.call`, `resources.read` et `resources.grep`. Seuls sa valeur retournée
et le nombre d'appels terminés arrivent au client. Un résultat final volumineux
devient une ressource privée. Le Registry conserve ses contrôles de droits et schémas.

Chaque appel crée une VM neuve. Limites par défaut : 64 Mio de mémoire VM,
256 Kio de pile, cinq secondes actives JavaScript/pont natif, 1 Mio de source et
16 Mio par transfert JSON. Les handlers natifs coopèrent à l'annulation ; un handler
bloqué ne peut pas être interrompu de force. Aucun système de fichiers, réseau ou
chargeur de modules implicite n'est fourni. Il s'agit d'une isolation de capacités
dans l'hôte, pas d'un processus système séparé.

Pour Codex app-server, activer `app_commands.code_mode` et `attach_to_ai`.
Pour un autre CLI pris en charge, activer `code_mode` et le `mcp` local, laisser
`attach_to_ai` faux puis connecter le MCP natif du CLI à l'application.
Le CLI appelle `cy_tools_execute` ; l'application l'exécute. L'injection directe
d'outils dépend du transport. Les fournisseurs API peuvent recevoir le même gateway.

## Proposer les liens de documentation à la demande {#documentation}

Renseigner en option `ToolGatewayOptions.documentation`, ou
`CodeModeOptions.gateway.documentation`, avec des `DocumentationLink`.
Chaque entrée fournit `id`, `title`, `uri`, `kind` (`ai` ou `app`) et un
`format` choisi par l'hôte ; MIME, description, langue et version sont optionnels.
Une liste vide désactive cette fonction et conserve le schéma initial d'origine.

```json
{"view":"documentation","kind":"ai"}
```

Passer ces arguments à `cy_tools_search`, ou à `tools.search` dans Code Mode.
La réponse contient `documentation` paginée, `total_documents` et `revision`.
Conserver kind/query à chaque curseur. La recherche porte sur les métadonnées,
jamais les contenus. Les outils initiaux ne contiennent ni liens ni documents.

Routes CyDoc, Markdown, HTML, PDF, OpenAPI et formats personnalisés sont acceptés
comme liens typés. L'index ne les interprète ni ne les télécharge. `readable:true`
indique une ressource enregistrée et autorisée : la lire explicitement avec
`cy_resources_read`. Les autres URL demandent un lecteur côté client. Pour l'IA
hors ligne, l'hôte peut exposer du texte ou un export CyDoc structuré comme ressource.

Chat Lab accepte `app_commands.documentation` avec `enabled:true` et `entries`.
Chaque entrée fournit `id`, `title`, `uri`, `kind`, `format`, puis éventuellement
`mimeType`, `description`, `language` et `version`. L'index activé sélectionne le
gateway de découverte même si `deferred_tools` est faux. `enabled:false` le désactive.
Les chemins d'illustration du fichier `chat-documentation.json` sont à remplacer.

## Lire uniquement les données nécessaires {#resources}

`ResourceRegistry` appartient à `CyMCP::Core` et fonctionne sans MCP ni HTTP. Une `Resource`
déclare URI, nom, MIME, taille en octets et callback de lecture bornée sur un **instantané immuable
fourni par l'hôte**. Aucun fichier ni réseau n'est exposé implicitement. Les lectures appliquent leur
politique (`resources.read`, argument uri demandé), l'annulation et l'identité de l'appelant.

MCP annonce resources/list, resources/read et un catalogue de modèles vide seulement si
McpServerOptions.resources est fourni. Lister ne lit aucun contenu. Les petites ressources sont
renvoyées directement ; les grandes donnent un manifeste JSON (type cymcp.resource.v1), avec
firstUri, MIME d'origine, taille et taille des morceaux. Lire firstUri puis suivre
`_meta["com.cymcp/chunk"].nextUri` jusqu'à eof. Le texte préserve l'UTF-8 ; le binaire utilise base64.
Un extrait ne représente jamais le résultat complet.

Les résultats de passerelle au-delà de 16 Kio deviennent des références privées ; MCP ajoute un
resource_link standard. Les lire avec resources/read ou cy_resources_read. Valeurs par défaut :
morceaux de 32 Kio, 64 Mio conservés, 128 résultats et cinq minutes de rétention, tous réglables.
Les résultats privés ne sont pas listés et sont liés à CallContext.principal. L'hôte doit distinguer
les identités à isoler. Remplacer un instantané invalide ses anciens URI de morceaux. Expiration
ou éviction LRU renvoie ResourceNotFound sans réexécuter la commande.

Un résultat dépassant le budget de rétention reste en ligne, sans troncature ni nouvel appel.
Pour les jeux de données arbitrairement grands, fournir dès le départ une ressource sur instantané
ou une commande paginée. La passerelle ne supprime pas la mémoire déjà allouée par un handler
qui renvoie un gros objet JSON. Les outils classiques gardent leur sortie structurée : leur
outputSchema n'est pas remplacé par une référence incompatible.

## Cache et compatibilité {#cache}

tools/list et resources/list ont des curseurs liés à leur révision (64 entrées par page par défaut).
McpClient::list_tools() agrège toujours toutes les pages ; list_tools_page() en lit une seule.
L'absence de nextCursor termine la liste ; un curseur vide reçu d'un autre serveur reste accepté.
get_tool(name) utilise cymcp/tools/get si annoncé, sinon le catalogue complet d'un ancien serveur.
L'extension est facultative ; les cinq outils compacts utilisent des appels MCP ordinaires.

Le cache est privé à chaque client, indexé par méthode et ensemble des paramètres. Seules les
découvertes, descriptions et lectures avec ttlMs positif sont conservées. Par défaut : 256 entrées,
16 Mio sérialisés et TTL maximal de 30 secondes. TTL nul ou limites locales nulles désactivent
le cache. tools/call et les erreurs ne sont jamais mis en cache. Aucun sondage périodique.
Une modification peut rester invisible jusqu'au TTL : clear_cache() force un rafraîchissement
après un changement connu. Reconnexion, fermeture et notifications de changement reçues
invalident le cache. Une erreur d'outil le vide sans réessayer l'opération. cache_stats() indique
les accès, défauts de cache et octets conservés.

## Recherche texte rapide {#grep}

Le `cy_resources_grep` natif parcourt les textes enregistrés avec recherche littérale
et repli ASCII optionnel. `uri` sélectionne un instantané public ou votre résultat
privé conservé ; sans ce champ, seules les ressources publiques sont parcourues.
Les résultats donnent lignes, offsets en octets et `readUri`. `limit` accepte 1 à
100 correspondances par page, 50 par défaut ; `context_lines` accepte 0 à 5 lignes,
0 par défaut. Les extraits sont bornés à 512 octets UTF-8.
Conserver les options et passer `cursor:nextCursor` pour continuer. Les binaires
sont ignorés en recherche globale et refusés s'ils sont sélectionnés explicitement.
Aucun système de fichiers n'est parcouru.

## Filtrer un résultat avant sa réception {#result-grep}

```json
{"name":"diagnostics.get_logs","arguments":{},"grep":{"text":"ERROR","context_lines":2}}
```

Passer cet objet à `cy_tools_call`. La commande s'exécute une fois, puis son
résultat est conservé en privé et recherché avant l'envoi des lignes à l'agent.
Les chaînes sont parcourues en texte brut ; les autres résultats sont du JSON
indenté. Paginer avec `cy_resources_grep`, le `resource.uri` retourné et les mêmes
options, sans rappeler la commande. Le résultat complet reste disponible jusqu'à
expiration. Si la rétention ou le filtre échoue après exécution, `ResultFilterFailed`
signale que la commande s'est déjà terminée. Ne pas répéter une écriture pour relire son résultat.

Dans Code Mode : `await tools.call(name,args,{grep:{text:'ERROR',context_lines:2}})`.
Le filtre s'applique avant la limite de transfert de la VM. Ajouter du contexte
quand les valeurs utiles sont voisines ; un extrait ne préserve pas toutes les relations JSON.

Pour les fichiers, CyMCP::Platform propose un adaptateur **ripgrep** optionnel :

```cpp
#include <cymcp/search.hpp>

cymcp::FileSearchOptions search_options;
search_options.root = host_selected_folder; // Choix explicite de l'hôte/utilisateur.
// search_options.ripgrep = trusted_rg_executable; // Sinon rg est résolu dans PATH.
cymcp::FileSearch search(search_options);
search.add_to(*commands); // workspace.grep et workspace.read, découvrables via la passerelle.
```

L'hôte fournit séparément un exécutable ripgrep de confiance ; le SDK ne l'embarque ni ne le
télécharge. Les regex utilisent le moteur Rust par défaut. Arguments directs, sans shell ni config rg.
workspace.grep accepte pattern, regex (true par défaut), ignore_case, glob et include_ignored
(false par défaut). Les fichiers cachés sont inclus ; métadonnées Git et liens symboliques exclus.
Les exclusions restent actives sauf include_ignored ou sélection explicite par un glob de fichier. Ce périmètre
n'est pas une sandbox système contre un autre processus modifiant simultanément les fichiers ;
l'hôte doit isoler les arborescences non fiables.

Les pages contiennent par défaut au plus 100 lignes, path/line/byteOffset et des extraits UTF-8
bornés. truncated et lineBytes signalent les longues lignes ; workspace.read permet de lire tout
le texte par plages. Continuer avec **cursor seul** ; chaque curseur remplace le précédent.
Les processus sont possédés, annulables, limités à huit recherches simultanées et expirent après
60 secondes d'inactivité. skippedNonUtf8 compte les correspondances non UTF-8 ignorées par
cet adaptateur texte. Les limites de processus/ligne déclenchent une erreur explicite.

workspace.read accepte un chemin relatif, offset, length (1–65536 octets) et revision facultative.
Suivre nextOffset avec la même revision détecte un changement de fichier. Les frontières UTF-8
sont préservées ; les contenus binaires/non UTF-8 sont refusés. Aucune écriture ni dossier hors
périmètre n'est exposé. La politique du registre décide toujours des appels autorisés.

## Essayer dans Chat Lab {#example}

Les deux commandes du compteur restent inchangées par défaut. Dans une configuration JSON
privée passée à --config, activer le mode compact et choisir éventuellement un dossier en lecture seule :

```json
{
  "app_commands": {
    "deferred_tools": true,
    "workspace": {"root": "./sample-workspace"}
  }
}
```

Choisir un dossier existant. workspace.ripgrep peut indiquer l'exécutable de confiance. Aucun
dossier n'est configuré automatiquement. Le mode compact s'applique à MCP et aux outils IA
directs supportés ; le SDK JSON garde les noms d'origine. Registre et droits sont partagés.

## Références du protocole {#references}

L'implémentation suit les sections MCP [outils](https://modelcontextprotocol.io/specification/2026-07-28/server/tools),
[ressources](https://modelcontextprotocol.io/specification/2026-07-28/server/resources),
[cache](https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/caching) et
[pagination](https://modelcontextprotocol.io/specification/2026-07-28/server/utilities/pagination).
Les manifestes et la description ciblée sont des conventions CyMCPSDK facultatives, pas des
méthodes MCP imposées.

## Suivre la découverte des outils {#tool-map}

Lire ce graphe de la recherche au schéma, puis à l'invocation. L'appel conserve les droits de
la commande d'origine. Un gros résultat peut devenir une référence de ressource privée ; lire
ses blocs ou rechercher les instantanés textuels enregistrés sans rejouer l'opération.
Pour les petits résultats ordinaires, utiliser directement le JSON retourné.

```graph
{"id":"tool-discovery","controls":"minimal","nodes":[{"id":"search","title":"cy_tools_search","description":"Trouver une opération par son nom ou sa description, sans l’exécuter.","x":20,"y":20,"outputs":[{"id":"tool","label":"Nom de l’outil","type":"string"}],"href":"doc:optimization#tools"},{"id":"describe","title":"cy_tools_describe","description":"Charger le schéma complet d’entrée et de sortie de l’opération choisie.","x":320,"y":20,"inputs":[{"id":"tool","label":"Nom de l’outil","type":"string"}],"outputs":[{"id":"schema","label":"Schéma","type":"object"}],"href":"doc:optimization#tools"},{"id":"call","title":"cy_tools_call","description":"Invoquer l’opération d’origine. Le registre valide les arguments et applique les droits de l’hôte avant d’exécuter son gestionnaire.","x":620,"y":20,"inputs":[{"id":"schema","label":"Arguments valides","type":"object"}],"outputs":[{"id":"result","label":"Résultat / référence","type":"object"}],"href":"doc:operations#request-flow"},{"id":"read","title":"cy_resources_read","description":"Lire un gros résultat via son URI de ressource privée. Suivre firstUri et nextUri jusqu’à eof ; une référence expirée ne rejoue jamais une mutation.","x":620,"y":250,"inputs":[{"id":"resource","label":"URI de ressource","type":"string"}],"href":"doc:optimization#resources"},{"id":"grep","title":"cy_resources_grep","description":"Rechercher les instantanés textuels enregistrés. Cette recherche native ne parcourt pas les fichiers de l’espace de travail.","x":320,"y":250,"inputs":[{"id":"resource","label":"Instantané texte","type":"string"}],"href":"doc:optimization#grep"}],"links":[{"from":["search","tool"],"to":["describe","tool"]},{"from":["describe","schema"],"to":["call","schema"]},{"from":["call","result"],"to":["read","resource"]},{"from":["call","result"],"to":["grep","resource"]}]}
```

Le graphe démarre en mode lecture : la molette fait défiler le manuel. **Explorer le graphe**
active le déplacement et le zoom ; **Échap** quitte l'exploration. **Vue textuelle : nœuds et connexions**
propose les mêmes explications et liens documentaires dans une liste filtrable. Agrandir dans le
lecteur si les libellés sont trop petits. Le [guide des ressources](doc:optimization#resources)
reste la référence pour les références privées et l'appartenance des blocs.
