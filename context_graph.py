#!/usr/bin/env python3
"""context-explorer — visualize what Claude Code loads into context when it starts in a project.

Point it at a folder. If that folder has a CLAUDE.md / AGENTS.md / .claude/, the tool discovers
everything Claude Code injects at launch — project + user-global instructions, memory, skills,
subagents, slash commands, MCP servers, settings — plus the cross-references between those files,
and renders a single self-contained interactive HTML graph (zero runtime dependencies).

The graph separates context by LEVEL (user-global / project / auto-memory): each level is its own
anchored cluster, with "load" edges from the level to what it injects, layered over the textual
"reference" edges between files.

Usage:
    python context_graph.py [FOLDER] [-o OUT.html] [--no-global] [--open]

FOLDER defaults to the current directory. Output defaults to <folder>/context-graph.html.
Secrets in settings.json / .mcp.json are redacted before embedding. Nothing is written anywhere
except the output HTML.
"""
import os, re, json, glob, sys, argparse, datetime, webbrowser

CONTENT_CAP = 60000  # chars embedded per file; larger files get a head preview

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
SECRET_KEY = re.compile(r"(key|token|secret|password|passwd|auth|credential|bearer|cookie|session)", re.I)
TOKENISH   = re.compile(r"^[A-Za-z0-9_\-\.=/+]{24,}$")

def redact_json_text(text):
    """Parse JSON and mask secret-looking keys/values. Returns pretty JSON, or the input unchanged
    if it isn't valid JSON."""
    try:
        obj = json.loads(text)
    except Exception:
        return None
    def scrub_val(v):
        if isinstance(v, str) and TOKENISH.match(v) and not v.startswith(("./", "/", "~", "http")):
            return "***REDACTED***"
        return v
    def walk(o, parent_secret=False):
        if isinstance(o, dict):
            out = {}
            for k, v in o.items():
                if SECRET_KEY.search(str(k)):
                    out[k] = "***REDACTED***" if not isinstance(v, (dict, list)) else walk(v, True)
                else:
                    out[k] = walk(v, parent_secret)
            return out
        if isinstance(o, list):
            return [walk(x, parent_secret) for x in o]
        return "***REDACTED***" if parent_secret and isinstance(o, str) else scrub_val(o)
    return json.dumps(walk(obj), indent=2, ensure_ascii=False)

def read_text(path):
    try:
        return open(path, encoding="utf-8", errors="replace").read()
    except Exception:
        return ""

def parse_frontmatter(text):
    fm = {}
    m = re.match(r"^---\n(.*?)\n---\n", text, re.DOTALL)
    if not m:
        return fm, text
    block = m.group(1)
    for key, pat in (("name", r"^name:\s*(.+)$"), ("description", r"^description:\s*(.+)$")):
        mm = re.search(pat, block, re.MULTILINE)
        if mm:
            fm[key] = mm.group(1).strip().strip('"\'')
    tm = re.search(r"^\s*type:\s*([A-Za-z|]+)", block, re.MULTILINE)
    if tm:
        fm["type"] = tm.group(1).split("|")[0].strip()
    return fm, text[m.end():]

def first_heading(body):
    for line in body.splitlines():
        s = line.strip()
        if s.startswith("#"):
            return s.lstrip("#").strip()
    return None

def group_of(disp, fm_type):
    """File-type group (node fill color). Independent of scope (which is the cluster)."""
    b = os.path.basename(disp)
    low = disp.lower()
    if b in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md"):
        return "root"
    if b == "MEMORY.md":
        return "memory-index"
    if "/skills/" in disp or b == "SKILL.md":
        return "skill"
    if "/agents/" in disp:
        return "agent"
    if "/commands/" in disp:
        return "command"
    if b == ".mcp.json":
        return "mcp"
    if b in ("settings.json", "settings.local.json"):
        return "settings"
    if "/findings/" in disp:
        return "finding"
    if "memory" in low:
        if b.startswith("feedback") or fm_type == "feedback":
            return "feedback"
        return "memory"
    if "/context/" in disp or disp.startswith("context/"):
        return "context"
    return "other"

# ---------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------
def discover(folder, include_global=True):
    """Return (nodes_list, roots_list, alias, raw_texts). Each node is a dict; roots are synthetic
    per-level anchors."""
    P = os.path.abspath(folder)
    HOME = os.path.expanduser("~/.claude")
    nodes, alias, raw_texts = {}, {}, {}
    real_to_nid, nid_to_real = {}, {}

    def rel(p, base):
        return os.path.relpath(p, base).replace(os.sep, "/")

    def add_alias(a, nid):
        a = (a or "").strip()
        if a and a not in alias:
            alias[a] = nid

    def add_file(real, disp, scope, load):
        real = os.path.abspath(real)
        if not os.path.isfile(real):
            return None
        if real in real_to_nid:
            return real_to_nid[real]          # already a node — hand back its id (for import edges)
        raw = read_text(real)
        fm, body = parse_frontmatter(raw)
        b = os.path.basename(disp)
        is_json = b.endswith(".json")
        # body for embedding: redact json configs; cap everything
        if is_json:
            red = redact_json_text(raw)
            shown = "# " + b + "\n\n```json\n" + (red if red is not None else "(unparseable)") + "\n```\n"
        else:
            shown = raw
        truncated = len(shown) > CONTENT_CAP
        content = shown[:CONTENT_CAP] if truncated else shown
        stem = re.sub(r"\.(md|txt|csv|json)$", "", b)
        # skills are named by their containing directory, not the literal "SKILL" stem
        slug = os.path.basename(os.path.dirname(disp)) if b == "SKILL.md" else stem
        title = fm.get("name") or first_heading(body) or (b if is_json else slug)
        desc = fm.get("description") or ""
        if not desc:
            for line in body.splitlines():
                s = line.strip()
                if s and not s.startswith(("#", "---", "|", "```")):
                    desc = s[:240]; break
        if is_json:
            desc = desc or {"mcp": "MCP servers loaded for this project",
                            "settings": "Claude Code settings (hooks, permissions, env)"}.get(group_of(disp, ""), "")
        nid = disp
        nodes[nid] = {
            "id": nid, "path": disp, "title": title[:90], "desc": desc[:300],
            "group": group_of(disp, fm.get("type")), "slug": slug, "scope": scope, "load": load,
            "bytes": os.path.getsize(real), "content": content, "truncated": truncated,
            "fm_type": fm.get("type", ""), "is_root": False,
        }
        raw_texts[nid] = raw
        real_to_nid[real] = nid; nid_to_real[nid] = real
        add_alias(nid, nid); add_alias(slug, nid)
        if fm.get("name"):
            add_alias(fm["name"], nid)
        if b not in ("SKILL.md", "settings.json", "settings.local.json", ".mcp.json"):
            add_alias(b, nid)  # basenames shared across levels would mis-resolve
        if "/findings/" in disp:
            add_alias("findings/" + b, nid)
        return nid

    # ---- project level ----
    add_file(f"{P}/CLAUDE.md", "CLAUDE.md", "project", "full")
    add_file(f"{P}/CLAUDE.local.md", "CLAUDE.local.md", "project", "full")
    add_file(f"{P}/AGENTS.md", "AGENTS.md", "project", "full")
    for p in sorted(glob.glob(f"{P}/.claude/agents/*.md")):
        add_file(p, rel(p, P), "project", "meta")
    for p in sorted(glob.glob(f"{P}/.claude/skills/*/SKILL.md")):
        add_file(p, rel(p, P), "project", "meta")
    for p in sorted(glob.glob(f"{P}/.claude/commands/**/*.md", recursive=True)):
        add_file(p, rel(p, P), "project", "meta")
    add_file(f"{P}/.claude/settings.json", ".claude/settings.json", "project", "config")
    add_file(f"{P}/.claude/settings.local.json", ".claude/settings.local.json", "project", "config")
    add_file(f"{P}/.mcp.json", ".mcp.json", "project", "config")
    # project conventions (loaded on demand, not at launch): memory/, context/
    for p in sorted(glob.glob(f"{P}/memory/*.md")):
        add_file(p, rel(p, P), "project", "lazy")
    for p in sorted(glob.glob(f"{P}/memory/findings/*.md")):
        add_file(p, rel(p, P), "project", "lazy")
    for ext in ("md", "txt", "csv"):
        for p in sorted(glob.glob(f"{P}/context/*.{ext}")):
            add_file(p, rel(p, P), "project", "lazy")

    # ---- user-global level ----
    if include_global and os.path.isdir(HOME):
        add_file(f"{HOME}/CLAUDE.md", "~/.claude/CLAUDE.md", "user", "full")
        for p in sorted(glob.glob(f"{HOME}/agents/*.md")):
            add_file(p, "~/.claude/agents/" + os.path.basename(p), "user", "meta")
        for p in sorted(glob.glob(f"{HOME}/skills/*/SKILL.md")):
            d = os.path.basename(os.path.dirname(p))
            if d.endswith(".bak") or ".bak." in d:
                continue
            add_file(p, "~/.claude/skills/" + d + "/SKILL.md", "user", "meta")
        for p in sorted(glob.glob(f"{HOME}/commands/**/*.md", recursive=True)):
            add_file(p, "~/.claude/commands/" + rel(p, f"{HOME}/commands"), "user", "meta")
        add_file(f"{HOME}/settings.json", "~/.claude/settings.json", "user", "config")

        # ---- auto-memory level (per-project memory Claude maintains) ----
        am = f"{HOME}/projects/{P.replace(os.sep, '-')}/memory"
        if os.path.isdir(am):
            for p in sorted(glob.glob(f"{am}/**/*.md", recursive=True)):
                base = rel(p, am)
                load = "full" if os.path.basename(p) == "MEMORY.md" else "lazy"
                add_file(p, "auto-memory/" + base, "auto-memory", load)

    # ---- @import chains (Claude Code @path imports are pulled into context at launch, recursively) ----
    import_edges = []
    IMPORT_RE = re.compile(r"(?:^|\s)@([~./A-Za-z0-9_\-][^\s]*\.(?:md|txt|csv|json))")
    def _imp_disp_scope(real):
        if real.startswith(P + os.sep):
            return os.path.relpath(real, P).replace(os.sep, "/"), "project"
        claude = os.path.expanduser("~/.claude")
        if real.startswith(claude + os.sep):
            return "~/" + os.path.relpath(real, os.path.expanduser("~")).replace(os.sep, "/"), "user"
        return real, "project"
    def _expand(nid, depth):
        if depth > 5:
            return
        base = os.path.dirname(nid_to_real.get(nid, ""))
        for m in IMPORT_RE.finditer(raw_texts.get(nid, "")):
            p = m.group(1)
            cands = ([os.path.expanduser(p)] if p.startswith("~")
                     else [p] if os.path.isabs(p)
                     else [os.path.join(base, p), os.path.join(P, p)])
            target = next((os.path.abspath(c) for c in cands if os.path.isfile(c)), None)
            if not target:
                continue
            fresh = target not in real_to_nid
            d, sc = _imp_disp_scope(target)
            tnid = add_file(target, d, sc, "full")
            if tnid:
                import_edges.append((nid, tnid))
                if fresh:
                    _expand(tnid, depth + 1)
    for _nid in [k for k, v in nodes.items() if v["load"] == "full"]:
        _expand(_nid, 0)

    # ---- synthetic per-level anchors ----
    scopes_present = []
    for sc in ("user", "project", "auto-memory"):
        if any(n["scope"] == sc for n in nodes.values()):
            scopes_present.append(sc)
    roots = {}
    SCOPE_META = {
        "user":        ("User-global context", "~/.claude — applies to every project on this machine"),
        "project":     ("Project context", "this repo — .claude/, CLAUDE.md, .mcp.json"),
        "auto-memory": ("Auto-memory", "~/.claude/projects/… — per-project memory Claude maintains"),
    }
    for sc in scopes_present:
        title, sub = SCOPE_META[sc]
        rid = f"({sc})"
        roots[rid] = {
            "id": rid, "path": sub, "title": title, "desc": sub,
            "group": "session", "slug": sc, "scope": sc, "load": "root",
            "bytes": 0, "content": "", "truncated": False, "fm_type": "", "is_root": True,
        }
    return nodes, roots, alias, raw_texts, P, scopes_present, import_edges

# ---------------------------------------------------------------------------
# graph build
# ---------------------------------------------------------------------------
WIKI   = re.compile(r"\[\[([^\]\|]+)(?:\|[^\]]*)?\]\]")
MDLINK = re.compile(r"\]\(([^)\s]+\.(?:md|txt|csv))\)")
PATHRE = re.compile(r"(?:context|memory|\.claude/agents|\.claude/skills|\.claude/commands|scripts)/[A-Za-z0-9_./-]+\.(?:md|txt|csv)")

def build(folder, include_global=True):
    nodes, roots, alias, raw_texts, P, scopes, import_edges = discover(folder, include_global)

    def resolve(ref, src_id):
        ref = ref.strip().strip("`")
        if ref.startswith("./"):
            ref = ref[2:]
        if ref in alias:
            return alias[ref]
        if ref in nodes:
            return ref
        cand = os.path.normpath(os.path.join(os.path.dirname(src_id), ref)).replace(os.sep, "/")
        if cand in nodes:                      # resolve relative to the linking file before basename fallback
            return cand
        b = os.path.basename(ref)
        if b in alias:
            return alias[b]
        bstem = re.sub(r"\.(md|txt|csv|json)$", "", b)
        if bstem in alias and bstem != "SKILL":
            return alias[bstem]
        return None

    edges = {}  # (s,d,kind) -> weight
    allids = set(nodes) | set(roots)
    def add_edge(s, d, kind):
        if s != d and s in allids and d in allids:
            k = (s, d, kind)
            edges[k] = edges.get(k, 0) + 1

    # load edges: each level anchor -> what it injects at launch
    for nid, n in nodes.items():
        if n["load"] in ("full", "meta", "config"):
            add_edge(f"({n['scope']})", nid, "load")
    # @import chains: importing file -> imported file (also launch-loaded)
    for s, d in import_edges:
        add_edge(s, d, "load")

    # reference edges: textual cross-links between real files
    for src, raw in raw_texts.items():
        for rx, grp in ((WIKI, 1), (MDLINK, 1), (PATHRE, 0)):
            for m in rx.finditer(raw):
                d = resolve(m.group(grp), src)
                if d and d in nodes:
                    add_edge(src, d, "ref")

    # generate level-anchor summaries
    for rid, r in roots.items():
        r["content"] = root_summary(r, nodes, P)

    all_nodes = list(nodes.values()) + list(roots.values())
    by = {n["id"]: n for n in all_nodes}
    for n in all_nodes:
        n["deg_in"] = n["deg_out"] = 0
    edge_list = []
    for (s, d, kind), w in edges.items():
        if s in by and d in by:
            edge_list.append({"source": s, "target": d, "w": w, "kind": kind})
            by[s]["deg_out"] += 1; by[d]["deg_in"] += 1

    return {"nodes": all_nodes, "edges": edge_list, "scopes": scopes,
            "project": os.path.basename(P.rstrip("/")) or P}

def root_summary(root, nodes, P):
    sc = root["scope"]
    members = [n for n in nodes.values() if n["scope"] == sc]
    loaded = [n for n in members if n["load"] in ("full", "meta", "config")]
    lazy = [n for n in members if n["load"] == "lazy"]
    lines = [f"# {root['title']}", "", f"_{root['desc']}_", "",
             f"Claude Code injects **{len(loaded)}** item(s) from this level into context at launch."]
    if lazy:
        lines.append(f" A further **{len(lazy)}** file(s) at this level are loaded on demand (grep / recall).")
    lines.append("")
    by_group = {}
    for n in loaded:
        by_group.setdefault(n["group"], []).append(n)
    GLABEL = {"root": "Instructions", "skill": "Skills", "agent": "Subagents",
              "command": "Slash commands", "mcp": "MCP servers", "settings": "Settings",
              "memory-index": "Memory index"}
    for g in ("root", "memory-index", "skill", "agent", "command", "mcp", "settings"):
        items = by_group.get(g)
        if not items:
            continue
        lines.append(f"## {GLABEL.get(g, g)} ({len(items)})")
        for n in sorted(items, key=lambda x: x["title"].lower()):
            d = (" — " + n["desc"]) if n["desc"] else ""
            lines.append(f"- **{n['title']}**`{n['path']}`{d[:160]}")
        lines.append("")
    return "\n".join(lines)

# ---------------------------------------------------------------------------
# render
# ---------------------------------------------------------------------------
TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>%%TITLE%%</title>
<style>
  :root{--bg:#0c0f17;--panel:#141926;--panel2:#1b2233;--line:#273046;--txt:#e8edf7;--muted:#8b97b3;--accent:#5b9dff}
  *{box-sizing:border-box}
  html,body{margin:0;height:100%;background:var(--bg);color:var(--txt);
    font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,Helvetica,Arial,sans-serif;
    -webkit-font-smoothing:antialiased;overflow:hidden}
  #wrap{position:fixed;inset:0}
  canvas{display:block;position:absolute;inset:0;cursor:grab}
  canvas.drag{cursor:grabbing}
  #top{position:absolute;top:0;left:0;right:0;display:flex;align-items:center;gap:16px;padding:12px 18px;
    background:linear-gradient(180deg,rgba(12,15,23,.96),rgba(12,15,23,.55) 70%,transparent);pointer-events:none;z-index:5}
  #top h1{font-size:15px;margin:0;font-weight:650;letter-spacing:.2px}
  #top h1 span{color:var(--muted);font-weight:400}
  #stats{font-size:12px;color:var(--muted)}
  #search{pointer-events:auto;margin-left:auto;background:var(--panel);border:1px solid var(--line);color:var(--txt);
    border-radius:8px;padding:7px 11px;font-size:13px;width:230px;outline:none}
  #search:focus{border-color:var(--accent)}
  .panel{position:absolute;background:rgba(20,25,38,.92);border:1px solid var(--line);border-radius:10px;
    z-index:6;backdrop-filter:blur(6px)}
  #levels{left:14px;top:64px;padding:9px 11px;max-width:260px}
  #legend{left:14px;bottom:14px;padding:10px 12px;max-width:260px}
  .lh{font-size:10.5px;text-transform:uppercase;letter-spacing:.6px;color:var(--muted);margin-bottom:7px}
  .lg{display:flex;align-items:center;gap:8px;font-size:12.5px;padding:3px 4px;border-radius:6px;cursor:pointer;user-select:none}
  .lg:hover{background:var(--panel2)}
  .lg.off{opacity:.3}
  .lg .dot{width:11px;height:11px;border-radius:50%;flex:0 0 auto}
  .lg .sq{width:11px;height:11px;border-radius:3px;flex:0 0 auto}
  .lg .ct{margin-left:auto;color:var(--muted);font-size:11px}
  .elg{display:flex;align-items:center;gap:7px;font-size:11.5px;color:var(--muted);margin-top:9px;padding-top:8px;border-top:1px solid var(--line)}
  .elg i{display:inline-block;width:20px;height:0;border-top-width:2px;border-top-style:solid;vertical-align:middle}
  #ctrl{position:absolute;right:14px;bottom:14px;display:flex;gap:8px;z-index:6;flex-wrap:wrap;justify-content:flex-end;max-width:60vw}
  #ctrl button{background:rgba(20,25,38,.92);border:1px solid var(--line);color:var(--txt);border-radius:8px;
    padding:8px 12px;font-size:12.5px;cursor:pointer;backdrop-filter:blur(6px)}
  #ctrl button:hover{border-color:var(--accent);color:#fff}
  #ctrl button.on{border-color:var(--accent);color:var(--accent)}
  #depthbox{display:flex;align-items:center;gap:9px;background:rgba(20,25,38,.92);border:1px solid var(--line);
    border-radius:8px;padding:7px 12px;backdrop-filter:blur(6px);font-size:12.5px;color:var(--muted)}
  #depthbox input[type=range]{width:118px;accent-color:var(--accent);cursor:pointer;vertical-align:middle}
  #depthbox .dv{color:var(--accent);min-width:24px;text-align:right;font-variant-numeric:tabular-nums;font-weight:600}
  #tip{position:absolute;pointer-events:none;z-index:9;background:rgba(8,11,18,.96);border:1px solid var(--line);
    border-radius:8px;padding:7px 10px;font-size:12px;max-width:280px;display:none;line-height:1.35;box-shadow:0 6px 22px rgba(0,0,0,.5)}
  #tip .tt{font-weight:600}
  #tip .tp{color:var(--muted);font-family:ui-monospace,monospace;font-size:10.5px;margin-top:2px;word-break:break-all}
  #hint{position:absolute;left:50%;transform:translateX(-50%);bottom:14px;color:var(--muted);font-size:11.5px;z-index:4;pointer-events:none;opacity:.8}

  /* modal */
  #backdrop{position:fixed;inset:0;background:rgba(6,9,15,.62);backdrop-filter:blur(3px);z-index:20;display:none}
  #backdrop.show{display:block}
  #modal{position:fixed;inset:0;z-index:21;display:none;align-items:center;justify-content:center;padding:34px}
  #modal.show{display:flex}
  .mbox{background:#0f1422;border:1px solid var(--line);border-radius:14px;width:min(900px,100%);max-height:100%;
    display:flex;flex-direction:column;box-shadow:0 24px 70px rgba(0,0,0,.6);overflow:hidden}
  .mhead{padding:15px 18px 12px;border-bottom:1px solid var(--line);position:relative}
  .mbadges{display:flex;gap:7px;flex-wrap:wrap;margin-bottom:8px;padding-right:30px}
  .mb{font-size:10.5px;font-weight:600;padding:3px 9px;border-radius:20px;display:inline-flex;align-items:center;gap:5px}
  .mhead h2{font-size:17px;margin:0 0 3px;line-height:1.25;padding-right:34px}
  .mpath{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:11px;color:var(--muted);word-break:break-all}
  .mclose{position:absolute;top:13px;right:15px;color:var(--muted);cursor:pointer;font-size:22px;line-height:1}
  .mclose:hover{color:#fff}
  .medited{display:none;font-size:10.5px;color:#ffd166;border:1px solid rgba(255,209,102,.4);border-radius:20px;
    padding:2px 8px;vertical-align:middle}
  .medited.show{display:inline-flex}
  .mtools{display:flex;gap:8px;align-items:center;padding:9px 14px;border-bottom:1px solid var(--line);background:#0c1120;flex-wrap:wrap}
  .tabs{display:flex;background:var(--panel2);border-radius:8px;padding:2px}
  .tabs button{background:transparent;border:0;color:var(--muted);padding:6px 14px;font-size:12.5px;border-radius:6px;cursor:pointer}
  .tabs button.on{background:var(--accent);color:#08101f;font-weight:600}
  .mtools .sp{flex:1}
  .mtools .tb{background:var(--panel2);border:1px solid var(--line);color:var(--txt);border-radius:7px;padding:6px 11px;
    font-size:12px;cursor:pointer}
  .mtools .tb:hover{border-color:var(--accent);color:#fff}
  .mtools .tb.warn:hover{border-color:#ff8fa3;color:#ff8fa3}
  .mtools .tb[disabled]{opacity:.35;cursor:not-allowed}
  .mbody{overflow:auto;padding:0;flex:1;min-height:120px}
  .md{padding:20px 26px;font-size:14px;line-height:1.62;color:#dbe3f4}
  .md h1,.md h2,.md h3,.md h4{color:#fff;line-height:1.3;margin:1.4em 0 .5em}
  .md h1{font-size:22px;border-bottom:1px solid var(--line);padding-bottom:.3em}
  .md h2{font-size:18px}.md h3{font-size:15.5px}.md h4{font-size:14px;color:#c7d0e4}
  .md p{margin:.6em 0}
  .md ul,.md ol{margin:.5em 0;padding-left:1.5em}.md li{margin:.25em 0}
  .md code{background:#1b2233;border:1px solid var(--line);border-radius:4px;padding:1px 5px;font-size:12.5px;
    font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
  .md pre.cb{background:#0a0e18;border:1px solid var(--line);border-radius:8px;padding:12px 14px;overflow:auto;margin:.8em 0}
  .md pre.cb code{background:none;border:0;padding:0;font-size:12.5px;color:#cdd7ee;white-space:pre}
  .md blockquote{border-left:3px solid var(--accent);margin:.7em 0;padding:.2em 0 .2em 14px;color:#aeb9d3}
  .md a{color:var(--accent);text-decoration:none}.md a:hover{text-decoration:underline}
  .md a.wref,.md a.xref{border-bottom:1px dashed rgba(91,157,255,.5);cursor:pointer}
  .md hr{border:0;border-top:1px solid var(--line);margin:1.2em 0}
  .md table{border-collapse:collapse;margin:.8em 0;font-size:12.5px;display:block;overflow:auto;max-width:100%}
  .md th,.md td{border:1px solid var(--line);padding:6px 10px;text-align:left;vertical-align:top}
  .md th{background:#161d2e;color:#fff}
  .md .fm{background:#0a0e18;border:1px solid var(--line);border-left:3px solid #c08bff;border-radius:6px;
    padding:9px 12px;margin-bottom:14px;font-family:ui-monospace,monospace;font-size:11.5px;color:#9fb0d0;white-space:pre-wrap}
  .med{display:none;flex-direction:column;height:100%}
  .med.show{display:flex}
  .med textarea{flex:1;min-height:340px;width:100%;background:#0a0e18;color:#dbe3f4;border:0;border-bottom:1px solid var(--line);
    padding:16px 20px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:13px;line-height:1.55;resize:none;outline:none}
  #mlinks{padding:0 26px 22px}
  #mlinks details{border-top:1px solid var(--line);padding-top:12px;margin-top:4px}
  #mlinks summary{cursor:pointer;color:var(--muted);font-size:12px;list-style:none;user-select:none;
    text-transform:uppercase;letter-spacing:.5px}
  #mlinks summary::-webkit-details-marker{display:none}
  #mlinks summary b{color:var(--accent)}
  #mlinks .lks{margin-top:10px;display:flex;flex-wrap:wrap;gap:6px}
  #mlinks .chip{font-size:11.5px;background:var(--panel2);border:1px solid var(--line);border-radius:14px;
    padding:4px 10px;cursor:pointer;color:#cdd7ee;line-height:1.2}
  #mlinks .chip:hover{border-color:var(--accent);color:#fff}
  #mlinks .none{color:var(--muted);font-style:italic;font-size:12px}
  .mfoot{padding:9px 16px;border-top:1px solid var(--line);font-size:11px;color:#8b97b3;background:#0c1120;flex:0 0 auto}
</style>
</head>
<body>
<div id="wrap">
  <canvas id="cv"></canvas>
  <div id="top">
    <h1>%%HEAD%% <span>%%SUBHEAD%%</span></h1>
    <div id="stats"></div>
    <input id="search" placeholder="Search files&hellip;" autocomplete="off"/>
  </div>
  <div id="levels" class="panel"><div class="lh">Context level &middot; click to toggle</div><div id="lvlitems"></div></div>
  <div id="legend" class="panel"><div class="lh">File type</div><div id="legitems"></div>
    <div class="elg"><i style="border-color:#ffd166"></i> loaded at launch &nbsp; <i style="border-color:#8aa0c8;border-top-style:dotted"></i> reference</div>
  </div>
  <div id="ctrl">
    <div id="depthbox"><span class="dl">Context depth</span><input id="depth" type="range" min="0" step="1"/><span id="depthval" class="dv"></span></div>
    <button id="btnLabels">Labels: auto</button>
    <button id="btnFreeze">Freeze</button>
    <button id="btnReset">Reset view</button>
  </div>
  <div id="tip"></div>
  <div id="hint">drag nodes &middot; scroll to zoom &middot; drag background to pan &middot; click a node to open its file</div>

  <div id="backdrop"></div>
  <div id="modal"><div class="mbox">
    <div class="mhead">
      <span class="mclose" id="mclose">&times;</span>
      <div class="mbadges" id="mbadges"></div>
      <h2 id="mtitle"></h2>
      <div class="mpath" id="mpath"></div>
    </div>
    <div class="mtools">
      <div class="tabs"><button id="tabView" class="on">Preview</button><button id="tabEdit">Edit</button></div>
      <div class="sp"></div>
      <button class="tb" id="btnCopy">Copy</button>
      <button class="tb" id="btnDownload">Download .md</button>
      <button class="tb" id="btnSave">Save</button>
      <button class="tb warn" id="btnRevert">Revert</button>
    </div>
    <div class="mbody">
      <div class="md" id="mrender"></div>
      <div id="mlinks"></div>
      <div class="med" id="medit"><textarea id="mtext" spellcheck="false"></textarea></div>
    </div>
    <div class="mfoot" id="mfoot"></div>
  </div></div>
</div>
<script>
const DATA = %%DATA%%;
const GENERATED = "%%DATE%%";
const LS = "ccgraph:edit:"+(DATA.project||"_")+":";   // namespace edits per project (file:// can share storage)

const GROUPS = {
  "session":{label:"Context level (anchor)",color:"#ffffff"},
  "root":{label:"Instructions (CLAUDE.md / AGENTS.md)",color:"#ffd166"},
  "memory-index":{label:"Memory index (MEMORY.md)",color:"#ff8fa3"},
  "skill":{label:"Skill",color:"#67e8f9"},
  "agent":{label:"Subagent",color:"#ff9f5b"},
  "command":{label:"Slash command",color:"#e879f9"},
  "mcp":{label:"MCP servers",color:"#f59e0b"},
  "settings":{label:"Settings",color:"#94a3b8"},
  "finding":{label:"Finding (memory)",color:"#5b9dff"},
  "feedback":{label:"Feedback (memory)",color:"#c08bff"},
  "memory":{label:"Memory / protocol",color:"#4fd1c5"},
  "context":{label:"Context file",color:"#5be39b"},
  "other":{label:"Other",color:"#7a849c"},
};
const SCOPES = {
  "user":{label:"User-global (~/.claude)",color:"#f472b6"},
  "project":{label:"Project (this repo)",color:"#5b9dff"},
  "auto-memory":{label:"Auto-memory",color:"#4fd1c5"},
};
const LOADBADGE = {
  full:{t:"loaded at launch · full content",c:"#5be39b"},
  meta:{t:"loaded at launch · name + description (body on use)",c:"#67e8f9"},
  config:{t:"loaded at launch · configuration",c:"#ffd166"},
  lazy:{t:"loaded on demand (grep / recall)",c:"#8b97b3"},
  root:{t:"context level",c:"#ffffff"},
};

const nodes = DATA.nodes.map(n=>Object.assign({},n));
const byId = new Map(nodes.map(n=>[n.id,n]));
const edges = DATA.edges.filter(e=>byId.has(e.source)&&byId.has(e.target))
  .map(e=>({source:byId.get(e.source),target:byId.get(e.target),w:e.w,kind:e.kind}));
const adj = new Map(nodes.map(n=>[n.id,{out:[],in:[],nbr:new Set()}]));
edges.forEach(e=>{ adj.get(e.source.id).out.push(e.target); adj.get(e.target.id).in.push(e.source);
  adj.get(e.source.id).nbr.add(e.target.id); adj.get(e.target.id).nbr.add(e.source.id); });
nodes.forEach(n=>{ n.deg=adj.get(n.id).out.length+adj.get(n.id).in.length;
  n.r=n.is_root?14+Math.sqrt(n.deg)*1.6:4.2+Math.sqrt(n.deg)*2.6; });

// context depth = hop-distance from the launch-loaded core (anchors + full/meta/config nodes).
// depth 0 = only what's injected at agent start; each step = one reference hop outward.
let DISTMAX=0, SLIDERMAX=0, depthVal=0;
{ const seed=nodes.filter(n=>n.is_root||n.load==="full"||n.load==="meta"||n.load==="config");
  nodes.forEach(n=>n.dist=Infinity);
  let fr=seed.slice(); seed.forEach(n=>n.dist=0);
  while(fr.length){ const nx=[]; for(const n of fr){ for(const id of adj.get(n.id).nbr){ const m=byId.get(id);
    if(m.dist>n.dist+1){ m.dist=n.dist+1; nx.push(m); } } } fr=nx; }
  const fin=nodes.filter(n=>isFinite(n.dist)).map(n=>n.dist);
  DISTMAX=fin.length?Math.max.apply(null,fin):0;
  const hasU=nodes.some(n=>!isFinite(n.dist));
  nodes.forEach(n=>{ if(!isFinite(n.dist)) n.dist=DISTMAX+1; });   // unreachable: only shown at the top notch
  SLIDERMAX=hasU?DISTMAX+1:DISTMAX; depthVal=SLIDERMAX; }

// in-doc link resolution
const slugIndex=new Map(), baseIndex=new Map();
nodes.forEach(n=>{ if(!slugIndex.has(n.slug))slugIndex.set(n.slug,n.id);
  const b=n.path.split("/").pop(); if(!baseIndex.has(b))baseIndex.set(b,n.id); });
function resolveRef(ref){ ref=ref.replace(/^\.\//,"").replace(/`/g,"").trim();
  if(byId.has(ref))return ref;
  const b=ref.split("/").pop();
  if(baseIndex.has(b))return baseIndex.get(b);
  const stem=b.replace(/\.(md|txt|csv|json)$/,"");
  if(slugIndex.has(stem)&&stem!=="SKILL")return slugIndex.get(stem);
  return null; }
function resolveSlug(s){ s=s.trim(); if(slugIndex.has(s))return slugIndex.get(s);
  if(byId.has(s))return s; return resolveRef(s); }

function lsGet(k){try{return localStorage.getItem(k);}catch(e){return null;}}
function lsSet(k,v){try{localStorage.setItem(k,v);return true;}catch(e){return false;}}
function lsDel(k){try{localStorage.removeItem(k);}catch(e){}}
const editedSet=new Set();
try{ for(let i=0;i<localStorage.length;i++){ const k=localStorage.key(i);
  if(k&&k.startsWith(LS)) editedSet.add(k.slice(LS.length)); } }catch(e){}
function storedContent(n){ const v=lsGet(LS+n.id); return v!=null?v:n.content; }

// ---------- canvas ----------
const cv=document.getElementById("cv"),ctx=cv.getContext("2d");
let W=0,H=0,DPR=Math.min(2,window.devicePixelRatio||1);
function resize(){ W=window.innerWidth; H=window.innerHeight;
  // <canvas> is a REPLACED element: inset:0 does NOT stretch it (its CSS box falls back to the
  // width/height attributes). Pin CSS size to the viewport, keep the buffer at W*DPR for crispness.
  cv.style.width=W+"px"; cv.style.height=H+"px";
  cv.width=Math.round(W*DPR); cv.height=Math.round(H*DPR); ctx.setTransform(DPR,0,0,DPR,0,0); }
window.addEventListener("resize",resize);resize();
let view={x:0,y:0,k:0.9};

// per-level cluster centers (anchors spread horizontally) — separates context by level.
// Spacing scales with each cluster's node count so a big level can't overlap its neighbours.
const SCOPE_ORDER=["user","project","auto-memory"];
const present=[...new Set(nodes.map(n=>n.scope))].filter(s=>SCOPE_ORDER.includes(s))
  .sort((a,b)=>SCOPE_ORDER.indexOf(a)-SCOPE_ORDER.indexOf(b));
const sizeOf=sc=>nodes.filter(n=>n.scope===sc&&!n.is_root).length;
const radOf=sc=>50+Math.sqrt(Math.max(1,sizeOf(sc)))*26;   // estimated cluster radius
const centers={}; let acc=0;
present.forEach((sc,i)=>{ if(i>0) acc+=radOf(present[i-1])+radOf(sc)+140; centers[sc]={x:acc,y:0}; });
const _mid=present.length?(centers[present[0]].x+centers[present[present.length-1]].x)/2:0;
present.forEach(sc=>centers[sc].x-=_mid);
nodes.forEach(n=>{ const c=centers[n.scope]||{x:0,y:0};
  n.cx=c.x; n.cy=c.y;
  if(n.is_root){ n.x=c.x; n.y=c.y; n.fx=c.x; n.fy=c.y; }
  else { const jr=radOf(n.scope); n.x=c.x+(Math.random()-0.5)*jr*1.6; n.y=c.y+(Math.random()-0.5)*jr*1.6; n.fx=null; n.fy=null; }
  n.vx=0; n.vy=0; });

const hidden=new Set(), hiddenScope=new Set();
function visible(n){ if(n.dist>depthVal)return false;
  if(hidden.has(n.group))return false; if(hiddenScope.has(n.scope))return false; return true; }
let alpha=1,frozen=false;
const REPULSE=4600,SPRING=0.012,LINKLEN=92,GRAV=0.038,DAMP=0.86;
function tick(){
  if(frozen||alpha<0.005)return;
  const vis=nodes.filter(visible);
  for(let i=0;i<vis.length;i++){ const a=vis[i];
    for(let j=i+1;j<vis.length;j++){ const b=vis[j];
      let dx=a.x-b.x,dy=a.y-b.y,d2=dx*dx+dy*dy+0.01; if(d2>360000)continue;
      const d=Math.sqrt(d2),f=REPULSE/d2,fx=dx/d*f,fy=dy/d*f;
      a.vx+=fx;a.vy+=fy;b.vx-=fx;b.vy-=fy; } }
  edges.forEach(e=>{ if(!visible(e.source)||!visible(e.target))return;
    let dx=e.target.x-e.source.x,dy=e.target.y-e.source.y;const d=Math.sqrt(dx*dx+dy*dy)+0.01;
    const ll=e.kind==="load"?LINKLEN*1.25:LINKLEN;
    const f=(d-ll)*SPRING*(1+Math.min(e.w,4)*0.15),fx=dx/d*f,fy=dy/d*f;
    e.source.vx+=fx;e.source.vy+=fy;e.target.vx-=fx;e.target.vy-=fy; });
  vis.forEach(n=>{ if(n.fx!=null){n.x=n.fx;n.y=n.fy;n.vx=0;n.vy=0;return;}
    n.vx+=(n.cx-n.x)*GRAV*alpha; n.vy+=(n.cy-n.y)*GRAV*alpha;   // gravity toward this node's level center
    n.vx*=DAMP;n.vy*=DAMP;n.x+=n.vx*alpha;n.y+=n.vy*alpha; });
  alpha*=0.992;
}
function reheat(a){alpha=Math.max(alpha,a);}

let hover=null,selected=null,dragging=null,panning=false,last={x:0,y:0},down=null,moved=false;
let labelMode="auto";
function toScreen(n){return {x:(n.x-view.x)*view.k+W/2,y:(n.y-view.y)*view.k+H/2};}
function toWorld(px,py){return {x:(px-W/2)/view.k+view.x,y:(py-H/2)/view.k+view.y};}
function nodeAt(px,py){ const wp=toWorld(px,py);let best=null,bd=1e9;
  for(const n of nodes){ if(!visible(n))continue;
    const dx=n.x-wp.x,dy=n.y-wp.y,d=Math.hypot(dx,dy);
    if(d<n.r+6/view.k&&d<bd){bd=d;best=n;} } return best; }

const searchEl=document.getElementById("search");
let query="";
function matchQ(n){return query?((n.title+" "+n.path+" "+n.desc).toLowerCase().includes(query)):false;}
function focusNode(){return selected||hover;}
function isLit(n){const f=focusNode();return f?(n.id===f.id||adj.get(f.id).nbr.has(n.id)):true;}
function edgeLit(e){const f=focusNode();return f?(e.source.id===f.id||e.target.id===f.id):true;}

function collides(b,arr){for(const p of arr){ if(b.x<p.x+p.w&&b.x+b.w>p.x&&b.y<p.y+p.h&&b.y+b.h>p.y)return true;}return false;}

function draw(){
  tick();ctx.clearRect(0,0,W,H);
  const f=focusNode(),anyQ=!!query;
  // edges: load (gold, backbone) and reference (faint, dotted)
  for(const e of edges){ if(!visible(e.source)||!visible(e.target))continue;
    const s=toScreen(e.source),t=toScreen(e.target),lit=edgeLit(e),isLoad=e.kind==="load";
    let op=f?(lit?(isLoad?0.75:0.5):(isLoad?0.07:0.045)):(isLoad?0.32:0.14); if(anyQ)op*=0.5;
    if(isLoad){ ctx.strokeStyle="rgba(255,209,102,"+op+")"; ctx.lineWidth=(lit&&f?1.9:1.2); ctx.setLineDash([]); }
    else { ctx.strokeStyle="rgba(138,160,200,"+op+")"; ctx.lineWidth=Math.min(2.2,(0.6+Math.min(e.w,5)*0.26))*(lit&&f?1.4:1); ctx.setLineDash([1,3]); }
    ctx.beginPath();ctx.moveTo(s.x,s.y);ctx.lineTo(t.x,t.y);ctx.stroke();
    if(f&&lit&&!isLoad){ const ang=Math.atan2(t.y-s.y,t.x-s.x),tr=e.target.r*view.k+2.5;
      const ax=t.x-Math.cos(ang)*tr,ay=t.y-Math.sin(ang)*tr,sz=6;
      ctx.setLineDash([]);ctx.fillStyle="rgba(160,180,220,"+op+")";ctx.beginPath();ctx.moveTo(ax,ay);
      ctx.lineTo(ax-Math.cos(ang-0.4)*sz,ay-Math.sin(ang-0.4)*sz);
      ctx.lineTo(ax-Math.cos(ang+0.4)*sz,ay-Math.sin(ang+0.4)*sz);ctx.closePath();ctx.fill(); } }
  ctx.setLineDash([]);
  // nodes
  const labelCands=[];
  for(const n of nodes){ if(!visible(n))continue;
    const s=toScreen(n),col=(GROUPS[n.group]||GROUPS.other).color,lit=isLit(n),qhit=anyQ&&matchQ(n);
    let a2=f?(lit?1:0.16):1; if(anyQ)a2=qhit?1:0.1;
    const r=n.r*view.k;
    if(n.is_root){ const sc=(SCOPES[n.scope]||{color:"#fff"}).color;
      ctx.beginPath();ctx.arc(s.x,s.y,r+7,0,7);ctx.fillStyle=hexA(sc,0.16*a2);ctx.fill();
      ctx.beginPath();ctx.arc(s.x,s.y,r,0,7);ctx.fillStyle=hexA("#0f1422",a2);ctx.fill();
      ctx.lineWidth=2.4;ctx.strokeStyle=hexA(sc,a2);ctx.stroke();
      drawStar(s.x,s.y,r*0.62,hexA(sc,a2));
      labelCands.push({n,sx:s.x,sy:s.y,r,a2,lit:true,root:true}); continue; }
    if((f&&n.id===f.id)||qhit||n===selected){ ctx.beginPath();ctx.arc(s.x,s.y,r+6,0,7);ctx.fillStyle=hexA(col,0.22);ctx.fill(); }
    ctx.beginPath();ctx.arc(s.x,s.y,r,0,7);ctx.fillStyle=hexA(col,a2);ctx.fill();
    ctx.lineWidth=(n===selected)?2.4:1;ctx.strokeStyle=(n===selected)?"#fff":hexA("#0c0f17",a2*0.85);ctx.stroke();
    if(editedSet.has(n.id)){ ctx.beginPath();ctx.arc(s.x,s.y,r+2.5,0,7);ctx.strokeStyle=hexA("#ffd166",a2*0.9);ctx.lineWidth=1.6;ctx.stroke(); }
    const show=labelMode==="all"||qhit||(labelMode==="auto"&&((f&&lit)||n.deg>=6||view.k>1.5)&&!(f&&!lit));
    if(show) labelCands.push({n,sx:s.x,sy:s.y,r,a2,lit,root:false});
  }
  // labels: smaller, greedy de-overlap (focused node always wins)
  labelCands.sort((A,B)=>(B.root-A.root)||((B.lit?1:0)-(A.lit?1:0))||(B.n.deg-A.n.deg));
  const placed=[];
  for(const c of labelCands){ const t=c.n.title;
    const fs=c.root?12.5:(8.8+Math.min(c.n.deg,14)*0.13);
    ctx.font=((c.root||c.n.deg>=10)?"600 ":"")+fs.toFixed(1)+"px -apple-system,Segoe UI,sans-serif";
    const tw=ctx.measureText(t).width, ly=c.sy+c.r+(c.root?13:9);
    const box={x:c.sx-tw/2-4,y:ly-8,w:tw+8,h:13};
    const force=c.root||(f&&c.n.id===f.id);
    if(!force&&collides(box,placed))continue;
    placed.push(box);
    ctx.fillStyle="rgba(8,11,18,"+(0.6*c.a2)+")";roundRect(box.x,box.y,box.w,box.h,4);ctx.fill();
    ctx.fillStyle=hexA(c.root?"#fff":"#e8edf7",c.a2);ctx.textAlign="center";ctx.textBaseline="middle";
    ctx.fillText(t,c.sx,ly-1.5); }
  requestAnimationFrame(draw);
}
function drawStar(cx,cy,R,fill){ ctx.beginPath();
  for(let i=0;i<10;i++){ const ang=Math.PI/5*i-Math.PI/2,rr=(i%2?R*0.45:R);
    const x=cx+Math.cos(ang)*rr,y=cy+Math.sin(ang)*rr; i?ctx.lineTo(x,y):ctx.moveTo(x,y); }
  ctx.closePath();ctx.fillStyle=fill;ctx.fill(); }
function roundRect(x,y,w,h,r){ctx.beginPath();ctx.moveTo(x+r,y);ctx.arcTo(x+w,y,x+w,y+h,r);
  ctx.arcTo(x+w,y+h,x,y+h,r);ctx.arcTo(x,y+h,x,y,r);ctx.arcTo(x,y,x+w,y,r);ctx.closePath();}
function hexA(hex,a){if(hex[0]!=="#")return hex;const n=parseInt(hex.slice(1),16);
  return "rgba("+((n>>16)&255)+","+((n>>8)&255)+","+(n&255)+","+a+")";}

// ---------- pointer ----------
cv.addEventListener("mousemove",ev=>{ const px=ev.clientX,py=ev.clientY;
  if(down&&(Math.abs(px-down.x)>6||Math.abs(py-down.y)>6))moved=true;
  if(dragging){const wp=toWorld(px,py);dragging.fx=wp.x;dragging.fy=wp.y;reheat(0.6);return;}
  if(panning){view.x-=(px-last.x)/view.k;view.y-=(py-last.y)/view.k;last={x:px,y:py};return;}
  const n=nodeAt(px,py); if(n!==hover){hover=n;} updateTip(ev); cv.style.cursor=n?"pointer":"grab"; });
function updateTip(ev){ const tip=document.getElementById("tip");
  if(hover){ tip.style.display="block"; const lb=LOADBADGE[hover.load]||LOADBADGE.lazy;
    tip.innerHTML='<div class="tt">'+esc(hover.title)+(editedSet.has(hover.id)?' <span style="color:#ffd166">&#9679;</span>':'')+
      '</div><div class="tp">'+esc(hover.path)+'</div><div style="color:'+lb.c+';font-size:11px;margin-top:3px">'+lb.t+
      '</div><div style="color:#8b97b3;font-size:11px;margin-top:2px">'+
      adj.get(hover.id).out.length+' out &middot; '+adj.get(hover.id).in.length+' in &middot; click to open</div>';
    let x=ev.clientX+14,y=ev.clientY+14; if(x+290>W)x=ev.clientX-290; if(y+90>H)y=ev.clientY-90;
    tip.style.left=x+"px";tip.style.top=y+"px"; } else tip.style.display="none"; }
cv.addEventListener("mousedown",ev=>{ down={x:ev.clientX,y:ev.clientY};moved=false;
  const n=nodeAt(ev.clientX,ev.clientY);
  if(n){dragging=n;n.fx=n.x;n.fy=n.y;} else {panning=true;last={x:ev.clientX,y:ev.clientY};}
  cv.classList.add("drag"); });
window.addEventListener("mouseup",ev=>{
  if(dragging){ if(!dragging.is_root){dragging.fx=null;dragging.fy=null;} }   // roots stay pinned
  if(!moved){ const n=nodeAt(ev.clientX,ev.clientY); if(n) openModal(n); else if(panning) select(null); }
  dragging=null;panning=false;down=null;cv.classList.remove("drag"); });
cv.addEventListener("wheel",ev=>{ ev.preventDefault();const wp=toWorld(ev.clientX,ev.clientY);
  view.k=Math.max(0.2,Math.min(5,view.k*Math.exp(-ev.deltaY*0.0014)));
  const wp2=toWorld(ev.clientX,ev.clientY);view.x+=wp.x-wp2.x;view.y+=wp.y-wp2.y; },{passive:false});

function select(n){ selected=n; if(n)reheat(0.15); }
function centerOn(n){ view.x=n.x;view.y=n.y; if(view.k<1.05)view.k=1.25; }
function fitView(){ const vis=nodes.filter(visible); if(!vis.length)return;
  let a=1e9,b=1e9,c=-1e9,d=-1e9;
  vis.forEach(n=>{a=Math.min(a,n.x-n.r);b=Math.min(b,n.y-n.r);c=Math.max(c,n.x+n.r);d=Math.max(d,n.y+n.r);});
  const gw=Math.max(c-a,1),gh=Math.max(d-b,1),m=100;
  view.k=Math.max(0.22,Math.min((W-m*2)/gw,(H-m*2)/gh,1.5));
  view.x=(a+c)/2; view.y=(b+d)/2; }
function settle(){ let it=0; while(alpha>0.03&&it<2500){tick();it++;} alpha=0; }

// ---------- markdown ----------
function escMd(s){return (s||"").replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;");}
function escAttr(s){return escMd(s).replace(/"/g,"&quot;");}
function inlineMd(t){
  t=escMd(t);
  t=t.replace(/`([^`]+)`/g,(m,c)=>'<code>'+c+'</code>');
  t=t.replace(/!?\[([^\]]+)\]\(([^)\s]+)\)/g,(m,txt,url)=>{
     if(/\.(md|txt|csv)$/.test(url)) return '<a class="xref" data-ref="'+escAttr(url)+'">'+txt+'</a>';
     // block any scheme that isn't http(s)/mailto (javascript:, data:, file:, …) — files may be untrusted
     const unsafe=/^[a-z][a-z0-9+.\-]*:/i.test(url)&&!/^(https?:|mailto:)/i.test(url);
     return unsafe ? '<span>'+txt+'</span>'
                   : '<a href="'+escAttr(url)+'" target="_blank" rel="noopener noreferrer">'+txt+'</a>'; });
  t=t.replace(/\[\[([^\]\|]+)(?:\|([^\]]+))?\]\]/g,(m,slug,lbl)=>
     '<a class="wref" data-slug="'+escAttr(slug.trim())+'">'+escMd((lbl||slug).trim())+'</a>');
  t=t.replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>');
  t=t.replace(/(^|[^*\w])\*([^*\n]+)\*/g,'$1<em>$2</em>');
  return t;
}
function splitRow(s){return s.trim().replace(/^\||\|$/g,"").split("|").map(c=>c.trim());}
function mdToHtml(src){
  src=(src||"").replace(/\r\n/g,"\n");
  let fmHtml="";
  const fm=src.match(/^---\n([\s\S]*?)\n---\n/);
  if(fm){fmHtml='<div class="fm">'+escMd(fm[1])+'</div>';src=src.slice(fm[0].length);}
  const blocks=[];
  src=src.replace(/```([^\n]*)\n([\s\S]*?)```/g,(m,lang,code)=>{
    blocks.push('<pre class="cb"><code>'+escMd(code.replace(/\n$/,""))+'</code></pre>');
    return "@@CBLOCK"+(blocks.length-1)+"@@"; });
  const lines=src.split("\n");let html="",i=0;
  const isBreak=l=>/^\s*$/.test(l)||/^#{1,6}\s/.test(l)||/^\s*[-*+]\s/.test(l)||/^\s*\d+[.)]\s/.test(l)||/^\s*>/.test(l)||/^@@CBLOCK\d+@@$/.test(l);
  while(i<lines.length){ let ln=lines[i];
    let pb=ln.match(/^@@CBLOCK(\d+)@@$/); if(pb){html+=blocks[+pb[1]];i++;continue;}
    if(/^\s*$/.test(ln)){i++;continue;}
    let h=ln.match(/^(#{1,6})\s+(.*)$/); if(h){const lv=h[1].length;html+='<h'+lv+'>'+inlineMd(h[2])+'</h'+lv+'>';i++;continue;}
    if(/^\s*([-*_])\1{2,}\s*$/.test(ln)){html+='<hr>';i++;continue;}
    if(ln.includes("|")&&i+1<lines.length&&/^\s*\|?[\s:|-]*-[\s:|-]*\|?\s*$/.test(lines[i+1])){
      const head=splitRow(ln);i+=2;let rows=[];
      while(i<lines.length&&lines[i].includes("|")&&lines[i].trim()!==""){rows.push(splitRow(lines[i]));i++;}
      html+='<table><thead><tr>'+head.map(c=>'<th>'+inlineMd(c)+'</th>').join("")+'</tr></thead><tbody>'+
        rows.map(r=>'<tr>'+r.map(c=>'<td>'+inlineMd(c)+'</td>').join("")+'</tr>').join("")+'</tbody></table>';continue;}
    if(/^\s*>/.test(ln)){let buf=[];while(i<lines.length&&/^\s*>/.test(lines[i])){buf.push(lines[i].replace(/^\s*>\s?/,""));i++;}
      html+='<blockquote>'+inlineMd(buf.join(" "))+'</blockquote>';continue;}
    if(/^\s*[-*+]\s+/.test(ln)){let buf=[];while(i<lines.length&&/^\s*[-*+]\s+/.test(lines[i])){
      buf.push('<li>'+inlineMd(lines[i].replace(/^\s*[-*+]\s+/,""))+'</li>');i++;}html+='<ul>'+buf.join("")+'</ul>';continue;}
    if(/^\s*\d+[.)]\s+/.test(ln)){let buf=[];while(i<lines.length&&/^\s*\d+[.)]\s+/.test(lines[i])){
      buf.push('<li>'+inlineMd(lines[i].replace(/^\s*\d+[.)]\s+/,""))+'</li>');i++;}html+='<ol>'+buf.join("")+'</ol>';continue;}
    let buf=[];while(i<lines.length&&!isBreak(lines[i])){buf.push(lines[i]);i++;}
    html+='<p>'+inlineMd(buf.join("\n")).replace(/\n/g,"<br>")+'</p>'; }
  return fmHtml+html;
}

// ---------- modal ----------
let cur=null;
const $=id=>document.getElementById(id);
function openModal(n){
  cur=n; select(n);
  const g=GROUPS[n.group]||GROUPS.other, sc=SCOPES[n.scope], lb=LOADBADGE[n.load]||LOADBADGE.lazy;
  let badges='<span class="mb" style="background:'+hexA(g.color,0.18)+';color:'+g.color+'">'+esc(g.label)+'</span>';
  if(sc) badges+='<span class="mb" style="background:'+hexA(sc.color,0.18)+';color:'+sc.color+'">'+esc(sc.label)+'</span>';
  badges+='<span class="mb" style="background:'+hexA(lb.c,0.16)+';color:'+lb.c+'">'+lb.t+'</span>';
  badges+='<span class="medited'+(editedSet.has(n.id)?' show':'')+'" id="medited">edited locally</span>';
  $("mbadges").innerHTML=badges;
  $("mtitle").textContent=n.title; $("mpath").textContent=n.path;
  $("mtext").value=storedContent(n);
  const out=adj.get(n.id).out, inn=adj.get(n.id).in;
  const chips=arr=>arr.length?'<div class="lks">'+arr.slice().sort((a,b)=>b.deg-a.deg).map(t=>
     '<span class="chip" data-id="'+escAttr(t.id)+'">'+esc(t.title)+'</span>').join("")+'</div>':'<div class="none">none</div>';
  const block=(label,arr,open)=>'<details'+(open&&arr.length?' open':'')+'><summary>'+label+' <b>'+arr.length+'</b></summary>'+chips(arr)+'</details>';
  $("mlinks").innerHTML = block('References &amp; loads &rarr;', out, out.length<=12) + block('&larr; Referenced / loaded by', inn, inn.length<=12);
  $("mlinks").querySelectorAll(".chip").forEach(c=>c.onclick=()=>{const t=byId.get(c.dataset.id);if(t){openModal(t);centerOn(t);}});
  const synthetic=n.is_root;
  $("btnSave").disabled=synthetic; $("btnDownload").disabled=synthetic; $("btnRevert").disabled=synthetic;
  let foot='';
  if(synthetic) foot+='<div>Generated overview of this context level &mdash; not an editable file.</div>';
  else{
    if(n.truncated) foot+='<div>&#9888; Large file ('+Math.round(n.bytes/1024)+' KB) &mdash; preview truncated; edit the real file in your editor.</div>';
    foot+='<div>Edits save to this browser only (a standalone file can&rsquo;t write to disk) &mdash; use <b>Download .md</b> to persist.</div>';
  }
  $("mfoot").innerHTML=foot;
  setTab("view");
  $("backdrop").classList.add("show"); $("modal").classList.add("show");
  document.querySelector(".mbody").scrollTop=0;
  try{ history.replaceState(null,"","#"+encodeURIComponent(n.id)); }catch(e){}
}
function closeModal(){ $("backdrop").classList.remove("show"); $("modal").classList.remove("show"); cur=null;
  try{ if(location.hash) history.replaceState(null,"",location.pathname+location.search); }catch(e){} }
function renderPreview(){
  const r=$("mrender"); r.innerHTML=mdToHtml($("mtext").value);
  r.querySelectorAll("a.wref").forEach(a=>a.onclick=e=>{e.preventDefault();const id=resolveSlug(a.dataset.slug);
    if(id){openModal(byId.get(id));centerOn(byId.get(id));}});
  r.querySelectorAll("a.xref").forEach(a=>a.onclick=e=>{e.preventDefault();const id=resolveRef(a.dataset.ref);
    if(id){openModal(byId.get(id));centerOn(byId.get(id));}});
}
function setTab(which){
  const v=which==="view";
  $("tabView").classList.toggle("on",v); $("tabEdit").classList.toggle("on",!v);
  $("mrender").style.display=v?"block":"none"; $("mlinks").style.display=v?"block":"none";
  $("medit").classList.toggle("show",!v);
  if(v) renderPreview(); else $("mtext").focus();
}
$("tabView").onclick=()=>setTab("view");
$("tabEdit").onclick=()=>setTab("edit");
$("mclose").onclick=closeModal;
$("backdrop").onclick=closeModal;
$("btnSave").onclick=()=>{ if(!cur||cur.is_root)return;
  if(lsSet(LS+cur.id,$("mtext").value)){ editedSet.add(cur.id); $("medited").classList.add("show"); flash($("btnSave"),"Saved"); }
  else flash($("btnSave"),"Can't save — use Download"); };
$("btnRevert").onclick=()=>{ if(!cur||cur.is_root)return; lsDel(LS+cur.id); editedSet.delete(cur.id);
  $("mtext").value=cur.content; $("medited").classList.remove("show"); renderPreview(); flash($("btnRevert"),"Reverted"); };
$("btnCopy").onclick=()=>{ navigator.clipboard&&navigator.clipboard.writeText($("mtext").value); flash($("btnCopy"),"Copied"); };
$("btnDownload").onclick=()=>{ if(!cur||cur.is_root)return; const blob=new Blob([$("mtext").value],{type:"text/markdown"});
  const a=document.createElement("a"); a.href=URL.createObjectURL(blob);
  a.download=cur.path.split("/").pop(); a.click(); setTimeout(()=>URL.revokeObjectURL(a.href),2000); };
function flash(btn,txt){ const o=btn.textContent; btn.textContent=txt; setTimeout(()=>btn.textContent=o,1100); }

// ---------- panels / controls ----------
const counts={},scopeCounts={};
nodes.forEach(n=>{counts[n.group]=(counts[n.group]||0)+1; scopeCounts[n.scope]=(scopeCounts[n.scope]||0)+1;});
const lvl=$("lvlitems");
present.forEach(sc=>{ const el=document.createElement("div");el.className="lg";el.dataset.s=sc;
  el.innerHTML='<span class="sq" style="background:'+SCOPES[sc].color+'"></span><span>'+esc(SCOPES[sc].label)+
    '</span><span class="ct">'+scopeCounts[sc]+'</span>';
  el.onclick=()=>{if(hiddenScope.has(sc))hiddenScope.delete(sc);else hiddenScope.add(sc);el.classList.toggle("off");settle();fitView();reheat(0.5);};
  lvl.appendChild(el); });
const li=$("legitems");
Object.keys(GROUPS).forEach(g=>{ if(!counts[g])return;
  const el=document.createElement("div");el.className="lg";el.dataset.g=g;
  el.innerHTML='<span class="dot" style="background:'+GROUPS[g].color+'"></span><span>'+esc(GROUPS[g].label)+
    '</span><span class="ct">'+counts[g]+'</span>';
  el.onclick=()=>{if(hidden.has(g))hidden.delete(g);else hidden.add(g);el.classList.toggle("off");reheat(0.5);};
  li.appendChild(el); });
const launchN=nodes.filter(n=>n.load!=="lazy"&&!n.is_root).length, lazyN=nodes.filter(n=>n.load==="lazy").length;
$("stats").textContent=launchN+" loaded at launch · "+lazyN+" on demand · "+edges.length+" edges · "+GENERATED;
const btnFreeze=$("btnFreeze");
btnFreeze.onclick=()=>{frozen=!frozen;btnFreeze.textContent=frozen?"Resume":"Freeze";btnFreeze.classList.toggle("on",frozen);if(!frozen)reheat(0.4);};
const btnLabels=$("btnLabels");
btnLabels.onclick=()=>{labelMode=labelMode==="auto"?"all":labelMode==="all"?"none":"auto";btnLabels.textContent="Labels: "+labelMode;};
const depthEl=$("depth"), depthValEl=$("depthval");
depthEl.max=SLIDERMAX; depthEl.value=depthVal;
function setDepthUI(){ const atAll=depthVal>=SLIDERMAX; depthValEl.textContent=atAll?"all":(""+depthVal);
  const shown=nodes.filter(n=>n.dist<=depthVal&&!n.is_root).length;
  $("depthbox").title="depth "+(atAll?"all":depthVal)+" — "+shown+" files in view  ·  "+
    "0 = only what loads at agent start; each step = one reference hop outward"; }
depthEl.addEventListener("input",()=>{ depthVal=+depthEl.value; setDepthUI(); reheat(0.6); });
depthEl.addEventListener("change",()=>{ settle(); fitView(); });
setDepthUI();
$("btnReset").onclick=()=>{select(null);settle();fitView();};
searchEl.addEventListener("input",e=>{query=e.target.value.trim().toLowerCase();
  if(query){const h=nodes.filter(matchQ);if(h.length===1){view.x=h[0].x;view.y=h[0].y;}}});
searchEl.addEventListener("keydown",e=>{ if(e.key==="Enter"){const h=nodes.filter(matchQ);if(h.length){openModal(h[0]);centerOn(h[0]);}}
  if(e.key==="Escape"){searchEl.value="";query="";searchEl.blur();} });
window.addEventListener("keydown",e=>{ if(e.key==="Escape"&&$("modal").classList.contains("show"))closeModal(); });
function esc(s){return (s||"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));}

settle(); fitView();
draw();
window.addEventListener("resize",()=>{ if(!cur) fitView(); });
(function(){ const h=decodeURIComponent(location.hash.replace(/^#/,"")); if(h&&byId.has(h)){const n=byId.get(h);openModal(n);centerOn(n);} })();
</script>
</body>
</html>
"""

def render(data, project):
    blob = (json.dumps(data, ensure_ascii=False)
            .replace("</", "<\\/").replace(" ", "\\u2028").replace(" ", "\\u2029"))
    date = datetime.datetime.now().strftime("%B %d, %Y %H:%M")
    head = "Claude Code Context"
    sub = "&mdash; what loads into context when Claude Code starts in " + esc_html(project)
    return (TEMPLATE
            .replace("%%DATA%%", blob)
            .replace("%%DATE%%", date)
            .replace("%%TITLE%%", "Claude Code Context — " + esc_html(project))
            .replace("%%HEAD%%", head)
            .replace("%%SUBHEAD%%", sub))

def esc_html(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

# ---------------------------------------------------------------------------
# cli
# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Graph what Claude Code loads into context for a project.")
    ap.add_argument("folder", nargs="?", default=".", help="project folder (default: current dir)")
    ap.add_argument("-o", "--out", help="output HTML path (default: <folder>/context-graph.html)")
    ap.add_argument("--no-global", action="store_true", help="exclude user-global ~/.claude context")
    ap.add_argument("--open", action="store_true", help="open the result in a browser")
    args = ap.parse_args()

    folder = os.path.abspath(args.folder)
    if not os.path.isdir(folder):
        sys.exit(f"error: not a folder: {folder}")
    markers = [os.path.join(folder, m) for m in ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.md")]
    if not any(os.path.isfile(m) for m in markers) and not os.path.isdir(os.path.join(folder, ".claude")):
        sys.exit(f"error: {folder} has no CLAUDE.md / AGENTS.md / .claude — not a Claude Code project.")

    data = build(folder, include_global=not args.no_global)
    out = args.out or os.path.join(folder, "context-graph.html")
    html = render(data, data["project"])
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)

    n_load = sum(1 for n in data["nodes"] if n.get("load") not in ("lazy", "root"))
    print(f"wrote {out}  ({len(data['nodes'])} nodes, {len(data['edges'])} edges, "
          f"{n_load} loaded at launch, levels: {', '.join(data['scopes'])})", file=sys.stderr)
    scope_note = "incl. user-global ~/.claude and auto-memory (use --no-global to limit to the project)" \
        if not args.no_global else "project files only"
    print(f"note: this HTML embeds the text of every file it graphs ({scope_note}). "
          f"Treat it as sensitive — don't commit it.", file=sys.stderr)
    if args.open:
        webbrowser.open("file://" + os.path.abspath(out))

if __name__ == "__main__":
    main()
