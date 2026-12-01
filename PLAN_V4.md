# Plan d'Exécution V4 — Optigravity Control Plane & Orchestrateur Hybride (Post-Clause 6 · 1er déc. 2026)

> **Sources vérifiées & socle de départ** :
> * *Google Antigravity Additional Terms of Service* — **Clause 6** mise à jour le **1er décembre 2026** (`antigravity.google/terms`) et FAQ officielle.
> * Documentation officielle **Headless Mode** (`antigravity.google/docs/cli/headless/`) : `--output-format text|json|stream-json`, `--input-format stream-json`, `--json-schema`, `--print-timeout`, `--continue` / `--conversation`, permissions v1.5.7 / v1.5.14+.
> * Documentation officielle **Agent Client Protocol** (`antigravity.google/docs/cli/acp/` & `antigravity.google/docs/ide/extensions/acp/`) : flags ACP, portée modèles tiers (Claude 5.5 réservé aux IDE partenaires).
> * État du dépôt Optigravity post-V3.7 (`a16fcf6`) : 100 % stdlib hot path, isolation V3.1, ACP TUI Studio Pro, `ogy_core/quota_sync.py`, `ogy_subagents/` (L1/L2 + `worktree.py` L3).
>
> **Objectif V4** : capitaliser sur la clarification officielle du **runtime ownership** pour faire évoluer Optigravity de *« compagnon frugal passif + sous-agents API »* vers un ***Control Plane & Orchestrateur Frugal Hybride*** combinant :
> 1. **ACP interactif (`agy acp`)** pour la session principale ;
> 2. **Sous-agents natifs `agy -p` (OAuth Pro/Ultra, zéro clé API)** — en lecture seule ou en édition isolée `git worktree` avec revue de patch ;
> 3. **Sous-agents API `ogy-subagents` (`GEMINI_API_KEY` Flash-Lite)** pour le haut volume / faible coût sans entamer les quotas 5h/7j ;
> 4. **Pipelines multi-étapes & interopérabilité multi-harness** (`ogy delegate`, `ogy pipeline`, invocation `ogy run -p` depuis Claude Code / Codex / CI).

---

## 0. Cadre Réglementaire Vérifié (1er déc. 2026) & Audit Pré-V4

### 0.1 Ce que dit exactement la Clause 6 révisée

Le critère contractuel retenu par Google est désormais **la propriété de la boucle d'exécution (*runtime ownership*)** :

| Catégorie | Statut (Pro / Ultra) | Impact direct sur Optigravity |
| :--- | :--- | :--- |
| **Wrapper UI / TUI / Control Plane sur `agy acp` non modifié** (1 compte / utilisateur, `clientInfo` honnête) | **Explicitement autorisé** (y compris usage commercial) | Valide définitivement `ogy tui` et lève toute zone grise pour une diffusion large. |
| **Invocation d'`agy` / `agy -p` comme outil ou sous-agent** depuis un autre harness, orchestrateur, script ou CI | **Explicitement autorisé** *(nouveauté 1er déc.)* | Débloque les sous-agents natifs `agy -p` sous OAuth, `ogy delegate`, `ogy pipeline` et le pont Claude Code / Codex → `ogy run -p`. |
| **Extensions natives** (hooks, MCP, skills, rules, plugins, custom agents) | **Explicitement autorisé** | Valide `ogy-hook`, `ogy-mcp`, `ogy-subagents`, `ogy-hygiene.md` et `ogy-budget/SKILL.md`. |
| **Boucle d'agent externe via `GEMINI_API_KEY`** (crédits Cloud Pro/Ultra ou AI Studio) | **Chemin officiel recommandé** | Valide `ogy_subagents/` (`google-genai` async) pour le haut volume hors quota OAuth. |
| **Extraction / réutilisation de tokens OAuth hors runtime officiel** — *Clause 6(a)* | **Strictement interdit** | `ogy` ne lit jamais les tokens OAuth pour appeler des endpoints ; le lien V3.1 dans `profile.py` sert uniquement au binaire `agy` officiel. |
| **Patch du binaire ou *raw model proxy* pour une boucle externe** — *Clause 6(b)* | **Strictement interdit** | Tout appel `agy -p` doit laisser `agy` exécuter sa propre boucle agentique et ses propres outils. |
| **Partage, pooling, revente ou concurrence multi-comptes sur une même machine** — *Clause 6(c)* | **Strictement interdit** *(détection anti-abus active)* | `ogy` reste strictement mono-compte ; aucune fonctionnalité de rotation de comptes OAuth ne sera jamais ajoutée. |
| **Portée des sanctions Clause 6** | Suspension **limitée à Antigravity** (avec appel), **sans impact sur le compte Google** | Réduit drastiquement le risque perçu par les utilisateurs ; les systèmes anti-fraude Google généraux restent toutefois indépendants (d'où le respect strict du mono-compte). |

> **Vérification technique complémentaire (1er déc. 2026)** :
> * **Modèles tiers (Claude 5.5) sous `agy acp`** : la documentation officielle `Other editors (ACP)` maintient que les modèles Gemini fonctionnent dans tout client ACP, tandis que les modèles tiers (Claude) restent limités aux IDE partenaires (JetBrains, Android Studio, Zed, Xcode). Le garde-fou [`check_model_compatibility()`](ogy_frontends/acp_tui/orchestrator.py#L86-L100) redirigeant Claude 5.5 vers `ogy run` (V1) reste donc **100 % pertinent** et conservé.
> * **Annonce écosystème du 2 décembre 2026** : Google ayant annoncé une étape supplémentaire sur le support des harnesses tiers, la V4 introduit une interface `SubagentBackend` propre afin de brancher ultérieurement tout mécanisme officiel (ex. jeton développeur scopé) sans refonte.

---

### 0.2 Les 7 Invariants Non Négociables V4

1. **Chemin chaud V1 100 % stdlib préservé** : `ogy_core/` (y compris le nouveau `ogy_core/headless.py`), `ogy_cli/`, `ogy_hooks/`, `ogy_statusline/` conservent **0 dépendance externe** (latence hook `< 25 ms`).
2. **Isolation V3.1 intacte** : `OGY_ACTIVE=1`, `profile_mode = "isolated" | "shared"`, sauvegardes/restaurations `.gemini` et `build_agy_subprocess_env()` sont réutilisés tels quels par le runner headless.
3. **Conformité Clause 6 stricte (*runtime ownership*)** : `agy -p` est toujours invoqué via le binaire officiel non modifié avec sa propre boucle d'outils ; **zéro** *raw model proxy*, **zéro** extraction OAuth, **zéro** multi-comptes.
4. **Sécurité des permissions en headless** : jamais de `--dangerously-skip-permissions` par défaut. Les sous-agents en lecture seule utilisent `--mode plan --sandbox` ; les sous-agents d'édition s'exécutent exclusivement dans un `git worktree` détaché (`worktree.py`) et produisent un `.patch` soumis à validation humaine.
5. **Garde anti-récursion bornée** : toute invocation `agy -p` incrémente `OGY_SUBAGENT_DEPTH` (plafond configurable `max_subagent_depth = 2`) pour empêcher toute cascade infinie `agy → hook/MCP → agy -p → ...`.
6. **Zéro blocage du thread UI Textual** : tout sous-agent `agy -p` lancé depuis `ogy tui` tourne via `asyncio.create_subprocess_exec` et diffuse sa progression vers `TelemetryPanel` et `ogy.db` (WAL) sans geler l'interface.
7. **Rétrocompatibilité totale V3.7** : 100 % des tests existants, snapshots SVG et comportements par défaut (validation 1 touche `[R]`/`[U]`/`[D]`, `subagents.worktree_enabled = false`) restent verts.

---

### 0.3 Analyse des Risques Techniques & Mitigations V4

| Risque identifié | Impact potentiel | Mitigation V4 intégrée |
| :--- | :--- | :--- |
| **Récursion infinie `agy` → sous-agent `agy -p` → `agy -p`** | Épuisement rapide du quota 5h/7j et fork bomb locale. | Variable d'environnement `OGY_SUBAGENT_DEPTH` vérifiée avant tout spawn (refus propre si `>= max_subagent_depth`, défaut `2`). |
| **Compteurs cumulatifs en `--input-format stream-json`** | Double comptage des tokens/coûts dans `ogy.db` (la doc officielle précise que `usage`, `num_turns` et `duration_seconds` dans `result` sont **cumulatifs** sur la session). | Calcul systématique des **deltas par tour** (`curr_usage - prev_usage`) dans `HeadlessSession` avant l'UPSERT dans `turns`. |
| **Sandbox Windows 11 < 24H2 (août 2026)** | Échec de `--sandbox` / `--mode auto` sur Windows plus ancien. | Détection OS + fallback documenté (`--mode accept-edits` dans worktree isolé ou avertissement dans `ogy doctor`). |
| **Conflit `settings.json` / `modelProvider` sur `agy -p`** | Un `agy -p` lancé en OAuth ne doit pas hériter d'un `modelProvider: "gemini"` parasite (et vice-versa). | En mode `isolated`, passage explicite de `--settings <isolated_settings.json>` ; contrôle de cohérence dans `ogy doctor`. |
| **Processus `agy -p` orphelins après annulation (`Ctrl+C`)** | Consommation de quota en arrière-plan après abandon utilisateur. | Fermeture propre `stdin` → `SIGTERM` (grace 3 s) → `SIGKILL` + nettoyage garanti du `git worktree` en bloc `finally`. |
| **Sur-délégation OAuth sur tâches triviales** | Gaspillage du quota Pro/Ultra là où Flash-Lite API coûte \$0.30/1M. | Routage hybride par défaut (`auto`) + nouveau détecteur `W9` dans `ogy waste` signalant les sous-agents `agy -p` surdimensionnés. |

---

## PHASE 1 — Moteur Headless Unifié (`ogy_core/headless.py`) & Télémétrie 3 Sources

### Lot 4.1 — Runner `agy -p` 100 % stdlib (`ogy_core/headless.py`)
* **Fichiers** : `ogy_core/headless.py` *(nouveau)*, `ogy_core/config.py`, `ogy_core/storage.py`
* **Livrables** :
  1. **Exécution one-shot (`run_agy_headless` / `arun_agy_headless`)** :
     * Construit les flags officiels vérifiés : `-p <prompt>`, `--output-format json|stream-json`, `--model`, `--effort`, `--mode`, `--agent`, `--sandbox`, `--json-schema`, `--print-timeout`, `--continue` / `--conversation`, et `--settings` en mode `isolated`.
     * Parse en streaming les événements NDJSON (`init`, `step_update` avec `tool_info`/`subagent_info`/`text_delta`/`usage`, et `result` avec `conversation_id`, `status`, `response`, `structured_output`, `duration_seconds`, `num_turns`, `usage`).
     * Normalise les codes de sortie et statuts terminaux (`SUCCESS`, `ERROR`, `CANCELED`, `INTERRUPTED`, `INVALID`, `WAITING`).
     * Applique la garde `OGY_SUBAGENT_DEPTH` et protège l'environnement via `build_agy_subprocess_env()`.
  2. **Session headless persistante multi-tours (`HeadlessStreamSession`)** :
     * Exploite `--input-format stream-json --output-format stream-json` (sans flag `-p`, conformément à la doc officielle) pour envoyer des messages `{"event": "user", "message": {"content": "..."}}` sur `stdin` tout en gardant le processus et le **cache de prompt chauds** entre étapes d'un pipeline.
     * Calcule les **deltas de tokens par tour** à partir des compteurs cumulatifs `result.usage`.
     * Ferme `stdin` proprement à la fin de session (`exit 0`) et rejette toute commande slash CLI (`/model`, `/usage`) non supportée en mode stream.
  3. **Persistance SQLite WAL temps réel** :
     * Enregistre la session dans `sessions` (`surface = 'cli_headless'`, `parent_session_id` renseigné si délégué depuis une session active), chaque tour dans `turns` (`data_source = 'stream_json'`), et l'état temps réel dans `subagent_runs` (`tier = 'oauth_headless'`).

### Lot 4.2 — Télémétrie 3 Sources & Détecteur `W9` (`ogy stats`, `ogy waste`, `TelemetryPanel`)
* **Fichiers** : `ogy_core/storage.py`, `ogy_core/pricing.py`, `ogy_cli/stats_render.py`, `ogy_frontends/acp_tui/widgets/telemetry.py`
* **Livrables** :
  1. **Ventilation claire des 3 sources de consommation** dans `ogy stats` et la sidebar `ogy tui` :
     * `OAuth Main` (sessions `cli_tui` / `cli_acp`) ;
     * `OAuth Headless` (sous-agents & pipelines `agy -p`, avec économie estimée de *Switch Tax* évitée sur la session parente) ;
     * `Gemini API` (`ogy-subagents`, Free Tier vs Tier 1 USD).
  2. **Détecteur `W9` (`subagent_backend_mismatch`) dans `ogy waste`** :
     * Repère les appels `agy -p` OAuth courts/read-only à faible complexité (ex. résumés de logs, recherches simples `< 2` outils) qui auraient été plus économes en quota via `ogy-subagents` (`gemini-3.5-flash-lite`) lorsque une clé API est disponible.

---

## PHASE 2 — Délégation Hybride `[D] > 60K` & Édition Isolée Worktree dans `ogy tui`

### Lot 4.3 — `DelegationModal` Multi-Backends & Streaming Live (`ogy tui`)
* **Fichiers** : `ogy_frontends/acp_tui/screens/modals.py`, `ogy_frontends/acp_tui/screens/main.py`, `ogy_frontends/acp_tui/widgets/telemetry.py`, `ogy_frontends/acp_tui/i18n.py`, `ogy_frontends/acp_tui/styles.tcss`
* **Livrables** :
  1. **Sélecteur de backend dans `DelegationModal` (`[D]`)** :
     * **`API Flash-Lite (read-only)`** : appelle `ogy_research_repo` via `ogy-subagents` (0 quota OAuth ; grisé avec indice clair si aucune clé `GEMINI_API_KEY` configurée).
     * **`agy -p Read-Only (OAuth, 0 clé API)`** : lance `arun_agy_headless(..., mode="plan", sandbox=True)` avec choix du modèle/effort (`gemini-4-neon/high` pré-sélectionné en escalade `> 60K`) et joint automatiquement le rapport sourcé au prochain prompt de la session parente (préservant 100 % du cache parent).
     * **`agy -p Worktree Isolé (OAuth, édition + revue patch)`** : disponible si `subagents.worktree_enabled = true` (ou case opt-in explicite dans la modale). Exécute `agy -p` dans un `git worktree` détaché via [`run_isolated_worktree_edit()`](ogy_subagents/worktree.py#L60-L132) et ouvre le résultat dans `DiffPreviewModal`.
  2. **Revue & application de patch en 1 clic (`DiffPreviewModal`)** :
     * Affiche le `git_diff_stat`, les fichiers touchés, le résumé sourcé du sous-agent et le diff coloré du fichier `.ogy/patches/worktree-<id>.patch`.
     * Boutons explicites : **`Vérifier (git apply --check)`**, **`Appliquer le patch`** (`apply_approved_patch(check_only=False)`), **`Insérer résumé dans le prompt`**, **`Fermer`**.
  3. **Arbre live `parent → agy-p` dans `TelemetryPanel`** :
     * Affiche en direct l'étape active (`step_update` : outil en cours, tokens, durée) pour les sous-agents `agy -p` au même titre que les sous-agents API, avec possibilité d'annulation propre.

### Lot 4.4 — Auto-Rotation Opt-In en Zone Rouge (`SessionOrchestrator`)
* **Fichiers** : `ogy_core/config.py`, `ogy_cli/config_cmd.py`, `ogy_frontends/acp_tui/orchestrator.py`, `ogy_frontends/acp_tui/screens/main.py`, `ogy_frontends/acp_tui/i18n.py`
* **Livrables** :
  1. Nouvelle section `config.toml` :
     ```toml
     [orchestrator]
     auto_rotate_red_zone = false   # Opt-in : rotation auto propre en fin de tour Zone Rouge
     max_subagent_depth = 2         # Garde anti-récursion agy -p
     default_delegate_backend = "auto"  # "auto" | "agy-p" | "api"
     ```
  2. Quand `auto_rotate_red_zone = true`, dès qu'un tour se termine en Zone Rouge (`>= 100K` ou `exceeds_200k`), `ogy tui` exécute automatiquement `write_handoff` → `close_session` → `new_session` avec toast informatif (la session précédente reste accessible via `Ctrl+S`). Par défaut (`false`), le bandeau 1 touche `[R]` est intégralement préservé.

---

## PHASE 3 — Orchestrateur Frugal (`ogy delegate`, `ogy pipeline`) & Pont Multi-Harness

### Lot 4.5 — Commandes CLI `ogy delegate` & `ogy pipeline`
* **Fichiers** : `ogy_cli/main.py`, `ogy_cli/orchestrate.py` *(nouveau)*, `ogy_core/headless.py`, `ogy_subagents/worktree.py`
* **Livrables** :
  1. **`ogy delegate "<tâche>" [OPTIONS]`** :
     * Options : `--backend auto|agy-p|api`, `--model`, `--effort`, `--mode`, `--sandbox`, `--worktree`, `--json-schema`, `--output-format text|json`, `--timeout 5m`, `--dry-run`.
     * En mode `auto` : choisit `api` (Flash-Lite) pour les tâches de lecture/résumé si une clé est configurée et le quota OAuth est bas (`< 30 %`), sinon `agy-p` routé par Stage 1/2.
     * En mode `--worktree` : retourne le contrat JSON [`WorktreeEditContract`](ogy_subagents/worktree.py#L32-L44) (`files_touched`, `git_diff_stat`, `patch_path`, `requires_human_approval: true`) sans jamais modifier l'arbre principal.
  2. **`ogy pipeline <fichier.toml> [--dry-run] [--json] [--worktree]`** :
     * Exécute un workflow déclaratif en plusieurs étapes avec **isolation de contexte entre étapes** (passage explicite de sorties structurées `--json-schema` ou handoff borné `<= 30` lignes) et routage frugal par étape :
       * Exemple type : `research` (`api` ou `hydrogen/low`) → `implement` (`neon/medium`, `worktree=true`) → `verify` (`hydrogen/low`, `--json-schema` verdict `pass/fail`).
     * Supporte `reuse_session = true` sur des étapes consécutives de même modèle via `HeadlessStreamSession` (`--input-format stream-json`) pour préserver le cache chaud.
     * Échoue bruyamment (*fail-loud*) sur modèle invalide ou étape en `ERROR`, et consigne l'ensemble sous un `task_id` parent unique dans `ogy.db` (`v_task_rollup_with_subagents`).

### Lot 4.6 — Interopérabilité Multi-Harness (`ogy run -p` & `ogy export-skill`)
* **Fichiers** : `ogy_cli/wrapper.py`, `ogy_cli/main.py`, `ogy_cli/init_audit.py`, `templates/harness/` *(nouveau)*, `README.md`, `README.technical.md`
* **Livrables** :
  1. **Parité complète `ogy run -p` pour orchestrateurs externes (Claude Code, Codex, CI)** :
     * Passage transparent et validé dans [`build_agy_args()`](ogy_cli/wrapper.py#L44-L68) des flags headless officiels : `--output-format`, `--input-format`, `--json-schema`, `--print-timeout`, `--continue` / `-c`, `--conversation`, `--agent`.
     * Permet à Claude Code ou Codex d'appeler `ogy run -p "..." --output-format json` au lieu de `agy -p` brut afin de bénéficier automatiquement du **routage Stage 1/2**, des **firebreaks `ogy-hook`**, de la **compression `ogy wrap`** et de la **télémétrie `ogy.db`**.
  2. **Commande `ogy export-skill <claude-code|codex|generic> [--out <path>]`** :
     * Génère un `SKILL.md` / bloc d'instructions prêt à l'emploi pour appeler Antigravity (`ogy run -p` / `ogy delegate`) comme sous-agent depuis Claude Code ou Codex, incluant les bonnes pratiques Clause 6 (*runtime ownership*, timeouts, `--json-schema`).
  3. **Audit Clause 6 & Headless dans `ogy doctor`** :
     * Vérifie la compatibilité headless d'`agy` (`--output-format stream-json`, `--json-schema`), la cohérence `modelProvider` en mode `shared`/`isolated`, la disponibilité du sandbox sur Windows, et rappelle l'invariant mono-compte Clause 6(c).
  4. **Mise à jour documentation** :
     * Actualisation de `README.md`, `README.technical.md` et `guide_antigravity_api_gemini_cr_dits_cloud_et_sous_agents_mcp.md` pour refléter la Clause 6 du 1er décembre 2026 et la nouvelle matrice de choix *ACP vs `agy -p` OAuth vs `GEMINI_API_KEY`*.

---

## PHASE 4 — Extensibilité Écosystème & Pyramide de Tests V4

### Lot 4.7 — Abstraction `SubagentBackend` (Veille Post-2 Décembre 2026)
* **Fichiers** : `ogy_core/subagent_backend.py` *(nouveau)*
* **Livrables** :
  * Protocole léger 100 % stdlib `SubagentBackend` (`name`, `billing_source`, `is_available()`, `run()`, `arun()`) implémenté par `AgyHeadlessBackend` (stdlib) et `GeminiApiBackend` (lazy-load `ogy_subagents`).
  * Prépare l'intégration sans rupture d'un éventuel futur backend officiel annoncé par Google après le 1er décembre 2026 (ex. jeton développeur scopé ou nouveau mode partenaire).

### Lot 4.8 — Suite de Tests Complète V4 (Pyramide 4 Étages)
* **Fichiers** : `tests/fixtures/fake_agy_cli.py`, `tests/test_headless_v4.py` *(nouveau)*, `tests/test_pipeline_v4.py` *(nouveau)*, `tests/test_tui_snapshots.py`, `tests/__snapshots__/*`
* **Validation** :
  1. **Étage 1 (Unitaires & Core stdlib)** : parsing `json` / `stream-json`, calcul des deltas cumulatifs `HeadlessStreamSession`, `--json-schema`, garde anti-récursion `OGY_SUBAGENT_DEPTH`, détection `W9` dans `ogy waste`, routage `ogy delegate --backend auto`, validation TOML `ogy pipeline`, génération `ogy export-skill`.
  2. **Étage 2 (TUI Pilot + Fake `agy` Headless & Worktree)** :
     * `DelegationModal` 3 backends (API / `agy -p` read-only / `agy -p` worktree), streaming `step_update` dans `TelemetryPanel`, revue + `git apply --check` / `apply` dans `DiffPreviewModal`, annulation propre sans processus orphelin, et auto-rotation opt-in Zone Rouge.
     * Exécution réelle d'un `ogy pipeline` multi-étapes sur `fake_agy_cli.py` dans un dépôt git temporaire avec `--worktree` (vérification que l'arbre principal reste 100 % intact jusqu'à approbation).
  3. **Étage 3 (Snapshots SVG visuels)** : 12 SVGs existants préservés + **2 nouveaux snapshots V4** (`delegation_modal_v4_backends`, `worktree_patch_review_modal`).
  4. **Étage 4 (Validation globale)** : `uv run -m pytest -q --tb=short` — 100 % vert, 0 régression, vérification `0` dépendance externe ajoutée dans `ogy_core/` et `ogy_cli/`.

---

## Synthèse des Jalons & Critères d'Acceptation V4

| Phase | Lots | Critère d'acceptation mesurable |
| :--- | :--- | :--- |
| **Phase 1** | 4.1 – 4.2 | `agy -p` (`json` + `stream-json` + multi-tours `stdin`) piloté en 100 % stdlib, deltas tokens exacts en WAL, `ogy stats` ventilé sur 3 sources, `W9` actif. |
| **Phase 2** | 4.3 – 4.4 | `[D] > 60K` fonctionne **sans clé API** via `agy -p` (read-only ou worktree `.patch` + revue diff) et préserve 100 % du cache parent ; auto-rotation Zone Rouge opt-in validée. |
| **Phase 3** | 4.5 – 4.6 | `ogy delegate`, `ogy pipeline`, `ogy run -p` (parité flags headless) et `ogy export-skill` opérationnels et documentés ; `ogy doctor` audite la conformité Clause 6. |
| **Phase 4** | 4.7 – 4.8 | Interface `SubagentBackend` extensible en place ; 100 % des tests (unitaires, Pilot, worktree, snapshots SVG) verts sans régression. |
