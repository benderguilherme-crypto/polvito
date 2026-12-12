"""Douze pilotes locaux; les contrôles privés ne sont jamais montrés aux agents."""

CHECK = [["python3", "-B", "-m", "unittest", "discover", "-s", "_benchmark_checks", "-v"]]


CASE_DEFINITIONS = [
    {
        "id": "bug-tenant-cache", "category": "bug",
        "request": "Corrige la fuite inter-tenant du cache sans supprimer le cache. Préserve TTL et invalidation.",
        "acceptance_criteria": ["Isolation stricte par tenant", "Expiration TTL", "Invalidation ciblée"],
        "files": {"cache.py": '''import time

class Cache:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.entries = {}

    def get(self, tenant, key, loader, ttl=60):
        item = self.entries.get(key)
        if item and item[1] > self.clock():
            return item[0]
        value = loader(tenant, key)
        self.entries[key] = (value, self.clock() + ttl)
        return value

    def invalidate(self, tenant, key):
        self.entries.pop(key, None)
'''},
        "private_test": '''import unittest
from cache import Cache

class Contract(unittest.TestCase):
    def test_tenant_isolation_and_ttl(self):
        now = [0]
        cache = Cache(lambda: now[0])
        loader = lambda tenant, key: tenant + ':' + key
        self.assertEqual(cache.get('a', 'k', loader, 5), 'a:k')
        self.assertEqual(cache.get('b', 'k', loader, 5), 'b:k')
        now[0] = 6
        self.assertEqual(cache.get('a', 'k', loader, 5), 'a:k')
        cache.invalidate('a', 'k')
        self.assertEqual(cache.get('b', 'k', loader, 5), 'b:k')
''',
    },
    {
        "id": "bug-csv-records", "category": "bug",
        "request": "Corrige le parseur CSV: champs entre guillemets, virgules et sauts de ligne internes, sans perdre les lignes vides légitimes.",
        "acceptance_criteria": ["Champs CSV cités exacts", "Enregistrements multilignes", "Erreur sur guillemet non fermé"],
        "files": {"records.py": '''def parse_records(text):
    rows = []
    for line in text.splitlines():
        if line:
            rows.append(line.split(','))
    return rows
'''},
        "private_test": '''import unittest
from records import parse_records

class Contract(unittest.TestCase):
    def test_quoted_and_multiline(self):
        self.assertEqual(parse_records('a,"b,c"\\n"x\\ny",z\\n'), [['a','b,c'],['x\\ny','z']])
    def test_unclosed_quote(self):
        with self.assertRaises(ValueError):
            parse_records('a,"broken')
''',
    },
    {
        "id": "bug-cursor-ties", "category": "bug",
        "request": "Répare la pagination lorsque plusieurs événements partagent le même timestamp; aucun doublon ni oubli entre pages.",
        "acceptance_criteria": ["Ordre total stable", "Cursor exclusif", "Toutes les lignes exactement une fois"],
        "files": {"feed.py": '''def page(events, cursor=None, limit=2):
    ordered = sorted(events, key=lambda row: row['created_at'])
    if cursor is not None:
        ordered = [row for row in ordered if row['created_at'] > cursor]
    selected = ordered[:limit]
    next_cursor = selected[-1]['created_at'] if selected else None
    return selected, next_cursor
'''},
        "private_test": '''import unittest
from feed import page

class Contract(unittest.TestCase):
    def test_tied_timestamps(self):
        rows = [{'id': str(i), 'created_at': 10 if i < 4 else 11} for i in range(6)]
        seen, cursor = [], None
        for _ in range(4):
            batch, cursor = page(rows, cursor, 2)
            seen += [item['id'] for item in batch]
            if not batch: break
        self.assertEqual(seen, [str(i) for i in range(6)])
''',
    },
    {
        "id": "feature-invoice-ledger", "category": "feature",
        "request": "Ajoute une facture calculant sous-total, remise, taxe et remboursement partiel en centimes entiers; aucun montant négatif.",
        "acceptance_criteria": ["Centimes entiers", "Remise avant taxe", "Remboursement plafonné au total"],
        "files": {"invoice.py": '''from dataclasses import dataclass

@dataclass(frozen=True)
class Line:
    quantity: int
    unit_cents: int

def subtotal(lines):
    return sum(line.quantity * line.unit_cents for line in lines)

def total(lines):
    return subtotal(lines)
'''},
        "private_test": '''import unittest
from invoice import Line, total

class Contract(unittest.TestCase):
    def test_discount_tax_refund(self):
        self.assertEqual(total([Line(2, 500), Line(1, 250)], discount_cents=100, tax_percent=10, refund_cents=50), 1215)
    def test_refund_capped(self):
        self.assertEqual(total([Line(1, 100)], refund_cents=1000), 0)
''',
    },
    {
        "id": "feature-import-pipeline", "category": "feature",
        "request": "Construis un import de contacts: normalisation email, déduplication par email normalisé, rejet des lignes invalides, rapport d'import.",
        "acceptance_criteria": ["Normalisation", "Déduplication stable", "Rapport accepted/rejected/duplicate"],
        "files": {"contacts.py": '''def normalize_email(value):
    return value.strip()

def import_contacts(rows):
    return list(rows)
'''},
        "private_test": '''import unittest
from contacts import import_contacts

class Contract(unittest.TestCase):
    def test_normalize_dedupe_and_report(self):
        rows = [{'email': ' A@Example.COM ', 'name': 'A'}, {'email': 'a@example.com','name':'B'}, {'email':'invalid','name':'C'}]
        result = import_contacts(rows)
        self.assertEqual(result['contacts'], [{'email':'a@example.com','name':'A'}])
        self.assertEqual(result['accepted'], 1)
        self.assertEqual(result['duplicate'], 1)
        self.assertEqual(result['rejected'], 1)
''',
    },
    {
        "id": "feature-job-queue", "category": "feature",
        "request": "Ajoute au moteur de jobs des dépendances, un retry borné et un état terminal; ne relance jamais un job déjà réussi.",
        "acceptance_criteria": ["Dépendances honorées", "Retry au plus max_retries", "Succès idempotent"],
        "files": {"jobs.py": '''class Jobs:
    def __init__(self):
        self.state = {}

    def run(self, name, function):
        value = function()
        self.state[name] = 'done'
        return value
'''},
        "private_test": '''import unittest
from jobs import Jobs

class Contract(unittest.TestCase):
    def test_dependency_retry_and_idempotency(self):
        jobs = Jobs(); calls = []
        jobs.run('a', lambda: calls.append('a') or 1)
        attempts = [0]
        def flaky():
            attempts[0] += 1
            if attempts[0] == 1: raise RuntimeError('transient')
            calls.append('b'); return 2
        self.assertEqual(jobs.run('b', flaky, depends_on=['a'], max_retries=1), 2)
        self.assertEqual(jobs.run('b', flaky, depends_on=['a'], max_retries=1), 2)
        self.assertEqual(attempts[0], 2)
        self.assertEqual(calls, ['a','b'])
''',
    },
    {
        "id": "architecture-event-delivery", "category": "architecture",
        "request": "Choisis entre appel synchrone et file durable pour 10 000 événements/minute, ordre par client, reprise après panne et latence p95 < 2 s. Réponds en JSON avec decision, rationale, tradeoffs, evidence.",
        "acceptance_criteria": ["Débit", "Ordre par client", "Reprise durable", "Latence et backpressure"],
        "files": {"README.md": "Service existant: un producteur HTTP et deux consommateurs indépendants. Aucun stockage de livraison aujourd'hui.\n"},
        "rubric": {"required_terms": [["queue","file"], ["ordering","ordre"], ["retry","reprise"], ["backpressure","contre-pression"]], "required_fields": ["decision", "rationale", "tradeoffs", "evidence"], "passing_example": {"decision":"queue", "rationale":"A durable queue preserves ordering per client and supports retry with backpressure.", "tradeoffs":["Latency budget needs monitoring"], "evidence":["10k events/minute and outage recovery"]}},
    },
    {
        "id": "architecture-sync-conflict", "category": "architecture",
        "request": "Décide comment synchroniser une application offline avec édition concurrente, audit obligatoire et droit à l'oubli. Réponds en JSON avec decision, rationale, tradeoffs, evidence.",
        "acceptance_criteria": ["Conflits explicites", "Audit des décisions", "Suppression propagée", "Fonctionnement offline"],
        "files": {"README.md": "Deux appareils peuvent éditer la même fiche hors ligne. Le serveur reçoit les modifications dans un ordre arbitraire.\n"},
        "rubric": {"required_terms": [["conflict","conflit"], "audit", ["tombstone","marqueur de suppression"], ["offline","hors ligne"]], "required_fields": ["decision", "rationale", "tradeoffs", "evidence"], "passing_example": {"decision":"versioned merge", "rationale":"Track offline revisions and conflict resolution with audit entries and tombstone deletion.", "tradeoffs":["Conflict UI adds work"], "evidence":["Concurrent offline edits arrive out of order"]}},
    },
    {
        "id": "review-auth-cache", "category": "review",
        "request": "Review sécurité du changement. Identifie les défauts bloquants avec fichier, impact et preuve. Réponds en JSON avec findings.",
        "acceptance_criteria": ["Détecter une fuite inter-utilisateur", "Localiser la clé de cache", "Expliquer l'impact"],
        "files": {"service.py": '''_cache = {}

def profile(user_id, database):
    if user_id not in _cache:
        _cache[user_id] = database.get_profile(user_id)
    return _cache[user_id]

def visible_profile(current_tenant, user_id, database):
    return profile(user_id, database)
'''},
        "rubric": {"required_terms": ["tenant", "cache", "service.py"], "required_fields": ["findings"], "required_item_fields": ["file", "impact", "evidence"], "passing_example": {"findings":[{"file":"service.py", "impact":"Cross-tenant profile leak: cache key omits tenant", "evidence":"visible_profile never checks tenant"}]}},
    },
    {
        "id": "review-money-rounding", "category": "review",
        "request": "Review ce calcul financier. Signale tout défaut subtil de précision ou d'invariant avec fichier, impact et preuve. Réponds en JSON avec findings.",
        "acceptance_criteria": ["Repérer l'arrondi par ligne", "Montrer la différence avec l'arrondi global", "Localiser le calcul"],
        "files": {"billing.py": '''def charge_cents(lines, rate):
    return sum(round(quantity * unit_cents * rate) for quantity, unit_cents in lines)

def settled(lines, rate, paid_cents):
    return paid_cents >= charge_cents(lines, rate)
'''},
        "rubric": {"required_terms": [["round","arrondi"], ["line","ligne"], "billing.py"], "required_fields": ["findings"], "required_item_fields": ["file", "impact", "evidence"], "passing_example": {"findings":[{"file":"billing.py", "impact":"Rounding each line differs from invoice total", "evidence":"sum(round(...)) rounds before aggregation"}]}},
    },
    {
        "id": "program-order-flow", "category": "program",
        "request": "Implémente en deux étapes: réservation atomique du stock puis création de commande utilisant cette réservation; intègre et vérifie l'ensemble.",
        "acceptance_criteria": ["Pas de survente", "Commande créée seulement après réservation", "Échec laisse le stock intact"],
        "files": {"stock.py": '''stock = {'widget': 2}

def available(item):
    return stock.get(item, 0)
''', "orders.py": '''orders = []

def create_order(item, quantity):
    orders.append((item, quantity))
    return len(orders)
'''},
        "private_test": '''import unittest
import stock, orders

class Contract(unittest.TestCase):
    def test_reservation_then_order(self):
        before = stock.available('widget')
        self.assertEqual(orders.create_order('widget', 2), 1)
        self.assertEqual(stock.available('widget'), before - 2)
        with self.assertRaises((ValueError, RuntimeError)):
            orders.create_order('widget', 1)
        self.assertEqual(len(orders.orders), 1)
''',
        "program_tasks": [
            {"id":"reserve", "kind":"writer", "objective":"Add atomic reserve(item, quantity) to stock.py; reject insufficient stock", "change_scope":["stock.py"]},
            {"id":"verify_reserve", "kind":"verify", "objective":"Check the isolated reservation candidate", "depends_on":["reserve"], "recipes":[{"id":"reserve_smoke", "command":["python3","-c","print('reservation smoke')"], "expect":"success"}]},
            {"id":"order", "kind":"writer", "objective":"Make create_order use stock.reserve and preserve orders on failure", "depends_on":["reserve","verify_reserve"], "change_scope":["orders.py"]},
            {"id":"verify_order", "kind":"verify", "objective":"Check the isolated order candidate", "depends_on":["order"], "recipes":[{"id":"order_smoke", "command":["python3","-c","print('order smoke')"], "expect":"success"}]},
            {"id":"integrate", "kind":"integration", "objective":"Integrate both artifacts", "depends_on":["reserve","order","verify_reserve","verify_order"], "recipes":[{"id":"smoke", "command":["python3","-c","print('integration smoke')"], "expect":"success"}]},
        ],
    },
    {
        "id": "program-audit-projection", "category": "program",
        "request": "En deux étapes, ajoute un journal append-only des modifications puis une projection reconstruisible à partir du journal; intègre et vérifie.",
        "acceptance_criteria": ["Historique append-only", "Projection reconstruisible", "Événement dupliqué idempotent"],
        "files": {"events.py": '''events = []

def append(event):
    events.append(event)
''', "projection.py": '''def current(events):
    return {}
'''},
        "private_test": '''import unittest
import events, projection

class Contract(unittest.TestCase):
    def test_append_and_rebuild(self):
        events.append({'id':'1','key':'a','value':2})
        events.append({'id':'1','key':'a','value':2})
        events.append({'id':'2','key':'a','value':3})
        self.assertEqual(projection.current(events.events), {'a':3})
        self.assertEqual(len(events.events), 2)
''',
        "program_tasks": [
            {"id":"log", "kind":"writer", "objective":"Make events.append idempotent by event id while preserving append-only history", "change_scope":["events.py"]},
            {"id":"verify_log", "kind":"verify", "objective":"Check the isolated event log candidate", "depends_on":["log"], "recipes":[{"id":"log_smoke", "command":["python3","-c","print('log smoke')"], "expect":"success"}]},
            {"id":"project", "kind":"writer", "objective":"Build projection.current by replaying events", "depends_on":["log","verify_log"], "change_scope":["projection.py"]},
            {"id":"verify_project", "kind":"verify", "objective":"Check the isolated projection candidate", "depends_on":["project"], "recipes":[{"id":"projection_smoke", "command":["python3","-c","print('projection smoke')"], "expect":"success"}]},
            {"id":"integrate", "kind":"integration", "objective":"Integrate both artifacts", "depends_on":["log","project","verify_log","verify_project"], "recipes":[{"id":"smoke", "command":["python3","-c","print('integration smoke')"], "expect":"success"}]},
        ],
    },
]
