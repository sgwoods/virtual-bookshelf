#!/usr/bin/env python3
"""Local review page for the catalogue — and the control panel for everyday actions.

Usage:  python3 scripts/review.py            # opens http://127.0.0.1:8765
        python3 scripts/review.py --all      # old list view: every row, not just the queue
        python3 scripts/review.py --port 9000 --no-browser

The main page (/) shows one book at a time — see scripts/focus_page.py and
scripts/review_queue.py: pick an option and it is applied at once, the book
leaves the queue, and Publish pushes everything that is ready to main.

The older list view (/list) shows each book that needs a human: weak or missing Open Library match, or a
spine read below high confidence. After those come quick checks: matches that
dropped the spine's subtitle (e.g. "Manifold: Time" → "Manifold"), which are
usually right but sometimes another book. For each card you can
  • pick the right candidate (cover, title, author, year shown),
  • say the best guess looks right,
  • mark it "not listed" (real book, just not in Open Library — keep as read),
  • mark it "not a book",
  • or fix the title/author as read from the spine (writes back to books.csv;
    the next lookup run looks it up again).

Decisions go to data/overrides.csv. The Actions bar runs the steps in
scripts/pipeline.py without leaving the page: get the latest from GitHub,
retry lookups, apply decisions, rebuild and preview the site, run the tests,
save and push the data on a review branch — or Finish, which does apply →
build → test → push in one go and gives the pull-request link.

Standard library only. Binds to 127.0.0.1, so only this Mac can reach it.
Requests must carry the page's per-session token and a localhost Host header,
so other websites open in the browser cannot drive these actions.
"""
from __future__ import annotations

import argparse, atexit, base64, csv, html, json, os, secrets, signal, sys, threading, time, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote_plus, unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import focus_page                                  # noqa: E402
import image_search                                # noqa: E402
import localport                                   # noqa: E402
import local_images                                # noqa: E402
import pipeline                                    # noqa: E402
import resolve                                     # noqa: E402
import review_queue                                # noqa: E402
from resolve import clean_title, norm              # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BOOKS = ROOT / "data/books.csv"
RESOLVED = ROOT / "data/resolved.csv"
OVERRIDES = ROOT / "data/overrides.csv"
DRIVE = ROOT / "data/drive_files.tsv"
PHOTOS = ROOT / "photos/jpg"
OV_FIELDS = ["row_id", "decision", "pick_json", "note", "decided_at"]
SITE = ROOT / "_site"
SPINES = ROOT / "data/spines.csv"        # row_id,x0,y0,x1,y1 — spine outline as fractions of the photo
DRIVE_FOLDER = "https://drive.google.com/drive/folders/1JzdleTTMrVzkyHPjlxewpk4VbQcn1uo0"
LOCK = threading.Lock()
SHOW_ALL = False
TOKEN = secrets.token_urlsafe(24)       # per run; required on every POST
PORT = 8765
JOB = {"action": "", "running": False, "ok": None, "log": [], "started": 0.0}
RUN_ID = secrets.token_hex(4)           # changes on every restart; the page waits for a new one
STARTED_AT = time.time()
STARTED_HEAD = ""                       # the commit this process was started from
VERSION = {"behind": 0, "checked": 0.0}
VERSION_LOCK = threading.Lock()
JOB_LOCK = threading.Lock()
ACTIONS = {           # button → (label, pipeline step, reload cards afterwards)
    "update":  ("Get latest",        "update_code", False),   # then restarts itself
    "retry":   ("Retry lookups",     "retry",   True),
    "photos":  ("Import shelf photos", "import_photos", True),
    "apply":   ("Apply decisions",   "apply",   True),
    "build":   ("Rebuild site",      "build",   False),
    "test":    ("Run tests",         "test",    False),
    "save":    ("Save & push",       "save",    True),
    "finish":  ("Finish",            "finish",  True),
    "publish": ("Publish",           "publish_main", False),
    "backup":  ("Back up local files", "backup", False),
    "restore": ("Restore local files", "restore", True),
}


# ---------------------------------------------------------------- new versions
def check_version(max_age: float = 300) -> dict:
    """Is there a newer version on GitHub, or newer code on disk than this process runs?"""
    with VERSION_LOCK:
        stale = time.time() - VERSION["checked"] > max_age
        if stale:
            VERSION["checked"] = time.time()
    if stale:
        n = pipeline.behind()
        with VERSION_LOCK:
            VERSION["behind"] = max(n, 0)
    return {"behind": VERSION["behind"], "restart_needed": code_changed(), "run": RUN_ID}


def code_changed() -> bool:
    """Has the page's own code changed since this process started? (Publishing
    commits data, which needs no restart.)"""
    head = pipeline.git("rev-parse", "HEAD")
    if not (STARTED_HEAD and head and head != STARTED_HEAD):
        return False
    return bool(pipeline.git("diff", "--name-only", STARTED_HEAD, head, "--", "scripts", "site"))


def build_label() -> dict:
    """What is running: build number (commits on this branch), short commit, its date,
    and when this process started — shown small at the top of the page."""
    count = pipeline.git("rev-list", "--count", "HEAD")
    sha = pipeline.git("rev-parse", "--short", "HEAD")
    when = pipeline.git("log", "-1", "--format=%cd", "--date=format-local:%b %-d %H:%M")
    return {"build": count, "commit": sha, "date": when,
            "started": time.strftime("%b %-d %H:%M", time.localtime(STARTED_AT))}


def restart_args(argv: list[str]) -> list[str]:
    """The command line to come back with: same options, without opening another tab."""
    args = [a for a in argv[1:]]
    if "--no-browser" not in args:
        args.append("--no-browser")
    return [sys.executable, argv[0], *args]


def restart_soon(delay: float = 0.8) -> None:
    """Replace this process with a fresh one running the current code (same Terminal,
    same port). The listening socket is not inherited, so the new one can bind it."""
    def go():
        time.sleep(delay)
        print("\nrestarting with the current version…", flush=True)
        os.execv(sys.executable, restart_args(sys.argv))
    threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------- data
def rid(r): return f"{r['photo']}:{r['stack']}:{r['position']}"


def load():
    books = list(csv.DictReader(open(BOOKS, encoding="utf-8")))
    res = {r["row_id"]: r for r in csv.DictReader(open(RESOLVED, encoding="utf-8"))} \
        if RESOLVED.exists() else {}
    ov = {r["row_id"]: r for r in csv.DictReader(open(OVERRIDES, encoding="utf-8"))} \
        if OVERRIDES.exists() else {}
    drive = dict(l.rstrip("\n").split("\t") for l in open(DRIVE)) if DRIVE.exists() else {}
    return books, res, ov, drive


def needs_review(b, r):
    if b["position"] == "0":
        return False
    if b["confidence"] not in ("high", "checked"):
        return True
    return (r or {}).get("status") in ("weak", "none", "skipped", None, "")


def spine_boxes() -> dict:
    """{row_id: [x0, y0, x1, y1]} from data/spines.csv (fractions of the photo)."""
    out = {}
    if SPINES.exists():
        for r in csv.DictReader(open(SPINES, encoding="utf-8")):
            try:
                box = [float(r[k]) for k in ("x0", "y0", "x1", "y1")]
            except (KeyError, ValueError):
                continue
            if 0 <= box[0] < box[2] <= 1 and 0 <= box[1] < box[3] <= 1:
                out[r["row_id"]] = box
    return out


def subtitle_dropped(spine_title: str, match_title: str) -> bool:
    """The spine title has a subtitle that the matched title leaves out.

    "Outliers: The Story of Success" → "Outliers" is fine; "Serenity: Better
    Days" → "Serenity" is another book. Only a person can tell, so these are
    shown as quick checks rather than demoted automatically."""
    ct = clean_title(spine_title or "")
    if ":" not in ct or not match_title:
        return False
    sub = norm(ct.split(":", 1)[1])
    return len(sub) >= 4 and sub not in norm(clean_title(match_title))


def auto_find(b, r, ov, check=False) -> bool:
    """Should this card look further on its own when it scrolls into view?

    Yes for undecided cards whose lookup is weak or found nothing; not for
    quick checks (they already have a confident match) or unreadable spines
    (there is nothing to search for)."""
    status = (r or {}).get("status") or ""
    return (not ov and not check and status in ("weak", "none")
            and not b["title"].lower().startswith("unknown"))


def quick_check(b, r):
    return (b["position"] != "0" and b["confidence"] in ("high", "checked")
            and (r or {}).get("status") == "matched"
            and subtitle_dropped(b["title"], (r or {}).get("match_title", "")))


def write_override(row_id, decision, pick_json="", note=""):
    with LOCK:
        rows = {r["row_id"]: r for r in csv.DictReader(open(OVERRIDES, encoding="utf-8"))} \
            if OVERRIDES.exists() else {}
        if decision == "undo":
            rows.pop(row_id, None)
        else:
            rows[row_id] = {"row_id": row_id, "decision": decision, "pick_json": pick_json,
                            "note": note, "decided_at": time.strftime("%Y-%m-%d %H:%M")}
        with open(OVERRIDES, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=OV_FIELDS); w.writeheader(); w.writerows(rows.values())


def edit_book(row_id, title, author):
    with LOCK:
        rows = list(csv.DictReader(open(BOOKS, encoding="utf-8")))
        fields = list(rows[0].keys())
        for r in rows:
            if rid(r) == row_id:
                if title: r["title"] = title.strip()
                if author: r["author"] = author.strip()
                r["confidence"] = "checked"
                r["notes"] = (r["notes"] + "; " if r["notes"] else "") + "corrected in review"
        with open(BOOKS, "w", newline="", encoding="utf-8") as f:
            w = csv.DictWriter(f, fieldnames=fields); w.writeheader(); w.writerows(rows)
    # an edited spine read invalidates any earlier decision on this row
    write_override(row_id, "undo")


# ---------------------------------------------------------------- html
CSS = """
:root{--bg:#f6f4ef;--card:#fff;--ink:#1d1b18;--mute:#6d675e;--line:#e3ded4;--acc:#7a3e1d;
--ok:#2f6b3a;--warn:#9a6a00;--bad:#9b2c2c;--chip:#efe9dd}
@media (prefers-color-scheme:dark){:root{--bg:#171513;--card:#211e1b;--ink:#ece6dc;--mute:#a39b8f;
--line:#38332d;--acc:#e0a370;--ok:#7fc48b;--warn:#e2b44f;--bad:#ef8b8b;--chip:#2c2824}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
header{position:sticky;top:0;z-index:2;background:var(--bg);border-bottom:1px solid var(--line);
padding:14px 20px;display:flex;gap:16px;align-items:baseline;flex-wrap:wrap}
h1{font:600 19px/1 Georgia,serif;margin:0}.count{color:var(--mute)}
.bar{flex:1;min-width:120px;height:6px;background:var(--line);border-radius:3px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--acc)}
main{max-width:1100px;margin:0 auto;padding:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px;margin:0 0 14px;
display:grid;grid-template-columns:300px 1fr;gap:20px;transition:opacity .25s}
.card.done{opacity:.35}
@media (max-width:820px){.card{grid-template-columns:1fr}}
.read h2{font:600 17px/1.25 Georgia,serif;margin:0 0 4px}.read .by{color:var(--mute);margin-bottom:8px}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin:6px 0}.chip{background:var(--chip);border-radius:99px;
padding:2px 9px;font-size:12px;color:var(--mute)}.chip.low,.chip.none{color:var(--bad)}
.chip.medium,.chip.weak{color:var(--warn)}.chip.skipped{color:var(--mute)}
.note{font-size:13px;color:var(--mute)}a{color:var(--acc)}
.cands{display:grid;grid-template-columns:repeat(auto-fill,minmax(190px,1fr));gap:12px;align-content:start}
.cand{border:1px solid var(--line);border-radius:8px;padding:10px;display:flex;gap:8px;flex-direction:column}
.cand .cover{width:100%;aspect-ratio:2/3;max-height:260px;border-radius:4px;background:var(--chip);
object-fit:contain;cursor:zoom-in;display:block}
.cand .ph{width:100%;height:90px;border-radius:4px;background:var(--chip);display:flex;
align-items:center;justify-content:center;color:var(--mute);font-size:12px}
.cand b{font-size:14px;line-height:1.25;display:block}
.cand small{color:var(--mute);font-size:12px;display:block}.sc{font-size:11px;color:var(--mute)}
.cand .row{display:flex;gap:6px}.cand .row button{flex:1}
.cands .more{grid-column:1/-1;font-size:13px;color:var(--mute);margin:0}
.shelf{margin:10px 0 4px}.shelf img{width:100%;max-height:230px;object-fit:contain;border-radius:6px;
background:var(--chip);cursor:zoom-in;display:block}.shelf .cap{font-size:12px;color:var(--mute);margin-top:4px}
form.more,form.details,form.edit{display:none;flex-direction:column;gap:6px;margin-top:8px}
form.more.open,form.details.open,form.edit.open{display:flex}
form.more input,form.details input,form.edit input{font:inherit;font-size:13px;padding:5px 8px;
border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--ink)}
.own .meta{display:block;font-size:11px;margin-top:2px}.own .pub{font-size:11px;padding:1px 6px}
.own .pub.on{border-color:var(--ok);color:var(--ok)}.own .pub.off{color:var(--mute)}
.bm{display:inline-block;font-size:12px;padding:3px 9px;border:1px dashed var(--acc);border-radius:6px;
text-decoration:none;color:var(--acc);cursor:grab}.bmhelp{font-size:12px;color:var(--mute)}
.dl figcaption.src{color:var(--acc)}
.own{display:flex;gap:10px;margin:10px 0 2px;flex-wrap:wrap}.own figure{margin:0;font-size:12px;color:var(--mute)}
.own img{height:120px;max-width:140px;object-fit:contain;border-radius:4px;background:var(--chip);
cursor:zoom-in;display:block;margin-bottom:3px}.own .x{font-size:11px;padding:1px 6px;margin-left:4px}
.dl{display:none;border:1px dashed var(--acc);border-radius:8px;padding:10px;margin-top:10px}
.dl.open{display:block}.dl p{margin:0 0 8px;font-size:13px}.dl .items{display:flex;gap:10px;flex-wrap:wrap}
.dl figure{margin:0;width:120px;font-size:11px;color:var(--mute)}
.dl figure img,.dl figure .ph{width:120px;height:150px;object-fit:contain;background:var(--chip);border-radius:4px;
display:flex;align-items:center;justify-content:center;cursor:zoom-in}
.dl figure button{width:100%;margin-top:4px}.dl figure button.k-skip{opacity:.6}
.dl figcaption{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.dl figcaption.auto{color:var(--ok)}.dl .row{margin-top:10px;display:flex;gap:6px}
.crop{position:fixed;inset:0;z-index:11;background:rgba(0,0,0,.86);display:none;flex-direction:column;
align-items:center;justify-content:center;gap:10px;padding:16px}.crop.open{display:flex}
.crop .stage{position:relative;touch-action:none;cursor:crosshair;line-height:0}
.crop canvas{max-width:92vw;max-height:76vh;display:block;background:#222}
.crop .sel{position:absolute;border:2px solid #ffcf6e;box-shadow:0 0 0 9999px rgba(0,0,0,.55);display:none;pointer-events:none}
.crop .cbar{display:flex;gap:8px;align-items:center;color:#eee;font-size:13px;flex-wrap:wrap;justify-content:center}
.crop .cbar b{font-weight:600}
.ver{font-size:11px;color:var(--mute);opacity:.8;letter-spacing:.01em;white-space:nowrap}
.newver{display:none;width:100%;background:var(--acc);color:var(--card);border-radius:8px;padding:8px 12px;
font-size:14px;align-items:center;gap:12px}.newver.open{display:flex}.newver span{margin-right:auto}
.newver button{background:var(--card);color:var(--acc);border-color:var(--card);font-weight:600}
.shelf .shot{position:relative;line-height:0}.shelf .shot img{width:100%}
.box{position:absolute;border:2px solid #ffcf6e;box-shadow:0 0 0 1px rgba(0,0,0,.65),0 0 0 9999px rgba(0,0,0,.28);
border-radius:2px;cursor:zoom-in}.shelf .shot{overflow:hidden;border-radius:6px}
.lbwrap{position:relative;display:inline-block;line-height:0}
.lbbox{position:absolute;border:3px solid #ffcf6e;box-shadow:0 0 0 2px rgba(0,0,0,.6);display:none;pointer-events:none}
.sv{position:fixed;inset:0;z-index:12;background:rgba(0,0,0,.88);display:none;flex-direction:column;align-items:center;
justify-content:center;gap:10px}.sv.open{display:flex}.sv .svstage{position:relative}
.sv .svport{position:absolute;left:50%;top:50%;overflow:hidden;background:#111}
.sv .svport img{position:absolute;max-width:none;max-height:none}
.sv .svbox{position:absolute;border:2px solid #ffcf6e;pointer-events:none}
.sv .cbar{display:flex;gap:8px;align-items:center;color:#eee;font-size:13px}
.lb{position:fixed;inset:0;z-index:10;background:rgba(0,0,0,.82);display:none;align-items:center;
justify-content:center;overflow:auto;cursor:zoom-out}.lb.open{display:flex}
.lb img{max-width:96vw;max-height:94vh;object-fit:contain;cursor:zoom-in;background:#222}
.lb.zoom{align-items:flex-start;justify-content:flex-start}.lb.zoom img{max-width:none;max-height:none;cursor:zoom-out}
.lb .lbcap{position:fixed;left:0;right:0;bottom:0;padding:8px 14px;color:#eee;font-size:13px;
background:rgba(0,0,0,.55);pointer-events:none}
button{font:inherit;font-size:13px;border:1px solid var(--line);background:var(--chip);color:var(--ink);
border-radius:6px;padding:5px 10px;cursor:pointer}button:hover{border-color:var(--acc)}
button.primary{background:var(--acc);color:var(--card);border-color:var(--acc)}
.acts{display:flex;gap:6px;flex-wrap:wrap;margin-top:10px}
form.fix{display:none;gap:6px;margin-top:8px;flex-wrap:wrap}form.fix.open{display:flex}
form.fix input{font:inherit;font-size:13px;padding:5px 8px;border:1px solid var(--line);border-radius:6px;
background:var(--bg);color:var(--ink);flex:1;min-width:140px}
.empty{text-align:center;color:var(--mute);padding:60px 0}.decided{font-size:13px;color:var(--ok);margin-top:6px}
.chip.check{color:var(--acc)}h3.sect{font:600 15px/1.3 Georgia,serif;margin:26px 0 4px}
p.sect{margin:0 0 14px;color:var(--mute);font-size:13px}
.tools{width:100%;display:flex;gap:6px;flex-wrap:wrap;align-items:center;font-size:13px}
.tools .stat{color:var(--mute);margin-right:auto}.tools .stat b{color:var(--ink);font-weight:600}
.tools button:disabled{opacity:.45;cursor:default}
#log{position:fixed;left:0;right:0;bottom:0;z-index:3;background:var(--card);border-top:1px solid var(--line);
max-height:42vh;display:none;flex-direction:column;box-shadow:0 -6px 18px rgba(0,0,0,.08)}
#log.open{display:flex}#log .lh{display:flex;gap:10px;align-items:center;padding:8px 14px;
border-bottom:1px solid var(--line);font-size:13px}#log .lh b{margin-right:auto}
#log pre{margin:0;padding:10px 14px;overflow:auto;font:12px/1.45 ui-monospace,Menlo,monospace;white-space:pre-wrap}
#log .ok{color:var(--ok)}#log .bad{color:var(--bad)}#log a{word-break:break-all}
body.logopen main{padding-bottom:44vh}
"""

JS = """
const TOKEN = document.body.dataset.token;
function api(path, data){
  return fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-Review-Token':TOKEN},
    body:JSON.stringify(data||{})});
}
async function post(path, data, card){
  const r = await api(path, data);
  if(!r.ok){alert('save failed: '+await r.text());return}
  card.classList.add('done');
  card.querySelector('.decided').textContent = '✓ ' + (data.label||data.decision) + ' — saved';
  const n=document.querySelectorAll('.card:not(.done)').length, t=document.querySelectorAll('.card').length;
  document.getElementById('left').textContent=n; document.querySelector('.bar i').style.width=(100*(t-n)/t)+'%';
}
function decide(btn,decision,pick,label){const c=btn.closest('.card');
  post('/decide',{row_id:c.dataset.id,decision,pick_json:pick?JSON.stringify(pick):'',label:label||btn.textContent.trim()},c)}
function toggleFix(btn){btn.closest('.card').querySelector('form.fix').classList.toggle('open')}
function fix(ev,form){ev.preventDefault();const c=form.closest('.card');
  post('/edit',{row_id:c.dataset.id,title:form.title.value,author:form.author.value,label:'corrected'},c)}

/* ---- candidates: drawn here for both the first lookup and Search harder ---- */
function big(url){return (url||'').replace('-M.jpg','-L.jpg').replace('zoom=1','zoom=0')}
function el(tag, attrs, text){const e=document.createElement(tag);
  for(const k in (attrs||{})) e.setAttribute(k, attrs[k]); if(text!=null) e.textContent=text; return e}
function tile(c, first){
  const t=el('div',{class:'cand'});
  if(c.cover_url){const im=el('img',{class:'cover',loading:'lazy',src:c.cover_url,alt:''});
    im.onclick=()=>lightbox(big(c.cover_url), c.title+' — '+c.author);
    im.onerror=()=>im.replaceWith(el('div',{class:'ph'},'no cover'));
    t.append(im)} else t.append(el('div',{class:'ph'},'no cover'));
  t.append(el('b',null,c.title), el('small',null,c.author),
    el('small',null,[c.publisher,c.year].filter(Boolean).join(' · ')),
    el('small',null,[c.isbn?'ISBN '+c.isbn:'',c.source].filter(Boolean).join(' · ')),
    el('span',{class:'sc'},'score '+Number(c.score||0).toFixed(2)));
  const row=el('div',{class:'row'});
  const use=el('button',first?{class:'primary'}:{},'Use this');
  use.onclick=()=>decide(use,'pick',c);
  const ed=el('button',{title:'Fix the title, author, year or ISBN, then use it'},'Edit & use…');
  ed.onclick=()=>f.classList.toggle('open');
  row.append(use, ed); t.append(row);
  const f=el('form',{class:'edit'});
  for(const [k,label] of [['title','title'],['author','author'],['year','year'],['isbn','ISBN']]){
    const i=el('input',{name:k,placeholder:label}); i.value=c[k]||''; f.append(i)}
  const sv=el('button',{class:'primary'},'Save'); f.append(sv);
  f.onsubmit=ev=>{ev.preventDefault();
    const e=Object.assign({},c,{title:f.title.value,author:f.author.value,year:f.year.value,isbn:f.isbn.value,edited:true});
    decide(sv,'pick',e,'picked (edited)')};
  t.append(f);
  return t;
}
function drawCands(box, list, note){
  box.replaceChildren();
  if(note) box.append(el('p',{class:'more'},note));
  if(!list.length){box.append(el('p',{class:'note'},'No candidates found.'));return}
  list.forEach((c,i)=>box.append(tile(c,i===0)));
}
document.querySelectorAll('.cands').forEach(b=>drawCands(b, JSON.parse(b.dataset.cands||'[]')));

function toggle(btn, cls){btn.closest('.card').querySelector('form.'+cls).classList.toggle('open')}
async function findMore(card, q, isbn, how){
  /* Ask the server for more candidates and merge them into the card's row, best first. */
  const box=card.querySelector('.cands');
  const old=JSON.parse(box.dataset.cands||'[]');
  drawCands(box, old, 'Looking further…');
  let found=[];
  try{
    const r=await api('/search',{row_id:card.dataset.id,q:q||'',isbn:isbn||''});
    if(r.ok) found=await r.json();
  } catch(e) {}
  const key=c=>c.work_id||c.gb_id||(c.title+'|'+c.author);
  const known=new Set(old.map(key));
  const fresh=found.filter(c=>!known.has(key(c)));
  const seen=new Set(found.map(key));
  const all=found.concat(old.filter(c=>!seen.has(key(c))));
  box.dataset.cands=JSON.stringify(all);
  card.dataset.looked='1';
  drawCands(box, all, fresh.length
    ? fresh.length+' more found '+how+' — best first. Click Use this on the right one.'
    : 'Looked further '+how+' — nothing new. If none of these is right, choose Not listed — keep as read.');
}
async function searchMore(btn, own){
  const card=btn.closest('.card'), f=card.querySelector('form.more');
  if(own) f.classList.add('open');
  const q=own?f.q.value:'', isbn=own?f.isbn.value:'';
  const label=btn.textContent; btn.disabled=true; btn.textContent='Searching…';
  try{ await findMore(card, q, isbn, isbn?'by ISBN':q?'for your search':'with wider searches') }
  finally {btn.disabled=false; btn.textContent=label}
}

/* Cards that need help look further on their own as you scroll to them, one at a time. */
const autoQueue=[]; let autoBusy=false;
async function autoNext(){
  if(autoBusy) return;
  const card=autoQueue.shift(); if(!card) return;
  autoBusy=true;
  try{ if(!card.classList.contains('done') && !card.dataset.looked) await findMore(card,'','','automatically') }
  finally{ autoBusy=false; autoNext() }
}
if('IntersectionObserver' in window){
  const io=new IntersectionObserver(es=>es.forEach(e=>{
    if(e.isIntersecting){io.unobserve(e.target); autoQueue.push(e.target); autoNext()}}),{rootMargin:'400px 0px'});
  document.querySelectorAll('section.card[data-auto]').forEach(c=>io.observe(c));
}
function details(ev, f){ev.preventDefault();
  const d={title:f.title.value,author:f.author.value,year:f.year.value,publisher:f.publisher.value,isbn:f.isbn.value};
  decide(f.querySelector('button'),'no-match',d,'not listed (details saved)')}

/* ---- your own images, from ~/Downloads ---- */
function markLink(a){a.closest('.card').dataset.linkAt=String(Date.now()/1000 - 5)}
const KIND_NEXT={cover:'spine',spine:'skip',skip:'cover'};
const KIND_LABEL={cover:'Cover',spine:'Spine',skip:'Skip'};
function setKind(btn, k){btn.dataset.kind=k; btn.textContent=KIND_LABEL[k]; btn.className='k-'+k}
function guessKind(btn, w, h){ if(btn.dataset.kind!=='skip') setKind(btn, h > 2.6*w ? 'spine' : 'cover') }

/* Auto-crop: trim plain margins; for a spine picture showing several books, keep one.
   Returns a rectangle in the image's own pixels, or null if nothing to trim. */
function suggestRect(im, kind){
  const W=im.naturalWidth, H=im.naturalHeight; if(!W||!H) return null;
  const s=Math.min(1, 360/Math.max(W,H)), w=Math.max(2,Math.round(W*s)), h=Math.max(2,Math.round(H*s));
  const cv=document.createElement('canvas'); cv.width=w; cv.height=h;
  const g=cv.getContext('2d'); g.drawImage(im,0,0,w,h);
  let d; try{ d=g.getImageData(0,0,w,h).data }catch(e){ return null }
  const at=(x,y)=>(y*w+x)*4;
  let R=0,G=0,B=0,n=0;
  const add=(x,y)=>{const i=at(x,y); R+=d[i]; G+=d[i+1]; B+=d[i+2]; n++};
  for(let x=0;x<w;x++){add(x,0); add(x,h-1)} for(let y=0;y<h;y++){add(0,y); add(w-1,y)}
  R/=n; G/=n; B/=n;
  const far=(x,y)=>{const i=at(x,y); return Math.abs(d[i]-R)+Math.abs(d[i+1]-G)+Math.abs(d[i+2]-B)>60};
  const colFrac=(x,ya,yb)=>{let c=0; for(let y=ya;y<=yb;y++) if(far(x,y)) c++; return c/(yb-ya+1)};
  const rowFrac=(y,xa,xb)=>{let c=0; for(let x=xa;x<=xb;x++) if(far(x,y)) c++; return c/(xb-xa+1)};
  let x0=0,x1=w-1,y0=0,y1=h-1;
  while(x0<x1 && colFrac(x0,0,h-1)<0.03) x0++;
  while(x1>x0 && colFrac(x1,0,h-1)<0.03) x1--;
  while(y0<y1 && rowFrac(y0,x0,x1)<0.03) y0++;
  while(y1>y0 && rowFrac(y1,x0,x1)<0.03) y1--;
  if(kind==='spine' && (x1-x0) > 0.16*(y1-y0)){   /* wider than one spine usually is */
    /* several spines side by side: split at strong vertical edges and at background gaps */
    const cols=[]; for(let x=x0;x<=x1;x++) cols.push(colFrac(x,y0,y1));
    /* a dividing line between two books runs most of the height; a design element does not */
    const edge=[]; for(let x=x0+1;x<=x1;x++){let c=0,n=0; for(let y=y0;y<=y1;y+=2){const a=at(x-1,y), b=at(x,y);
      if(Math.abs(d[a]-d[b])+Math.abs(d[a+1]-d[b+1])+Math.abs(d[a+2]-d[b+2])>60) c++; n++} edge.push(c/Math.max(1,n))}
    const minw=(x1-x0)*0.06;
    const segs=[]; let a=x0;
    for(let x=x0+1;x<=x1+1;x++){
      const cut = x>x1 || cols[x-x0]<0.2 || edge[x-x0-1]>0.7;
      if(cut){ if(x-a>=minw){let fill=0; for(let i=a;i<x;i++) fill+=cols[i-x0]; if(fill/(x-a)>0.5) segs.push([a,x-1])} a=x }
    }
    if(segs.length>1){
      const cx=(x0+x1)/2; let best=segs.find(([p,q])=>p<=cx&&cx<=q);
      if(!best) best=segs.reduce((m,v)=>(v[1]-v[0]>m[1]-m[0]?v:m));
      [x0,x1]=best;
    }
  }
  const pad=1; x0=Math.max(0,x0-pad); y0=Math.max(0,y0-pad); x1=Math.min(w-1,x1+pad); y1=Math.min(h-1,y1+pad);
  const r={x:x0/s, y:y0/s, w:(x1-x0+1)/s, h:(y1-y0+1)/s};
  if(r.w*r.h > 0.92*W*H) return null;
  return r;
}
function cropURL(im, r){
  const scale=Math.min(1, 2400/Math.max(r.w,r.h));
  const out=document.createElement('canvas'); out.width=Math.round(r.w*scale); out.height=Math.round(r.h*scale);
  out.getContext('2d').drawImage(im, r.x, r.y, r.w, r.h, 0, 0, out.width, out.height);
  return out.toDataURL('image/jpeg', 0.92);
}

async function showDownloads(card, since, quiet){
  const box=card.querySelector('.dl');
  const r=await api('/downloads',{since:since||0});
  if(!r.ok){ if(!quiet) alert(await r.text()); return }
  const files=await r.json();
  if(!files.length){
    if(quiet) return;
    box.replaceChildren(el('p',null,'No images in Downloads from the last few hours. Save one there (from Google Images, say) and press Add downloaded images again.'));
    box.classList.add('open'); return}
  const intro=el('p',null,files.length+' image'+(files.length>1?'s':'')+' in Downloads'+
    (since?' since you opened Google Images':'')+'. Each is cropped automatically to just this book and labelled Cover or Spine — check them and press Save these. Re-crop… or click a label (Cover → Spine → Skip) only if a suggestion is wrong.');
  const items=el('div',{class:'items'});
  for(const f of files){
    const fig=el('figure'); fig.dataset.name=f.name;
    const kind=el('button',{type:'button',title:'Click to change: Cover → Spine → Skip'}); setKind(kind,'cover');
    kind.onclick=()=>setKind(kind, KIND_NEXT[kind.dataset.kind]);
    if(f.showable){
      const src='/downloads/'+encodeURIComponent(f.name);
      const im=el('img',{src,alt:''});
      const crop=el('button',{type:'button'},'Crop…');
      const note=el('figcaption',{class:'auto'},'');
      let sug=null;
      im.onload=()=>{
        if(fig.dataset.loaded) return; fig.dataset.loaded='1';
        guessKind(kind, im.naturalWidth, im.naturalHeight);
        sug=suggestRect(im, kind.dataset.kind);
        if(sug){
          const url=cropURL(im, sug); fig.dataset.crop=url;
          im.src=url;
          guessKind(kind, sug.w, sug.h); note.textContent='auto-cropped ✓'; crop.textContent='Re-crop…';
        }
      };
      const doCrop=()=>openCropper(src, f.name, (url,w,h)=>{
        fig.dataset.crop=url; im.src=url; guessKind(kind,w,h); crop.textContent='Re-crop…'; note.textContent='cropped ✓'}, sug);
      crop.onclick=doCrop; im.onclick=doCrop;
      fig.append(im, note, el('figcaption',{title:f.name},f.name));
      if(f.source) fig.append(el('figcaption',{class:'src',title:'Where this image came from'},'from '+f.source));
      fig.append(crop, kind);
    } else {
      fig.append(el('div',{class:'ph'},'HEIC — crop after saving'), el('figcaption',{title:f.name},f.name), kind);
    }
    items.append(fig);
  }
  const save=el('button',{class:'primary',type:'button'},'Save these');
  save.onclick=async()=>{
    save.disabled=true;
    for(const fig of items.querySelectorAll('figure')){
      const k=fig.querySelector('button[class^="k-"]').dataset.kind; if(k==='skip') continue;
      const r=await api('/attach',{row_id:card.dataset.id,name:fig.dataset.name,kind:k,data:fig.dataset.crop||''});
      if(!r.ok){alert(await r.text()); save.disabled=false; return}
      showOwn(card, await r.json());
    }
    box.classList.remove('open'); delete card.dataset.linkAt;
  };
  const hide=el('button',{type:'button'},'Not now'); hide.onclick=()=>box.classList.remove('open');
  const row=el('div',{class:'row'}); row.append(save, hide);
  box.replaceChildren(intro, items, row); box.classList.add('open');
}
function addDownloads(btn){showDownloads(btn.closest('.card'), 0, false)}

function showOwn(card, img){   /* img: {kind, url, orig, source, source_url, published} */
  const own=card.querySelector('.own');
  own.querySelector('[data-kind="'+img.kind+'"]')?.remove();
  const fig=el('figure',{'data-kind':img.kind});
  const im=el('img',{src:img.url+'?t='+Date.now(),alt:''}); im.onclick=()=>lightbox(im.src,'Your '+img.kind);
  const cap=el('figcaption',null,'Your '+img.kind);
  const rc=el('button',{class:'x',type:'button',title:'Crop again from the original download'},'re-crop');
  rc.onclick=()=>openCropper(img.orig||img.url, 'Your '+img.kind, async url=>{
    const r=await api('/recrop',{row_id:card.dataset.id,kind:img.kind,data:url});
    if(r.ok) showOwn(card, Object.assign({}, img, await r.json())); else alert(await r.text())});
  const x=el('button',{class:'x',type:'button',title:'Remove this image'},'remove');
  x.onclick=async()=>{const r=await api('/detach',{row_id:card.dataset.id,kind:img.kind}); if(r.ok) fig.remove()};
  cap.append(rc, x); fig.append(im, cap);
  if(img.source){
    const a=el('a',{class:'meta',href:img.source_url,target:'_blank',rel:'noopener',title:img.source_url},'from '+img.source);
    fig.append(a)}
  const pub=el('button',{type:'button',title:'Show this image on the public site (applied on Save & push / Finish)'});
  const paint=on=>{pub.className='pub '+(on?'on':'off'); pub.textContent=on?'✓ on public site':'not on public site'; pub.dataset.on=on?'1':''};
  paint(img.published!==false);
  pub.onclick=async()=>{const on=!pub.dataset.on;
    const r=await api('/publish',{row_id:card.dataset.id,kind:img.kind,on}); if(r.ok) paint(on); else alert(await r.text())};
  fig.append(pub); own.append(fig);
}
document.querySelectorAll('.own[data-own]').forEach(o=>{
  const card=o.closest('.card'); JSON.parse(o.dataset.own).forEach(img=>showOwn(card,img))});
window.addEventListener('focus',()=>{
  document.querySelectorAll('section.card[data-link-at]').forEach(c=>{
    if(!c.querySelector('.dl').classList.contains('open')) showDownloads(c, Number(c.dataset.linkAt), true)});
});

/* ---- cropper: drag a box, rotate in quarter turns, keep just that part ---- */
const CR={};
function openCropper(src, title, done, suggest){
  const box=document.getElementById('crop');
  CR.done=done; CR.rot=0; CR.rect=null;
  box.querySelector('.ctitle').textContent=title;
  CR.base=new Image();
  CR.base.onload=()=>{drawRotated(); box.classList.add('open');
    if(suggest) requestAnimationFrame(()=>{
      const cv=document.querySelector('#crop canvas'), k=cv.width/cv.getBoundingClientRect().width;
      CR.rect={x:suggest.x/k, y:suggest.y/k, w:suggest.w/k, h:suggest.h/k}; showSel()})};
  CR.base.onerror=()=>alert('Could not load that image to crop.');
  CR.base.src=src;
}
function drawRotated(){
  const cv=document.querySelector('#crop canvas'), b=CR.base, q=CR.rot%2===1;
  cv.width=q?b.naturalHeight:b.naturalWidth; cv.height=q?b.naturalWidth:b.naturalHeight;
  const g=cv.getContext('2d'); g.save(); g.translate(cv.width/2, cv.height/2); g.rotate(CR.rot*Math.PI/2);
  g.drawImage(b, -b.naturalWidth/2, -b.naturalHeight/2); g.restore();
  CR.rect=null; showSel();
}
function rotateCrop(){CR.rot=(CR.rot+1)%4; drawRotated()}
function showSel(){
  const s=document.querySelector('#crop .sel');
  if(!CR.rect){s.style.display='none'; document.getElementById('cropsize').textContent='drag a box around just this book'; return}
  const r=CR.rect; Object.assign(s.style,{display:'block',left:r.x+'px',top:r.y+'px',width:r.w+'px',height:r.h+'px'});
  const cv=document.querySelector('#crop canvas'), k=cv.width/cv.getBoundingClientRect().width;
  document.getElementById('cropsize').textContent=Math.round(r.w*k)+' × '+Math.round(r.h*k)+' px';
}
(function(){
  const stage=document.querySelector('#crop .stage'); let start=null;
  const pt=e=>{const b=stage.querySelector('canvas').getBoundingClientRect();
    return {x:Math.max(0,Math.min(b.width,e.clientX-b.left)), y:Math.max(0,Math.min(b.height,e.clientY-b.top))}};
  stage.addEventListener('pointerdown',e=>{start=pt(e); stage.setPointerCapture(e.pointerId); CR.rect=null; showSel()});
  stage.addEventListener('pointermove',e=>{ if(!start) return; const p=pt(e);
    CR.rect={x:Math.min(start.x,p.x), y:Math.min(start.y,p.y), w:Math.abs(p.x-start.x), h:Math.abs(p.y-start.y)}; showSel()});
  stage.addEventListener('pointerup',()=>{start=null; if(CR.rect && (CR.rect.w<6||CR.rect.h<6)){CR.rect=null; showSel()}});
})();
function finishCrop(whole){
  const cv=document.querySelector('#crop canvas'), k=cv.width/cv.getBoundingClientRect().width;
  const r=(!whole && CR.rect) ? CR.rect : {x:0,y:0,w:cv.width/k,h:cv.height/k};
  let sw=Math.round(r.w*k), sh=Math.round(r.h*k);
  const scale=Math.min(1, 2400/Math.max(sw,sh));
  const out=document.createElement('canvas'); out.width=Math.round(sw*scale); out.height=Math.round(sh*scale);
  out.getContext('2d').drawImage(cv, Math.round(r.x*k), Math.round(r.y*k), sw, sh, 0, 0, out.width, out.height);
  const url=out.toDataURL('image/jpeg', 0.92);
  closeCrop(); CR.done(url, out.width, out.height);
}
function closeCrop(){document.getElementById('crop').classList.remove('open')}

/* ---- new versions: a banner, one click to update and restart ---- */
async function checkVersion(fresh){
  try{
    const v=await (await fetch('/version'+(fresh?'?fresh=1':''))).json();
    const nb=document.getElementById('newver');
    if(v.behind>0){
      nb.replaceChildren(el('span',null,'A new version of the review page is available ('+v.behind+' change'+(v.behind>1?'s':'')+' on GitHub).'));
      const b=el('button',{type:'button'},'Update & restart'); b.onclick=()=>act('update'); nb.append(b); nb.classList.add('open');
    } else if(v.restart_needed){
      nb.replaceChildren(el('span',null,'Newer code is on this Mac than the page is running.'));
      const b=el('button',{type:'button'},'Restart'); b.onclick=()=>restartPage(false); nb.append(b); nb.classList.add('open');
    } else nb.classList.remove('open');
    return v;
  }catch(e){return null}
}
async function restartPage(){
  const before=(await checkVersion(false)||{}).run;
  const r=await api('/restart',{}); if(!r.ok){alert(await r.text());return}
  waitForNewRun(before);
}
async function waitForNewRun(before){
  const nb=document.getElementById('newver');
  nb.replaceChildren(el('span',null,'Restarting the review page…')); nb.classList.add('open');
  for(let i=0;i<60;i++){
    await new Promise(r=>setTimeout(r,700));
    try{const v=await (await fetch('/version')).json(); if(v.run && v.run!==before){location.reload();return}}catch(e){}
  }
  nb.replaceChildren(el('span',null,'The review page did not come back. Check its Terminal window.'));
}
let RUN_AT_LOAD=null;
checkVersion(false).then(v=>{RUN_AT_LOAD=v&&v.run});
setInterval(()=>checkVersion(false), 60000);
window.addEventListener('focus',()=>checkVersion(true));

/* ---- lightbox ---- */
function lightbox(src, cap, box){
  const lb=document.getElementById('lb'); lb.classList.remove('zoom');
  lb.querySelector('img').src=src; lb.querySelector('.lbcap').textContent=cap||'';
  const bx=lb.querySelector('.lbbox');
  if(box){Object.assign(bx.style,{display:'block',left:box[0]*100+'%',top:box[1]*100+'%',
    width:(box[2]-box[0])*100+'%',height:(box[3]-box[1])*100+'%'})} else bx.style.display='none';
  lb.classList.add('open')}
document.addEventListener('keydown',e=>{if(e.key==='Escape'){
  document.getElementById('lb').classList.remove('open'); closeSpine()}});

/* ---- just this spine: the outlined part of the shelf photo, enlarged ---- */
const SV={turn:false};
function spineView(src, box, cap){
  const sv=document.getElementById('sv'), im=sv.querySelector('.svport img');
  sv.querySelector('.svcap').textContent=cap||''; SV.box=box; SV.turn=false;
  if(im.getAttribute('src')===src && im.complete && im.naturalWidth){layoutSpine()}
  else {im.onload=layoutSpine; im.src=src}
  sv.classList.add('open');
}
function layoutSpine(){
  const sv=document.getElementById('sv'), st=sv.querySelector('.svstage'), port=sv.querySelector('.svport'),
        im=port.querySelector('img'), bx=port.querySelector('.svbox'), b=SV.box;
  const W=im.naturalWidth, H=im.naturalHeight; if(!W) return;
  const bw=b[2]-b[0], bh=b[3]-b[1];
  const x0=Math.max(0,b[0]-bw*0.35), x1=Math.min(1,b[2]+bw*0.35), y0=Math.max(0,b[1]-bh*0.03), y1=Math.min(1,b[3]+bh*0.03);
  const rw=(x1-x0)*W, rh=(y1-y0)*H;
  const vw=innerWidth*0.92, vh=innerHeight*0.8;
  const k=SV.turn ? Math.min(vw/rh, vh/rw) : Math.min(vw/rw, vh/rh);
  const pw=rw*k, ph=rh*k;
  st.style.width=(SV.turn?ph:pw)+'px'; st.style.height=(SV.turn?pw:ph)+'px';
  Object.assign(port.style,{width:pw+'px',height:ph+'px',
    transform:'translate(-50%,-50%)'+(SV.turn?' rotate(-90deg)':'')});
  Object.assign(im.style,{width:W*k+'px',height:H*k+'px',left:(-x0*W*k)+'px',top:(-y0*H*k)+'px'});
  Object.assign(bx.style,{left:(b[0]-x0)*W*k+'px',top:(b[1]-y0)*H*k+'px',width:bw*W*k+'px',height:bh*H*k+'px'});
}
function turnSpine(){SV.turn=!SV.turn; layoutSpine()}
function closeSpine(){document.getElementById('sv').classList.remove('open')}
window.addEventListener('resize',()=>{if(document.getElementById('sv').classList.contains('open')) layoutSpine()});

/* ---- Google Images in a side window, not a tab ---- */
function openGoogle(a){
  markLink(a);
  const w=Math.min(960, Math.round(screen.availWidth*0.5)), h=screen.availHeight;
  const win=window.open(a.href,'vbgoogle','popup,width='+w+',height='+h+',left='+(screen.availWidth-w)+',top=0');
  if(win) win.focus();
  return !win;      /* if popups are blocked, fall back to a normal tab */
}
function lbClick(e){const lb=document.getElementById('lb');
  if(e.target.tagName==='IMG'){lb.classList.toggle('zoom');return}
  lb.classList.remove('open')}

/* ---- actions bar ---- */
const CONFIRM = {
  save:'Apply your decisions, then commit the review data and push it to GitHub on a review branch?',
  finish:'Apply decisions, rebuild, run tests, then commit and push the data on a review branch?',
  update:'Get the latest version from GitHub and restart the review page? Your decisions and images are kept.'};
let polling = null;
async function act(name){
  if(CONFIRM[name] && !confirm(CONFIRM[name])) return;
  const r = await api('/run',{action:name});
  if(!r.ok){alert(await r.text());return}
  openLog(); poll();
}
function openLog(){document.getElementById('log').classList.add('open');document.body.classList.add('logopen')}
function closeLog(){document.getElementById('log').classList.remove('open');document.body.classList.remove('logopen')}
function linkify(t){return t.replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]))
  .replace(/(https:\\/\\/github\\.com\\/[^\\s]+)/g,'<a href="$1" target="_blank">$1</a>')}
async function poll(){
  clearTimeout(polling);
  const j = await (await fetch('/job')).json();
  document.querySelectorAll('.tools button').forEach(b=>b.disabled=j.running);
  const st = document.getElementById('jobstate');
  st.textContent = j.running ? (j.label+' — running…') : j.action ? (j.label+(j.ok?' — done':' — failed')) : '';
  st.className = j.running ? '' : (j.ok ? 'ok' : 'bad');
  const pre = document.getElementById('logtext');
  pre.innerHTML = linkify(j.log.join('\\n'));
  pre.scrollTop = pre.scrollHeight;
  if(j.running){polling=setTimeout(poll,800);return}
  if(j.ok && j.action==='build') window.open('/site/','_blank');
  if(j.ok && j.action==='update'){waitForNewRun(RUN_AT_LOAD);return}
  if(j.ok && j.reload) setTimeout(()=>location.reload(), 1200);
}
fetch('/job').then(r=>r.json()).then(j=>{if(j.running){openLog();poll()}});
"""


def esc(s): return html.escape(str(s or ""), quote=True)


def shelf_photo(b, drive):
    """The shelf photo this book was read from: a local copy if there is one,
    otherwise Drive's thumbnail (shown because the browser is signed in to
    Google; the photos themselves stay private in Drive)."""
    photo = b["photo"]
    if (PHOTOS / f"{photo}_small.jpg").exists():
        small, big = f"/photo/{photo}", f"/photo/{photo}?full=1"
    elif photo in drive:
        fid = drive[photo]
        small = f"https://drive.google.com/thumbnail?id={fid}&sz=w900"
        big = f"https://drive.google.com/thumbnail?id={fid}&sz=w4000"
    else:
        return ""
    where = f"{b['stack']} stack, #{b['position']}" if b["stack"] not in ("shelf", "") else f"#{b['position']} on the shelf"
    box = spine_boxes().get(rid(b))
    cap = f"{photo} — this book is {where}" + (" (outlined)" if box else "")
    bj = esc(json.dumps(box)) if box else "null"
    overlay = ""
    if box:
        x0, y0, x1, y1 = (round(100 * v, 3) for v in box)
        overlay = (f'<div class="box" style="left:{x0}%;top:{y0}%;width:{round(x1 - x0, 3)}%;height:{round(y1 - y0, 3)}%" '
                   f'title="Click to see just this spine" '
                   f'onclick="event.stopPropagation();spineView(&#39;{esc(big)}&#39;,{bj},&#39;{esc(cap)}&#39;)"></div>')
    hint = "click the outlined spine to see just it, or the photo to enlarge" if box else "click to enlarge, click again to zoom"
    return (f'<div class="shelf"><div class="shot"><img loading="lazy" src="{esc(small)}" alt="shelf photo {esc(photo)}" '
            f'onclick="lightbox(&#39;{esc(big)}&#39;, &#39;{esc(cap)}&#39;, {bj})" '
            f'onerror="this.closest(&#39;.shelf&#39;).querySelector(&#39;.cap&#39;).textContent=&#39;Shelf photo not available here — {esc(photo)}&#39;;this.parentNode.remove()">'
            f'{overlay}</div><div class="cap">{esc(cap)} · {hint}</div></div>')


def image_search_url(b) -> str:
    """Google image search for the spine read, to open in a new tab.

    For a person to look at — seller photos often show the ISBN, publisher and
    catalogue number. Nothing is fetched automatically and none of those images
    are used as covers (they belong to the sellers)."""
    q = f"{b['title']} {resolve.first_author(b['author'])}".strip()
    return "https://www.google.com/search?udm=2&q=" + quote_plus(q)


def photo_link(photo, drive):
    if (PHOTOS / f"{photo}_small.jpg").exists():
        return f'<a href="/photo/{esc(photo)}" target="_blank">view photo</a>'
    if photo in drive:
        return f'<a href="https://drive.google.com/file/d/{esc(drive[photo])}/view" target="_blank">photo in Drive</a>'
    return ""


def own_images(row_id: str) -> str:
    """Your own cover/spine images for this copy (from images/, never published);
    drawn by the page script so they can be re-cropped or removed."""
    imgs = [{"kind": k, "url": "/" + rel, "orig": "/" + local_images.original(row_id, k),
             **local_images.describe(row_id, k)}
            for k, rel in local_images.images_for(row_id).items()]
    return f'<div class="own" data-own="{esc(json.dumps(imgs))}"></div>'


def card(b, r, ov, drive, check=False):
    rid_ = rid(b)
    status = (r or {}).get("status") or "unresolved"
    cands = json.loads((r or {}).get("candidates") or "[]")
    done = ""
    if ov:
        done = f'✓ already decided: {esc(ov["decision"])} ({esc(ov["decided_at"])})'
    return f"""
<section class="card{' done' if ov else ''}" data-id="{esc(rid_)}"{' data-auto' if auto_find(b, r, ov, check) else ''}>
  <div class="read">
    <h2>{esc(b['title'])}</h2><div class="by">{esc(b['author'])}</div>
    <div class="chips"><span class="chip {esc(b['confidence'])}">spine: {esc(b['confidence'])}</span>
      <span class="chip {esc(status)}">lookup: {esc(status)}</span>
      {f'<span class="chip check">check: matched without the subtitle</span>' if check else ''}</div>
    {f'<div class="note">matched to <b>{esc(r.get("match_title"))}</b> · {esc(r.get("match_author"))} {esc(r.get("year"))}</div>' if check else ''}
    <div class="note">{esc(b['photo'])} · {esc(b['stack'])} #{esc(b['position'])} · {photo_link(b['photo'], drive)}
      · <a href="{esc(image_search_url(b))}" target="_blank" rel="noopener" onclick="return openGoogle(this)"
           title="Opens Google Images in a side window: click a picture, then your Add to bookshelf bookmark">Google Images ↗</a></div>
    {f'<div class="note">{esc(b["notes"])}</div>' if b["notes"] else ''}
    {shelf_photo(b, drive)}
    {own_images(rid_)}
    <div class="dl"></div>
    <div class="acts">
      {(f'<button {"class=primary " if check else ""}onclick="decide(this,&#39;accept&#39;)" '
        f'title="The current best match is the right book">{"Looks right" if check else "Best guess is right"}</button>')
       if cands else ''}
      <button onclick="searchMore(this,false)" title="Wider searches with more results">Search harder</button>
      <button onclick="addDownloads(this)" title="Attach a cover or spine image you saved to Downloads (kept on this Mac only)">Add downloaded images</button>
      <button onclick="toggle(this,'more')">Search by text or ISBN…</button>
      <button onclick="decide(this,'no-match')" title="Real book, just not in Open Library">Not listed — keep as read</button>
      <button onclick="toggle(this,'details')">Not listed — add details…</button>
      <button onclick="decide(this,'not-a-book')">Not a book</button>
      <button onclick="toggleFix(this)">Fix spine read…</button>
      {'<button onclick="decide(this,&#39;undo&#39;)">Undo</button>' if ov else ''}
    </div>
    <form class="fix" onsubmit="fix(event,this)">
      <input name="title" value="{esc(b['title'])}" placeholder="title">
      <input name="author" value="{esc(b['author'])}" placeholder="author">
      <button class="primary">Save</button></form>
    <form class="more" onsubmit="event.preventDefault();searchMore(this.querySelector('button'),true)">
      <input name="q" value="{esc(clean_title(b['title']) + ' ' + resolve.first_author(b['author']))}" placeholder="your own search">
      <input name="isbn" placeholder="ISBN from the back cover (surest)" inputmode="numeric">
      <button class="primary">Search</button></form>
    <form class="details" onsubmit="details(event,this)">
      <input name="title" value="{esc(b['title'])}" placeholder="title">
      <input name="author" value="{esc(b['author'])}" placeholder="author">
      <input name="year" placeholder="year">
      <input name="publisher" placeholder="publisher">
      <input name="isbn" placeholder="ISBN">
      <button class="primary">Save as not listed</button></form>
    <div class="decided">{done}</div>
  </div>
  <div class="cands" data-cands="{esc(json.dumps(cands))}"></div>
</section>"""


FAVICON = ('<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 '
           'viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>📚</text></svg>">')


def version_html() -> str:
    v = build_label()
    if not v["commit"]:
        return f'<span class="ver">virtual-bookshelf · port {PORT}</span>'
    return (f'<span class="ver" title="Build = number of changes in this version; started = when this page was last '
            f'(re)started">virtual-bookshelf · port {PORT} · build {esc(v["build"])} · {esc(v["commit"])} · '
            f'{esc(v["date"])} · started {esc(v["started"])}</span>')


def tools_bar():
    s = pipeline.status()
    lk = s["lookup"]
    counts = " · ".join(f"{k} <b>{v}</b>" for k, v in sorted(lk.items()))
    unpub = len(s["unpublished"])
    state = (f"branch <b>{esc(s['branch'])}</b> · {s['decisions']} decisions · "
             + (f"<b>{unpub} data file{'s' if unpub != 1 else ''} not yet pushed</b>" if unpub else "all pushed"))
    btns = "".join(
        f'<button {"class=primary " if k == "finish" else ""}onclick="act(\'{k}\')" '
        f'title="{esc(pipeline.STEPS[step].__doc__ or "")}">{esc(label)}</button>'
        for k, (label, step, _) in ACTIONS.items())
    return (f'<div class="tools"><span class="stat">{counts}<br>{state}</span>{btns}'
            f'<button onclick="window.open(\'/site/\',\'_blank\')">Preview site</button>'
            f'<button onclick="restartPage(false)" title="Restart the review page (picks up any newer code already on this Mac)">Restart</button></div>'
            f'<div class="tools"><span class="bmhelp">Once: drag this to your bookmarks bar →</span>'
            f'<a class="bm" href="{esc(bookmarklet())}" onclick="event.preventDefault();alert(\'Drag this button to your '
            f'bookmarks bar. Then, on Google Images, click the picture you want and click the bookmark: the image '
            f'arrives on the card you came from, with its source.\')">📚 Add to bookshelf</a>'
            f'<span class="bmhelp">On Google Images: click the picture, then the bookmark.</span>'
            + ('' if any(PHOTOS.glob("*_small.jpg")) else
               f'<span class="bmhelp">· Shelf photos: <a href="{DRIVE_FOLDER}" target="_blank" rel="noopener">open the Drive '
               f'folder</a>, Download all, then press <b>Import shelf photos</b>.</span>')
            + '</div>')


def page():
    books, res, ov, drive = load()
    live = [b for b in books if b["position"] != "0"]
    if SHOW_ALL:
        rows, checks = live, []
    else:
        rows = [b for b in live if needs_review(b, res.get(rid(b)))]
        checks = [b for b in live if quick_check(b, res.get(rid(b)))]
    every = rows + checks
    left = sum(1 for b in every if rid(b) not in ov)
    body = "".join(card(b, res.get(rid(b)), ov.get(rid(b)), drive) for b in rows)
    if checks:
        body += (f'<h3 class="sect">Quick checks · {len(checks)}</h3><p class="sect">Matched, but without the '
                 'subtitle on the spine. Usually the same book — press <b>Looks right</b> — but sometimes '
                 'another one (<i>Serenity: Better Days</i> is not <i>Serenity</i>).</p>')
        body += "".join(card(b, res.get(rid(b)), ov.get(rid(b)), drive, check=True) for b in checks)
    body = body or '<p class="empty">Nothing to review. 🎉  Press <b>Finish</b> to apply, build, test and push.</p>'
    hint = "" if res else ('<p class="note" style="padding:0 20px">No <code>data/resolved.csv</code> yet — '
                           'run <code>python3 scripts/resolve.py</code> first to get Open Library candidates.</p>')
    pct = 100 * (len(every) - left) / len(every) if every else 100
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>📚 Bookshelf list · {PORT}</title>{FAVICON}
<style>{CSS}</style></head><body data-token="{esc(TOKEN)}">
<header><h1>Bookshelf review</h1>{version_html()}<span class="count"><b id="left">{left}</b> of {len(every)} left</span>
<div class="bar"><i style="width:{pct:.0f}%"></i></div>
<a href="/">one at a time</a> · <a href="/list?all={'0' if SHOW_ALL else '1'}">{'queue only' if SHOW_ALL else 'show all books'}</a>
{tools_bar()}<div id="newver" class="newver"></div></header>
{hint}<main>{body}</main>
<div id="lb" class="lb" onclick="lbClick(event)"><span class="lbwrap"><img alt=""><div class="lbbox"></div></span><div class="lbcap"></div></div>
<div id="sv" class="sv" onclick="if(event.target===this)closeSpine()"><div class="cbar"><b class="svcap"></b></div>
<div class="svstage"><div class="svport"><img alt=""><div class="svbox"></div></div></div>
<div class="cbar"><button type="button" onclick="turnSpine()">Turn to read ↺</button>
<button type="button" onclick="closeSpine()">Close</button></div></div>
<div id="crop" class="crop"><div class="cbar"><b class="ctitle"></b> · <span id="cropsize"></span></div>
<div class="stage"><canvas></canvas><div class="sel"></div></div>
<div class="cbar"><button type="button" onclick="rotateCrop()">Rotate ↻</button>
<button type="button" class="primary" onclick="finishCrop(false)">Use crop</button>
<button type="button" onclick="finishCrop(true)">Use whole image</button>
<button type="button" onclick="closeCrop()">Cancel</button></div></div>
<div id="log"><div class="lh"><b>Actions</b><span id="jobstate"></span>
<button onclick="closeLog()">Hide</button></div><pre id="logtext"></pre></div>
<script>{JS}</script></body></html>"""


# ---------------------------------------------------------------- one book at a time
def photo_urls(photo: str, drive: dict):
    """(small, big) URLs for a shelf photo: the local copy, else Drive's thumbnail."""
    if (PHOTOS / f"{photo}_small.jpg").exists():
        return f"/photo/{photo}", f"/photo/{photo}?full=1"
    if photo in drive:
        fid = drive[photo]
        return (f"https://drive.google.com/thumbnail?id={fid}&sz=w1600",
                f"https://drive.google.com/thumbnail?id={fid}&sz=w4000")
    return None


def focus_book(row_id: str, counts: dict | None = None, after: list | None = None) -> dict:
    """Everything the one-book page draws for one book."""
    st = review_queue.state()
    b = review_queue.book(row_id)
    drive = load()[3]
    row = {"photo": b["photo"], "stack": b["stack"], "position": b["position"],
           "title": b["title"], "author": b["author"]}
    box = spine_boxes().get(row_id)
    urls = photo_urls(b["photo"], drive)
    spine = None
    if box and urls:
        where = f"{b['stack']} stack, #{b['position']}" if b["stack"] not in ("shelf", "") else f"#{b['position']}"
        spine = {"small": urls[0], "big": urls[1], "box": box, "cap": f"{b['photo']} — {where}",
                 "local": urls[0].startswith("/")}
    own = [{"kind": k, "url": "/" + rel, **local_images.describe(row_id, k)}
           for k, rel in local_images.images_for(row_id).items()]
    order = [x for x in st["order"] if x != row_id]
    return {"counts": {k: st[k] for k in ("to_review", "in_hand", "ready", "published", "total")},
            "book": b, "spine": spine, "shelf_html": shelf_photo(row, drive),
            "google_url": image_search_url(row), "own": own, "image_q": image_query(row),
            "auto_find": b["status"] in ("weak", "none") and not b["unreadable"],
            "next": order[0] if order else ""}


def image_query(b) -> str:
    """What to search the web's pictures for: the title as read and the first author."""
    t = b["title"]
    if t.lower().startswith("unknown"):
        return ""
    return f"{clean_title(t)} {resolve.first_author(b['author'])} book".strip()


def focus_next() -> dict:
    st = review_queue.state()
    if not st["order"]:
        return {"counts": {k: st[k] for k in ("to_review", "in_hand", "ready", "published", "total")}, "book": None}
    return focus_book(st["order"][0])


WARMED: set = set()


def warm(row_id: str) -> None:
    """Look the next book up in the background so its options are ready (cached)."""
    if row_id in WARMED:
        return
    WARMED.add(row_id)
    def go():
        try:
            b = next(x for x in csv.DictReader(open(BOOKS, encoding="utf-8")) if rid(x) == row_id)
            r = next((x for x in csv.DictReader(open(RESOLVED, encoding="utf-8")) if x["row_id"] == row_id), {})
            if b["title"].lower().startswith("unknown"):
                return
            image_search.search(image_query(b))
            if r.get("status") in ("weak", "none"):
                resolve.search_more(b, gentle=True)
        except Exception:
            pass
    threading.Thread(target=go, daemon=True).start()


# ---------------------------------------------------------------- saving one book
def save_book(data: dict) -> None:
    """The editor's Save: details (from a match or as read, with edits), which
    cover and spine to use. Applied at once; published in the background."""
    row = str(data["row_id"])
    d = data.get("details") or {}
    cover, spine = data.get("cover") or "match", data.get("spine") or "keep"
    if cover not in ("match", "mine", "none") or spine not in ("shelf", "mine", "none", "keep"):
        raise ValueError("bad cover or spine choice")
    pick = {k: str(d.get(k) or "").strip() for k in ("title", "author", "year", "publisher", "isbn")}
    if not pick["title"]:
        raise ValueError("a title is needed")
    pick["sources"] = {k: str(v) for k, v in (d.get("sources") or {}).items() if k in pick}
    m = d.get("match") or {}
    if d.get("base") == "match" and m:
        decision = "pick"
        pick.update(source=m.get("source", ""), work_id=m.get("work_id", ""), gb_id=m.get("gb_id", ""),
                    cover_url=m.get("cover_url", "") if cover == "match" else "")
    else:
        decision = "no-match"
    own = local_images.images_for(row)
    if "cover" in own:
        local_images.set_published(row, "cover", cover == "mine")
    if "spine" in own and spine == "none":
        local_images.set_published(row, "spine", False)
    review_queue.decide(row, decision, json.dumps(pick, ensure_ascii=False))
    AUTO["last_save"] = time.time()


AUTO = {"on": True, "last_save": 0.0, "last_ok": 0.0, "last_error": "", "failed_at": 0.0}


def autopublisher() -> None:
    """Publish in the background: after five saved books, or when you pause."""
    while True:
        time.sleep(10)
        try:
            if not AUTO["on"]:
                continue
            with JOB_LOCK:
                if JOB["running"]:
                    continue
            ready = review_queue.state()["ready"]
            idle = time.time() - AUTO["last_save"]
            if ready and idle > 8 and (ready >= 5 or idle > 90) and time.time() - AUTO["failed_at"] > 600:
                start_job("publish")
        except Exception:
            pass


def pub_state() -> dict:
    st = review_queue.state()
    with JOB_LOCK:
        running = JOB["running"] and JOB["action"] == "publish"
    return {"auto": AUTO["on"], "waiting": st["ready"], "running": running, "last_ok": AUTO["last_ok"],
            "error": AUTO["last_error"] if AUTO["failed_at"] else "",
            "counts": {k: st[k] for k in ("to_review", "in_hand", "ready", "published", "total")}}


# ---------------------------------------------------------------- jobs
def start_job(name: str) -> str:
    """Run one ACTIONS entry in the background. Returns '' or a reason it can't start."""
    if name not in ACTIONS:
        return "unknown action"
    label, step, reload = ACTIONS[name]
    with JOB_LOCK:
        if JOB["running"]:
            return f"'{JOB['label']}' is still running"
        JOB.update(action=name, label=label, running=True, ok=None, log=[], reload=reload,
                   started=time.time())

    def work():
        def log(line):
            with JOB_LOCK:
                JOB["log"].append(line)
        try:
            ok = (pipeline.publish_main(log, lock=review_queue.LOCK) if step == "publish_main"
                  else pipeline.STEPS[step](log))
        except Exception as e:                      # keep the server alive, report it
            log(f"error: {type(e).__name__}: {e}")
            ok = False
        with JOB_LOCK:
            JOB.update(running=False, ok=ok)
        if step == "publish_main":
            if ok:
                AUTO.update(last_ok=time.time(), last_error="", failed_at=0.0)
            else:
                AUTO.update(failed_at=time.time(), last_error=(JOB["log"] or ["failed"])[-1])
        if ok and name == "update":
            log("Updated. Restarting the review page…")
            restart_soon()
    threading.Thread(target=work, daemon=True).start()
    return ""


def bookmarklet() -> str:
    """The "Add to bookshelf" bookmark: on any page, sends the largest web image
    (and the page it is linked from, when that is not Google) to this review
    page, which saves it to Downloads with its source. Opens a small window, so
    it is a plain navigation, not a cross-site request. When used in the Google
    side window the review page opened, it closes that window afterwards."""
    js = ("(()=>{let b=null,a=0;for(const i of document.images){const s=i.currentSrc||i.src;"
          "if(!/^https?:/.test(s))continue;const r=i.getBoundingClientRect();const v=r.width*r.height;"
          "if(v>a&&r.width>60&&r.height>60){a=v;b=i}}"
          "if(!b){alert('No picture found on this page. Click the picture first, then the bookmark.');return}"
          "let p=location.href;const l=b.closest('a[href^=\"http\"]');"
          "if(l&&!/(^|\\.)google\\./.test(l.hostname))p=l.href;"
          f"window.open('http://127.0.0.1:{PORT}/grab?k={local_images.grab_key()}"
          "&img='+encodeURIComponent(b.currentSrc||b.src)+'&page='+encodeURIComponent(p),"
          "'vbgrab','width=480,height=420');"
          "if(window.name==='vbgoogle')setTimeout(()=>window.close(),600)})()")
    return "javascript:" + js


GRAB_PAGE = """<!doctype html><html><head><meta charset="utf-8"><title>Add to bookshelf</title>
<style>body{{font:15px -apple-system,sans-serif;margin:24px;background:#f6f4ef;color:#1d1b18}}
img{{max-width:100%;max-height:240px;display:block;margin:10px 0;border-radius:4px}}b{{color:{color}}}</style></head>
<body><b>{headline}</b><p>{detail}</p>{img}<script>{script}</script></body></html>"""


def grab_page(ok: bool, headline: str, detail: str, name: str = "") -> str:
    return GRAB_PAGE.format(color="#2f6b3a" if ok else "#9b2c2c", headline=esc(headline), detail=esc(detail),
                            img=f'<img src="/downloads/{esc(name)}" alt="">' if name else "",
                            script="setTimeout(()=>window.close(),2200)" if ok else "")


def jpeg_from_data_url(url: str):
    """The bytes of a 'data:image/jpeg;base64,…' URL from the cropper, or None."""
    if not url:
        return None
    head, _, body = url.partition(",")
    if head != "data:image/jpeg;base64":
        raise ValueError("expected a JPEG from the cropper")
    return base64.b64decode(body)


def allowed_host(host: str, port: int) -> bool:
    """Only answer to our own address, which blocks DNS-rebinding tricks."""
    return host in (f"127.0.0.1:{port}", f"localhost:{port}")


# ---------------------------------------------------------------- server
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def send(self, code, body, ctype="text/html; charset=utf-8"):
        b = body if isinstance(body, bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        global SHOW_ALL
        if not allowed_host(self.headers.get("Host", ""), PORT):
            return self.send(403, "forbidden", "text/plain")
        u = urlparse(self.path)
        if u.path == "/version":
            fresh = parse_qs(u.query).get("fresh") == ["1"]
            return self.send(200, json.dumps(check_version(60 if fresh else 300)), "application/json")
        if u.path == "/whoami":
            return self.send(200, json.dumps({"project": localport.PROJECT, "port": PORT, "pid": os.getpid(),
                                              "version": pipeline.git("rev-parse", "--short", "HEAD")}),
                             "application/json")
        if u.path == "/job":
            with JOB_LOCK:
                return self.send(200, json.dumps({k: v for k, v in JOB.items() if k != "started"}),
                                 "application/json")
        if u.path in ("/site", "/site/"):
            f = SITE / "index.html"
            if f.exists():
                return self.send(200, f.read_bytes())
            return self.send(404, "No site built yet — press Rebuild site.", "text/plain")
        if u.path == "/":
            return self.send(200, focus_page.page(CSS, JS, esc(TOKEN), version_html(),
                                                  f'<a class="bm" href="{esc(bookmarklet())}" '
                                                  f'onclick="event.preventDefault()">📚 Add to bookshelf</a>',
                                                  port=PORT, favicon=FAVICON))
        if u.path == "/list":
            q = parse_qs(u.query)
            if "all" in q: SHOW_ALL = q["all"][0] == "1"
            return self.send(200, page())
        if u.path == "/grab":
            q = parse_qs(u.query)
            key = (q.get("k") or [""])[0]
            if not secrets.compare_digest(key, local_images.grab_key()):
                return self.send(403, grab_page(False, "Not sent", "This bookmark is out of date: drag "
                                                "“Add to bookshelf” from the review page to your bookmarks bar again."))
            try:
                name = local_images.grab((q.get("img") or [""])[0], (q.get("page") or [""])[0])
            except Exception as e:
                return self.send(400, grab_page(False, "Not sent", f"Could not fetch that image ({e}). "
                                                "Try opening the picture full size first, or save it to Downloads."))
            return self.send(200, grab_page(True, "Sent to your bookshelf ✓",
                                            "Switch back to the review page: it is waiting on the card you came from, "
                                            "ready to crop and save.", name))
        if u.path.startswith("/downloads/"):
            try:
                f = local_images.safe_download(unquote(u.path[len("/downloads/"):]))
                ctype = local_images.TYPES.get(f.suffix.lower())
                if ctype:
                    return self.send(200, f.read_bytes(), ctype)
            except ValueError:
                pass
            return self.send(404, "not found", "text/plain")
        if u.path.startswith("/images/"):
            try:
                f = local_images.serve_path(unquote(u.path[len("/images/"):]))
                return self.send(200, f.read_bytes(), local_images.TYPES[f.suffix.lower()])
            except (ValueError, KeyError):
                return self.send(404, "not found", "text/plain")
        if u.path.startswith("/photo/"):
            name = Path(u.path).name
            full = PHOTOS / f"{name}.jpg"
            f = full if parse_qs(u.query).get("full") == ["1"] and full.exists() else PHOTOS / f"{name}_small.jpg"
            if f.parent == PHOTOS and f.exists():
                return self.send(200, f.read_bytes(), "image/jpeg")
        self.send(404, "not found", "text/plain")

    def do_POST(self):
        if not allowed_host(self.headers.get("Host", ""), PORT) or \
                not secrets.compare_digest(self.headers.get("X-Review-Token", ""), TOKEN):
            return self.send(403, "forbidden — reload the review page", "text/plain")
        try:
            data = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            if self.path == "/restart":
                with JOB_LOCK:
                    if JOB["running"]:
                        return self.send(409, f"'{JOB['label']}' is still running", "text/plain")
                restart_soon()
                return self.send(200, "restarting", "text/plain")
            if self.path == "/run":
                why = start_job(str(data.get("action", "")))
                return self.send(409 if why else 200, why or "started", "text/plain")
            if self.path == "/downloads":
                files = local_images.recent_downloads(float(data.get("since") or 0))
                return self.send(200, json.dumps(files), "application/json")
            if self.path == "/attach":
                rel = local_images.attach(data["row_id"], data["name"], data["kind"],
                                          jpeg_from_data_url(data.get("data", "")))
                return self.send(200, json.dumps(
                    {"kind": data["kind"], "url": "/" + rel,
                     "orig": "/" + local_images.original(data["row_id"], data["kind"]),
                     **local_images.describe(data["row_id"], data["kind"])}), "application/json")
            if self.path == "/publish":
                if data.get("kind") not in local_images.KINDS:
                    raise ValueError("kind must be cover or spine")
                local_images.set_published(data["row_id"], data["kind"], bool(data.get("on")))
                return self.send(200, "ok", "text/plain")
            if self.path == "/recrop":
                rel = local_images.recrop(data["row_id"], data["kind"], jpeg_from_data_url(data["data"]))
                return self.send(200, json.dumps({"url": "/" + rel}), "application/json")
            if self.path == "/detach":
                local_images.detach(data["row_id"], data["kind"])
                return self.send(200, "ok", "text/plain")
            if self.path == "/search":
                books = {rid(b): b for b in csv.DictReader(open(BOOKS, encoding="utf-8"))}
                row = books[data["row_id"]]
                found = resolve.search_more(row, str(data.get("q", "")), str(data.get("isbn", "")),
                                            gentle=bool(data.get("gentle")))
                return self.send(200, json.dumps(found), "application/json")
            if self.path == "/api/next":
                return self.send(200, json.dumps(focus_next()), "application/json")
            if self.path == "/api/book":
                return self.send(200, json.dumps(focus_book(str(data["row_id"]))), "application/json")
            if self.path == "/api/decide":
                review_queue.decide(str(data["row_id"]), str(data["decision"]), str(data.get("pick_json") or ""))
                return self.send(200, "ok", "text/plain")
            if self.path == "/api/undo":
                review_queue.undo(str(data["row_id"]))
                return self.send(200, "ok", "text/plain")
            if self.path == "/api/skip":
                review_queue.skip(str(data["row_id"]))
                return self.send(200, "ok", "text/plain")
            if self.path == "/api/images":
                return self.send(200, json.dumps(image_search.search(str(data.get("q", "")))), "application/json")
            if self.path == "/api/grab":
                page_url = str(data.get("page") or "")
                try:
                    name = local_images.grab(str(data.get("image", "")), page_url)
                except Exception:
                    if not data.get("thumb"):
                        raise
                    name = local_images.grab(str(data["thumb"]), page_url)    # the site refused: use the preview
                return self.send(200, json.dumps({"name": name, "source": local_images.host(page_url or data.get("image", ""))}),
                                 "application/json")
            if self.path == "/api/paste":
                return self.send(200, json.dumps({"name": local_images.save_pasted(str(data.get("data", "")))}),
                                 "application/json")
            if self.path == "/api/save":
                save_book(data)
                return self.send(200, json.dumps(pub_state()), "application/json")
            if self.path == "/api/attach_data":
                rel = local_images.attach_bytes(str(data["row_id"]), str(data["kind"]),
                                                jpeg_from_data_url(str(data.get("data", ""))),
                                                str(data.get("label") or "your shelf photo"))
                return self.send(200, json.dumps({"url": "/" + rel}), "application/json")
            if self.path == "/api/list":
                return self.send(200, json.dumps(review_queue.listing(str(data.get("bucket", "to_review")),
                                                                      str(data.get("q", "")))), "application/json")
            if self.path == "/api/pubstate":
                return self.send(200, json.dumps(pub_state()), "application/json")
            if self.path == "/api/autopublish":
                AUTO["on"] = bool(data.get("on"))
                return self.send(200, json.dumps(pub_state()), "application/json")
            if self.path == "/api/warm":
                warm(str(data["row_id"]))
                return self.send(200, "ok", "text/plain")
            if self.path == "/decide":
                if data["decision"] not in ("pick", "accept", "no-match", "not-a-book", "undo"):
                    raise ValueError("bad decision")
                write_override(data["row_id"], data["decision"], data.get("pick_json", ""))
            elif self.path == "/edit":
                edit_book(data["row_id"], data.get("title", ""), data.get("author", ""))
            else:
                return self.send(404, "not found", "text/plain")
            self.send(200, "ok", "text/plain")
        except Exception as e:
            self.send(400, str(e), "text/plain")


def main():
    global SHOW_ALL, PORT
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=None, help="ignored unless inside 8760-8769 (the agreed block)")
    ap.add_argument("--all", action="store_true")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--status", action="store_true", help="show which local projects are running, and where")
    a = ap.parse_args()
    if a.status:
        print(localport.status())
        return
    SHOW_ALL = a.all
    global STARTED_HEAD
    STARTED_HEAD = pipeline.git("rev-parse", "HEAD")
    localport.ensure_registry()
    localport.stop_older_copies()
    if a.port and a.port != localport.DEFAULT:
        if localport.BLOCK[0] <= a.port <= localport.BLOCK[1]:
            print(f"Note: --port {a.port} is not needed any more; the page uses {localport.DEFAULT} and stops older copies.")
        else:
            print(f"Note: --port {a.port} is outside this project's ports "
                  f"({localport.BLOCK[0]}–{localport.BLOCK[1]}), so it is ignored.")
    srv, PORT = localport.bind(lambda port: ThreadingHTTPServer(("127.0.0.1", port), H))
    if PORT != localport.DEFAULT:
        print(f"Using port {PORT}. If you use the 📚 bookmark, drag it to the bookmarks bar again from the ⋯ menu.")
    localport.record(PORT, pipeline.git("rev-parse", "--short", "HEAD"))
    threading.Thread(target=autopublisher, daemon=True).start()
    atexit.register(localport.forget)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    url = f"http://127.0.0.1:{PORT}/"
    print(f"virtual-bookshelf running at {url}   (Ctrl-C to stop)")
    if not a.no_browser:
        threading.Timer(0.5, webbrowser.open, [url]).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped.")


if __name__ == "__main__":
    main()
