"""Réponses attendues des cas PostgreSQL rejouées sur un vrai serveur jetable.

Cluster temporaire (initdb), socket Unix privé, aucune écoute réseau, arrêté et
supprimé en fin de test. Ignoré si PostgreSQL n'est pas installé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import json
import queue
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path

from test_benchmark_cases_v2 import expected

PORT = "54391"
TENANT_A = "00000000-0000-0000-0000-00000000000a"
TENANT_B = "00000000-0000-0000-0000-00000000000b"


class Session:
    """Une connexion psql pilotée instruction par instruction."""

    def __init__(self, socket_dir, user):
        self.process = subprocess.Popen(
            ["psql", "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=0", "-h", socket_dir,
             "-p", PORT, "-U", user, "-d", "bench"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1)
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line.rstrip("\n"))

    def send(self, sql):
        self.process.stdin.write(sql + "\n\\echo __END__\n")
        self.process.stdin.flush()

    def collect(self, timeout=10):
        output = []
        while True:
            line = self.lines.get(timeout=timeout)
            if line == "__END__":
                return output
            output.append(line)

    def run(self, sql):
        self.send(sql)
        return self.collect()

    def blocked(self, sql):
        """Envoie une instruction qui doit attendre un verrou ; vérifie qu'elle attend."""
        self.send(sql)
        try:
            self.lines.get(timeout=0.7)
        except queue.Empty:
            return True
        raise AssertionError(f"statement did not block: {sql}")

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=10)
        self.process.stdout.close()


@unittest.skipUnless(shutil.which("initdb") and shutil.which("pg_ctl") and shutil.which("psql"),
                     "PostgreSQL non installé")
class PostgresFacts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix="pgv2-")
        root = Path(cls.temporary.name)
        cls.socket = str(root)
        data = root / "data"
        subprocess.run(["initdb", "-D", str(data), "-U", "postgres", "--auth=trust", "-E", "UTF8",
                        "--no-locale"], check=True, capture_output=True)
        subprocess.run(["pg_ctl", "-D", str(data), "-l", str(root / "log"), "-w", "-o",
                        f"-k {root} -c listen_addresses='' -p {PORT}", "start"],
                       check=True, capture_output=True)
        cls.data = data
        admin = subprocess.run(["psql", "-X", "-q", "-h", cls.socket, "-p", PORT, "-U", "postgres",
                                "-d", "postgres", "-c", "CREATE DATABASE bench"],
                               check=True, capture_output=True)
        del admin
        cls.sessions = []

    @classmethod
    def tearDownClass(cls):
        for session in cls.sessions:
            try:
                session.close()
            except Exception:
                session.process.kill()
        subprocess.run(["pg_ctl", "-D", str(cls.data), "-m", "immediate", "stop"], capture_output=True)
        cls.temporary.cleanup()

    def session(self, user="postgres"):
        session = Session(self.socket, user)
        self.sessions.append(session)
        return session

    # --- Isolation : chaque ordonnancement, à chaque niveau. ---
    def schedule(self, name, level):
        admin = self.session()
        admin.run("DROP TABLE IF EXISTS items, doctors, bookings;"
                  "CREATE TABLE items(id int primary key, qty int);"
                  f"INSERT INTO items VALUES (1, {1 if name == 'B' else 10});"
                  "CREATE TABLE doctors(id int primary key, on_call bool);"
                  "INSERT INTO doctors VALUES (1, true), (2, true);"
                  "CREATE TABLE bookings(room int, slot int);")
        t1, t2 = self.session(), self.session()
        begin = f"BEGIN ISOLATION LEVEL {level};"
        log = []
        if name == "A":
            log += t1.run(begin + "SELECT qty FROM items WHERE id = 1;")
            log += t2.run(begin + "SELECT qty FROM items WHERE id = 1;")
            log += t1.run("UPDATE items SET qty = 9 WHERE id = 1; COMMIT;")
            log += t2.run("UPDATE items SET qty = 9 WHERE id = 1; COMMIT;")
        elif name == "B":
            log += t1.run(begin + "UPDATE items SET qty = qty - 1 WHERE id = 1 AND qty >= 1;")
            t2.blocked(begin + "UPDATE items SET qty = qty - 1 WHERE id = 1 AND qty >= 1;")
            log += t1.run("COMMIT;")
            log += t2.collect() + t2.run("COMMIT;")
        elif name in {"C", "D"}:
            read = ("SELECT count(*) FROM doctors WHERE on_call;" if name == "C" else
                    "SELECT count(*) FROM bookings WHERE room = 1 AND slot = 9;")
            log += t1.run(begin + read)
            log += t2.run(begin + read)
            if name == "C":
                log += t1.run("UPDATE doctors SET on_call = false WHERE id = 1;")
                log += t2.run("UPDATE doctors SET on_call = false WHERE id = 2;")
            else:
                log += t1.run("INSERT INTO bookings VALUES (1, 9);")
                log += t2.run("INSERT INTO bookings VALUES (1, 9);")
            log += t1.run("COMMIT;")
            log += t2.run("COMMIT;")
        elif name == "E":
            log += t1.run(begin + "SELECT qty FROM items WHERE id = 1 FOR UPDATE;")
            t2.blocked(begin + "SELECT qty FROM items WHERE id = 1 FOR UPDATE;")
            log += t1.run("UPDATE items SET qty = 9 WHERE id = 1; COMMIT;")
            read = t2.collect()
            log += read
            if read and read[0].strip().isdigit():
                log += t2.run(f"UPDATE items SET qty = {int(read[0]) - 1} WHERE id = 1;")
            log += t2.run("COMMIT;")
        if any("could not serialize" in line for line in log):
            return "serialization_error"
        final = {
            "A": ("SELECT qty FROM items", lambda value: value == 8),
            "B": ("SELECT qty FROM items", lambda value: value == 0),
            "C": ("SELECT count(*) FROM doctors WHERE on_call", lambda value: value >= 1),
            "D": ("SELECT count(*) FROM bookings", lambda value: value == 1),
            "E": ("SELECT qty FROM items", lambda value: value == 8),
        }[name]
        value = int(admin.run(final[0] + ";")[0])
        return "correct" if final[1](value) else "anomaly"

    def test_isolation_grid_matches_postgresql(self):
        levels = {"RC": "READ COMMITTED", "RR": "REPEATABLE READ", "SER": "SERIALIZABLE"}
        observed = {}
        for name in "ABCDE":
            observed[name] = {short: self.schedule(name, level) for short, level in levels.items()}
            self.assertEqual(observed[name], expected("architecture-v2-pg-isolation", f"grid_{name}")["value"],
                             name)
        # Sûr sans réessai : seules les implémentations dont l'issue est « correct ».
        options = {"O1": observed["A"]["RC"], "O2": observed["B"]["RC"], "O3": observed["E"]["RC"],
                   "O4": observed["A"]["RR"], "O5": observed["A"]["SER"]}
        self.assertEqual({name for name, outcome in options.items() if outcome == "correct"},
                         set(expected("architecture-v2-pg-isolation", "safe_without_retry")["value"]))

    # --- RLS multitenant : chaque route, telle que décrite. ---
    def test_tenant_routes_match_postgresql(self):
        admin = self.session()
        admin.run(
            "DROP ROLE IF EXISTS app_owner; DROP ROLE IF EXISTS app_user;"
            "CREATE ROLE app_owner LOGIN; CREATE ROLE app_user LOGIN;"
            "GRANT CREATE ON SCHEMA public TO app_owner;")
        owner = self.session("app_owner")
        owner.run(
            "CREATE TABLE invoices(id int primary key, tenant_id uuid, amount int);"
            f"INSERT INTO invoices VALUES (1, '{TENANT_A}', 10), (2, '{TENANT_A}', 20), (3, '{TENANT_B}', 30);"
            "ALTER TABLE invoices ENABLE ROW LEVEL SECURITY;"
            "CREATE POLICY t ON invoices USING (tenant_id = current_setting('app.tenant', true)::uuid);"
            "CREATE MATERIALIZED VIEW invoice_totals AS SELECT tenant_id, sum(amount) FROM invoices GROUP BY tenant_id;"
            "REFRESH MATERIALIZED VIEW invoice_totals;"
            "CREATE VIEW open_invoices AS SELECT * FROM invoices;"
            "CREATE FUNCTION get_invoice(wanted int) RETURNS SETOF invoices SECURITY DEFINER LANGUAGE sql "
            "AS 'SELECT * FROM invoices WHERE id = wanted';"
            "GRANT SELECT ON invoices, invoice_totals, open_invoices TO app_user;"
            "GRANT EXECUTE ON FUNCTION get_invoice(int) TO app_user;")

        def tenants(rows):
            return {row.split("|")[0] for row in rows if row}

        leaks = {}
        user = self.session("app_user")
        leaks["P1"] = tenants(user.run(
            f"BEGIN; SET LOCAL app.tenant = '{TENANT_A}'; SELECT tenant_id FROM invoices WHERE id = 3; COMMIT;"))
        # Pooling transactionnel : le SET de session du client A part sur une connexion,
        # son SELECT sur une autre, que le client B avait réglée sur son tenant.
        first, second = self.session("app_user"), self.session("app_user")
        second.run(f"SET app.tenant = '{TENANT_B}';")
        first.run(f"SET app.tenant = '{TENANT_A}';")
        leaks["P2"] = tenants(second.run("SELECT tenant_id FROM invoices;")) - {TENANT_A}
        leaks["P3"] = tenants(owner.run(
            f"SET app.tenant = '{TENANT_A}'; SELECT tenant_id FROM invoices;")) - {TENANT_A}
        leaks["P4"] = tenants(user.run(
            f"BEGIN; SET LOCAL app.tenant = '{TENANT_A}'; SELECT tenant_id FROM invoice_totals; COMMIT;")) - {TENANT_A}
        leaks["P5"] = tenants(user.run(
            f"BEGIN; SET LOCAL app.tenant = '{TENANT_A}'; SELECT tenant_id FROM get_invoice(3); COMMIT;")) - {TENANT_A}
        # Route publique : seule, elle ne voit rien ; sur une connexion marquée par P2, elle fuit.
        alone = tenants(self.session("app_user").run("BEGIN; SELECT tenant_id FROM invoices; COMMIT;"))
        self.assertEqual(alone, set())
        leaks["P6"] = tenants(second.run("BEGIN; SELECT tenant_id FROM invoices; COMMIT;"))
        leaks["P7"] = tenants(user.run(
            f"BEGIN; SET LOCAL app.tenant = '{TENANT_A}'; SELECT tenant_id FROM open_invoices; COMMIT;")) - {TENANT_A}
        dedicated = self.session("app_user")
        seen_a = tenants(dedicated.run(f"SET app.tenant = '{TENANT_A}'; SELECT tenant_id FROM invoices;"))
        seen_b = tenants(dedicated.run(f"SET app.tenant = '{TENANT_B}'; SELECT tenant_id FROM invoices;"))
        leaks["P8"] = (seen_a - {TENANT_A}) | (seen_b - {TENANT_B})
        leaking = {route for route, rows in leaks.items() if rows}
        self.assertEqual(leaking, set(expected("architecture-v2-tenant-rls", "leaking_paths")["value"]),
                         json.dumps({key: sorted(value) for key, value in leaks.items()}))
        self.assertEqual(set(leaks) - leaking, set(expected("architecture-v2-tenant-rls", "safe_paths")["value"]))


if __name__ == "__main__":
    unittest.main()
