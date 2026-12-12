"""Habillage des pages du Control Center : navigation, style, squelette.

Rien ici ne lit ni ne décide quoi que ce soit. Le style est servi en ligne
pour qu'une page locale ne dépende d'aucun réseau extérieur.
"""

from __future__ import annotations

from html import escape

NAV = (("/", "Dashboard"), ("/runs", "Runs"), ("/sessions", "Sessions"),
       ("/missions", "Missions"),
       ("/models", "Models"), ("/memory", "Memory"))

STYLE = """
:root{--bg:#f6f5f2;--card:#fff;--line:#e4e1da;--ink:#191917;--mute:#6d6a63;
--ok:#2f6f4f;--warn:#8a5d12;--bad:#8c2f2a;--run:#2b4f80;--radius:10px}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Helvetica,Arial,sans-serif}
a{color:inherit;text-decoration:none}
header{background:var(--card);border-bottom:1px solid var(--line);
padding:0 40px;display:flex;align-items:center;gap:36px;position:sticky;top:0;z-index:5}
header .brand{font-weight:650;letter-spacing:-.01em;padding:20px 0;font-size:16px}
header nav{display:flex;gap:28px}
header nav a{padding:20px 0;color:var(--mute);font-size:14px;font-weight:500;
border-bottom:2px solid transparent}
header nav a.on{color:var(--ink);border-bottom-color:var(--ink)}
main{max-width:1180px;margin:0 auto;padding:36px 40px 80px}
h1{font-size:24px;font-weight:650;letter-spacing:-.02em;margin:0 0 4px}
h2{font-size:12px;font-weight:650;letter-spacing:.09em;text-transform:uppercase;
color:var(--mute);margin:40px 0 14px}
h3{font-size:15px;font-weight:600;margin:0 0 10px}
p.sub{color:var(--mute);margin:0 0 28px;font-size:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:var(--radius);
padding:20px 22px}
.kpis{display:grid;grid-template-columns:repeat(3,1fr);gap:14px}
.kpis.four{grid-template-columns:repeat(4,1fr)}
.kpi .label{font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--mute)}
.kpi .value{font-size:30px;font-weight:650;letter-spacing:-.02em;margin:8px 0 2px}
.kpi .note{font-size:12px;color:var(--mute);line-height:1.4}
.cols{display:grid;grid-template-columns:1fr 1fr;gap:14px;align-items:start}
.cols3{display:grid;grid-template-columns:1fr 1fr 1fr;gap:14px;align-items:start}
table{width:100%;border-collapse:collapse;font-size:14px}
th{text-align:left;font-size:11px;letter-spacing:.07em;text-transform:uppercase;
color:var(--mute);font-weight:600;padding:0 12px 10px 0;border-bottom:1px solid var(--line)}
td{padding:12px 12px 12px 0;border-bottom:1px solid var(--line);vertical-align:top}
tr:last-child td{border-bottom:none}
.tag{display:inline-block;font-size:11px;font-weight:650;letter-spacing:.06em;
padding:3px 8px;border-radius:5px;border:1px solid currentColor}
.DONE{color:var(--ok)}.RUNNING{color:var(--run)}.NEEDS_APPROVAL{color:var(--warn)}
.BLOCKED{color:var(--bad)}.CANCELLED{color:var(--mute)}
.muted{color:var(--mute)}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
.empty{color:var(--mute);font-size:14px;padding:6px 0}
ul.plain{margin:0;padding:0;list-style:none}
ul.plain li{padding:9px 0;border-bottom:1px solid var(--line)}
ul.plain li:last-child{border-bottom:none}
.step{display:flex;gap:14px;padding:13px 0;border-bottom:1px solid var(--line)}
.step:last-child{border-bottom:none}
.step .mark{width:18px;font-weight:650}
details summary{cursor:pointer;color:var(--mute);font-size:13px;margin-top:6px}
form.act{display:inline}
button{font:inherit;font-size:13px;font-weight:600;padding:8px 16px;border-radius:7px;
border:1px solid var(--line);background:var(--card);color:var(--ink);cursor:pointer}
button[disabled]{color:#a6a39c;cursor:not-allowed;background:transparent;
border-style:dashed;border-color:#d8d5ce}
.bar{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin:0 0 18px}
.bar a{font-size:13px;padding:7px 13px;border:1px solid var(--line);border-radius:7px;
background:var(--card);color:var(--mute)}
.bar a.on{color:var(--ink);border-color:var(--ink)}
input[type=search],select{font:inherit;font-size:13px;padding:8px 12px;
border:1px solid var(--line);border-radius:7px;background:var(--card);color:var(--ink)}
"""

LIVE = ("<script>if(document.body.dataset.live==='1')"
        "setTimeout(function(){location.reload()},5000)</script>")


def shell(title: str, active: str, body: str, *, live: bool = False) -> str:
    nav = "".join(
        f'<a href="{href}" class="{"on" if href == active else ""}">{label}</a>'
        for href, label in NAV
    )
    return (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>{escape(title)} · Polvito Control Center</title>"
        f"<style>{STYLE}</style></head>"
        f'<body data-live="{"1" if live else "0"}">'
        f'<header><span class="brand">Polvito Control Center</span>'
        f"<nav>{nav}</nav></header><main>{body}</main>{LIVE}</body></html>"
    )


def error(status: int, message: str) -> str:
    return shell("Error", "", f"<h1>{status}</h1><p class=\"sub\">{escape(message)}</p>")


