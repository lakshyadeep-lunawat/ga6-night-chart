"""
GA6 night-chart agent.

  python watcher.py --login      # once: opens Chrome, log into GA6 with Google, then close the window
  python watcher.py --test       # dry run on test_chart.html (no GitHub, no submit)
  python watcher.py              # the real overnight watcher

Settings come from .env (see .env.example). Never commit .env or the chrome-profile folder.
"""
import base64, json, os, re, sys, time, ctypes, traceback, pathlib, datetime
import requests

HERE = pathlib.Path(__file__).resolve().parent
LOGS = HERE / "logs"; LOGS.mkdir(exist_ok=True)

# ---------------------------------------------------------------- config
def load_env():
    p = HERE / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
load_env()

EMAIL      = os.environ.get("GA6_EMAIL", "")
QUIZ_SIGN  = os.environ.get("GA6_QUIZ_SIGN", "")        # the raw quizSign value (url-DEcoded or encoded, both ok)
QID        = "q-night-chart-server"
BASE       = "https://exam.sanand.workers.dev"
GA6_URL    = f"{BASE}/tds-2026-09-ga6"
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
MODEL      = os.environ.get("CLAUDE_MODEL", "claude-opus-5-5")
GH_TOKEN   = os.environ.get("GITHUB_TOKEN", "")
GH_REPO    = os.environ.get("GITHUB_REPO", "")          # e.g. yourname/ga6-night-chart  (PUBLIC repo)
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "")           # optional: phone alerts via ntfy.sh app
POLL_SEC   = int(os.environ.get("POLL_SEC", "30"))
CLICK_SAVE = os.environ.get("CLICK_SAVE", "1") == "1"
PROFILE    = str(HERE / "chrome-profile")
CHANNEL    = os.environ.get("BROWSER_CHANNEL", "chrome") or None
HEADLESS   = os.environ.get("HEADLESS", "0") == "1"
AUTH_STATE = os.environ.get("AUTH_STATE", "")             # cloud: exported login (storage_state json)
RUN_MINUTES = float(os.environ.get("RUN_MINUTES", "0"))  # cloud: stop after N minutes (0 = forever)

from urllib.parse import quote, unquote
def qs():
    sign = unquote(QUIZ_SIGN)
    return f"email={quote(EMAIL, safe='')}&quizSign={quote(sign, safe='')}&questionId={QID}"

STATUS_URL = lambda: f"{BASE}/night-chart-status?{qs()}"
CHART_URL  = lambda: f"{BASE}/questionData?{qs()}"

# ---------------------------------------------------------------- helpers
def redact(msg):
    sign = unquote(QUIZ_SIGN)
    for secret in {EMAIL, quote(EMAIL, safe=''), sign, quote(sign, safe=''), QUIZ_SIGN, ANTHROPIC_KEY, GH_TOKEN}:
        if secret and len(secret) > 5:
            msg = msg.replace(secret, "***")
    return msg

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
    """Stop Windows from sleeping while this script runs (lid close still needs 'Do nothing')."""
    if os.name == "nt":
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
        log("Windows sleep blocked while watcher runs")

def get_status():
    r = requests.get(STATUS_URL(), timeout=20)
    r.raise_for_status()
    return r.json()

# ---------------------------------------------------------------- chart capture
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

def capture_chart(page, url, outdir):
    """Open the chart, collect everything that might hold the exact numbers."""
    net = []
    def on_resp(resp):
        try:
            ct = resp.headers.get("content-type", "")
            if "json" in ct or "csv" in ct or "text/plain" in ct:
                net.append({"url": resp.url.split("?")[0], "body": resp.text()[:50000]})
        except Exception:
            pass
    page.on("response", on_resp)
    page.goto(url, wait_until="networkidle", timeout=90000)
    page.wait_for_timeout(3000)

    data = page.evaluate(HOVER_JS)
    data["visibleText"] = page.inner_text("body")[:20000]
    data["network"] = net

    # hover sweep: move the mouse across every chart area and record tooltip text
    tips = []
    seen = set()
    targets = page.query_selector_all("svg, canvas")
    for t in targets:
        box = t.bounding_box()
        if not box or box["width"] < 100 or box["height"] < 60:
            continue
        # sweep marks directly if SVG has shapes
        marks = t.query_selector_all("rect, circle, path.point, path.bar, .bar, .point, [data-value], [data-date]") if t.evaluate("e=>e.tagName").lower()=="svg" else []
        points = []
        for m in marks[:400]:
            b = m.bounding_box()
            if b and b["width"] < box["width"] * 0.9:
                points.append((b["x"] + b["width"]/2, b["y"] + b["height"]/2))
        if not points:   # canvas or unknown: grid sweep
            for i in range(0, 121):
                x = box["x"] + box["width"] * i / 120
                for fy in (0.25, 0.5, 0.75, 0.9):
                    points.append((x, box["y"] + box["height"] * fy))
        for (x, y) in points:
            page.mouse.move(x, y)
            page.wait_for_timeout(40)
            txt = page.evaluate("""() => [...document.querySelectorAll('[role=tooltip], .tooltip, [class*=tooltip], [class*=Tooltip], [id*=tooltip]')]
                   .filter(e => e.offsetParent !== null || getComputedStyle(e).opacity !== '0').map(e => e.innerText.trim()).filter(Boolean).join(' | ')""")
            if txt and txt not in seen:
                seen.add(txt); tips.append(txt)
    data["tooltips"] = tips
    page.mouse.move(0, 0)
    shot = outdir / "chart.png"
    page.screenshot(path=str(shot), full_page=True)
    data["html"] = page.content()[:60000]
    (outdir / "capture.json").write_text(json.dumps(data, indent=1)[:2_000_000], encoding="utf-8")
    log(f"captured: {len(tips)} tooltips, {len(net)} network bodies, libs={list(data['libs'])}")
    return data, shot

# ---------------------------------------------------------------- Claude
PROMPT = """You are extracting exact data from an interactive revenue chart for an assignment.

Return ONLY a JSON object, no prose, shaped exactly like:
{"assignment": "<the assignment ID shown on the chart page>", "values": {"D01": 12345, "D02": 67890, ...}}

Rules:
- "values" maps EVERY date code shown on the chart (D01, D02, ... or whatever codes the page uses) to revenue as a whole-dollar integer.
- Missing or wrong dates score zero, so include every date code exactly once.
- Prefer exact numbers from tooltips, chart-library data, network JSON, SVG attributes or scripts over reading pixels.
  Use the screenshot only to orient yourself and to sanity-check.
- If the page states units (e.g. $K, thousands) or a transformation, apply it so values are whole dollars.
- Follow any extra instructions printed on the chart page itself.
{feedback}
Captured page data follows.
"""

def ask_claude(data, shot, feedback=""):
    blob = json.dumps({k: data[k] for k in ("visibleText","tooltips","libs","svgText","attrs","network","scripts")}, indent=0)
    if len(blob) > 350_000:
        blob = blob[:350_000]
    img = base64.b64encode(shot.read_bytes()).decode()
    fb = f"\nA previous attempt was graded. Grader feedback: {feedback}\nFix the problem.\n" if feedback else ""
    body = {
        "model": MODEL, "max_tokens": 8000,
        "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": img}},
            {"type": "text", "text": PROMPT.replace("{feedback}", fb) + blob},
        ]}],
    }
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

# ---------------------------------------------------------------- GitHub (one commit, three files)
README = """# GA6 night chart report

`report.json` was produced unattended by a watcher agent: it polled the GA6 status endpoint
every 30 seconds, opened the chart when it went live, captured tooltips / chart data / a screenshot,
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

# ---------------------------------------------------------------- submit on GA6
def submit(page, link, outdir):
    page.on("dialog", lambda d: d.accept())
    page.goto(GA6_URL, wait_until="networkidle", timeout=90000)
    if page.locator("#logged-in-email").count() == 0:
        raise RuntimeError("Not logged in on GA6 - run: python watcher.py --login")
    page.locator(f"#hq-{QID}").scroll_into_view_if_needed()
    page.locator(f"#{QID}-controls").wait_for(state="visible", timeout=120000)
    inp = page.locator(f"input#{QID}")
    inp.fill(link)
    page.locator(f"#{QID}-controls button", has_text="Submit and grade").click()
    fb = page.locator(f"#{QID}-feedback")
    text = ""
    for _ in range(90):
        text = fb.inner_text().strip()
        if text and "grading" not in text.lower() and "checking" not in text.lower():
            break
        page.wait_for_timeout(2000)
    page.screenshot(path=str(outdir / "submitted.png"), full_page=True)
    log("grader feedback:", text)
    if CLICK_SAVE:
        try:
            page.locator("form#exam-form button.save-action").click()
            page.wait_for_timeout(15000)
            page.screenshot(path=str(outdir / "saved.png"), full_page=True)
            log("clicked Save")
        except Exception as e:
            log("Save click failed:", e)
    return text

# ---------------------------------------------------------------- browser
def open_context(p):
    """Laptop: persistent Chrome profile. Cloud: fresh Chromium + exported login state."""
    if AUTH_STATE and pathlib.Path(AUTH_STATE).exists():
        browser = p.chromium.launch(headless=HEADLESS, channel=CHANNEL)
        return browser.new_context(storage_state=AUTH_STATE, viewport={"width": 1400, "height": 1000})
    return p.chromium.launch_persistent_context(PROFILE, headless=HEADLESS, channel=CHANNEL,
                                                viewport={"width": 1400, "height": 1000})

def login_ok(page):
    """True only if GA6 shows we're logged in AND the server returned our saved scores."""
    page.goto(GA6_URL, wait_until="networkidle", timeout=90000)
    page.wait_for_timeout(5000)
    logged = page.locator("#logged-in-email").count() > 0
    saves = page.locator("#notification").inner_text() if page.locator("#notification").count() else ""
    log("login check: logged_in =", logged, "| server scores visible =", "Score:" in saves)
    return logged and "Score:" in saves

# ---------------------------------------------------------------- one full solve
def solve(test_file=None):
    from playwright.sync_api import sync_playwright
    outdir = LOGS / datetime.datetime.now().strftime("run-%Y%m%d-%H%M%S"); outdir.mkdir()
    with sync_playwright() as p:
        ctx = open_context(p)
        page = ctx.new_page()
        url = pathlib.Path(test_file).resolve().as_uri() if test_file else CHART_URL()
        data, shot = capture_chart(page, url, outdir)
        report = ask_claude(data, shot)
        (outdir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        log("report:", json.dumps(report))
        if test_file:
            ctx.close(); return report
        best = 0.0
        feedback = ""
        for attempt in range(3):
            if attempt:
                report = ask_claude(data, shot, feedback)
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
            # re-capture once in case the chart needed more loading
            data, shot = capture_chart(page, CHART_URL(), outdir)
        ctx.close()
        return best

# ---------------------------------------------------------------- main loop
def main():
    if "--login" in sys.argv:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(PROFILE, headless=False, channel=CHANNEL)
            pg = ctx.new_page(); pg.goto(GA6_URL)
            print("Log in with Google in the window, check you see 'You are logged in as', then close the window.")
            pg.wait_for_event("close", timeout=0)
        return
    if "--export-auth" in sys.argv:
        import gzip
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(PROFILE, headless=True, channel=CHANNEL)
            pg = ctx.new_page()
            if not login_ok(pg):
                sys.exit("Not logged in here - run: python watcher.py --login  first")
            st = ctx.storage_state()
            ctx.close()
        keep = lambda d: "sanand" in d or "google" in d
        st["cookies"] = [c for c in st["cookies"] if keep(c["domain"])]
        st["origins"] = [o for o in st["origins"] if "sanand" in o["origin"]]
        blob = base64.b64encode(gzip.compress(json.dumps(st).encode())).decode()
        (HERE / "auth_state.b64").write_text(blob)
        print(f"Saved auth_state.b64 ({len(blob)} chars, {len(st['cookies'])} cookies). Keep it private.")
        return
    if "--check-login" in sys.argv:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            ctx = open_context(p)
            ok = login_ok(ctx.new_page()); ctx.close()
        print("LOGIN OK" if ok else "LOGIN FAILED"); sys.exit(0 if ok else 1)
    if "--test" in sys.argv:
        print(json.dumps(solve(test_file=str(HERE / "test_chart.html")), indent=2)); return
    if "--status" in sys.argv:
        print(get_status()); return

    missing = [k for k, v in {"GA6_EMAIL": EMAIL, "GA6_QUIZ_SIGN": QUIZ_SIGN, "ANTHROPIC_API_KEY": ANTHROPIC_KEY,
               "GITHUB_TOKEN": GH_TOKEN, "GITHUB_REPO": GH_REPO}.items() if not v]
    if missing:
        sys.exit(f"Missing in .env: {missing}")
    keep_awake()
    notify("Watcher started")
    last_beat = 0; fails = 0; done_score = 0.0
    t0 = time.time()
    while not RUN_MINUTES or time.time() - t0 < RUN_MINUTES * 60:
        try:
            st = get_status(); fails = 0
            if time.time() - last_beat > 3600:
                log("heartbeat", st); last_beat = time.time()
            if st.get("active") and done_score < 1:
                notify("CHART IS LIVE - solving now", "urgent")
                try:
                    done_score = solve() or 0
                except Exception:
                    log(traceback.format_exc()); notify("Solve crashed: " + traceback.format_exc()[-300:], "urgent")
            elif not st.get("active") and done_score:
                done_score = 0   # window closed; be ready if another one opens
        except Exception as e:
            fails += 1
            log("status error", e)
            if fails == 10:
                notify(f"Status endpoint failing: {e}", "high")
        time.sleep(POLL_SEC)
    log("run time limit reached, exiting (next run takes over)")

if __name__ == "__main__":
    main()
