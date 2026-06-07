#!/usr/bin/env python3
"""
Medical Literature Daily Digest
All configuration lives in digest_config.txt — edit that file, not this one.
"""

import os, time, datetime, smtplib, json, re
import xml.etree.ElementTree as ET
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.request import urlopen, Request
from urllib.parse import urlencode
from urllib.error import URLError

SCRIPT_DIR  = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(SCRIPT_DIR, "digest_config.txt")

# ─────────────────────────────────────────────
# CONFIG PARSER
# ─────────────────────────────────────────────

def load_config(path):
    cfg = {}
    domains = {}
    current_domain = None

    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue

            # Domain block header
            m = re.match(r'^\[DOMAIN:\s*(.+?)\]$', line)
            if m:
                current_domain = m.group(1).strip()
                domains[current_domain] = []
                continue

            # Inside a domain block — each non-blank line is a search term
            if current_domain is not None:
                if "=" in line and not line.startswith(" "):
                    # Looks like a key=value — back to top-level
                    current_domain = None
                else:
                    if line:
                        domains[current_domain].append(line)
                    continue

            # Key = value pairs
            if "=" in line:
                key, _, val = line.partition("=")
                cfg[key.strip()] = val.strip()

    cfg["DOMAINS"] = domains
    return cfg

def _bool(val):  return val.strip().lower() in ("yes", "true", "1")
def _int(val):   return int(val.strip())

# ─────────────────────────────────────────────
# PUBMED
# ─────────────────────────────────────────────

PUBMED_BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/"

PUBTYPE_FILTERS = {
    "RCT":            "Randomized Controlled Trial[pt]",
    "Guideline":      "Guideline[pt] OR Practice Guideline[pt]",
    "Meta-analysis":  "Meta-Analysis[pt] OR Systematic Review[pt]",
    "Observational":  "Observational Study[pt] OR Cohort Studies[pt] OR Case-Control Studies[pt]",
    "AI-study":       "artificial intelligence OR machine learning OR deep learning",
}

def pubmed_date_filter(hours):
    now  = datetime.datetime.utcnow()
    past = now - datetime.timedelta(hours=hours)
    return f"{past.strftime('%Y/%m/%d')}[PDAT]:{now.strftime('%Y/%m/%d')}[PDAT]"

def pubmed_search(terms, pubtype_filter, date_filter, lang_filter, max_results=60):
    term_query = " OR ".join(f'"{t}"[Title/Abstract]' for t in terms)
    lang       = "AND (English[lang])" if lang_filter else ""
    query      = f"({term_query}) AND ({pubtype_filter}) AND ({date_filter}) {lang}"
    params = urlencode({
        "db": "pubmed", "term": query,
        "retmax": max_results, "retmode": "json", "sort": "relevance"
    })
    try:
        resp = _fetch(f"{PUBMED_BASE}esearch.fcgi?{params}")
        return json.loads(resp).get("esearchresult", {}).get("idlist", [])
    except Exception as e:
        print(f"  PubMed search error: {e}")
        return []

def pubmed_fetch(pmids):
    if not pmids:
        return []
    params = urlencode({"db": "pubmed", "id": ",".join(pmids),
                        "retmode": "xml", "rettype": "abstract"})
    try:
        xml_text = _fetch(f"{PUBMED_BASE}efetch.fcgi?{params}")
        return _parse_pubmed_xml(xml_text)
    except Exception as e:
        print(f"  PubMed fetch error: {e}")
        return []

def _parse_pubmed_xml(xml_text):
    articles = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return articles
    for art in root.findall(".//PubmedArticle"):
        try:
            pmid     = _xt(art, ".//PMID")
            title    = "".join(art.find(".//ArticleTitle").itertext()) if art.find(".//ArticleTitle") is not None else "No title"
            abstract = "".join(art.find(".//AbstractText").itertext()) if art.find(".//AbstractText") is not None else ""
            journal  = _xt(art, ".//Journal/Title") or "Unknown journal"
            year     = _xt(art, ".//PubDate/Year") or ""
            auth_els = art.findall(".//Author")
            authors  = []
            for a in auth_els[:3]:
                last = _xt(a, "LastName")
                if last:
                    authors.append(f"{last} {_xt(a,'ForeName') or ''}".strip())
            if len(auth_els) > 3:
                authors.append("et al.")
            articles.append({
                "pmid": pmid, "title": title, "abstract": abstract,
                "journal": journal, "year": year,
                "authors": ", ".join(authors),
                "link": f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                "source": "PubMed"
            })
        except Exception:
            continue
    return articles

def _xt(el, path):
    found = el.find(path)
    return found.text if found is not None else ""

# ─────────────────────────────────────────────
# MEDRXIV
# ─────────────────────────────────────────────

MEDRXIV_API = "https://api.biorxiv.org/details/medrxiv/"

def medrxiv_search(all_terms, hours, max_results=30):
    now   = datetime.datetime.utcnow()
    start = (now - datetime.timedelta(hours=hours)).strftime("%Y-%m-%d")
    end   = now.strftime("%Y-%m-%d")
    try:
        resp    = _fetch(f"{MEDRXIV_API}{start}/{end}/0/json")
        results = json.loads(resp).get("collection", [])
        matched = []
        for r in results:
            text = (r.get("title","") + " " + r.get("abstract","")).lower()
            if any(t.lower() in text for t in all_terms):
                matched.append({
                    "pmid":     r.get("doi",""),
                    "title":    r.get("title","No title"),
                    "abstract": r.get("abstract",""),
                    "journal":  "medRxiv (preprint)",
                    "year":     r.get("date","")[:4],
                    "authors":  r.get("authors",""),
                    "link":     f"https://doi.org/{r.get('doi','')}",
                    "source":   "medRxiv",
                    "preprint": True
                })
        return matched[:max_results]
    except Exception as e:
        print(f"  medRxiv error: {e}")
        return []

# ─────────────────────────────────────────────
# AI SUMMARY
# ─────────────────────────────────────────────

OPENAI_API = "https://api.openai.com/v1/chat/completions"

def ai_summary(title, abstract, model, max_tokens, api_key):
    if not abstract:
        return "Abstract not available."
    prompt = (
        "You are a senior intensivist summarizing a paper for ICU/ID colleagues. "
        "Write 2-3 crisp sentences: (1) design & population, (2) key finding, "
        "(3) clinical takeaway. Direct clinical language, no preamble.\n\n"
        f"Title: {title}\n\nAbstract: {abstract[:1500]}"
    )
    payload = json.dumps({
        "model": model,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}]
    }).encode()
    req = Request(OPENAI_API, data=payload, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}"
    })
    try:
        resp = json.loads(urlopen(req, timeout=20).read())
        return resp["choices"][0]["message"]["content"].strip()
    except Exception as e:
        return f"[Summary unavailable: {e}]"

# ─────────────────────────────────────────────
# PIPELINE
# ─────────────────────────────────────────────

def collect_articles(cfg):
    domains      = cfg["DOMAINS"]
    hours        = _int(cfg.get("LOOKBACK_HOURS", "24"))
    english_only = _bool(cfg.get("ENGLISH_ONLY", "yes"))
    date_filter  = pubmed_date_filter(hours)
    all_terms    = [t for terms in domains.values() for t in terms]

    seen   = set()
    result = {k: [] for k in ["RCT","Guideline","Observational","AI-study","Meta-analysis"]}

    if _bool(cfg.get("USE_PUBMED", "yes")):
        for domain, terms in domains.items():
            print(f"PubMed: {domain}")
            for ptype, pfilter in PUBTYPE_FILTERS.items():
                if ptype == "AI-study":
                    continue
                pmids = pubmed_search(terms, pfilter, date_filter, english_only)
                for a in pubmed_fetch(pmids):
                    uid = a["pmid"]
                    if uid and uid not in seen:
                        seen.add(uid)
                        a["domain"]  = domain
                        a["pubtype"] = ptype
                        result[ptype].append(a)
                time.sleep(0.4)

        # AI cross-domain
        print("PubMed: AI-explicit")
        ai_pmids = pubmed_search(all_terms[:10], PUBTYPE_FILTERS["AI-study"],
                                 date_filter, english_only, max_results=40)
        for a in pubmed_fetch(ai_pmids):
            uid = a["pmid"]
            if uid and uid not in seen:
                seen.add(uid)
                a["domain"]  = "AI / Clinical Decision Support"
                a["pubtype"] = "AI-study"
                a["ai_flag"] = True
                result["AI-study"].append(a)
        time.sleep(0.4)

    if _bool(cfg.get("USE_MEDRXIV", "yes")):
        print("medRxiv: fetching preprints...")
        for a in medrxiv_search(all_terms, hours):
            uid = a["pmid"]
            if uid and uid not in seen:
                seen.add(uid)
                a["domain"]  = "Preprint"
                a["pubtype"] = "Observational"
                result["Observational"].append(a)

    # Apply caps
    caps = {
        "RCT":           _int(cfg.get("CAP_RCT",           "20")),
        "Guideline":     _int(cfg.get("CAP_GUIDELINE",     "10")),
        "Observational": _int(cfg.get("CAP_OBSERVATIONAL", "20")),
        "Meta-analysis": _int(cfg.get("CAP_META_ANALYSIS",  "5")),
        "AI-study":      _int(cfg.get("CAP_AI_STUDIES",    "10")),
    }
    for ptype, cap in caps.items():
        result[ptype] = result[ptype][:cap]

    return result

def generate_summaries(articles_by_type, cfg):
    api_key    = os.environ.get("OPENAI_API_KEY", cfg.get("OPENAI_API_KEY",""))
    model      = cfg.get("OPENAI_MODEL", "gpt-4o-mini")
    max_tokens = _int(cfg.get("SUMMARY_MAX_TOKENS", "120"))
    sections   = []
    n = 0
    for ptype in ["RCT","Guideline","Observational","AI-study","Meta-analysis"]:
        arts = articles_by_type.get(ptype, [])
        if not arts:
            continue
        for a in arts:
            a["summary"] = ai_summary(a["title"], a["abstract"], model, max_tokens, api_key)
            time.sleep(0.5)
            n += 1
            print(f"  [{n}] {a['title'][:65]}…")
        sections.append((ptype, arts))
    return sections

# ─────────────────────────────────────────────
# HTML EMAIL BUILDER
# ─────────────────────────────────────────────

TYPE_META = {
    "RCT":           {"label": "Randomised Controlled Trials",       "color": "#1D9E75", "badge": "RCT"},
    "Guideline":     {"label": "Guidelines & Consensus Statements",   "color": "#378ADD", "badge": "GUIDELINE"},
    "Observational": {"label": "Observational Studies",               "color": "#888780", "badge": "OBS"},
    "AI-study":      {"label": "AI / Clinical Decision Support",      "color": "#7F77DD", "badge": "AI"},
    "Meta-analysis": {"label": "Meta-analyses & Systematic Reviews",  "color": "#BA7517", "badge": "META"},
}

def build_email(sections, cfg, date_str):
    include_abstracts = _bool(cfg.get("INCLUDE_ABSTRACTS", "yes"))
    total = sum(len(arts) for _, arts in sections)
    hours = cfg.get("LOOKBACK_HOURS", "24")
    body  = ""

    for ptype, arts in sections:
        m     = TYPE_META.get(ptype, {"label": ptype, "color": "#888", "badge": ptype})
        cards = ""
        for a in arts:
            pre_tag = '<span style="background:#FAEEDA;color:#854F0B;font-size:10px;padding:2px 6px;border-radius:3px;font-weight:700;margin-left:5px">PREPRINT</span>' if a.get("preprint") else ""
            ai_tag  = '<span style="background:#EEEDFE;color:#534AB7;font-size:10px;padding:2px 6px;border-radius:3px;font-weight:700;margin-left:5px">AI</span>' if a.get("ai_flag") else ""
            abs_block = ""
            if include_abstracts and a.get("abstract"):
                abs_block = f'''<details style="margin-top:8px">
                  <summary style="font-size:11px;color:#888;cursor:pointer">Show abstract</summary>
                  <p style="font-size:11px;color:#555;line-height:1.6;margin:6px 0 0;border-left:3px solid #ddd;padding-left:8px">{a["abstract"][:800]}{"…" if len(a["abstract"])>800 else ""}</p>
                </details>'''
            cards += f'''<div style="background:#fff;border:1px solid #E0DFD8;border-radius:8px;padding:14px 16px;margin-bottom:10px">
              <p style="margin:0 0 3px;font-size:10px;color:#999;letter-spacing:.5px;text-transform:uppercase">{a.get("domain","")}{pre_tag}{ai_tag}</p>
              <a href="{a["link"]}" style="font-size:14px;font-weight:600;color:#1a1a1a;text-decoration:none;line-height:1.4;display:block;margin-bottom:5px">{a["title"]}</a>
              <p style="margin:0 0 8px;font-size:11px;color:#888">{a["journal"]} {a["year"]} &nbsp;·&nbsp; {a["authors"]}</p>
              <p style="margin:0;font-size:12px;color:#2C2C2A;line-height:1.65;background:#F7F6F2;border-radius:5px;padding:9px 11px">{a["summary"]}</p>
              {abs_block}
              <a href="{a["link"]}" style="display:inline-block;margin-top:8px;font-size:11px;color:#185FA5;text-decoration:none">→ Full article</a>
            </div>'''

        body += f'''<div style="margin-bottom:28px">
          <div style="display:flex;align-items:center;gap:8px;padding-bottom:7px;margin-bottom:12px;border-bottom:2px solid {m["color"]}">
            <span style="background:{m["color"]};color:#fff;font-size:10px;font-weight:700;letter-spacing:.8px;padding:2px 8px;border-radius:3px">{m["badge"]}</span>
            <span style="font-size:15px;font-weight:600;color:#1a1a1a">{m["label"]}</span>
            <span style="margin-left:auto;font-size:11px;color:#888">{len(arts)} article{"s" if len(arts)!=1 else ""}</span>
          </div>{cards}</div>'''

    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="UTF-8">
<title>Medical Digest — {date_str}</title></head>
<body style="margin:0;padding:0;background:#F1EFE8;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif">
<div style="max-width:680px;margin:0 auto;padding:20px 14px">
  <div style="background:#1a1a1a;border-radius:10px;padding:22px 26px;margin-bottom:20px">
    <p style="margin:0 0 3px;font-size:10px;color:#888;letter-spacing:1px;text-transform:uppercase">Daily Medical Literature Digest</p>
    <h1 style="margin:0 0 6px;font-size:22px;font-weight:700;color:#fff">{date_str}</h1>
    <p style="margin:0 0 12px;font-size:12px;color:#B4B2A9">Critical Care · Infectious Diseases · TDM · Emergency Medicine · Anesthesia</p>
    <span style="background:#2C2C2A;color:#9FE1CB;font-size:11px;padding:3px 9px;border-radius:16px;margin-right:5px">{total} articles</span>
    <span style="background:#2C2C2A;color:#B4B2A9;font-size:11px;padding:3px 9px;border-radius:16px;margin-right:5px">Last {hours}h</span>
    <span style="background:#2C2C2A;color:#B4B2A9;font-size:11px;padding:3px 9px;border-radius:16px">PubMed + medRxiv</span>
  </div>
  {body}
  <div style="border-top:1px solid #D3D1C7;padding-top:12px;text-align:center;font-size:10px;color:#aaa">
    Auto-generated · Summaries by {cfg.get("OPENAI_MODEL","gpt-4o-mini")} · Not a substitute for clinical judgement
  </div>
</div></body></html>"""

# ─────────────────────────────────────────────
# EMAIL SEND
# ─────────────────────────────────────────────

def send_email(html, cfg, date_str):
    to       = cfg.get("EMAIL_TO", "")
    from_    = os.environ.get("DIGEST_EMAIL_FROM", cfg.get("EMAIL_FROM", ""))
    password = os.environ.get("DIGEST_EMAIL_PASS", cfg.get("EMAIL_PASS", ""))
    if not to or not from_ or not password:
        print("→ Email skipped: EMAIL_TO / EMAIL_FROM / EMAIL_PASS not fully configured")
        return
    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"Medical Literature Digest — {date_str}"
    msg["From"]    = from_
    msg["To"]      = to
    msg.attach(MIMEText(html, "html"))
    with smtplib.SMTP("smtp.gmail.com", 587) as s:
        s.starttls()
        s.login(from_, password)
        s.sendmail(from_, to.split(","), msg.as_string())
    print(f"✓ Email sent to {to}")

# ─────────────────────────────────────────────
# UTILITY
# ─────────────────────────────────────────────

def _fetch(url, retries=3):
    for i in range(retries):
        try:
            req = Request(url, headers={"User-Agent": "MedDigest/1.0"})
            return urlopen(req, timeout=15).read().decode("utf-8")
        except URLError:
            if i == retries - 1:
                raise
            time.sleep(2 ** i)

# ─────────────────────────────────────────────
# ENTRY POINT
# ─────────────────────────────────────────────

def run():
    cfg      = load_config(CONFIG_PATH)
    date_str = datetime.datetime.utcnow().strftime("%d %B %Y")
    print(f"\n=== Medical Digest: {date_str} | Lookback: {cfg.get('LOOKBACK_HOURS','24')}h ===\n")

    articles = collect_articles(cfg)
    sections = generate_summaries(articles, cfg)
    html     = build_email(sections, cfg, date_str)

    out_path = os.path.join(SCRIPT_DIR, f"digest_{datetime.datetime.utcnow().strftime('%Y%m%d')}.html")
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"✓ HTML saved: {out_path}")

    send_email(html, cfg, date_str)

if __name__ == "__main__":
    run()
