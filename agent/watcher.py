"""
GA6 night-chart agent v5 (values drawn as images are read exactly; any range dropdown; fixed: submit resilience, raw tooltip logging, retry circuit breaker, exit 42 handoff).
"""
import base64, json, os, re, sys, time, ctypes, traceback, pathlib, datetime
import requests
from urllib.parse import quote, unquote

HERE = pathlib.Path(__file__).resolve().parent
LOGS = HERE / "logs"; LOGS.mkdir(exist_ok=True)

def load_env():
    p = HERE / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
load_env()

EMAIL         = os.environ.get("GA6_EMAIL", "")
QUIZ_SIGN     = os.environ.get("GA6_QUIZ_SIGN", "")
QID           = "q-night-chart-server"
BASE          = "https://exam.sanand.workers.dev"
GA6_URL       = f"{BASE}/tds-2026-09-ga6"
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL         = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
GH_TOKEN      = os.environ.get("GITHUB_TOKEN", "")
GH_REPO       = os.environ.get("GITHUB_REPO", "")
NTFY_TOPIC    = os.environ.get("NTFY_TOPIC", "")
POLL_SEC      = int(os.environ.get("POLL_SEC", "25"))
CLICK_SAVE    = os.environ.get("CLICK_SAVE", "1") == "1"
PROFILE       = str(HERE / "chrome-profile")
CHANNEL       = os.environ.get("BROWSER_CHANNEL", "chrome") or None
HEADLESS      = os.environ.get("HEADLESS", "0") == "1"
AUTH_STATE    = os.environ.get("AUTH_STATE", "")
RUN_MINUTES   = float(os.environ.get("RUN_MINUTES", "300"))
MAX_SOLVE_TRIES = int(os.environ.get("MAX_SOLVE_TRIES", "3"))

def qs():
    sign = unquote(QUIZ_SIGN)
    return f"email={quote(EMAIL, safe='')}&quizSign={quote(sign, safe='')}&questionId={QID}"

STATUS_URL = lambda: f"{BASE}/night-chart-status?{qs()}"
CHART_URL  = lambda: f"{BASE}/questionData?{qs()}"

def redact(msg):
    sign = unquote(QUIZ_SIGN)
    for secret in {EMAIL, quote(EMAIL, safe=''), sign, quote(sign, safe=''), QUIZ_SIGN, ANTHROPIC_KEY, GH_TOKEN}:
        if secret and len(secret) > 5:
            msg = msg.replace(secret, "***")
    return msg

def mask_gha(val):
    if val and os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{val}", flush=True)

def log(*a):
    msg = redact(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] " + " ".join(str(x) for x in a))
    print(msg, flush=True)
    with open(LOGS / "watcher.log", "a", encoding="utf-8") as f:
        f.write(msg + "\n")

def notify(text, prio="default"):
    log("NOTIFY:", text)
    if NTFY_TOPIC:
        try:
            requests.post(f"https://ntfy.sh/{NTFY_TOPIC}", data=text.encode(),
                          headers={"Title": "GA6 agent", "Priority": prio}, timeout=10)
        except Exception as e:
            log("ntfy failed", e)

def keep_awake():
    if os.name == "nt":
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)

def get_status():
    r = requests.get(STATUS_URL(), timeout=20)
    r.raise_for_status()
    return r.json()

HOVER_JS = r"""
() => {
  const out = {libs:{}, svgText:[], attrs:[], scripts:[]};
  try { if (window.Chart && Chart.instances) out.libs.chartjs = Object.values(Chart.instances).map(c => ({labels:c.data.labels, datasets:c.data.datasets.map(d=>({label:d.label,data:d.data}))})); } catch(e){}
  try { if (window.echarts) out.libs.echarts = [...document.querySelectorAll('[_echarts_instance_]')].map(el => echarts.getInstanceByDom(el).getOption().series.map(s=>({name:s.name,data:s.data})) ); } catch(e){}
  try { if (window.Plotly) out.libs.plotly = [...document.querySelectorAll('.js-plotly-plot')].map(el => el.data.map(t=>({name:t.name,x:t.x,y:t.y}))); } catch(e){}
  try { if (window.Highcharts) out.libs.highcharts = Highcharts.charts.filter(Boolean).map(c => c.series.map(s=>({name:s.name,data:s.data.map(p=>[p.category??p.x,p.y])}))); } catch(e){}
  try { if (window.vegaEmbed || window.VEGA_DEBUG) out.libs.vega = 'present'; } catch(e){}
  document.querySelectorAll('svg text, svg title, svg desc').forEach(t => out.svgText.push(t.textContent.trim()));
  document.querySelectorAll('*').forEach(el => {
    for (const a of el.attributes) {
      if (/^(data-|aria-label|title)/.test(a.name) && a.value.length < 300) out.attrs.push(el.tagName + ' ' + a.name + '=' + a.value);
    }
  });
  document.querySelectorAll('script:not([src])').forEach(s => out.scripts.push(s.textContent.slice(0, 20000)));
  return out;
}
"""

VISIBLE_TEXT_JS = r"""() => {
  const out = new Set();
  const all = [];
  const walk = root => { for (const e of root.querySelectorAll('*')) { all.push(e); if (e.shadowRoot) walk(e.shadowRoot); } };
  walk(document);
  const vis = e => { const cs = getComputedStyle(e);
    return cs.display !== 'none' && cs.visibility !== 'hidden' && parseFloat(cs.opacity || '1') > 0.05; };
  // floating HTML boxes (tooltips are almost always absolute/fixed or named tooltip/popover)
  for (const e of all) {
    if (e.closest('svg') || e.tagName === 'SCRIPT' || e.tagName === 'STYLE') continue;
    const cs = getComputedStyle(e);
    const name = ((typeof e.className === 'string' ? e.className : '') + ' ' + (e.id || '') + ' ' + (e.getAttribute('role') || '')).toLowerCase();
    if (!(cs.position === 'absolute' || cs.position === 'fixed' || /tooltip|tip|popover|hover/.test(name))) continue;
    if (!vis(e)) continue;
    e.style.pointerEvents = 'none';   // a tooltip under the cursor must not block the next hover
    const t = (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim();
    if (t && t.length < 300) out.add(t);
  }
  // text drawn inside the chart itself
  for (const e of all.filter(x => ['text','tspan','title'].includes(x.tagName) && x.closest('svg'))) {
    let ok = true; for (let p = e; p && p.tagName; p = p.parentElement) { if (!vis(p)) { ok = false; break; } }
    const t = (e.textContent || '').replace(/\s+/g, ' ').trim();
    if (ok && t) out.add('svg:' + t);
  }
  return [...out];
}"""


CODE_RE = re.compile(r"\bD\d{2}\b")

CANVAS_HOOK = r"""(() => {
  window.__ct = [];
  const protos = [window.CanvasRenderingContext2D, window.OffscreenCanvasRenderingContext2D]
    .filter(Boolean).map(c => c.prototype);
  for (const P of protos) for (const fn of ['fillText', 'strokeText']) {
    const orig = P[fn]; if (!orig) continue;
    P[fn] = function (t, ...a) {
      try { window.__ct.push(String(t)); if (window.__ct.length > 4000) window.__ct.splice(0, 1000); } catch (e) {}
      return orig.call(this, t, ...a);
    };
  }
})();"""


# --- Exact reader for pixel-font digit images (e.g. 5x7 font drawn at 3x). No dependencies.
FONT = {   # learned from the real GA6 scatter-chart images (19 Dec)
 "0": [".###.","#...#","#..##","#.#.#","##..#","#...#",".###."],
 "1": ["..#..",".##..","..#..","..#..","..#..","..#..",".###."],
 "2": [".###.","#...#","....#","...#.","..#..",".#...","#####"],
 "3": ["####.","....#","....#",".###.","....#","....#","####."],
 "5": ["#####","#....","#....","####.","....#","....#","####."],
 "6": [".###.","#....","#....","####.","#...#","#...#",".###."],
 "7": ["#####","....#","...#.","..#..",".#...",".#...",".#..."],
 "8": [".###.","#...#","#...#",".###.","#...#","#...#",".###."],
 "9": [".###.","#...#","#...#",".####","....#","....#",".###."],
}
ALT = {    # "4" was never seen: two likely shapes, plus other common 5x7 styles
 "4": ["#...#","#...#","#...#","#####","....#","....#","....#"],
 "4b": ["...#.","..##.",".#.#.","#..#.","#####","...#.","...#."],
 "0b": [".###.","#...#","#...#","#...#","#...#","#...#",".###."],
 "1b": [".#...","##...",".#...",".#...",".#...",".#...","###.."],
}

def _runs(line):
    out, n = [], 0
    for v in line:
        if v: n += 1
        elif n: out.append(n); n = 0
    if n: out.append(n)
    return out

def read_digits(w, h, gray):
    """gray: flat list of w*h values 0..255 (dark ink on light). Returns (int|None, confident, text)."""
    ink = [[gray[y * w + x] < 128 for x in range(w)] for y in range(h)]
    rows = [y for y in range(h) if any(ink[y])]
    cols = [x for x in range(w) if any(ink[y][x] for y in range(h))]
    if not rows:
        return None, False, ""
    y0, y1, x0, x1 = rows[0], rows[-1], cols[0], cols[-1]
    runs = []
    for y in range(y0, y1 + 1): runs += _runs(ink[y][x0:x1 + 1])
    for x in range(x0, x1 + 1): runs += _runs([ink[y][x] for y in range(y0, y1 + 1)])
    s = max(1, min(runs))                      # pixel scale of the font
    gh = round((y1 - y0 + 1) / s)
    gw = round((x1 - x0 + 1) / s)
    grid = [[ink[min(h - 1, y0 + int((r + .5) * s))][min(w - 1, x0 + int((c + .5) * s))] for c in range(gw)] for r in range(gh)]
    # split glyphs on empty columns
    glyphs, cur = [], []
    for c in range(gw):
        col = [grid[r][c] for r in range(gh)]
        if any(col): cur.append(c)
        elif cur: glyphs.append(cur); cur = []
    if cur: glyphs.append(cur)
    text, conf = "", True
    for g in glyphs:
        best, bd = None, 99
        for font in (FONT, ALT):
            for d, pat in font.items():
                if len(pat) != gh:
                    continue
                # align glyph columns inside a 5-wide cell, try every offset
                for off in range(0, 6 - len(g)):
                    dist = 0
                    for r in range(gh):
                        for c in range(5):
                            gc = c - off
                            v = grid[r][g[gc]] if 0 <= gc < len(g) and g[0] + gc == g[gc] else False
                            dist += v != (pat[r][c] == "#")
                    if dist < bd: best, bd = d[0], dist
        if best is None or bd > 3:            # not a digit we know ($ , . etc.)
            if len(g) <= 2 and gh == 7 and not any(grid[r][g[0]] for r in range(0, 4)):
                continue                       # comma / period: ignore
            conf = False; text += "?"; continue
        if bd: conf = False
        text += best
    digits = "".join(ch for ch in text if ch.isdigit())
    return (int(digits) if digits else None), conf and "?" not in text and bool(digits), text


TIP_IMGS_JS = r"""() => {
  const out = [];
  const sel = '[role=status] img, [aria-live] img, output img, [id*=tip i] img, [class*=tip i] img, [class*=readout i] img';
  for (const im of document.querySelectorAll(sel)) if (im.src) out.push(im.src);
  return out;
}"""

DECODE_JS = r"""async (srcs) => {
  const res = [];
  for (const src of srcs) {
    try {
      const im = new Image(); im.src = src; await im.decode();
      const w = im.naturalWidth, h = im.naturalHeight;
      const c = document.createElement('canvas'); c.width = w; c.height = h;
      const x = c.getContext('2d'); x.fillStyle = '#fff'; x.fillRect(0, 0, w, h); x.drawImage(im, 0, 0);
      const d = x.getImageData(0, 0, w, h).data, g = [];
      for (let i = 0; i < d.length; i += 4) g.push(Math.round((d[i] + d[i+1] + d[i+2]) / 3));
      const k = Math.max(1, Math.round(240 / Math.max(h, 1)));
      const b = document.createElement('canvas'); b.width = w * k + 40; b.height = h * k + 40;
      const y = b.getContext('2d'); y.fillStyle = '#fff'; y.fillRect(0, 0, b.width, b.height);
      y.imageSmoothingEnabled = false; y.drawImage(c, 20, 20, w * k, h * k);
      res.push({w, h, gray: g, big: b.toDataURL('image/png')});
    } catch (e) { res.push({error: String(e)}); }
  }
  return res;
}"""

IMG_IN_DATA_RE = re.compile(r'\{[^{}]*?"label"\s*:\s*"(D\d{2})"[^{}]*?"(data:image/[a-z]+;base64,[A-Za-z0-9+/=]+)"[^{}]*\}|\{[^{}]*?"(data:image/[a-z]+;base64,[A-Za-z0-9+/=]+)"[^{}]*?"label"\s*:\s*"(D\d{2})"[^{}]*\}')

def ocr_images(page, by_code):
    """{code: data-url} -> ({code: int}, {code: (value, confident, text)}, {code: big data-url})"""
    codes = sorted(by_code)
    dec = page.evaluate(DECODE_JS, [by_code[c] for c in codes]) if codes else []
    vals, info, big = {}, {}, {}
    for c, d in zip(codes, dec):
        if "error" in d:
            info[c] = (None, False, d["error"]); continue
        v, conf, txt = read_digits(d["w"], d["h"], d["gray"])
        info[c] = (v, conf, txt); big[c] = d["big"]
        if v is not None and conf:
            vals[c] = v
    return vals, info, big

def parse_value(text):
    """Best whole-dollar value in a readout like 'D03 · 12 Dec 2026 · $48,213' -> 48213."""
    for pat in (r"(?:\$|USD|US\$|₹|INR)\s*([\d][\d,]*)", r"\b(\d{1,3}(?:,\d{3})+)\b"):
        m = re.findall(pat, text)
        if m:
            return int(m[-1].replace(",", ""))
    nums = [int(n) for n in re.findall(r"\b\d{3,}\b", text) if not 1900 <= int(n) <= 2100]
    return max(nums) if nums else None


def body_lines(page):
    lines = set()
    try:
        lines |= {l.strip() for l in page.inner_text("body").splitlines() if l.strip()}
    except Exception:
        pass
    try:   # text drawn onto <canvas> (captured by CANVAS_HOOK)
        lines |= {"canvas: " + t.strip() for t in page.evaluate("() => (window.__ct || []).slice(-150)") if t and t.strip()}
    except Exception:
        pass
    try:   # live regions / status boxes that announce the selected value
        for t in page.locator("[aria-live], [role=status], output").all_inner_texts():
            lines |= {l.strip() for l in t.splitlines() if l.strip()}
    except Exception:
        pass
    return lines


def click_through(page):
    """Click every week tab and every date (button, then keyboard fallback); read what appears."""
    readings = {}            # code -> readout text
    images = {}              # code -> data URL of the image shown in the readout
    def readout_after(action, code_hint=None):
        before = body_lines(page)
        action()
        page.wait_for_timeout(350)
        new = [l for l in body_lines(page) - before if re.search(r"\d", l)]
        if not new:
            page.wait_for_timeout(500)
            new = [l for l in body_lines(page) - before if re.search(r"\d", l)]
        return " | ".join(new)

    # Week controls can be buttons, tabs, radio buttons or a <select> dropdown.
    week_re = re.compile(r"^\s*(week\s*\d+|D\d{2}\s*[–—-]+\s*D\d{2}|(quarter|range|part|page|zoom)\s*\d+|Q\d)\s*$", re.I)
    week_actions = []
    for sel in page.locator("select").all():
        try:
            opts = [o for o in sel.locator("option").all_inner_texts() if o.strip()]   # every option of a chart dropdown
        except Exception:
            opts = []
        for o in opts:
            week_actions.append((o.strip(), lambda sel=sel, o=o: sel.select_option(label=o.strip())))
    if not week_actions:
        cands = page.locator("button, [role=tab], [role=radio], [role=button], [role=option], label, a")
        for i in range(min(cands.count(), 200)):
            el = cands.nth(i)
            try:
                txt = (el.inner_text(timeout=500) or el.get_attribute("aria-label") or "").strip()
            except Exception:
                continue
            if week_re.match(txt) and txt not in [w for w, _ in week_actions]:
                week_actions.append((txt, lambda el=el: el.click(timeout=3000)))
    log("week controls found:", [w for w, _ in week_actions] or "none")
    visited = []
    for wname, wact in (week_actions or [(None, None)]):
        if wact:
            try:
                wact(); page.wait_for_timeout(600); visited.append(wname)
            except Exception as e:
                log("week switch failed", wname, e)
        dates = page.locator('[aria-label="Dates"] :is(button, [role=button], [role=tab], [role=radio], [role=option], label, a)')
        if dates.count() == 0:
            dates = page.locator("button, [role=button], [role=tab], [role=radio], [role=option], label").filter(has_text=re.compile(r"^\s*D\d{2}\s*$"))
        for di in range(dates.count()):
            btn = dates.nth(di)
            try:
                label = (btn.inner_text(timeout=2000) or "") + " " + (btn.get_attribute("aria-label") or "")
                code = (CODE_RE.findall(label) or [None])[0]
                text = readout_after(lambda: btn.click(timeout=3000))
                code = code or (CODE_RE.findall(text) or [None])[0]
                if code and text:
                    readings[code] = text
                imgs = page.evaluate(TIP_IMGS_JS)
                if code and imgs:
                    images[code] = imgs[-1]
            except Exception as e:
                log("date click failed", di, e)
        # keyboard fallback: focus the chart and walk with arrow keys
        if (not readings or all(parse_value(t) is None for t in readings.values())) and not images:
            canvas = page.locator("canvas, svg[role], [aria-label*='chart' i]").first
            try:
                canvas.focus(timeout=2000)
                text = readout_after(lambda: page.keyboard.press("Home"))
                code = (CODE_RE.findall(text) or [None])[0]
                if code and text:
                    readings.setdefault(code, text)
                for _ in range(16):
                    text = readout_after(lambda: page.keyboard.press("ArrowRight"))
                    code = (CODE_RE.findall(text) or [None])[0]
                    if code and text:
                        readings.setdefault(code, text)
            except Exception as e:
                log("keyboard walk failed", e)
    values = {c: parse_value(t) for c, t in readings.items()}
    readings["_weeks"] = {"found": [w for w, _ in week_actions], "visited": visited}
    readings["_images"] = sorted(images)
    return readings, {c: v for c, v in values.items() if v is not None}, images


def capture_chart(page, url, outdir):
    """Open the chart and collect everything that might hold the exact numbers.

    Hover strategy: hover every mark (and a fine grid for line/canvas charts), wait for
    the tooltip to finish appearing, and record any text that appears only while hovering
    (diffed against the page's resting text). Values that appear after a delay or in a
    second element of the tooltip are therefore captured too.
    """
    mask_gha(url)
    net = []
    def on_resp(resp):
        try:
            ct = resp.headers.get("content-type", "")
            same_site = "sanand" in resp.url or "workers.dev" in resp.url
            skip = any(k in ct for k in ("image/", "font", "css", "video", "audio"))
            if not skip and ("json" in ct or "csv" in ct or "text/plain" in ct or same_site):
                net.append({"url": resp.url.split("?")[0], "type": ct.split(";")[0], "body": resp.text()[:120000]})
        except Exception:
            pass
    page.on("response", on_resp)
    try:
        page.add_init_script(CANVAS_HOOK)
    except Exception as e:
        log("canvas hook failed", e)
    page.goto(url, wait_until="networkidle", timeout=90000)
    page.wait_for_timeout(4000)

    data = page.evaluate(HOVER_JS)
    data["visibleText"] = page.inner_text("body")[:20000]
    data["network"] = net
    try:
        data["canvas_text"] = page.evaluate("() => [...new Set(window.__ct || [])].slice(0, 400)")
    except Exception:
        data["canvas_text"] = []
    try:
        data["aria"] = page.locator("body").aria_snapshot()[:30000]
    except Exception as e:
        data["aria"] = f"unavailable: {e}"

    try:
        readings, clicked, clicked_imgs = click_through(page)
    except Exception as e:
        log("click-through failed", e); readings, clicked, clicked_imgs = {}, {}, {}
    # Values drawn as images: from the readout after each click, and from data embedded in the page.
    page_imgs = {}
    try:
        for m in IMG_IN_DATA_RE.finditer(page.content()):
            code, src = (m.group(1), m.group(2)) if m.group(1) else (m.group(4), m.group(3))
            page_imgs.setdefault(code, src)
    except Exception as e:
        log("embedded image scan failed", e)
    img_vals, img_info, img_big = {}, {}, {}
    try:
        a_vals, a_info, a_big = ocr_images(page, clicked_imgs)
        b_vals, b_info, b_big = ocr_images(page, page_imgs)
        log("IMAGE_OCR clicked:", json.dumps({c: a_info[c][2] for c in sorted(a_info)}))
        log("IMAGE_OCR embedded:", json.dumps({c: b_info[c][2] for c in sorted(b_info)}))
        for c in set(a_vals) & set(b_vals):
            if a_vals[c] != b_vals[c]:
                log(f"WARNING {c}: clicked image says {a_vals[c]}, embedded image says {b_vals[c]} - using clicked")
        img_vals = {**b_vals, **a_vals}
        img_info = {**b_info, **a_info}
        img_big = {**b_big, **a_big}
    except Exception as e:
        log("image OCR failed", e)
    data["image_values"] = img_vals
    data["image_ocr"] = {c: list(v) for c, v in img_info.items()}
    data["_image_big"] = img_big
    log(f"image values: {len(img_vals)} exact: {json.dumps(dict(sorted(img_vals.items())))}")
    clicked = {**clicked, **img_vals}
    data["click_readings"] = readings
    data["click_values"] = clicked
    log("CLICK_READINGS:", json.dumps(readings, ensure_ascii=False)[:2500])
    log(f"click-through: {len(clicked)} dates with values: {json.dumps(dict(sorted(clicked.items())))}")

    baseline = set(page.evaluate(VISIBLE_TEXT_JS))
    events, seen = [], set()
    state = {"last": None}

    def probe(x, y, tag):
        page.mouse.move(x, y)
        page.wait_for_timeout(70)
        new = [t for t in page.evaluate(VISIBLE_TEXT_JS) if t not in baseline]
        key = " | ".join(new)
        if key and key != state["last"]:
            page.wait_for_timeout(450)          # a new tooltip: let delayed / animated values finish
            key = " | ".join(t for t in page.evaluate(VISIBLE_TEXT_JS) if t not in baseline)
        state["last"] = key
        if key and key not in seen:
            seen.add(key)
            events.append({"at": tag, "text": key})

    def numeric_events():
        return sum(1 for e in events if re.search(r"\d[\d,]{3,}", e["text"]))

    for t in ([] if len(clicked) >= 6 else page.query_selector_all("svg, canvas")):
        try:
            t.scroll_into_view_if_needed(timeout=3000)   # charts below the fold can't be hovered
            page.wait_for_timeout(200)
        except Exception:
            pass
        box = t.bounding_box()
        if not box or box["width"] < 100 or box["height"] < 60:
            continue
        if t.evaluate("e => e.tagName").lower() == "svg":
            for m in t.query_selector_all("rect, circle, ellipse, path, polygon, line, [data-value], [data-date], [data-index]")[:600]:
                b = m.bounding_box()
                if b and 0 < b["width"] < box["width"] * 0.9 and b["height"] < box["height"] * 0.98:
                    probe(b["x"] + b["width"] / 2, b["y"] + b["height"] / 2, "mark")
                    if b["height"] > 12:   # tall bars: also hover near the top edge
                        probe(b["x"] + b["width"] / 2, b["y"] + 4, "mark-top")
        if numeric_events() >= 6:
            continue                       # marks already gave the values; skip the slow grid
        steps = max(60, int(box["width"] / 6))
        for fy in (0.2, 0.45, 0.7, 0.92):
            for i in range(steps + 1):
                probe(box["x"] + box["width"] * i / steps, box["y"] + box["height"] * fy, "grid")
    page.mouse.move(0, 0)

    tips = [e["text"] for e in events]
    data["tooltips"] = tips
    data["hover_events"] = events[:400]
    shot = outdir / "chart.png"
    page.screenshot(path=str(shot), full_page=True)
    data["html"] = page.content()[:80000]
    (outdir / "capture.json").write_text(redact(json.dumps({k: v for k, v in data.items() if k != "_image_big"}, indent=1))[:3_000_000], encoding="utf-8")
    for c, u in data.get("_image_big", {}).items():
        try:
            (outdir / f"img-{c}.png").write_bytes(base64.b64decode(u.split(",", 1)[1]))
        except Exception:
            pass

    numeric = [t for t in tips if re.search(r"\d[\d,]{3,}", t)]
    log(f"captured: {len(tips)} hover texts ({len(numeric)} with numbers), {len(net)} network bodies, libs={list(data['libs'])}")
    log("RAW_TOOLTIPS:", json.dumps(tips[:30], ensure_ascii=False))
    if len(numeric) < 3:
        log("WARNING: hover texts contain almost no numbers - extraction will rely on page data/screenshot")
    return data, shot

PROMPT = """You are extracting exact data from an interactive revenue chart for an assignment.

Return ONLY a JSON object, no prose, shaped exactly like:
{"assignment": "<the assignment ID shown on the chart page>", "values": {"D01": 12345, "D02": 67890, ...}}

Rules:
- "values" maps EVERY date code shown on the chart (D01, D02, ... or whatever codes the page uses) to revenue as a whole-dollar integer.
- Missing or wrong dates score zero, so include every date code exactly once.
- Prefer EXACT numbers from tooltips / hover_events, chart-library data, network JSON, aria text, SVG attributes or scripts (decode them if needed) over reading pixels. DO NOT round values.
- If value images are attached (each labelled with its date code), the exact revenue is the number written in that image: read every digit carefully. image_values / image_ocr are a local exact reading of those images; if image_ocr marks a value as confident, use it.
- click_readings are the exact values the chart showed after clicking each date; they are the most reliable source.
- A text like "D03 · USD 48,213" gives D03 = 48213. Match each value to its date code carefully.
- Use the screenshot only to orient yourself and to sanity-check.
- If the page states units (e.g. $K, thousands) or a transformation, apply it so values are whole dollars.
- Follow any extra instructions printed on the chart page itself.
{feedback}
Captured page data follows.
"""

def ask_claude(data, shot, feedback=""):
    blob = json.dumps({k: data.get(k) for k in ("visibleText","image_values","image_ocr","click_readings","click_values","canvas_text","tooltips","hover_events","libs","svgText","attrs","aria","network","scripts")}, indent=0)
    if len(blob) > 350_000:
        blob = blob[:350_000]
    img = base64.b64encode(shot.read_bytes()).decode()
    fb = f"\nA previous attempt was graded. Grader feedback: {feedback}\nFix the problem.\n" if feedback else ""
    content = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": img}}]
    for c, u in sorted((data.get("_image_big") or {}).items())[:40]:
        content += [{"type": "text", "text": f"Value image for {c}:"},
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": u.split(",", 1)[1]}}]
    content.append({"type": "text", "text": PROMPT.replace("{feedback}", fb) + blob})
    body = {"model": MODEL, "max_tokens": 8000, "messages": [{"role": "user", "content": content}]}
    for attempt in range(4):
        try:
            r = requests.post("https://api.anthropic.com/v1/messages", json=body, timeout=300, headers={
                "x-api-key": ANTHROPIC_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
            r.raise_for_status()
            j = r.json()
            text = "".join(c.get("text", "") for c in j["content"])
            log("Claude usage:", j.get("usage"))
            m = re.search(r"\{.*\}", text, re.S)
            rep = json.loads(m.group(0))
            rep["values"] = {str(k): int(round(float(str(v).replace(",", "").replace("$", "")))) for k, v in rep["values"].items()}
            return {"assignment": str(rep["assignment"]), "values": dict(sorted(rep["values"].items()))}
        except Exception as e:
            log("Claude call failed:", e, getattr(e, "response", None) and e.response.text[:500])
            time.sleep(10)
    raise RuntimeError("Claude failed 4 times")

README = """# GA6 night chart report

`report.json` was produced unattended by a watcher agent: it polled the GA6 status endpoint,
opened the chart when it went live, captured tooltips / chart data / a screenshot,
asked Claude to return exact whole-dollar revenue per date code, then committed and submitted this file.
See `extract.txt` for the extraction script.
"""

def gh(method, path, **kw):
    r = requests.request(method, f"https://api.github.com/repos/{GH_REPO}{path}", timeout=30, headers={
        "Authorization": f"Bearer {GH_TOKEN}", "Accept": "application/vnd.github+json"}, **kw)
    if r.status_code >= 300:
        raise RuntimeError(f"GitHub {method} {path}: {r.status_code} {r.text[:300]}")
    return r.json()

def publish(report):
    repo = gh("GET", "")
    branch = repo["default_branch"]
    head = gh("GET", f"/git/ref/heads/{branch}")["object"]["sha"]
    base_tree = gh("GET", f"/git/commits/{head}")["tree"]["sha"]
    extract_src = (HERE / "watcher.py").read_text(encoding="utf-8")
    files = {"report.json": json.dumps(report, indent=2) + "\n", "README.md": README, "extract.txt": extract_src}
    tree = gh("POST", "/git/trees", json={"base_tree": base_tree, "tree": [
        {"path": p, "mode": "100644", "type": "blob", "content": c} for p, c in files.items()]})["sha"]
    commit = gh("POST", "/git/commits", json={"message": f"report {report['assignment']}", "tree": tree, "parents": [head]})["sha"]
    gh("PATCH", f"/git/refs/heads/{branch}", json={"sha": commit})
    link = f"https://github.com/{GH_REPO}/blob/{commit}/report.json"
    log("published", link)
    return link

def submit(page, link, outdir):
    page.on("dialog", lambda d: d.accept())
    page.goto(GA6_URL, wait_until="networkidle", timeout=90000)
    page.wait_for_timeout(4000)
    if page.locator("#logged-in-email").count() == 0:
        raise RuntimeError("Not logged in on GA6 - re-export AUTH_STATE_B64")

    # Wait for the input to actually exist in DOM (resilient against slow client rendering)
    inp = page.locator(f"input#{QID}")
    try:
        inp.wait_for(state="attached", timeout=120000)
    except Exception:
        # Fallback: log what IDs are present to diagnose cleanly
        ids = page.evaluate("() => [...document.querySelectorAll('[id]')].map(e => e.id).filter(i => i.includes('chart') || i.includes('q-')).slice(0, 30)")
        log("DEBUG missing input; matching IDs on page:", ids)
        raise

    # Expand any parent <details> element if collapsed
    page.evaluate(f"""() => {{
      const el = document.getElementById('{QID}');
      if (el) {{
        let p = el.closest('details');
        while (p) {{ p.open = true; p = p.parentElement ? p.parentElement.closest('details') : null; }}
        el.scrollIntoView({{block: 'center'}});
      }}
    }}""")
    page.wait_for_timeout(1000)

    inp.fill(link, force=True)
    btn = page.locator(f"#{QID}-controls button", has_text="Submit and grade")
    if btn.count() == 0:
        btn = page.locator("button", has_text="Submit and grade").first
    btn.click(force=True)

    fb = page.locator(f"#{QID}-feedback")
    text = ""
    for _ in range(90):
        text = fb.inner_text().strip() if fb.count() else ""
        if text and "grading" not in text.lower() and "checking" not in text.lower():
            break
        page.wait_for_timeout(2000)
    log("grader feedback:", text)

    if CLICK_SAVE:
        try:
            page.locator("form#exam-form button.save-action").click(force=True)
            page.wait_for_timeout(10000)
            log("clicked Save")
        except Exception as e:
            log("Save click failed:", e)
    return text

def open_context(p):
    if AUTH_STATE and pathlib.Path(AUTH_STATE).exists():
        browser = p.chromium.launch(headless=HEADLESS, channel=CHANNEL)
        return browser.new_context(storage_state=AUTH_STATE, viewport={"width": 1400, "height": 1000})
    return p.chromium.launch_persistent_context(PROFILE, headless=HEADLESS, channel=CHANNEL,
                                                viewport={"width": 1400, "height": 1000})

def login_ok(page):
    page.goto(GA6_URL, wait_until="networkidle", timeout=90000)
    page.wait_for_timeout(5000)
    logged = page.locator("#logged-in-email").count() > 0
    saves = page.locator("#notification").inner_text() if page.locator("#notification").count() else ""
    q_present = page.locator(f"input#{QID}").count() > 0
    log(f"login check: logged_in={logged} | server_scores={'Score:' in saves} | question_input_present={q_present}")
    return logged and "Score:" in saves

def direct_report(data):
    """Build report.json straight from clicked values when every date has one (no Claude needed)."""
    vals = data.get("click_values") or {}
    m = re.search(r"Assignment ID:\s*([A-Za-z0-9-]+)", data.get("visibleText", ""))
    rd = data.get("click_readings") or {}
    wk = rd.get("_weeks") or {}
    if len(wk.get("visited", [])) < len(wk.get("found", [])):
        log(f"direct report refused: visited ranges {wk.get('visited')} of {wk.get('found')} - using Claude")
        return None
    codes = set(CODE_RE.findall(data.get("visibleText", ""))) | {k for k in rd if CODE_RE.fullmatch(k)}
    if codes:   # every date from D01 up to the highest one seen must have a value
        top = max(int(c[1:]) for c in codes)
        codes |= {f"D{i:02d}" for i in range(1, top + 1)}
    if not m or len(vals) < 6 or not codes or not codes <= set(vals):
        log(f"direct report not possible (id={'yes' if m else 'no'}, values={len(vals)}, codes={len(codes)}) - using Claude")
        return None
    rep = {"assignment": m.group(1), "values": dict(sorted(vals.items()))}
    log("DIRECT report from clicked values (no Claude call)")
    return rep


def solve(submitted):
    """One solve try. `submitted` holds JSON of reports already submitted in this window."""
    from playwright.sync_api import sync_playwright
    outdir = LOGS / datetime.datetime.now().strftime("run-%Y%m%d-%H%M%S"); outdir.mkdir()
    with sync_playwright() as p:
        ctx = open_context(p)
        page = ctx.new_page()
        data, shot = capture_chart(page, CHART_URL(), outdir)
        report = direct_report(data) or ask_claude(data, shot)
        best = 0.0
        feedback = ""
        for attempt in range(MAX_SOLVE_TRIES):
            if attempt:
                report = ask_claude(data, shot, feedback)
            key = json.dumps(report, sort_keys=True)
            (outdir / f"report{attempt}.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            log("report:", json.dumps(report))
            if key in submitted:
                log("Same report already submitted in this window - not resubmitting.")
                break
            submitted.add(key)
            link = publish(report)
            feedback = submit(ctx.new_page(), link, outdir)
            try:
                st = get_status(); best = float(st.get("score", 0) or 0)
                log("status after submit:", st)
            except Exception as e:
                log("status check failed", e)
            notify(f"Attempt {attempt+1}: score {best}. {feedback[:200]}", "high")
            if best >= 1 or not get_status().get("active"):
                break
        ctx.close()
        return best

def main():
    if "--check-login" in sys.argv:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            ctx = open_context(p)
            ok = login_ok(ctx.new_page()); ctx.close()
        print("LOGIN OK" if ok else "LOGIN FAILED"); sys.exit(0 if ok else 1)
    if "--status" in sys.argv:
        print(get_status()); return
    if "--capture-test" in sys.argv:
        from playwright.sync_api import sync_playwright
        target = pathlib.Path(sys.argv[sys.argv.index("--capture-test") + 1]).resolve().as_uri()
        out = LOGS / "capture-test"; out.mkdir(exist_ok=True)
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True); pg = b.new_page(viewport={"width": 1400, "height": 1000})
            capture_chart(pg, target, out); b.close()
        return

    missing = [k for k, v in {"GA6_EMAIL": EMAIL, "GA6_QUIZ_SIGN": QUIZ_SIGN, "ANTHROPIC_API_KEY": ANTHROPIC_KEY,
               "GITHUB_TOKEN": GH_TOKEN, "GITHUB_REPO": GH_REPO}.items() if not v]
    if missing:
        sys.exit(f"Missing env vars: {missing}")

    keep_awake()
    notify("Watcher started (patched)")
    last_beat = 0; fails = 0; done_score = 0.0; solve_tries = 0
    submitted = set()
    t0 = time.time()

    while not RUN_MINUTES or time.time() - t0 < RUN_MINUTES * 60:
        try:
            st = get_status(); fails = 0
            if time.time() - last_beat > 3600:
                log("heartbeat", st); last_beat = time.time()
            if st.get("active") and done_score < 1:
                if solve_tries >= MAX_SOLVE_TRIES:
                    log(f"Hit MAX_SOLVE_TRIES ({MAX_SOLVE_TRIES}) for this window; pausing retries to save credits.")
                else:
                    solve_tries += 1
                    notify(f"CHART IS LIVE - solve try {solve_tries}/{MAX_SOLVE_TRIES}", "urgent")
                    try:
                        done_score = solve(submitted) or 0
                        if done_score >= 1:
                            notify("SCORE 1/1 ACHIEVED - exiting cleanly", "urgent")
                            sys.exit(0)
                    except Exception:
                        log(traceback.format_exc())
                        notify("Solve crashed (try {}/{}): {}".format(solve_tries, MAX_SOLVE_TRIES, traceback.format_exc()[-300:]), "urgent")
            elif not st.get("active") and (done_score or solve_tries):
                done_score = 0.0; solve_tries = 0; submitted.clear()
        except Exception as e:
            fails += 1
            log("status error", e)
            if fails == 10:
                notify(f"Status endpoint failing: {e}", "high")
        time.sleep(POLL_SEC)

    log("run time limit reached, exiting with code 42 for handoff")
    sys.exit(42)

if __name__ == "__main__":
    main()
