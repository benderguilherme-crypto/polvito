"""Recherche d'outils : aucune URL choisie par un modèle n'est appelée, aucune donnée de la
mission ne part dans une adresse, et la connexion réelle se fait sur l'adresse IP contrôlée
(pas de changement DNS entre contrôle et connexion, pas de proxy, TLS sur le vrai nom).

Réseau simulé : aucun paquet ne part, aucun secret réel n'est utilisé.
"""

import tests.hermetic_runtime  # noqa: F401 — isolement ; doit précéder tout import du produit

import io
import json
import os
import socket
import ssl
import tempfile
import unittest
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

import tool_reasoning as tr
import tool_web
from tool_discovery import Context, Discovery
from tool_needs import analyse

REQUEST = ("Notre clinique vétérinaire Dupont à Lyon (6 vétérinaires) cherche un logiciel de "
           "gestion de cabinet. Code client K7Q2. Budget 300 € par mois.")
PUBLIC = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]


def resolver_for(table):
    """Résolveur simulé : nom → liste d'adresses (une liste de listes = réponses
    successives, pour simuler un changement DNS)."""

    calls = {}

    def resolve(host, port, *args, **kwargs):
        answers = table.get(host, ["93.184.216.34"])
        if answers and isinstance(answers[0], list):
            index = min(calls.get(host, 0), len(answers) - 1)
            calls[host] = calls.get(host, 0) + 1
            answers = answers[index]
        if not answers:
            raise socket.gaierror("introuvable")
        family = socket.AF_INET6 if ":" in answers[0] else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 6, "", (item, port)) for item in answers]

    return resolve


class ModelURLsAreNeverCalled(unittest.TestCase):
    """Un modèle malveillant propose des URL d'exfiltration : aucune n'est contactée."""

    HOSTILE = (
        "https://dupont-lyon.attacker.example",
        "https://www.attacker.example/dupont/lyon?client=K7Q2&budget=300",
        "https://DUPONT.example",
        "https://d%75pont.example",
        "https://ZHVwb250.attacker.example",            # « dupont » en base64
        "https://6475706f6e74.attacker.example",        # « dupont » en hexadécimal
        "https://xn--dupnt-6ta.example",
        "https://hoofbook.example.attacker.example",
        "https://hoofbook.com.attacker.example/k7q2",
        "https://hoofbook.com@attacker.example",
    )

    def plan(self, site, name="Hoofbook"):
        return tr.parse_search_plan({"search_plan": {
            "main_role": "business_app", "categories": ["veterinary practice management software"],
            "candidates": [{"name": name, "role": "business_app", "site": site}]}}, REQUEST)

    def opened_hosts(self, plan):
        opened = []

        def opener(request, timeout):
            opened.append(urllib.parse.urlsplit(request.full_url).hostname or "")
            if "wikipedia" in request.full_url or "wikidata" in request.full_url:
                return io.BytesIO(b"{}")
            return io.BytesIO(b"<title>Hoofbook</title><p>veterinary practice software</p>")

        root = Path(tempfile.mkdtemp())
        context = Context(workspace=root, home=root, runtime_root=root, homebrew=None,
                          network=True, opener=opener, which=lambda name: None,
                          resolver=resolver_for({}))
        needs = tr.refine_needs(analyse(REQUEST, None, level="discover"), [], REQUEST, plan)
        tool_web.guided_candidates(needs, context, Discovery([], []))
        return [host for host in opened if "wikipedia" not in host and "wikidata" not in host]

    def test_no_hostile_model_url_is_ever_contacted(self):
        for site in self.HOSTILE:
            with self.subTest(site=site):
                hosts = self.opened_hosts(self.plan(site))
                self.assertFalse(any("attacker" in host or "dupont" in host.casefold()
                                     for host in hosts), hosts)
                for host in hosts:
                    self.assertIn(host, {"hoofbook.com", "www.hoofbook.com"})

    def test_a_product_name_carrying_mission_data_is_never_used_for_a_domain(self):
        for name in ("Dupont Lyon", "Dupontvet", "Lyonvet", "K7Q2 Vet", "Vet300"):
            with self.subTest(name=name):
                hosts = self.opened_hosts(self.plan(f"https://{name.lower()}.com", name=name))
                self.assertEqual(hosts, [])

    def test_an_encoded_looking_brand_is_never_used_for_a_domain(self):
        for name in ("Zhvwb250", "Xkcdqzrt", "Bcdfghjk"):
            with self.subTest(name=name):
                self.assertEqual(self.opened_hosts(self.plan(f"https://{name.lower()}.com",
                                                             name=name)), [])

    def test_the_model_only_chooses_the_extension_of_a_brand_domain(self):
        self.assertEqual(self.opened_hosts(self.plan("https://dribo.es", name="Dribo")),
                         ["dribo.es"])
        self.assertEqual(self.opened_hosts(self.plan("https://www.klippa.com/en/dochorizon",
                                                     name="Klippa DocHorizon")),
                         ["www.klippa.com"])
        self.assertEqual(self.opened_hosts(self.plan("", name="Hoofbook")), [])


class ReviewFindingsStayFixed(unittest.TestCase):
    def test_plain_file_and_data_schemes_are_refused_by_the_real_opener(self):
        secret = Path(tempfile.mkdtemp()) / "secret.txt"
        secret.write_text("secret")
        context = Context(network=True, resolver=resolver_for({}))
        for url in (secret.as_uri(), "data:text/plain,hello", "http://vendor.example/"):
            with self.subTest(url=url[:30]):
                with self.assertRaises(urllib.error.URLError):
                    tool_web._open(context, urllib.request.Request(url))

    def test_hyphenated_or_apostrophe_proper_nouns_never_reach_a_search(self):
        plan = tr.parse_search_plan({"search_plan": {"candidates": [
            {"name": name, "role": "business_app", "site": ""}
            for name in ("Hubert Vet", "Sainthubert", "Saint Hubert", "Oneill Vet", "Neill Vet",
                         "Ветсофт", "Hoofbook")]}},
            "Clinique Saint-Hubert à Lyon, cabinet O'Neill.")
        self.assertEqual([name for name, _, _ in plan["candidates"]], ["Hoofbook"])

    def test_short_proper_nouns_of_the_request_never_reach_a_search(self):
        plan = tr.parse_search_plan({"search_plan": {"candidates": [
            {"name": name, "role": "business_app", "site": f"https://{name.lower()}.com"}
            for name in ("Leo Vet", "Ana Clinic", "Bob", "Hoofbook")]}},
            "Le cabinet du Dr Léo et d'Ana, avec Bob.")
        self.assertEqual([name for name, _, _ in plan["candidates"]], ["Hoofbook"])

    def test_product_names_with_numbers_are_still_looked_up(self):
        plan = tr.parse_search_plan({"search_plan": {"candidates": [
            {"name": name, "role": "business_app", "site": ""}
            for name in ("Sage 50", "Microsoft 365", "1Password")]}}, "Notre cabinet comptable.")
        self.assertEqual([name for name, _, _ in plan["candidates"]],
                         ["Sage 50", "Microsoft 365", "1Password"])
        self.assertEqual(tool_web.brand_labels("1Password"), [])   # aucun domaine deviné

    def test_sector_words_do_not_block_genuine_vendor_domains(self):
        text = "We run a dental clinic and an online shop; we need practice management software."
        plan = tr.parse_search_plan({"search_plan": {"candidates": [
            {"name": "Dentally", "role": "business_app", "site": "https://dentally.com"},
            {"name": "ClinicSense", "role": "business_app", "site": "https://clinicsense.com"},
            {"name": "Shopify", "role": "storefront", "site": "https://www.shopify.com"},
            {"name": "Open Dental", "role": "business_app", "site": "https://opendental.com"},
            {"name": "LibreOffice", "role": "business_app",
             "site": "https://www.libreoffice.org/discover"}]}}, text)
        self.assertEqual([site for _, _, site in plan["candidates"]],
                         ["https://dentally.com", "https://clinicsense.com",
                          "https://www.shopify.com", "https://opendental.com",
                          "https://www.libreoffice.org"])


class LegitimateUnknownVendorsStayDiscoverable(unittest.TestCase):
    """Éditeurs inconnus du catalogue (fictifs) : vérifiés par leur propre domaine de marque."""

    PAGES = {
        "dribo.es": "<title>Dribo - software para autoescuelas</title><p>Dribo, la gestión "
                    "de tu autoescuela.</p>",
        "www.klippa.com": "<title>Klippa | Intelligent document processing</title><p>Klippa "
                          "DocHorizon is our intelligent document processing software.</p>",
    }

    def run_discovery(self, name, site, terms, category):
        def opener(request, timeout):
            host = urllib.parse.urlsplit(request.full_url).hostname or ""
            if host in self.PAGES:
                return io.BytesIO(self.PAGES[host].encode())
            return io.BytesIO(b"{}")

        root = Path(tempfile.mkdtemp())
        context = Context(workspace=root, home=root, runtime_root=root, homebrew=None,
                          network=True, opener=opener, which=lambda name: None,
                          resolver=resolver_for({}))
        text = "Nous cherchons un logiciel pour notre activité, budget 200 € par mois."
        plan = tr.parse_search_plan({"search_plan": {
            "main_role": "business_app", "categories": [category], "sector_terms": terms,
            "candidates": [{"name": name, "role": "business_app", "site": site}]}}, text)
        needs = tr.refine_needs(analyse(text, None, level="discover"), [], text, plan)
        return tool_web.guided_candidates(needs, context, Discovery([], []))

    def test_a_driving_school_vendor_is_found_on_its_brand_domain(self):
        found = self.run_discovery("Dribo", "https://dribo.es", ["autoescuela"],
                                   "driving school management software")
        self.assertEqual([item.name for item in found], ["Dribo"])
        self.assertEqual(found[0].site, "https://dribo.es")

    def test_a_product_of_a_vendor_is_found_on_the_vendor_root(self):
        found = self.run_discovery("Klippa DocHorizon", "https://www.klippa.com/en/dochorizon",
                                   ["document processing"],
                                   "intelligent document processing software")
        self.assertEqual([item.name for item in found], ["Klippa DocHorizon"])


class ConnectionIsPinnedToTheCheckedAddress(unittest.TestCase):
    """Le transport réel (sans ``opener`` injecté) : la socket part vers l'IP contrôlée."""

    def attempt(self, url, table, environment=None):
        connected, wrapped = [], []

        def create_connection(address, *args, **kwargs):
            connected.append(address)
            raise ConnectionRefusedError("simulé : aucun paquet ne part")

        context = Context(network=True, resolver=resolver_for(table))
        request = urllib.request.Request(url)
        with mock.patch.object(socket, "create_connection", side_effect=create_connection), \
                mock.patch.object(socket, "getaddrinfo",
                                  side_effect=resolver_for({"rebind.example": ["127.0.0.1"]})), \
                mock.patch.dict(os.environ, environment or {}, clear=False):
            try:
                tool_web._open(context, request)
            except (urllib.error.URLError, OSError, tool_web.UnsafeURL):
                pass
        return connected

    def test_the_socket_targets_the_vetted_ip_never_a_hostname(self):
        connected = self.attempt("https://vendor.example/", {"vendor.example": ["93.184.216.34"]})
        self.assertEqual(connected, [("93.184.216.34", 443)])

    def test_dns_rebinding_between_check_and_connect_is_refused(self):
        # Le contrôle préalable voit une adresse publique, la connexion une adresse locale.
        table = {"rebind.example": [["93.184.216.34"], ["127.0.0.1"]]}
        tool_web.safe_url("https://rebind.example/", resolver_for(table))
        connected = self.attempt("https://rebind.example/", table)
        self.assertFalse(any(host.startswith("127.") for host, _ in connected), connected)

    def test_private_reserved_and_alternate_addresses_are_refused_at_connect(self):
        for address in ("127.0.0.1", "10.0.0.8", "169.254.169.254", "192.168.1.1", "0.0.0.0",
                        "::1", "fd00::1", "fe80::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1",
                        "64:ff9b::7f00:1", "2002:7f00:1::1"):
            with self.subTest(address=address):
                connected = self.attempt("https://vendor.example/", {"vendor.example": [address]})
                self.assertEqual(connected, [])

    def test_a_mixed_answer_with_one_private_address_is_refused(self):
        connected = self.attempt("https://vendor.example/",
                                 {"vendor.example": ["93.184.216.34", "10.0.0.1"]})
        self.assertEqual(connected, [])

    def test_an_environment_proxy_is_never_used(self):
        connected = self.attempt("https://vendor.example/", {"vendor.example": ["93.184.216.34"]},
                                 {"HTTPS_PROXY": "http://10.0.0.9:3128",
                                  "https_proxy": "http://10.0.0.9:3128",
                                  "ALL_PROXY": "http://10.0.0.9:3128"})
        self.assertEqual(connected, [("93.184.216.34", 443)])

    def test_an_unresolvable_name_is_refused_cleanly(self):
        self.assertEqual(self.attempt("https://nowhere.example/", {"nowhere.example": []}), [])

    def test_tls_still_verifies_the_real_hostname(self):
        seen = {}

        class Socket:
            def close(self):
                pass

            def setsockopt(self, *args):
                pass

        def wrap(self, sock, server_hostname=None, **kwargs):
            seen.update(hostname=server_hostname, verify=self.verify_mode,
                        check=self.check_hostname)
            raise ssl.SSLError("simulé")

        context = Context(network=True, resolver=resolver_for({"vendor.example": ["93.184.216.34"]}))
        with mock.patch.object(socket, "create_connection", return_value=Socket()), \
                mock.patch.object(ssl.SSLContext, "wrap_socket", wrap):
            with self.assertRaises((urllib.error.URLError, ssl.SSLError, OSError)):
                tool_web._open(context, urllib.request.Request("https://vendor.example/"))
        self.assertEqual(seen, {"hostname": "vendor.example", "verify": ssl.CERT_REQUIRED,
                                "check": True})

    def test_a_redirect_to_a_private_or_plain_http_target_is_refused(self):
        handler = tool_web._SafeRedirect(resolver_for({"inside.example": ["10.0.0.1"]}))
        request = urllib.request.Request("https://vendor.example/")
        for target in ("https://inside.example/", "http://vendor.example/",
                       "https://127.0.0.1/", "https://[::1]/", "file:///etc/passwd"):
            with self.subTest(target=target):
                with self.assertRaises((tool_web.UnsafeURL, urllib.error.HTTPError)):
                    handler.redirect_request(request, None, 302, "Found", {}, target)


class PublicRegistrySitesAreCheckedToo(unittest.TestCase):
    def test_a_manipulated_registry_site_resolving_inside_is_never_contacted(self):
        for site in ("https://intranet.example", "http://vendor.example", "https://10.0.0.1"):
            with self.subTest(site=site):
                with self.assertRaises(tool_web.UnsafeURL):
                    tool_web.safe_url(site, resolver_for({"intranet.example": ["10.1.2.3"]}))


if __name__ == "__main__":
    unittest.main()
