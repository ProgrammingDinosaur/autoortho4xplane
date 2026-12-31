"""Static local report. No CDN, web server, privileged renderer or remote fetch."""
import csv
from html import escape
import json


STYLE = """
:root{color-scheme:dark;--line:#27384b;--faint:#a3b4c4;--mint:#5ce1c7;--blue:#6ebafc}
*{box-sizing:border-box}body{margin:0;background:#0a111d;color:#edf2f7;font:15px/1.48 'Segoe UI',sans-serif}
main{max-width:1250px;margin:auto;padding:36px 4% 76px}header,nav,.flex{display:flex;gap:18px;align-items:center;flex-wrap:wrap}
header{justify-content:space-between}small,.k{font-size:12px;letter-spacing:.11em;text-transform:uppercase;color:var(--faint)}
.k{color:var(--mint);font-weight:650}h1{font-size:clamp(28px,4vw,46px);letter-spacing:-.04em;margin:6px 0 0}
h2{font-size:21px;margin:35px 0 12px;font-weight:600}p{color:var(--faint);margin:9px 0 17px}
a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}.warn{color:#ffca88}
nav{border-top:1px solid var(--line);margin-top:24px;padding-top:20px;font-size:14px}
article{background:#101d2b;border:1px solid var(--line);border-radius:14px;overflow:hidden}
.numbers{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:1px;background:var(--line);margin:20px 0}
.numbers div{background:#121f2e;padding:17px 21px}.numbers b{display:block;font-weight:580;font-size:27px;letter-spacing:-.025em}
table{border-collapse:collapse;width:100%;white-space:nowrap}th,td{text-align:right;border-bottom:1px solid var(--line);padding:10px 15px}
td,b{font-variant-numeric:tabular-nums}th{color:#9bafc3;font-weight:500}th:first-child,td:first-child{text-align:left}
tr:last-child td{border:0}.scroll{overflow:auto}.grid{display:grid;grid-template-columns:1.2fr 1fr;gap:16px}
img,video{display:block;width:100%;height:auto}.tools{padding:13px 15px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
button,select{font:inherit;background:#1d3147;color:white;cursor:pointer;border-radius:6px;border:1px solid #40526c;padding:6px 13px}
button:hover,button.sel{background:#205552;border-color:#40bbac}canvas{width:100%;height:170px;display:block}
details{margin:18px 0}summary{cursor:pointer;color:var(--mint)}code{color:#d7e4ef}strong{color:#f2f6fa}
.legend{color:#b6c5d3;font-size:14px}.legend span{margin-right:12px}.pair{position:relative}
.pair img+img{position:absolute;left:0;top:0;clip-path:inset(0 50% 0 0)}
input[type=range]{width:100%;accent-color:var(--mint)}footer{margin-top:30px;color:var(--faint)}
@media(max-width:800px){.grid{grid-template-columns:1fr}td,th{padding:8px}}
"""


def doc(title, body):
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{escape(title)} · Photo Lab</title><style>{STYLE}</style></head>'
            f'<body><main>{body}</main></body></html>')


def table(names, rows):
    cols = "".join(f"<th>{escape(str(s))}</th>" for s in names)
    vals = "".join("<tr>"+"".join(f"<td>{escape(str(v))}</td>" for v in row)+"</tr>" for row in rows)
    return f'<article class="scroll"><table><thead><tr>{cols}</tr></thead><tbody>{vals}</tbody></table></article>'


def fmt(value, digits=3):
    return "—" if value is None else f"{value:,.{digits}f}"


def chart(out, frames):
    stride = max(1, frames//1600)
    with (out/"frames.csv").open(encoding="utf-8") as source:
        rows = [[round(float(r["t"]), 3), int(r["active"]), int(r["submitted"] or 0),
                 sum(int(r.get(f"active{k}", 0)) for k in range(19, 23)), int(r["pending"])] for i, r in
                enumerate(csv.DictReader(source)) if not i % stride or i == frames-1]
    if not rows:
        return ""
    return """<h2>Model activity</h2><article><div class="tools legend">
<span style="color:#6ebafc">Active</span><span style="color:#5ce1c7">Submitted</span>
<span style="color:#ffb273">Contains L19 or finer</span><span id="readout"></span></div>
<canvas id="timeline"></canvas></article><script>
const series="""+json.dumps(rows, separators=(",", ":"))+""";
const plot=document.getElementById('timeline'),g=plot.getContext('2d');
function chart(i){
const ratio=devicePixelRatio||1,w=plot.clientWidth,h=plot.clientHeight;
plot.width=w*ratio;plot.height=h*ratio;g.scale(ratio,ratio);
const max=Math.max(1,...series.map(r=>r[1])),last=Math.max(.001,series[series.length-1][0]);
g.font="12px Segoe UI";g.fillStyle="#b5c8dd";g.strokeStyle="#25374b";
for(let j=0;j<=4;j++){let y=12+(h-44)*j/4;g.beginPath();g.moveTo(40,y);g.lineTo(w-15,y);g.stroke();
g.fillText((max*(4-j)/4).toFixed(1),6,y+4);g.fillText((last*j/4).toFixed(1)+'s',27+(w-75)*j/4,h-9);}
for(let k=1;k<4;k++){g.beginPath();for(let r of series)g.lineTo(40+r[0]/last*(w-55),12+(h-44)*(1-r[k]/max));
g.lineWidth=2;g.strokeStyle=["","#6ebafc","#5ce1c7","#ffb273"][k];g.stroke();}
if(i!=null){let r=series[i],x=40+r[0]/last*(w-55);g.strokeStyle="#eee";g.lineWidth=1;g.beginPath();g.moveTo(x,9);g.lineTo(x,h-29);g.stroke();
document.getElementById('readout').textContent=r[0]+" s   ·   "+r[1]+" active   ·   "+r[2]+" submitted   ·   "+r[3]+" refined";}}
plot.onpointermove=e=>chart(Math.round(Math.max(0,Math.min(1,(e.offsetX-40)/(plot.clientWidth-55)))*(series.length-1)));
window.onresize=()=>chart();chart();</script>"""


def region_table(areas):
    if not areas:
        return ""

    def pct(n, d):
        return f"{100*n/d:.1f}%" if d else "—"

    rows = [(r["region"], pct(r["pixels"], r["area"]),
             *(pct(r[k], r["pixels"]) for k in ("l18", "l19", "l20", "l21", "magnified")))
            for r in areas]
    result = table(("Region", "3D coverage", "L18+", "L19+", "L20+", "L21+", "Magnified"), rows)
    return f"""<details><summary style="margin-left:15px">Detail across the view</summary>
        <p>Each region covers one ninth of the screen. The level and magnification columns
        use its visible 3D pixels. Blank sky and terrain are excluded.</p>{result}</details>"""


def gallery(shots):
    if not shots:
        return ""
    panels = []
    for i, s in enumerate(shots):
        cells = [(v["grid"], f'L{v["level"]}', v["atlas"], f'{v["pixels"]:,}') for v in s["visible"]]
        levels = s.get("pixels_by_level", {})
        breakdown = " · ".join(f'{("L"+k) if k.isdigit() else k} {v:,} px' for k, v in levels.items() if v)
        name = escape(s["rgb"])
        other = escape(s["levels"])
        panels.append(f"""<section class="shot" {'hidden' if i<len(shots)-1 else ''}>
        <a href="{name}"><img src="{name}" alt="Captured simulator frame" data-alt="{other}"></a>
        <div class="tools"><strong>Frame {s['frame']}</strong> · {s['coverage_pct']:.2f}% screen coverage ·
        {len(cells)} contributing models · {fmt(s['magnified_pct'], 1)}% of mesh pixels magnified
        <a href="{other}">Level map</a></div>
        <div class="tools">{breakdown or "No classified pixels"}</div>
        {region_table(s.get("regions"))}
        <details><summary style="margin-left:15px">See contributing cells</summary>
        {table(("Grid", "Max level", "Atlas", "Pixels"), cells)}</details></section>""")
    buttons = "".join(f'<option value="{i}" {"selected" if i==len(shots)-1 else ""}>{s["t"]:.2f} s</option>'
                      for i, s in enumerate(shots))
    return f"""<h2>Frame inspection</h2><article>
    <div class="tools"><select id="shot" aria-label="Capture time">{buttons}</select>
    <button id="swap">Show levels</button><div class="legend"><span style="color:#f48c3f">L16</span><span style="color:#f3c93d">L17</span>
    <span style="color:#38a6f6">L18</span><span style="color:#29ca8b">L19</span>
    <span style="color:#cd77f9">L20</span>
    <span style="color:#f84d78">L21</span><span style="color:#45e3e8">L22</span><span style="color:#99a8b5">Mixed, unknown</span></div></div>{''.join(panels)}</article>
    <p>Colors identify the source detail of the visible triangles. Grey marks older mixed models without saved vertex ranges.
    The table shows the maximum level in each model.
    Pixel counts use the depth test at pixel centres. Magnification is estimated from the texture footprint.</p>
    <script>
    const shots=document.querySelectorAll(".shot"),choose=document.getElementById("shot"),swap=document.getElementById("swap");
    choose.onchange=()=>shots.forEach((s,i)=>s.hidden=(i!==Number(choose.value)));
    swap.onclick=()=>{{swap.classList.toggle('sel');swap.textContent=swap.classList.contains('sel')?'Show image':'Show levels';
    shots.forEach(s=>{{let img=s.querySelector('img'),a=img.getAttribute('src');img.src=img.dataset.alt;img.dataset.alt=a;img.parentNode.href=img.src;}})}};
    </script>"""


def report(out, meta):
    w, times, peaks = meta["worker"], meta["timings"], meta["peaks"]
    gpu = meta.get("gpu", {})
    mode = meta["mode"]
    names = {"recorded": "Saved flight · no provider traffic", "fixture": "Procedural geometry · offline",
             "packets": "Generated packets · loopback HTTP/2", "live": "Live provider · current client",
             "locked": "Recorded placements · second graphics pass"}
    camera = "recorded aircraft · reconstructed chase" if meta.get("track", {}).get("aircraft_only") else (
        "recorded camera" if meta.get("track") else meta["route"])
    title = f"{camera.title()}   /   {meta['size'][0]} × {meta['size'][1]}"
    body = f"""<header><div><div class="k">AutoOrtho &nbsp; / &nbsp; Photo Lab</div><h1>{escape(title)}</h1></div>
    <small>{names[mode]}</small></header><p>{meta['frames']:,} frames · {meta['fps']} Hz target ·
    {meta['cadence']} cadence · {meta['pressure']} imagery · {meta['settings']['graphics_budget_mb']} MiB budget ·
    L{meta['settings']['max_level']} ceiling</p>"""
    checked = meta.get("wire_check", {})
    errors = sum(checked.get("failures", {}).values())+checked.get("unmatched", 0)+checked.get("dropped", 0)+checked.get("sequence_gaps", 0)
    from .verify import input_errors
    refs = meta.get("datarefs", {})
    if problems := input_errors(refs):
        body += f'<p class="warn">SDK input contract requires review. {escape(str(problems))}</p>'
    if mode != "locked" and meta.get("ready_start"):
        body += f'<p>The flight clock excluded {fmt(meta.get("setup_s"))} s of worker and endpoint setup.</p>'
        if checked.get("first_frame") != 0:
            body += '<p class="warn">The first frame did not reach the worker. Check the input trace.</p>'
    if meta.get("lock_error"):
        body += f'<p class="warn">Locked replay unavailable. {escape(meta["lock_error"])}</p>'
    if meta.get("locked"):
        body += ('<p><a href="placement-comparison/index.html">Compare recorded placements to the new flight</a> · '
                 '<a href="locked/index.html">Inspect the locked scene</a></p>')
    if proof := meta.get("image_check"):
        count = proof["counts"].get("same_images", 0)
        result = "passed" if proof["identical"] else "differs or is incomplete"
        body += (f'<p><a href="renderer-comparison/index.html">Original vs locked frame verification</a> '
                 f'{result}. {count:,} of {proof["counts"]["total"]:,} images match exactly.</p>')
    if meta.get("image_check_error"):
        body += f'<p class="warn">Original comparison unavailable. {escape(meta["image_check_error"])}</p>'
    if mode == "locked":
        body += ('<p class="warn">This unpaced graphics pass uses the exact recorded object schedule. '
                 'Its timing excludes the live worker. See the <a href="../index.html">current logic run</a>.</p>')
    elif errors or not checked.get("samples"):
        body += f'<p class="warn">Camera verification requires review. {errors} mismatches or dropped samples.</p>'
    if w.get("denied"):
        body += f'<p class="warn">Source stopped. {escape(w.get("message", ""))}</p>'
    if not peaks.get("active"):
        body += '<p class="warn">No instance was positioned during this run.</p>'
    if meta.get("baseline"):
        body += '<p class="warn">Draw calls disabled. The worker, plugin and model uploads remained active.</p>'
    if meta.get("instrumented") and mode != "locked":
        body += '<p class="warn">Continuous readback enabled. Use a separate timing run to measure performance.</p>'
    metrics = [("First placement", fmt(meta["first_s"].get("active"))+" s"),
               ("Peak active", str(peaks.get("active", 0))), ("Swaps", str(meta["swaps"])),
               ("Source calls", str(w.get("requests", 0))),
               ("Draw p95", fmt(times["photo_gpu_ms"].get("p95"), 4)+" ms")]
    body += '<article class="numbers">'+''.join(
        f'<div><small>{k}</small><b>{v}</b></div>' for k, v in metrics)+'</article>'
    if ready := meta.get("readiness"):
        body += f"""<h2>Was the scenery there in time?</h2><p>The same camera ran again with all
        {ready['cells']} reference cells loaded. <b>{fmt(ready['fraction_pct'], 1)}%</b> of reference
        building pixels belonged to cells already visible in the streaming run. Any detail counts.
        <a href="readiness.csv">Frame-by-frame results</a></p>"""
        body += table(("First 95% for one second", "Frames below 95%", "On first appearance", "Late"),
                      [(fmt(ready['sustained_95_s'])+" s", f"{ready['under_95']:,} / {ready['frames']:,}",
                        ready["on_time"], ready["late"])])
        body += f"""<p>First appearance counts each cell once at {ready['threshold']:,} visible
        reference pixels (0.1% of this view). The full-district pass runs separately after streaming.
        <a href="arrivals.csv">Arrival time per cell</a></p>"""
        if "matched_area_pct" in ready:
            body += table(("Matched area", "Never ready", "Dropouts", "Largest late arrival"),
                          [(fmt(ready["matched_area_pct"], 2)+"%", ready["never_ready"],
                            ready["dropouts"], f"{ready['largest_late_entry']:,} px")])
            body += """<p>Matched area caps each cell’s pixel count at its reference area. A dropout
            means a visible cell disappeared while the reference stayed above the threshold.
            The largest late arrival counts reference pixels when an absent cell became visible.
            Different detail can change occlusion in saved scenery.</p>"""
        if detail := ready.get("detail"):
            body += "<h2>Detail across the district</h2>"
            rows = []
            for band, values in (("Whole view", detail), ("Beyond 350 m", ready.get("outer")),
                                 (f"Within {ready.get('near_m', 0):,} m", ready.get("in_range"))):
                if values:
                    rows.append((band, *(fmt(values[key], 2)+"%" if values.get(key) is not None else "—" for key in
                                        ("l17_area_pct", "l18_area_pct", "l19_area_pct", "l20_area_pct",
                                         "majority_l18_pct", "majority_l19_pct")),
                                 fmt(values["sustained_area_s"])+" s" if values["sustained_area_s"] is not None
                                 else "Not reached"))
            body += table(("Reference", "L17+ area", "L18+ area", "L19+ area", "L20+ area",
                           "Cells at L18+", "Cells at L19+", "Time to 80% at L18+"), rows)
            if ready.get("outer"):
                body += "<p>Each distance uses the nearest horizontal edge of a cell on that frame.</p>"
            if ready.get("in_range"):
                body += ("<p>The near radius limits which cells can request L18. The whole view also "
                         "includes cells beyond it. The two distance groups can overlap.</p>")
            body += """<p>Area totals count actual detail pixels up to each cell’s reference size.
            Cells count equally on each frame where they occupy at least 0.1% of the view.
            A cell qualifies when at least half its reference area reaches the level.
            Time to 80% requires both area and cell shares to hold for one second.</p>"""
            if visits := ready.get("visits"):
                body += table(("Visible visits", "L18+ on entry", "Never reached L18+", "Falls below L18+"),
                              [(visits["visits"], visits["on_entry"], visits["never"], visits["losses"])])
                body += """<p>Each uninterrupted appearance above the 0.1% threshold counts as a visit.
                A changing view can expose a coarser side of the same model.
                <a href="visits.csv">Wait for detail by cell and visit</a></p>"""
    if check := meta.get("silhouette"):
        result = "Passed" if check["passed"] else "Incomplete or changed"
        body += f"""<h2>Fixed building coverage</h2><p><b>{result}</b> · {check['compared_frames']:,} adjacent
        frames · {check['visible_swaps']} visible replacements · {check['lost_pixels']:,} lost pixels ·
        {check['unexpected_pixels']:,} unexpected pixels. Aircraft drawing was disabled to isolate the buildings.
        At least one visible replacement is required.</p>"""
    if transitions := meta.get("transitions"):
        body += """<h2>Scenery changes at a fixed camera pose</h2><p>Each placement frame was rendered again
        before and after the change. Counts sum pixels across events. Exposed pixels lose geometry.
        Peak change measures a difference of at least 24/255 in any colour channel as a share of the whole frame.
        A sharper texture or a newly revealed neighbour can also change a pixel.</p>"""
        body += table(("Event", "Count", "Gained", "Exposed", "Finer", "Coarser", "Peak change", "Frame"),
                      [(kind.capitalize(), row["count"], *(f"{row[k]:,}" for k in
                        ("entered", "exposed", "upgraded", "downgraded")),
                        f"{row['peak_pct']:.2f}%", row["peak_frame"] or "—")
                       for kind, row in transitions["groups"].items()])
        body += '<p><a href="transitions.csv">All changes</a>'
        if transitions["peak_images"]:
            body += ' · Largest swap <a href="swap-before.png">before</a> and <a href="swap-after.png">after</a>'
        if transitions["verified"]:
            body += f' · {transitions["verified"]} frame hashes verified'
        body += '</p>'
    if meta.get("mesh_audit"):
        body += '<p><a href="mesh-audit.jsonl">Mesh diagnostics</a> include extra fitting and texture checks. Measure timing separately.</p>'
    if meta.get("repair_recorded"):
        body += """<h2>Saved mesh repairs</h2><p><a href="repairs.json">Repairs to private copies</a>
        cover surviving faces only. Low edges are exposed segments 8 cm to 1.6 m above terrain.
        Their length in plan view is a screening measure. Some edges are intentional.</p>"""
        body += table(("Exports", "Low edges before", "After", "Faces removed", "Faces moved",
                       "Collapsed", "Flipped", "Grew over 3×"),
                      [(f"{r['exports']} L{r['level']} · {'water' if r['wet'] else 'land'}",
                        f"{r['before']:,.1f} m", f"{r['after']:,.1f} m", r["rejected"], r["changed"],
                        r["collapsed"], r["flipped"], r["stretched"]) for r in meta.get("repair_summary", ())])
    if meta.get("frame_hashes"):
        body += "<p>Every resolved RGBA frame was fingerprinted before overlays. Compare two verification runs to find the first changed frame.</p>"
    if (out/"flight.mp4").exists():
        body += '<video controls preload="metadata" src="flight.mp4"></video>'
    body += gallery(meta["captures"])+chart(out, meta["frames"])
    if (out/"pixels.csv").is_file():
        from .delivery import coverage
        body += coverage_plot(coverage(out, meta["frames"], meta["size"]))
    body += '<p>Active tracks XPLM placement. Submitted counts models passing frustum culling. A submitted model can be completely hidden.</p>'
    body += "<h2>Timing in milliseconds</h2>"
    if gpu:
        body += (f'<p>{escape(gpu["device"])} · {gpu["samples"]}× sampling · {gpu["anisotropy"]:.0f}× filtering · '
                 f'{gpu["timer_bits"]}-bit OpenGL timer · {gpu["skipped"]} skipped queries</p>')
    labels = {"loop_ms": "SDK callback CPU", "frame_ms": "Frame interval", "photo_cpu_ms": "Photo submission CPU",
              "photo_gpu_ms": "Photo draw GPU", "base_gpu_ms": "Terrain + aircraft GPU",
              "upload_cpu_ms": "Upload CPU", "upload_gpu_ms": "Upload GPU", "parse_ms": "OBJ8 + DDS read",
              "load_ms": "Request to load callback", "readback_ms": "Capture readback"}
    body += table(("Stage", "Samples", "Median", "p95", "p99", "Max"),
                  [(labels[k], v["n"], *(fmt(v.get(f), 5) for f in ("p50", "p95", "p99", "max")))
                   for k, v in times.items() if v["n"]])
    body += (f'<p>Frame and draw rows exclude the first {meta["warmup"]} s and capture frames plus 250 ms. '
             'Photo GPU samples require a submitted mesh. Upload and load rows include startup. '
             'These are local OpenGL measurements. X-Plane rendering, scheduling and total frame impact require in-simulator validation.</p>')
    if flow := meta.get("delivery"):
        body += delivery_table(flow)
    body += '<div class="grid"><section><h2>Worker</h2>'
    body += table(("Counter", "Value"), [
        ("HTTP/2 responses", w.get("http2_responses", 0)), ("Peak streams", w.get("stream_peak", 0)),
        ("Received bytes", f'{w.get("source_bytes", 0):,}'), ("Reused assets", w.get("reused", 0)),
        ("Worker errors", w.get("errors", 0)), ("Late or absent terrain", w.get("probes_missed", 0)),
        ("Refinement attempts", w.get("detail_promotions", 0)), ("Turn holds", w.get("turns", 0)),
        ("Network wait (s)", w.get("wait_network_s", 0)), ("Credit wait (s)", w.get("wait_credit_s", 0)),
        ("CPU wait (s)", w.get("wait_cpu_s", 0)), ("Disk wait (s)", w.get("wait_disk_s", 0))])
    body += '</section><section><h2>SDK and scene</h2>'
    body += table(("Counter", "Value"), [
        ("Camera packets matched", f'{checked.get("matched", 0)} / {checked.get("samples", 0)}'),
        ("First camera frame", checked.get("first_frame", "—")),
        ("Packet checks failed", errors),
        ("Datarefs checked", len(refs["registry"]) if refs.get("registry") else "No installed registry"),
        ("SDK errors", meta["sdk"]["errors"]), ("Load requests", meta["sdk"]["loads"]),
        ("Load failures", w.get("load_failures", 0)), ("Invalid models", meta["invalid_models"]),
        ("Duplicate frames", meta["duplicate_frames"]), ("Elevation grids", meta["terrain_cells"]),
        ("Peak triangles submitted", f'{peaks.get("triangles", 0):,}'),
        ("Peak mesh payload (MiB)", fmt(peaks.get("resident_bytes", 0)/1048576, 2)),
        *((f"Peak cells containing L{k}", peaks.get(f"active{k}", 0)) for k in (16, 18, 19, 20, 21, 22))])
    body += "</section></div>"
    if cal := meta.get("calibration"):
        body += "<h2>Calibration against SDK reference</h2>"
        body += table(("Check", "Result"), [
            ("Recorded callbacks", cal["frames"]), ("Paired callbacks", cal["paired"]),
            ("Captured projections", cal["lens_frames"]),
            ("Non-empty frames with same model count", f'{cal["same_count"]} / {cal["nonempty"]}'),
            ("Non-empty frames with same asset IDs", f'{cal["same_assets"]} / {cal["nonempty"]}'),
            ("Inconsistent inventories", cal["invalid_inventory"]),
            ("Scheduled reference callbacks", meta["matched_loads"]),
            ("Callbacks ready after target frame", meta.get("late_loads", 0)),
            ("Replayed load failures", meta.get("reference_failures", 0)),
            ("Reference load p95 (ms)", fmt(cal["load_ms"].get("p95"))),
            ("Approximate reference GPU p95, entire frame (ms)", fmt(cal["gpu_approx_ms"].get("p95")))])
        body += "<p>Reference GPU data is the optional simulator-wide estimate. It cannot isolate photogrammetry. The mock records no such estimate.</p>"
        if cal["buffer_full"]:
            body += '<p class="warn">The reference reached its memory limit and covers only part of the flight.</p>'
    files = [("frames.csv", "Frames"), ("objects.jsonl", "Object events"), ("worker.jsonl", "Worker events"),
             ("status.jsonl", "Status"), ("views.csv", "Camera packets"), ("summary.json", "Summary"), ("inventory.json", "Inputs"),
             ("pixels.csv", "Pixel counts"), ("worker.log", "Worker log"), ("calibration.csv", "Reference comparison"),
             ("delivery.csv", "Delivery times")]
    files.extend((p.name, "SDK reference") for p in out.glob("flight-*.aoref"))
    body += "<nav>"+"".join(f'<a href="{f}">{label}</a>' for f, label in files if (out/f).is_file())+"</nav>"
    body += f'<footer>Source <code>{meta["code"]["photogrammetry"][:12]}</code> · native <code>{meta["native"][:12]}</code> · lab <code>{meta["code"]["lab"][:12]}</code></footer>'
    (out/"index.html").write_text(doc(title, body), encoding="utf-8")


def delivery_table(flow):
    labels = {"terrain": "Terrain grid, request to reply", "download": "Receive stage, including waits",
              "http": "HTTP transfer", "wait": "Resource wait while receiving", "local": "Local receive work",
              "convert": "Mesh conversion", "catalog": "Ready to SDK request", "placement": "SDK request to placement",
              "visibility": "Placement to first visible pixel"}
    body = (f'<h2>Scenery delivery</h2><p>{flow["requested"]} load requests · {flow["placed"]} placements · '
            f'{flow["submitted"]} submitted at least once')
    if flow["visible"] is not None:
        body += f' · {flow["visible"]} contributed pixels'
    body += ' · <a href="delivery.csv">Individual load history</a></p>'
    body += table(("Stage (ms)", "Samples", "Median", "p95", "Max"),
                  [(label, v["n"], *(fmt(v[k]) for k in ("p50", "p95", "max")))
                   for k, label in labels.items() if (v := flow["intervals"].get(k))])
    if flow.get("grants"):
        title = " · ".join(f"{n} {escape(k)}" for k, n in flow["grants"].items())
        body += (f'<p><b>Plugin upload decisions</b> &nbsp; {title}. '
                 f'The worker granted {flow["granted_bytes"]/1048576:.2f} MiB of texture allowance.</p>')
    return body+('<p>Only completed observations contribute. One terrain grid can support several upgrades. '
                 'Delivery and visibility are measured at frame boundaries. A camera turn can delay visibility. '
                 'The receive stage includes HTTP and waits, and work on different models can overlap.</p>')


def coverage_plot(data):
    if not data:
        return ""
    data = [[*r[:2], 0, *r[2:]] if len(r) == 6 else r for r in data]
    return """<h2>Visible detail across the flight</h2><article><div class="tools legend">
    <span style="color:#f48c3f">L16</span><span style="color:#f3c93d">L17</span><span style="color:#38a6f6">L18</span>
    <span style="color:#29ca8b">L19</span><span style="color:#cd77f9">L20</span>
    <span style="color:#f84d78">L21</span><span style="color:#45e3e8">L22</span>
    <span style="color:#99a8b5">Mixed</span><span id="fraction"></span></div>
    <canvas id="coverage"></canvas></article>
    <p>Fraction of the viewport covered by mesh pixels after the depth test. Long flights use frame averages.</p>
    <script>(()=>{const data="""+json.dumps(data, separators=(",", ":"))+""";
    const c=document.getElementById('coverage'),ctx=c.getContext('2d'),read=document.getElementById('fraction');
    const colors=["#f48c3f","#f3c93d","#38a6f6","#29ca8b","#cd77f9","#f84d78","#45e3e8","#99a8b5"];
    const end=Math.max(.001,data[data.length-1][0]);
    function draw(t){
      const w=c.clientWidth,h=c.clientHeight,d=devicePixelRatio||1;
      c.width=w*d;c.height=h*d;ctx.scale(d,d);
      ctx.fillStyle="#b5c8dd";ctx.font="12px Segoe UI";ctx.strokeStyle="#25374b";
      for(let j=0;j<=4;j++){let y=12+(h-44)*j/4;ctx.beginPath();ctx.moveTo(48,y);ctx.lineTo(w-18,y);ctx.stroke();
        ctx.fillText((100-j*25)+"%",6,y+4);ctx.fillText((j*end/4).toFixed(1)+" s",36+(w-91)*j/4,h-9);}
      const x=r=>48+(w-66)*r[0]/end,y=p=>h-32-p*(h-44)/100;
      for(let j=data[0].length-1;j>0;j--){ctx.beginPath();ctx.moveTo(48,y(0));
        for(const r of data)ctx.lineTo(x(r),y(r.slice(1,j+1).reduce((v,n)=>v+n,0)));
        ctx.lineTo(w-18,y(0));ctx.fillStyle=colors[j-1];ctx.fill();}
      if(t!=null){const r=data.reduce((a,b)=>Math.abs(x(a)-t)<Math.abs(x(b)-t)?a:b);
        ctx.beginPath();ctx.moveTo(x(r),12);ctx.lineTo(x(r),h-32);ctx.strokeStyle="#fff";ctx.stroke();
        read.textContent=r[0]+" s    ·    "+r.slice(1).map(n=>n.toFixed(2)+"%").join("    /    ");}
    }
    c.onpointermove=e=>draw(e.offsetX);window.addEventListener("resize",()=>draw());draw();
    })();</script>"""
