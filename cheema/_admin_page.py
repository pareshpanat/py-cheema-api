"""The admin dashboard page behind ``app.add_actuator(include=["admin", ...])``.

One static HTML page with its CSS and script inline, built once and served as fixed bytes. It
holds no data: everything it shows comes from the actuator's own endpoints, which keep their
``auth`` check. The page asks for one small summary every few seconds while it is open and
visible, keeps its charts' history in the browser (a fixed 60 points), and stops asking when
the tab is hidden or nobody has touched it for 30 minutes. Other views load only when opened.
"""

from __future__ import annotations

import base64
import hashlib

_CSS = """
:root{--bg:#f6f7f9;--panel:#fff;--text:#1d2330;--muted:#677084;--line:#e3e6ec;--accent:#3b6fd8;--up:#1f8a4c;--down:#c73a3a;--warn:#b7791f}
@media (prefers-color-scheme:dark){:root{--bg:#14171d;--panel:#1c2028;--text:#e6e9ef;--muted:#99a1b3;--line:#2c323d;--accent:#7aa2f7;--up:#4cc38a;--down:#f07178;--warn:#e0af68}}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:var(--bg);color:var(--text)}
header{display:flex;flex-wrap:wrap;gap:12px;align-items:center;padding:12px 20px;background:var(--panel);border-bottom:1px solid var(--line)}
header h1{font-size:17px;margin:0 8px 0 0}header .sp{flex:1}
.badge{display:inline-block;padding:2px 9px;border-radius:10px;font-size:12px;font-weight:600;color:#fff;background:var(--muted)}
.UP{background:var(--up)}.DOWN{background:var(--down)}.OUT_OF_SERVICE,.UNKNOWN{background:var(--warn)}
.muted{color:var(--muted)}button,select,input{font:inherit;color:inherit;background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:4px 10px}
button{cursor:pointer}button:hover{border-color:var(--accent)}
nav{display:flex;flex-wrap:wrap;gap:4px;padding:8px 20px;background:var(--panel);border-bottom:1px solid var(--line)}
nav button{border:0;border-bottom:2px solid transparent;border-radius:0}nav button.on{border-bottom-color:var(--accent);color:var(--accent)}
main{padding:16px 20px;max-width:1280px}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:12px;margin-bottom:16px}
.tile,.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:12px}
.tile .v{font-size:22px;font-weight:600}.tile .k{color:var(--muted);font-size:12px}
.charts{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:12px;margin-bottom:16px}
canvas{width:100%;height:90px;display:block}
table{width:100%;border-collapse:collapse;background:var(--panel)}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:12px}td.n{text-align:right;font-variant-numeric:tabular-nums}
pre{white-space:pre-wrap;word-break:break-all;font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;margin:0}
.bar{height:8px;background:var(--accent);border-radius:4px;min-width:2px}
.row{display:flex;gap:8px;align-items:center;margin-bottom:10px;flex-wrap:wrap}
.err{color:var(--down)}h2{font-size:15px;margin:18px 0 8px}
"""

_SCRIPT = r"""
(function(){
"use strict";
var TOKEN_KEY="cheema-admin-token",HISTORY=60,IDLE_MS=30*60*1000;
var state={data:null,timer:null,paused:false,hist:{cpu:[],rss:[],rps:[]},prev:null,view:"overview",lastTouch:Date.now(),refresh:5};
function $(id){return document.getElementById(id)}
function el(tag,attrs){var e=document.createElement(tag),i,k;if(attrs){for(k in attrs){if(k==="text")e.textContent=attrs[k];else if(k==="cls")e.className=attrs[k];else if(k.slice(0,2)==="on")e.addEventListener(k.slice(2),attrs[k]);else e.setAttribute(k,attrs[k]);}}
for(i=2;i<arguments.length;i++){var c=arguments[i];if(c==null)continue;e.appendChild(typeof c==="object"?c:document.createTextNode(String(c)));}return e}
function clear(n){while(n.firstChild)n.removeChild(n.firstChild);return n}
function bytes(n){if(n==null)return"—";var u=["B","KB","MB","GB","TB"],i=0;while(n>=1024&&i<u.length-1){n/=1024;i++}return n.toFixed(i?1:0)+" "+u[i]}
function dur(s){if(s==null)return"—";s=Math.floor(s);var d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return(d?d+"d ":"")+(d||h?h+"h ":"")+m+"m "+(s%60)+"s"}
function num(n,d){return n==null?"—":Number(n).toFixed(d||0)}
function headers(){var h={"Accept":"application/json"},t=sessionStorage.getItem(TOKEN_KEY);if(t)h["Authorization"]="Bearer "+t;return h}
function get(path){return fetch(path,{headers:headers(),credentials:"same-origin",cache:"no-store"}).then(function(r){if(r.status===401||r.status===403){showLogin(r.status);throw new Error("unauthorized")}if(!r.ok&&r.status!==503)throw new Error("HTTP "+r.status);return r.json()})}
function showLogin(status){stop();var box=clear($("main"));var input=el("input",{type:"password",placeholder:"Bearer token",autocomplete:"off",size:"40"});
box.appendChild(el("div",{cls:"card"},el("p",{text:status===403?"This account can't open the dashboard.":"Sign in to see the dashboard. Requests use your session cookie, or this token as a Bearer header."}),
el("div",{cls:"row"},input,el("button",{text:"Use token",onclick:function(){if(input.value){sessionStorage.setItem(TOKEN_KEY,input.value)}start()}}),el("button",{text:"Retry",onclick:start}))))}
function touch(){state.lastTouch=Date.now();if(state.idle){state.idle=false;start()}}
function stop(){if(state.timer){clearTimeout(state.timer);state.timer=null}}
function schedule(){stop();if(state.paused||document.hidden||state.view!=="overview")return;if(Date.now()-state.lastTouch>IDLE_MS){state.idle=true;$("live").textContent="Paused while idle. Move the mouse to resume.";return}
state.timer=setTimeout(poll,state.refresh*1000)}
function poll(){get("admin/data").then(function(d){state.data=d;if(d.refresh_seconds&&!state.userRefresh)state.refresh=d.refresh_seconds;record(d);renderHeader(d);if(!state.navReady)buildNav();if(state.view==="overview")renderOverview(d);$("live").textContent="Updated "+new Date().toLocaleTimeString();schedule()})
.catch(function(e){if(e.message!=="unauthorized"){$("live").textContent="Couldn't load: "+e.message;schedule()}})}
function start(){stop();buildNav();if(state.view==="overview")poll();else openView(state.view)}
function record(d){var p=d.process||{},cpu=(p.cpu_user_seconds||0)+(p.cpu_system_seconds||0),req=(d.http||{}).requests_total,now=d.time;
if(state.prev&&now>state.prev.t){var dt=now-state.prev.t;push("cpu",Math.max(0,(cpu-state.prev.cpu)/dt*100));if(req!=null&&state.prev.req!=null)push("rps",Math.max(0,(req-state.prev.req)/dt))}
if(p.rss_bytes!=null)push("rss",p.rss_bytes);state.prev={t:now,cpu:cpu,req:req}}
function push(k,v){var a=state.hist[k];a.push(v);if(a.length>HISTORY)a.shift()}
function spark(canvas,values,fmt){var dpr=window.devicePixelRatio||1,w=canvas.clientWidth||300,h=canvas.clientHeight||90;canvas.width=w*dpr;canvas.height=h*dpr;var c=canvas.getContext("2d");c.scale(dpr,dpr);c.clearRect(0,0,w,h);
if(!values.length)return;var max=Math.max.apply(null,values)||1,style=getComputedStyle(document.documentElement);c.strokeStyle=style.getPropertyValue("--accent");c.lineWidth=1.5;c.beginPath();
values.forEach(function(v,i){var x=values.length<2?w:i*(w/(HISTORY-1)),y=h-4-(v/max)*(h-18);if(i)c.lineTo(x,y);else c.moveTo(x,y)});c.stroke();c.fillStyle=style.getPropertyValue("--muted");c.font="11px system-ui";c.fillText("max "+fmt(max),4,11)}
function renderHeader(d){var a=d.app||{};$("title").textContent=(a.title||"App")+" "+(a.version||"");$("status").textContent=d.status||"UNKNOWN";$("status").className="badge "+(d.status||"UNKNOWN");
$("uptime").textContent="up "+dur(d.uptime_seconds)+(d.profiles&&d.profiles.length?" · profiles "+d.profiles.join(", "):"");document.title=(a.title||"App")+" admin"}
function tile(k,v){return el("div",{cls:"tile"},el("div",{cls:"k",text:k}),el("div",{cls:"v",text:v}))}
function last(a){return a.length?a[a.length-1]:null}
function renderOverview(d){var m=clear($("main")),p=d.process||{},h=d.http||{},s=h.requests_by_status||{},errors=0;Object.keys(s).forEach(function(k){if(k.charAt(0)==="5")errors+=s[k]});
m.appendChild(el("div",{cls:"tiles"},tile("CPU",num(last(state.hist.cpu),1)+" %"),tile("Memory (RSS)",bytes(p.rss_bytes)),tile("Threads",num(p.threads)),tile("Open files",num(p.open_fds)),
tile("Requests",num(h.requests_total)),tile("Server errors",h.requests_total==null?"—":String(errors)),tile("In flight",num(h.inflight)),tile("Requests/s",num(last(state.hist.rps),1))));
var charts=el("div",{cls:"charts"});[["CPU %","cpu",function(v){return v.toFixed(1)+" %"}],["Memory","rss",bytes],["Requests per second","rps",function(v){return v.toFixed(1)}]].forEach(function(c){var cv=el("canvas");charts.appendChild(el("div",{cls:"card"},el("div",{cls:"muted",text:c[0]}),cv));setTimeout(function(){spark(cv,state.hist[c[1]],c[2])},0)});m.appendChild(charts);
if(h.requests_total==null)m.appendChild(el("p",{cls:"muted",text:"Add PrometheusMiddleware to the app to see request counts and timings."}));
if(h.routes&&h.routes.length){m.appendChild(el("h2",{text:"Busiest routes"}));var t=el("table",null,el("tr",null,el("th",{text:"Route"}),el("th",{text:"Requests"}),el("th",{text:"Mean"})));
h.routes.forEach(function(r){t.appendChild(el("tr",null,el("td",{text:r.route}),el("td",{cls:"n",text:r.count}),el("td",{cls:"n",text:(r.mean_seconds*1000).toFixed(1)+" ms"})))});m.appendChild(t)}
var comp=d.components||{};if(Object.keys(comp).length){m.appendChild(el("h2",{text:"Health"}));var ht=el("table");Object.keys(comp).forEach(function(k){ht.appendChild(el("tr",null,el("td",{text:k}),el("td",null,el("span",{cls:"badge "+comp[k],text:comp[k]}))))});m.appendChild(ht)}
["databases","job_queues","brokers"].forEach(function(k){if(d[k]&&Object.keys(d[k]).length){m.appendChild(el("h2",{text:k.replace("_"," ")}));m.appendChild(el("div",{cls:"card"},el("pre",{text:JSON.stringify(d[k],null,2)})))}})}
function table(rows,cols,filter){var t=el("table"),hr=el("tr");cols.forEach(function(c){hr.appendChild(el("th",{text:c[0]}))});t.appendChild(hr);var shown=0;
rows.forEach(function(r){if(filter&&JSON.stringify(r).toLowerCase().indexOf(filter)<0)return;if(shown++>=300)return;var tr=el("tr");cols.forEach(function(c){var v=c[1](r);tr.appendChild(typeof v==="object"&&v?el("td",null,v):el("td",{text:v==null?"":String(v)}))});t.appendChild(tr)});
var wrap=el("div",null,t);if(shown>300)wrap.appendChild(el("p",{cls:"muted",text:"Showing 300 of "+shown+". Type to filter."}));return wrap}
function filtered(render){var m=clear($("main")),input=el("input",{placeholder:"Filter",size:"30"}),out=el("div");m.appendChild(el("div",{cls:"row"},input,el("button",{text:"Reload",onclick:function(){openView(state.view)}})));m.appendChild(out);
function draw(){clear(out).appendChild(render(input.value.toLowerCase()))}input.addEventListener("input",draw);draw()}
var VIEWS={
health:function(){return get("health").then(function(d){var rows=[];(function walk(prefix,c){Object.keys(c||{}).forEach(function(k){var v=c[k];rows.push({name:prefix+k,status:v.status,details:v.details});if(v.components)walk(prefix+k+".",v.components)})})("",d.components);
filtered(function(f){return table(rows,[["Component",function(r){return r.name}],["Status",function(r){return el("span",{cls:"badge "+r.status,text:r.status})}],["Details",function(r){return r.details?el("pre",{text:JSON.stringify(r.details)}):""}]],f)})})},
metrics:function(){return get("metrics").then(function(d){clear($("main")).appendChild(el("div",{cls:"card"},el("pre",{text:JSON.stringify(d,null,2)})))})},
loggers:function(){return get("loggers").then(function(d){var rows=Object.keys(d.loggers).map(function(k){return{name:k,configured:d.loggers[k].configuredLevel,effective:d.loggers[k].effectiveLevel}});
filtered(function(f){return table(rows,[["Logger",function(r){return r.name}],["Effective",function(r){return r.effective}],["Level",function(r){var s=el("select");s.appendChild(el("option",{value:"",text:"(inherit)"}));d.levels.forEach(function(l){var o=el("option",{value:l,text:l});if(r.configured===l)o.selected=true;s.appendChild(o)});
s.addEventListener("change",function(){var h=headers();h["Content-Type"]="application/json";fetch("loggers/"+encodeURIComponent(r.name),{method:"POST",headers:h,credentials:"same-origin",body:JSON.stringify({configuredLevel:s.value||null})}).then(function(x){if(!x.ok)alert("Couldn't change the level: HTTP "+x.status);openView("loggers")})});return s}]],f)})})},
env:function(){return get("env").then(function(d){var rows=[];Object.keys(d.config||{}).forEach(function(k){rows.push({key:k,value:d.config[k].value,source:d.config[k].source})});Object.keys(d.environment||{}).forEach(function(k){rows.push({key:k,value:d.environment[k],source:"environment"})});
filtered(function(f){var w=el("div");w.appendChild(el("p",{cls:"muted",text:"Profiles: "+((d.activeProfiles||[]).join(", ")||"none")+(d.configFiles&&d.configFiles.length?" · files: "+d.configFiles.join(", "):"")}));
w.appendChild(table(rows,[["Key",function(r){return r.key}],["Value",function(r){return el("pre",{text:typeof r.value==="string"?r.value:JSON.stringify(r.value)})}],["Source",function(r){return r.source}]],f));return w})})},
mappings:function(){return get("mappings").then(function(d){filtered(function(f){return table(d.routes,[["Method",function(r){return r.method}],["Path",function(r){return r.path}],["Name",function(r){return r.name}],["Handler",function(r){return r.handler}]],f)})})},
startup:function(){return get("startup").then(function(d){var m=clear($("main")),steps=d.steps||[],max=Math.max.apply(null,steps.map(function(s){return s.seconds}).concat([0.000001]));m.appendChild(el("p",{text:"Startup took "+num(d.startup_seconds,3)+" s"}));
m.appendChild(table(steps,[["Step",function(r){return r.step}],["Seconds",function(r){return r.seconds.toFixed(4)}],["",function(r){var b=el("div",{cls:"bar"});b.style.width=Math.max(1,r.seconds/max*100)+"%";return b}]]))})},
scheduledtasks:function(){return get("scheduledtasks").then(function(d){var rows=[];Object.keys(d.schedulers||{}).forEach(function(n){(d.schedulers[n].jobs||[]).forEach(function(j){rows.push(j)})});var m=clear($("main"));if(!rows.length){m.appendChild(el("p",{cls:"muted",text:"No scheduled jobs."}));return}
function when(v){return v?new Date(v).toLocaleString():"—"}
m.appendChild(table(rows,[["Job",function(j){return j.name}],["Schedule",function(j){var t=j.trigger||{};return t.type==="cron"?t.expression+" ("+t.timezone+")":t.type==="every"?"every "+t.seconds+" s":t.type}],["Next run",function(j){return when(j.next_run)}],["Last run",function(j){return when(j.last_run)}],["Status",function(j){return j.paused?"paused":j.running?"running":(j.last_status||"—")}],["Runs",function(j){return j.runs}],["Failures",function(j){return j.failures}],["Skipped",function(j){return j.skipped}],["Last error",function(j){return j.last_error||""}]]))})},
circuitbreakers:function(){return get("circuitbreakers").then(function(d){var m=clear($("main")),cb=d.circuitBreakers||{},bh=d.bulkheads||{},cbr=Object.keys(cb).map(function(k){return cb[k]}),bhr=Object.keys(bh).map(function(k){return bh[k]});if(!cbr.length&&!bhr.length){m.appendChild(el("p",{cls:"muted",text:"No circuit breakers or bulkheads."}));return}
if(cbr.length){m.appendChild(el("h2",{text:"Circuit breakers"}));m.appendChild(table(cbr,[["Name",function(b){return b.name}],["State",function(b){return el("span",{cls:"badge "+(b.state==="closed"?"UP":b.state==="open"?"DOWN":"UNKNOWN"),text:b.state.replace("_"," ")})}],["Failures in a row",function(b){return b.consecutive_failures+" of "+b.failure_threshold}],["Retry in",function(b){return b.state==="open"?num(b.retry_after,1)+" s":"—"}],["Successful",function(b){return b.calls.successful}],["Failed",function(b){return b.calls.failed}],["Rejected",function(b){return b.calls.rejected}],["Last error",function(b){return b.last_error||""}]]))}
if(bhr.length){m.appendChild(el("h2",{text:"Bulkheads"}));m.appendChild(table(bhr,[["Name",function(h){return h.name}],["Running",function(h){return h.active+" of "+h.max_concurrent}],["Peak",function(h){return h.peak}],["Accepted",function(h){return h.calls.accepted}],["Rejected",function(h){return h.calls.rejected}]]))}})},
features:function(){return get("features").then(function(d){var f=d.features||{},rows=Object.keys(f).map(function(k){return f[k]}),m=clear($("main"));if(!rows.length){m.appendChild(el("p",{cls:"muted",text:"No feature flags."}));return}
function send(n,b){var h=headers();h["Content-Type"]="application/json";fetch("features/"+encodeURIComponent(n),{method:"POST",headers:h,credentials:"same-origin",body:JSON.stringify(b)}).then(function(x){if(!x.ok)alert("Couldn't change the flag: HTTP "+x.status);openView("features")})}
m.appendChild(table(rows,[["Flag",function(r){return r.name}],["State",function(r){var part=r.enabled&&r.rollout!==null&&r.rollout<100;return el("span",{cls:"badge "+(part?"UNKNOWN":r.enabled?"UP":"DOWN"),text:part?num(r.rollout,0)+"%":r.enabled?"on":"off"})}],["Set by",function(r){return r.source}],["Description",function(r){return r.description||""}],["",function(r){var w=el("div",{cls:"row"});w.appendChild(el("button",{text:"On",onclick:function(){send(r.name,{enabled:true,rollout:100})}}));w.appendChild(el("button",{text:"Off",onclick:function(){send(r.name,{enabled:false})}}));if(r.source==="override")w.appendChild(el("button",{text:"Undo",onclick:function(){send(r.name,{enabled:null,rollout:null})}}));return w}]]))})},
auditevents:function(){return get("auditevents?limit=200").then(function(d){var m=clear($("main")),ev=d.events||[];if(!d.searchable&&!ev.length){m.appendChild(el("p",{cls:"muted",text:"No audit log with a searchable store."}));return}if(!ev.length){m.appendChild(el("p",{cls:"muted",text:"No audit events yet."}));return}filtered(function(q){return table(ev,[["Time",function(e){return e.time.replace("T"," ").slice(0,19)}],["Action",function(e){return e.action}],["Actor",function(e){return e.actor||""}],["Target",function(e){return e.target==null?"":String(e.target)}],["Outcome",function(e){return el("span",{cls:"badge "+(e.outcome==="success"?"UP":e.outcome==="denied"?"DOWN":"UNKNOWN"),text:e.outcome})}],["Path",function(e){return e.path?(e.method||"")+" "+e.path:""}]],q)})})},migrations:function(){return get("migrations").then(function(d){var m=clear($("main")),rows=d.migrations||[];if(d.error){m.appendChild(el("p",{cls:"muted",text:d.error}));return}if(!rows.length){m.appendChild(el("p",{cls:"muted",text:"No versioned migrations."}));return}m.appendChild(el("p",{text:"Current version: "+(d.current_version==null?"none":"V"+d.current_version)}));m.appendChild(table(rows,[["Version",function(r){return "V"+r.version}],["Name",function(r){return r.name.replace(/_/g," ")}],["State",function(r){return el("span",{cls:"badge "+(r.state==="applied"?"UP":r.state==="pending"?"UNKNOWN":"DOWN"),text:r.state})}],["Applied",function(r){return r.applied_at?r.applied_at.replace("T"," ").slice(0,19):""}],["Took",function(r){return r.duration_ms==null?"":r.duration_ms+" ms"}],["Undo",function(r){return r.reversible?"yes":"no"}]]))})},threaddump:function(){var m=clear($("main"));m.appendChild(el("div",{cls:"row"},el("button",{text:"Take a thread dump",onclick:function(){get("threaddump").then(function(d){var out=el("div");(d.threads||[]).forEach(function(t){out.appendChild(el("h2",{text:t.name+(t.daemon?" (daemon)":"")}));out.appendChild(el("div",{cls:"card"},el("pre",{text:(t.stack||[]).join("")})))});
(d.tasks||[]).forEach(function(t){out.appendChild(el("h2",{text:"task "+t.name}));out.appendChild(el("div",{cls:"card"},el("pre",{text:(t.stack||[]).join("")})))});m.appendChild(out)})}})),el("p",{cls:"muted",text:"A dump is taken only when you ask for one."}));return Promise.resolve()}
};
var LABELS={overview:"Overview",health:"Health",metrics:"Metrics",loggers:"Loggers",env:"Environment",mappings:"Routes",startup:"Startup",scheduledtasks:"Scheduled",circuitbreakers:"Breakers",features:"Features",auditevents:"Audit",migrations:"Migrations",threaddump:"Threads"};
function buildNav(){var nav=clear($("nav")),eps=(state.data&&state.data.endpoints)||[];state.navReady=!!state.data;Object.keys(LABELS).forEach(function(k){if(k!=="overview"&&eps.indexOf(k)<0)return;nav.appendChild(el("button",{text:LABELS[k],cls:state.view===k?"on":"",onclick:function(){openView(k)}}))})}
function openView(k){state.view=k;buildNav();stop();if(k==="overview"){if(state.data)renderOverview(state.data);poll();return}clear($("main")).appendChild(el("p",{cls:"muted",text:"Loading…"}));
VIEWS[k]().catch(function(e){if(e.message!=="unauthorized")clear($("main")).appendChild(el("p",{cls:"err",text:"Couldn't load: "+e.message}))})}
$("pause").addEventListener("click",function(){state.paused=!state.paused;this.textContent=state.paused?"Resume":"Pause";if(state.paused){stop();$("live").textContent="Paused"}else poll()});
$("every").addEventListener("change",function(){state.userRefresh=true;state.refresh=Number(this.value);schedule()});
$("signout").addEventListener("click",function(){sessionStorage.removeItem(TOKEN_KEY);start()});
document.addEventListener("visibilitychange",function(){if(document.hidden)stop();else if(state.view==="overview"&&!state.paused)poll()});
["mousemove","keydown","click","touchstart"].forEach(function(e){document.addEventListener(e,touch,{passive:true})});
start();
})();
"""

_BODY = """<header><h1 id="title">Admin</h1><span id="status" class="badge">…</span><span id="uptime" class="muted"></span><span class="sp"></span>
<span id="live" class="muted"></span><select id="every" aria-label="Refresh every"><option value="2">2 s</option><option value="5" selected>5 s</option><option value="10">10 s</option><option value="30">30 s</option></select>
<button id="pause">Pause</button><button id="signout" title="Forget the token in this tab">Forget token</button></header>
<nav id="nav"></nav><main id="main"><p class="muted">Loading…</p></main>"""


def _hash(text: str) -> str:
    return "sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii")


HTML = (
    '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
    '<meta name="robots" content="noindex"><title>Admin</title>'
    f"<style>{_CSS}</style></head><body>{_BODY}<script>{_SCRIPT}</script></body></html>"
).encode("utf-8")

#: Only this page's own inline style and script run; it may fetch from its own origin only.
CSP = (
    f"default-src 'none'; style-src '{_hash(_CSS)}'; script-src '{_hash(_SCRIPT)}'; "
    "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

ETAG = '"' + hashlib.sha256(HTML).hexdigest()[:20] + '"'
