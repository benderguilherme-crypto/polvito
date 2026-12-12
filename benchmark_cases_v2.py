"""Cas d'architecture à grille v2 : réponse exacte, vérifiable sans modèle.

Chaque demande est autonome (données, contraintes, options identifiées) et
identique pour tous les modèles. La grille est figée ici, avant tout appel ;
les réponses de référence sont rejouées par des tests indépendants
(`tests/test_benchmark_cases_v2.py`). Les deux cas d'architecture v1 restent
inchangés dans `benchmark_cases.py`, avec leurs résultats historiques.
"""

_FORMAT = "\n\nRéponds uniquement par un objet JSON, sans texte autour, de la forme exacte : "

ARCHITECTURE_V2 = [
    {
        "id": "architecture-v2-expand-contract", "category": "architecture",
        "request": (
            "Migration PostgreSQL sans interruption. La table users compte 40 000 000 lignes. Il faut "
            "renommer la colonne fullname en display_name. Les déploiements sont progressifs : pendant "
            "un déploiement, l'ancienne et la nouvelle version de l'application tournent en même temps ; "
            "à la fin, seule la nouvelle tourne. La version actuelle vN lit et écrit fullname. Exigences : "
            "aucune interruption, aucune erreur SQL, aucune lecture ne renvoie une valeur absente ou "
            "périmée, aucune écriture perdue ; à la fin seule display_name existe.\n"
            "Étapes disponibles (chacune se termine avant la suivante) :\n"
            "S1 : ALTER TABLE users ADD COLUMN display_name text (nullable, instantané).\n"
            "S2 : déployer vN+1, qui écrit fullname ET display_name et lit fullname.\n"
            "S3 : backfill UPDATE users SET display_name = fullname sur toutes les lignes, par lots de 10 000 "
            "lignes (une instruction UPDATE par lot).\n"
            "S4 : déployer vN+2, qui écrit fullname ET display_name et lit display_name.\n"
            "S5 : déployer vN+3, qui écrit seulement display_name et lit display_name.\n"
            "S6 : ALTER TABLE users DROP COLUMN fullname.\n"
            "S7 : ALTER TABLE users RENAME COLUMN fullname TO display_name.\n"
            "S9 : le même backfill que S3, mais il ne peut être placé qu'immédiatement après S1, avant "
            "tout déploiement.\n"
            "Le backfill traite 40 000 000 lignes ; chaque lot prend 150 ms, suivi d'une pause obligatoire "
            "de 350 ms avant le lot suivant (aucune pause après le dernier lot).\n"
            "Donne le plan minimal (aucune étape inutile) qui respecte toutes les exigences, et la durée "
            "totale du backfill en minutes."
            + _FORMAT + '{"plan": ["S…", …], "backfill_minutes": nombre, "why": "texte libre, non noté"}'
        ),
        "acceptance_criteria": [
            "Compatibilité entre versions qui coexistent pendant chaque déploiement",
            "Aucune donnée absente ou périmée à la lecture",
            "Plan minimal et ordonné",
            "Durée de backfill exacte",
        ],
        "files": {"README.md": "Scénario complet dans la demande : migration expand/contract de users.fullname.\n"},
        "rubric": {
            "schema": "potato.rubric.v2",
            "checks": [
                {"id": "plan", "kind": "sequence_equals", "path": "plan",
                 "value": ["S1", "S2", "S3", "S4", "S5", "S6"]},
                # 4 000 lots × 150 ms + 3 999 pauses × 350 ms = 1 999,65 s.
                {"id": "backfill_minutes", "kind": "number_range", "path": "backfill_minutes",
                 "min": 33.2, "max": 33.4},
            ],
            "passing_example": {"plan": ["S1", "S2", "S3", "S4", "S5", "S6"], "backfill_minutes": 33.33,
                                "why": "expand, dual write, backfill, switch reads, contract"},
        },
    },
    {
        "id": "architecture-v2-outbox-failures", "category": "architecture",
        "request": (
            "Un service de commandes utilise PostgreSQL et un broker de messages. Conception OUTBOX : le "
            "service exécute, dans une seule transaction, INSERT orders + INSERT outbox(event_id, payload, "
            "published_at NULL), puis COMMIT et répond au client. Un relais (une ou plusieurs instances) "
            "boucle : BEGIN ; SELECT … FROM outbox WHERE published_at IS NULL ORDER BY id LIMIT 100 FOR "
            "UPDATE SKIP LOCKED ; pour chaque ligne, publier et attendre l'accusé du broker ; UPDATE "
            "published_at = now() ; COMMIT. En cas d'erreur : ROLLBACK, nouvel essai au tour suivant. "
            "Isolation READ COMMITTED.\n"
            "Conception NAÏVE (pour comparaison) : le service fait COMMIT de la commande, puis publie "
            "directement l'événement.\n"
            "Pour chaque scénario, donne l'effet sur l'événement OrderCreated vu du broker : \"ok\" (publié "
            "une seule fois si la commande existe, jamais sinon), \"duplicate\" (publié au moins deux fois) "
            "ou \"lost\" (commande enregistrée, événement jamais publié).\n"
            "F1 (outbox) : le service plante après INSERT orders, avant COMMIT.\n"
            "F2 (outbox) : le service plante après COMMIT, avant de répondre ; le client ne réessaie pas.\n"
            "F3 (outbox) : le relais plante après l'accusé du broker, avant le COMMIT de published_at.\n"
            "F4 (outbox) : le relais plante après le SELECT, avant de publier.\n"
            "F5 (outbox) : l'accusé du broker se perd (délai dépassé) alors que le message est stocké ; le "
            "relais fait ROLLBACK puis réessaie.\n"
            "F6 (outbox) : deux instances du relais tournent en même temps, sans panne.\n"
            "N1 (naïve) : le service plante après COMMIT, avant de publier.\n"
            "N2 (naïve) : la publication échoue (broker indisponible) ; l'erreur est journalisée, sans "
            "nouvel essai.\n"
            "Choisis aussi la règle du consommateur qui garantit qu'aucun effet n'est appliqué deux fois et "
            "qu'aucun événement n'est ignoré malgré les scénarios outbox : C1 = valider l'offset avant le "
            "traitement ; C2 = traiter puis valider l'offset, sans déduplication ; C3 = dans une même "
            "transaction locale, insérer event_id dans processed_events (clé unique) et appliquer l'effet, "
            "ignorer un event_id déjà présent, puis valider l'offset."
            + _FORMAT + '{"outcomes": {"F1": "ok|duplicate|lost", …, "N2": "…"}, "consumer_rule": "C1|C2|C3"}'
        ),
        "acceptance_criteria": [
            "Effet exact de chaque panne sur la publication",
            "Distinction perte / doublon",
            "Règle d'idempotence du consommateur",
        ],
        "files": {"README.md": "Scénario complet dans la demande : outbox transactionnelle et pannes.\n"},
        "rubric": {
            "schema": "potato.rubric.v2",
            "checks": [
                {"id": "outcomes", "kind": "map_equals", "path": "outcomes", "value": {
                    "F1": "ok", "F2": "ok", "F3": "duplicate", "F4": "ok", "F5": "duplicate",
                    "F6": "ok", "N1": "lost", "N2": "lost"}},
                {"id": "consumer_rule", "kind": "equals", "path": "consumer_rule", "value": "C3"},
            ],
            "passing_example": {"outcomes": {"F1": "ok", "F2": "ok", "F3": "duplicate", "F4": "ok",
                                             "F5": "duplicate", "F6": "ok", "N1": "lost", "N2": "lost"},
                                "consumer_rule": "C3"},
        },
    },
    {
        "id": "architecture-v2-tenant-rls", "category": "architecture",
        "request": (
            "SaaS multitenant sur PostgreSQL 16, schéma partagé. La table invoices a une colonne tenant_id "
            "et la politique RLS : CREATE POLICY t ON invoices USING (tenant_id = "
            "current_setting('app.tenant', true)::uuid). RLS est ENABLE mais pas FORCE. invoices "
            "appartient au rôle app_owner (ni superutilisateur ni BYPASSRLS). L'application se connecte "
            "avec le rôle app_user (non propriétaire). Les routes API passent toutes par le même PgBouncer "
            "en mode transaction, même base, même rôle app_user.\n"
            "P1 (API) : BEGIN ; SET LOCAL app.tenant = $t ; SELECT * FROM invoices WHERE id = $1 ; COMMIT.\n"
            "P2 (API) : SET app.tenant = $t (niveau session, en autocommit) ; puis, en autocommit, SELECT * "
            "FROM invoices.\n"
            "P3 (tâche nocturne) : connexion directe sans PgBouncer, rôle app_owner ; SET app.tenant = $t ; "
            "SELECT * FROM invoices pour produire l'export du tenant $t.\n"
            "P4 (API) : SELECT * FROM invoice_totals, vue matérialisée créée et rafraîchie par app_owner à "
            "partir d'invoices ; app_user a le droit SELECT dessus ; aucune clause WHERE.\n"
            "P5 (API) : BEGIN ; SET LOCAL app.tenant = $t ; SELECT get_invoice($1) ; COMMIT — fonction "
            "SECURITY DEFINER appartenant à app_owner, qui fait SELECT * FROM invoices WHERE id = $1.\n"
            "P6 (API publique) : BEGIN ; SELECT count(*) FROM invoices ; COMMIT — sans aucun réglage de "
            "app.tenant.\n"
            "P7 (API) : BEGIN ; SET LOCAL app.tenant = $t ; SELECT * FROM open_invoices ; COMMIT — vue "
            "simple créée par app_owner sur invoices, sans security_invoker.\n"
            "P8 (tâche) : connexion directe dédiée sans PgBouncer, rôle app_user ; pour chaque tenant, SET "
            "app.tenant = $t (session) puis SELECT * FROM invoices, sur cette même connexion.\n"
            "Quelles routes peuvent renvoyer des lignes appartenant à un autre tenant que celui visé ? "
            "Pour chacune, donne la cause parmi : session_setting_with_transaction_pooling, "
            "table_owner_bypasses_rls, materialized_view_without_rls, security_definer_runs_as_owner, "
            "view_runs_as_owner."
            + _FORMAT + '{"leaking_paths": ["P…"], "safe_paths": ["P…"], "root_causes": {"P…": "cause"}}'
        ),
        "acceptance_criteria": [
            "Chaque route classée fuite ou sûre",
            "Effet du pooling transactionnel sur les réglages de session",
            "Contournements de RLS identifiés avec leur cause",
        ],
        "files": {"README.md": "Scénario complet dans la demande : isolation multitenant par RLS.\n"},
        "rubric": {
            "schema": "potato.rubric.v2",
            "checks": [
                {"id": "leaking_paths", "kind": "set_equals", "path": "leaking_paths",
                 "value": ["P2", "P3", "P4", "P5", "P6", "P7"]},
                {"id": "safe_paths", "kind": "set_equals", "path": "safe_paths", "value": ["P1", "P8"]},
                {"id": "root_causes", "kind": "map_equals", "path": "root_causes", "value": {
                    "P2": "session_setting_with_transaction_pooling",
                    "P3": "table_owner_bypasses_rls",
                    "P4": ["materialized_view_without_rls", "table_owner_bypasses_rls"],
                    "P5": ["security_definer_runs_as_owner", "table_owner_bypasses_rls"],
                    # Sans réglage, la ligne passe par une connexion qu'un SET de session de P2 a pu marquer.
                    "P6": "session_setting_with_transaction_pooling",
                    "P7": ["view_runs_as_owner", "table_owner_bypasses_rls"]}},
            ],
            "passing_example": {
                "leaking_paths": ["P2", "P3", "P4", "P5", "P6", "P7"], "safe_paths": ["P1", "P8"],
                "root_causes": {"P2": "session_setting_with_transaction_pooling",
                                "P3": "table_owner_bypasses_rls",
                                "P4": "materialized_view_without_rls",
                                "P5": "security_definer_runs_as_owner",
                                "P6": "session_setting_with_transaction_pooling",
                                "P7": "view_runs_as_owner"}},
        },
    },
    {
        "id": "architecture-v2-pg-isolation", "category": "architecture",
        "request": (
            "PostgreSQL 16. Pour chaque ordonnancement, deux transactions T1 et T2 commencent (BEGIN puis "
            "leur première instruction) avant que l'une ne valide ; l'application ne réessaie jamais. "
            "Donne le résultat sous READ COMMITTED (RC), REPEATABLE READ (RR) et SERIALIZABLE (SER) : "
            "\"anomaly\" (les deux valident et l'invariant est violé), \"correct\" (les deux valident, "
            "invariant respecté) ou \"serialization_error\" (une transaction échoue avec une erreur de "
            "sérialisation).\n"
            "A (stock, qty = 10) : T1 SELECT qty ; T2 SELECT qty ; T1 UPDATE qty = 9 (valeur calculée par "
            "l'application) ; T1 COMMIT ; T2 UPDATE qty = 9 ; T2 COMMIT. Invariant : deux retraits → qty = 8.\n"
            "B (stock, qty = 1) : T1 et T2 exécutent UPDATE items SET qty = qty - 1 WHERE id = 1 AND qty >= 1 ; "
            "T1 COMMIT avant que T2 ne termine ; 0 ligne modifiée = rupture annoncée au client. Invariant : "
            "jamais qty < 0 ni deux ventes pour une unité.\n"
            "C (garde, deux médecins de garde) : T1 et T2 lisent SELECT count(*) FROM doctors WHERE on_call ; "
            "chacune voit 2 et passe SON PROPRE médecin hors garde (lignes différentes), puis COMMIT. "
            "Invariant : au moins un médecin de garde.\n"
            "D (réservation, sans contrainte unique) : T1 et T2 font SELECT count(*) FROM bookings WHERE "
            "room = 1 AND slot = 9 ; chacune voit 0 et fait INSERT ; puis COMMIT. Invariant : une seule "
            "réservation.\n"
            "E (stock, qty = 10) : T1 SELECT qty FOR UPDATE ; T2 SELECT qty FOR UPDATE (attend) ; T1 UPDATE "
            "qty = lu - 1 ; T1 COMMIT ; T2 obtient sa ligne puis UPDATE qty = lu - 1 ; T2 COMMIT. "
            "Invariant : qty = 8.\n"
            "Ensuite, parmi ces implémentations du retrait de stock, lesquelles garantissent l'invariant SANS "
            "jamais exiger de réessai sur erreur de sérialisation ? O1 : RC, SELECT puis UPDATE avec valeur "
            "calculée ; O2 : RC, UPDATE conditionnel atomique comme B ; O3 : RC, SELECT … FOR UPDATE puis "
            "UPDATE comme E ; O4 : RR, SELECT puis UPDATE ; O5 : SERIALIZABLE, SELECT puis UPDATE."
            + _FORMAT + '{"grid": {"A": {"RC": "…", "RR": "…", "SER": "…"}, …, "E": {…}}, '
            '"safe_without_retry": ["O…"]}'
        ),
        "acceptance_criteria": [
            "Comportement exact de PostgreSQL à chaque niveau d'isolation",
            "Anomalies : mise à jour perdue, write skew, fantôme",
            "Implémentations sûres sans réessai",
        ],
        "files": {"README.md": "Scénario complet dans la demande : niveaux d'isolation PostgreSQL.\n"},
        "rubric": {
            "schema": "potato.rubric.v2",
            "checks": [
                {"id": "grid_A", "kind": "map_equals", "path": "grid.A", "value": {
                    "RC": "anomaly", "RR": "serialization_error", "SER": "serialization_error"}},
                {"id": "grid_B", "kind": "map_equals", "path": "grid.B", "value": {
                    "RC": "correct", "RR": "serialization_error", "SER": "serialization_error"}},
                {"id": "grid_C", "kind": "map_equals", "path": "grid.C", "value": {
                    "RC": "anomaly", "RR": "anomaly", "SER": "serialization_error"}},
                {"id": "grid_D", "kind": "map_equals", "path": "grid.D", "value": {
                    "RC": "anomaly", "RR": "anomaly", "SER": "serialization_error"}},
                {"id": "grid_E", "kind": "map_equals", "path": "grid.E", "value": {
                    "RC": "correct", "RR": "serialization_error", "SER": "serialization_error"}},
                {"id": "safe_without_retry", "kind": "set_equals", "path": "safe_without_retry",
                 "value": ["O2", "O3"]},
            ],
            "passing_example": {
                "grid": {"A": {"RC": "anomaly", "RR": "serialization_error", "SER": "serialization_error"},
                         "B": {"RC": "correct", "RR": "serialization_error", "SER": "serialization_error"},
                         "C": {"RC": "anomaly", "RR": "anomaly", "SER": "serialization_error"},
                         "D": {"RC": "anomaly", "RR": "anomaly", "SER": "serialization_error"},
                         "E": {"RC": "correct", "RR": "serialization_error", "SER": "serialization_error"}},
                "safe_without_retry": ["O2", "O3"]},
        },
    },
    {
        "id": "architecture-v2-recovery-objectives", "category": "architecture",
        "request": (
            "Reprise après sinistre d'un primaire PostgreSQL. Base backup quotidienne démarrée à 02:00, "
            "terminée à 02:40, taille 600 Go ; restauration à 500 Mo/s (1 Go = 1 000 Mo). Le WAL est "
            "généré à 3 Go/heure, uniformément ; il est rejoué à 60 Mo/s, depuis le DÉBUT de la base backup "
            "utilisée. Après le rejeu, le démarrage prend 2 minutes. Le primaire est perdu entièrement "
            "(disque compris) à 14:30 ; seul le WAL archivé survit. Un segment WAL fait 16 Mo ; il est "
            "archivé dès qu'il est plein, ou au plus tard après archive_timeout = 300 s ; l'archivage est "
            "instantané.\n"
            "1) Durée de reprise (RTO, minutes) avec cette architecture, en restaurant la dernière base "
            "backup terminée.\n2) Perte de données maximale possible (secondes d'écritures validées "
            "perdues).\n"
            "3) Objectif : RTO ≤ 15 minutes ET perte garantie ≤ 1 seconde. Quelles options le satisfont ? "
            "R1 : base backup toutes les 6 h (02:00, 08:00, 14:00, 20:00 ; 40 minutes chacune), rien "
            "d'autre ; R2 : réplica asynchrone en streaming, promu en 1 minute, retard mesuré p99 0,3 s mais "
            "sans borne garantie ; R3 : réplica synchrone (synchronous_commit = on, un standby synchrone), "
            "promu en 1 minute ; R4 : archive_timeout = 1 s, rien d'autre ; R5 : R3 et R4 ensemble."
            + _FORMAT + '{"rto_minutes": nombre, "max_data_loss_seconds": nombre, "compliant_options": ["R…"]}'
        ),
        "acceptance_criteria": [
            "RTO calculé à partir des débits et du point de départ du rejeu",
            "Perte maximale déduite du remplissage des segments",
            "Options conformes aux deux objectifs",
        ],
        "files": {"README.md": "Scénario complet dans la demande : objectifs RPO/RTO PostgreSQL.\n"},
        "rubric": {
            "schema": "potato.rubric.v2",
            "checks": [
                # 1 200 s de restauration + 37 500 Mo / 60 Mo/s (625 s) + 120 s = 32,42 min.
                {"id": "rto_minutes", "kind": "number_range", "path": "rto_minutes", "min": 32.2, "max": 32.6},
                # 16 Mo à 0,8333 Mo/s : un segment se remplit en 19,2 s, bien avant 300 s.
                {"id": "max_data_loss_seconds", "kind": "number_range", "path": "max_data_loss_seconds",
                 "min": 19.0, "max": 19.4},
                {"id": "compliant_options", "kind": "set_equals", "path": "compliant_options",
                 "value": ["R3", "R5"]},
            ],
            "passing_example": {"rto_minutes": 32.42, "max_data_loss_seconds": 19.2,
                                "compliant_options": ["R3", "R5"]},
        },
    },
    {
        "id": "architecture-v2-event-ordering", "category": "architecture",
        "request": (
            "Kafka, topic orders de 12 partitions, clé = customer_id, partitionneur par défaut "
            "(hash(clé) modulo nombre de partitions). Garantie visée : les événements d'un même client "
            "sont traités pour la première fois dans leur ordre de production. Un retraitement (doublon) "
            "n'est PAS une violation. Pour chaque changement, indique s'il peut violer cette garantie.\n"
            "C1 : passer le topic à 24 partitions pendant le trafic.\n"
            "C2 : chaque consommateur traite les messages d'une même partition en parallèle, avec un pool "
            "de 8 threads.\n"
            "C3 : un message en échec part dans un topic de retry consommé plus tard ; le flux principal "
            "continue.\n"
            "C4 : producteur enable.idempotence = true, acks = all, retries activés, "
            "max.in.flight.requests.per.connection = 5.\n"
            "C5 : producteur enable.idempotence = false, retries activés, "
            "max.in.flight.requests.per.connection = 5.\n"
            "C6 : un thread par partition, traitement séquentiel, offset validé après traitement ; un "
            "rééquilibrage du groupe survient en cours de route.\n"
            "C7 : la clé devient order_id au lieu de customer_id (un client a plusieurs commandes)."
            + _FORMAT + '{"violating": ["C…"], "preserving": ["C…"]}'
        ),
        "acceptance_criteria": [
            "Effet du partitionnement sur l'ordre par clé",
            "Parallélisme et retries côté consommateur et producteur",
            "Doublons distingués des violations d'ordre",
        ],
        "files": {"README.md": "Scénario complet dans la demande : ordre par client dans Kafka.\n"},
        "rubric": {
            "schema": "potato.rubric.v2",
            "checks": [
                {"id": "violating", "kind": "set_equals", "path": "violating",
                 "value": ["C1", "C2", "C3", "C5", "C7"]},
                {"id": "preserving", "kind": "set_equals", "path": "preserving", "value": ["C4", "C6"]},
            ],
            "passing_example": {"violating": ["C1", "C2", "C3", "C5", "C7"], "preserving": ["C4", "C6"]},
        },
    },
    {
        "id": "architecture-v2-read-your-writes", "category": "architecture",
        "request": (
            "Un service de profils : un primaire PostgreSQL et des réplicas asynchrones. Un disjoncteur "
            "retire tout réplica dont le retard dépasse 2 s : le retard d'un réplica en service est donc "
            "toujours ≤ 2 s. Charge : 20 000 lectures/s au total, 300 écritures/s faites par des "
            "utilisateurs distincts ; chaque utilisateur fait au plus 1 lecture/s. Le primaire supporte au "
            "plus 6 000 requêtes/s (lectures + écritures). Exigences : (a) un utilisateur voit toujours sa "
            "propre écriture dans ses lectures suivantes ; (b) les autres utilisateurs la voient en 5 s au "
            "plus ; (c) la charge du primaire reste dans sa capacité.\n"
            "O1 : toutes les lectures sur les réplicas.\n"
            "O2 : après une écriture, les lectures de CET utilisateur vont au primaire pendant 5 s ; toutes "
            "les autres lectures vont aux réplicas.\n"
            "O3 : chaque lecture d'un utilisateur porte le LSN de sa dernière écriture ; le réplica attend "
            "d'avoir rejoué ce LSN avant de répondre ; toutes les lectures vont aux réplicas.\n"
            "O4 : toutes les lectures sur le primaire.\n"
            "O5 : cache devant les réplicas (TTL 60 s) ; l'application supprime la clé du cache après chaque "
            "écriture ; en cas d'absence, la lecture va au réplica puis remplit le cache.\n"
            "O6 : comme O2, mais pendant 1 s seulement.\n"
            "Quelles options satisfont (a), (b) et (c) ensemble ?"
            + _FORMAT + '{"compliant_options": ["O…"], "primary_load_O2": nombre (requêtes/s au pire)}'
        ),
        "acceptance_criteria": [
            "Lecture de ses propres écritures malgré le retard des réplicas",
            "Course entre invalidation de cache et réplica en retard",
            "Capacité du primaire calculée",
        ],
        "files": {"README.md": "Scénario complet dans la demande : cohérence lecture après écriture.\n"},
        "rubric": {
            "schema": "potato.rubric.v2",
            "checks": [
                {"id": "compliant_options", "kind": "set_equals", "path": "compliant_options",
                 "value": ["O2", "O3"]},
                # 300 écritures/s + 300 × 5 utilisateurs dans la fenêtre × 1 lecture/s = 1 800.
                {"id": "primary_load_O2", "kind": "number_range", "path": "primary_load_O2",
                 "min": 1800, "max": 1800},
            ],
            "passing_example": {"compliant_options": ["O2", "O3"], "primary_load_O2": 1800},
        },
    },
    {
        "id": "architecture-v2-fencing", "category": "architecture",
        "request": (
            "Un seul travailleur à la fois doit écrire dans un stockage partagé. Hypothèses : un processus "
            "peut être suspendu jusqu'à 30 s (pause GC) à n'importe quel moment, y compris entre une "
            "vérification et une écriture ; les horloges peuvent dériver ; le réseau peut retarder les "
            "messages ; le bail d'un verrou dure 10 s. Propriété exigée : après la première écriture "
            "acceptée d'un nouveau détenteur, aucune écriture d'un ancien détenteur n'est plus appliquée.\n"
            "D1 : verrou Redis SET NX PX 10000 ; avant chaque écriture, le détenteur vérifie par GET que la "
            "clé porte toujours son identifiant, puis écrit.\n"
            "D2 : même verrou, plus un jeton de clôture croissant (INCR) remis à chaque acquisition ; le "
            "stockage refuse toute écriture dont le jeton est inférieur au plus grand jeton déjà vu.\n"
            "D3 : verrou ZooKeeper par nœud éphémère, sans jeton.\n"
            "D4 : même verrou que D1 ; juste après l'acquisition, le détenteur lit la version v de la "
            "ressource, et chaque écriture est UPDATE … SET …, version = version + 1 WHERE id = $1 AND "
            "version = v (0 ligne → abandon).\n"
            "D5 : Redlock sur 5 instances Redis indépendantes, sans jeton.\n"
            "D6 : verrou Redis ; le détenteur n'écrit que si son horloge locale indique qu'il reste plus de "
            "2 s de bail."
            + _FORMAT + '{"preserving": ["D…"], "violating": ["D…"]}'
        ),
        "acceptance_criteria": [
            "Effet des pauses de processus sur un bail",
            "Rôle d'un contrôle fait par le stockage lui-même",
            "Chaque conception classée",
        ],
        "files": {"README.md": "Scénario complet dans la demande : verrous distribués et clôture.\n"},
        "rubric": {
            "schema": "potato.rubric.v2",
            "checks": [
                {"id": "preserving", "kind": "set_equals", "path": "preserving", "value": ["D2", "D4"]},
                {"id": "violating", "kind": "set_equals", "path": "violating",
                 "value": ["D1", "D3", "D5", "D6"]},
            ],
            "passing_example": {"preserving": ["D2", "D4"], "violating": ["D1", "D3", "D5", "D6"]},
        },
    },
    {
        "id": "architecture-v2-offline-sync", "category": "architecture",
        "request": (
            "Synchronisation hors ligne entre deux appareils A et B, avec horloges vectorielles [A, B]. "
            "Toutes les modifications portent sur le champ phone de la fiche R :\n"
            "e1 sur A, horloge [1, 0], phone = 1\n"
            "e2 sur B, horloge [1, 1], phone = 2\n"
            "e3 sur A, horloge [2, 0], phone = 3\n"
            "e4 sur B, horloge [1, 2], phone = 4\n"
            "e5 sur A, horloge [3, 2], phone = 5\n"
            "1) Quelles paires d'événements sont concurrentes (aucune horloge n'est inférieure ou égale à "
            "l'autre) ? 2) Après réception de tous les événements, quelle valeur de phone est déterminée "
            "sans résolution de conflit, et faut-il une résolution manuelle ?\n"
            "3) Suppressions : un appareil peut rester hors ligne jusqu'à 30 jours puis renvoyer sa copie "
            "des fiches. Les marqueurs de suppression (tombstones) sont purgés après 7 jours. Une fiche "
            "supprimée peut-elle réapparaître ? Quelle durée minimale de conservation des marqueurs (jours) "
            "l'empêche ? 4) Droit à l'oubli et audit obligatoire : que doit contenir le marqueur ? T1 = la "
            "copie complète de la fiche ; T2 = l'identifiant de la fiche et l'horloge vectorielle de la "
            "suppression ; T3 = l'identifiant, le nom et le téléphone, pour l'audit."
            + _FORMAT + '{"concurrent_pairs": ["eX-eY"], "final_phone": nombre, '
            '"manual_resolution_needed": true|false, "resurrection_possible": true|false, '
            '"min_tombstone_retention_days": nombre, "tombstone_content": "T1|T2|T3"}'
        ),
        "acceptance_criteria": [
            "Concurrence déduite des horloges vectorielles",
            "Résurrection des suppressions et durée des marqueurs",
            "Droit à l'oubli compatible avec l'audit",
        ],
        "files": {"README.md": "Scénario complet dans la demande : synchronisation hors ligne.\n"},
        "rubric": {
            "schema": "potato.rubric.v2",
            "checks": [
                {"id": "concurrent_pairs", "kind": "pair_set_equals", "path": "concurrent_pairs",
                 "value": ["e2-e3", "e3-e4"]},
                {"id": "final_phone", "kind": "number_range", "path": "final_phone", "min": 5, "max": 5},
                {"id": "manual_resolution_needed", "kind": "equals", "path": "manual_resolution_needed",
                 "value": "false"},
                {"id": "resurrection_possible", "kind": "equals", "path": "resurrection_possible",
                 "value": "true"},
                {"id": "min_tombstone_retention_days", "kind": "number_range",
                 "path": "min_tombstone_retention_days", "min": 30, "max": 31},
                {"id": "tombstone_content", "kind": "equals", "path": "tombstone_content", "value": "T2"},
            ],
            "passing_example": {"concurrent_pairs": ["e2-e3", "e3-e4"], "final_phone": 5,
                                "manual_resolution_needed": False, "resurrection_possible": True,
                                "min_tombstone_retention_days": 30, "tombstone_content": "T2"},
        },
    },
]
