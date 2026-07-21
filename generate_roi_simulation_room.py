import json, sys, os

HTML_TPL = r'''<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="UTF-8"><title>ROI坐标拾取工具 - SimulationRoom</title>
<style>
*{margin:0;padding:0;box-sizing:border-box}
body{background:#1a1a2e;color:#e0e0e0;font-family:system-ui,sans-serif;min-height:100vh}
.header{background:#16213e;padding:10px 18px;display:flex;align-items:center;gap:10px;border-bottom:2px solid #0f3460}
.header h1{font-size:16px;color:#e94560}
.btn{background:#0f3460;color:#e0e0e0;border:none;padding:7px 14px;border-radius:5px;cursor:pointer;font-size:13px;transition:background .2s}
.btn:hover{background:#1a4a8a}
.btn-primary{background:#e94560}.btn-primary:hover{background:#c73650}
.btn-success{background:#2ecc71}.btn-success:hover{background:#27ae60}
.btn-warn{background:#e67e22}.btn-warn:hover{background:#d35400}
.info-bar{background:#16213e;padding:8px 18px;display:flex;align-items:center;gap:14px;font-size:12px;border-bottom:1px solid #0f3460}
.info-bar .lbl{color:#888}.info-bar .val{color:#e94560;font-weight:600;font-family:monospace}
.main{display:flex;height:calc(100vh - 112px)}
.canvas-wrap{flex:1;overflow:auto;background:#0d1b2a;cursor:crosshair}
.sidebar{width:320px;background:#16213e;padding:12px;overflow-y:auto;border-left:2px solid #0f3460;display:flex;flex-direction:column;gap:8px}
.sidebar h3{font-size:12px;color:#e94560;border-bottom:1px solid #0f3460;padding-bottom:3px;margin-bottom:4px}
.step-list{display:flex;flex-direction:column;gap:2px;max-height:35vh;overflow-y:auto}
.step-item{background:#0d1b2a;padding:5px 8px;border-radius:3px;font-size:11px;cursor:pointer;display:flex;justify-content:space-between;align-items:center}
.step-item:hover{background:#1a2a4a}
.step-item.active{border-left:3px solid #e94560;background:#1a2a4a}
.step-item.done{border-left:3px solid #2ecc71}
.step-name{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.step-coord{font-family:monospace;font-size:10px;min-width:100px;text-align:right}
.step-coord.pending{color:#e94560}.step-coord:not(.pending){color:#2ecc71}
.hl-box{background:#1a3a1a;padding:8px;border-radius:4px;color:#2ecc71;font-size:15px;text-align:center;border:1px solid #2ecc71;font-family:monospace;word-break:break-all}
.coord-detail{font-size:11px;color:#888;margin-top:4px;line-height:1.6}
.detail-row{display:flex;gap:20px}
#exportArea{width:100%;height:90px;background:#0d1b2a;border:1px solid #0f3460;color:#e0e0e0;padding:6px;border-radius:4px;font:11px monospace;resize:vertical}
::-webkit-scrollbar{width:5px}::-webkit-scrollbar-track{background:#0d1b2a}::-webkit-scrollbar-thumb{background:#0f3460;border-radius:3px}
</style></head><body>
<div class=header>
<h1>坐标拾取工具 — SimulationRoom</h1>
<button class=btn onclick="document.getElementById('fi').click()">\u6253\u5f00\u622a\u56fe</button>
<input id=fi type=file accept=image/* style=display:none onchange=loadImage(event)>
<button class="btn btn-success" onclick=copyCoord()>\u590d\u5236\u5750\u6807</button>
<button class=btn onclick=resetSelection()>\u91cd\u7f6e</button>
<button class=btn onclick="s.scale=Math.min(5,s.scale+0.2);uc();r()">\u653e\u5927</button>
<button class=btn onclick="s.scale=Math.max(0.1,s.scale-0.2);uc();r()">\u7f29\u5c0f</button>
<button class=btn onclick=fit()>\u9002\u5e94</button>
<button class="btn btn-warn" onclick=exportJSON()>\u5bfc\u51faJSON</button>
</div>
<div class=info-bar>
<span class=lbl>\u622a\u56fe:</span><span class=val id=fn>-</span>
<span class=lbl>\u5c3a\u5bf8:</span><span class=val id=isz>-</span>
<span class=lbl>\u7f29\u653e:</span><span class=val id=zl>100%</span>
<span style=margin-left:auto class=lbl>ROI:</span><span class=val id=roiText>-</span>
</div>
<div class=main>
<div class=canvas-wrap id=cw><canvas id=mc></canvas></div>
<div class=sidebar>
<h3>\u6b65\u9aa4\u5217\u8868\uff08\u70b9\u51fb\u9009\u62e9\u540e\u6846\u9009\u53d6\u622a\u56fe\u533a\u57df\uff09</h3>
<div class=step-list id=sl></div>
<h3>\u5f53\u524d\u5750\u6807</h3>
<div class=hl-box id=cc>[x, y, w, h]</div>
<div class=coord-detail>
<div class=detail-row><span>\u5de6\u4e0a: (<span id=x1>-</span>, <span id=y1>-</span>)</span><span>\u53f3\u4e0b: (<span id=x2>-</span>, <span id=y2>-</span>)</span></div>
</div>
<h3>\u5bfc\u51fa</h3>
<textarea id=exportArea readonly placeholder="\u70b9\u51fb\u5bfc\u51faJSON..."></textarea>
<div style=display:flex;gap:6px;margin-top:4px>
<button class="btn btn-primary" onclick=exportJSON()>\u5bfc\u51faJSON</button>
<button class="btn btn-success" onclick=copyExport()>\u4e00\u952e\u590d\u5236</button>
</div>
<p style="font-size:10px;color:#666;margin-top:4px">Enter\u786e\u8ba4  C\u590d\u5236  R\u91cd\u7f6e  \u6eda\u8f6e\u7f29\u653e  Shift+\u62d6\u52a8\u5e73\u79fb</p>
</div>
</div>
<script>
var PIPELINE = __PIPELINE_JSON__;
var STEPS = __STEPS_JSON__;

var s={img:null,scale:1,ox:10,oy:10,x1:null,y1:null,x2:null,y2:null,drag:false,sel:false,coords:__INITIAL_COORDS__,fn:""};
var c,ctx,co;
var d = function(id){return document.getElementById(id)};
function init(){
 c=d("mc");ctx=c.getContext("2d");co=d("cw");
 c.onmousedown=function(e){var r=c.getBoundingClientRect(),mx=e.clientX-r.left,my=e.clientY-r.top;if(e.shiftKey){s.drag=true;s.dx=mx-s.ox;s.dy=my-s.oy;return}s.sel=true;s.sx=mx;s.sy=my;s.x1=mx;s.y1=my;s.x2=mx;s.y2=my};
 c.onmousemove=function(e){var r=c.getBoundingClientRect(),mx=e.clientX-r.left,my=e.clientY-r.top;if(s.drag){s.ox=mx-s.dx;s.oy=my-s.dy;r()}if(s.sel){s.x2=mx;s.y2=my;ud();r()}};
 c.onmouseup=function(){s.drag=false;if(s.sel){s.sel=false;ud();r()}};
 c.onwheel=function(e){e.preventDefault();s.scale=Math.max(0.1,Math.min(5,s.scale+(e.deltaY>0?-0.1:0.1)));uc();r()};
 document.onkeydown=function(e){if(e.target.tagName=="INPUT"||e.target.tagName=="TEXTAREA")return;
  if(e.key=="r"||e.key=="R")resetSelection();
  else if(e.key=="c"||e.key=="C")copyCoord();
  else if(e.key.startsWith("Arrow")){e.preventDefault();if(s.x1==null)return;var t=e.shiftKey?10:1;
   if(e.key=="ArrowLeft"){s.x1-=t;s.x2-=t}if(e.key=="ArrowRight"){s.x1+=t;s.x2+=t}
   if(e.key=="ArrowUp"){s.y1-=t;s.y2-=t}if(e.key=="ArrowDown"){s.y1+=t;s.y2+=t};ud();r()}
  else if(e.key=="Enter")confirmCoord()};
 renderSteps();uc()
}
function r(){if(!s.img)return;ctx.clearRect(0,0,c.width,c.height);ctx.drawImage(s.img,s.ox,s.oy,s.img.naturalWidth*s.scale,s.img.naturalHeight*s.scale);
 if(s.x1!=null&&s.y1!=null){var x=Math.min(s.x1,s.x2),y=Math.min(s.y1,s.y2),w=Math.abs(s.x2-s.x1),h=Math.abs(s.y2-s.y1);
  ctx.fillStyle="rgba(233,69,96,0.2)";ctx.fillRect(x,y,w,h);ctx.strokeStyle="#e94560";ctx.lineWidth=2;ctx.strokeRect(x,y,w,h);
  ctx.fillStyle="#e94560";ctx.font="12px monospace";ctx.fillText(w+"x"+h,x+4,y-4)}}
function fit(){if(!s.img)return;var r=co.getBoundingClientRect();s.scale=Math.min((r.width-20)/s.img.naturalWidth,(r.height-20)/s.img.naturalHeight,2.5);s.ox=10;s.oy=10;uc();r()}
function uc(){if(!s.img)return;c.width=s.img.naturalWidth*s.scale+20;c.height=s.img.naturalHeight*s.scale+20;d("zl").textContent=Math.round(s.scale*100)+"%"}
function loadImage(e){var f=e.target.files[0];if(!f)return;s.fn=f.name;var rd=new FileReader();rd.onload=function(ev){var im=new Image();im.onload=function(){s.img=im;resetSelection();fit();r();setTimeout(function(){r()},50);d("fn").textContent=f.name;d("isz").textContent=im.naturalWidth+"x"+im.naturalHeight};im.src=ev.target.result};rd.readAsDataURL(f)}
function renderSteps(){
 var sl=d("sl");sl.innerHTML="";
 STEPS.forEach(function(t){
  var el=document.createElement("div");el.className="step-item"+(s.coords[t.key]?" done":"");
  var c=s.coords[t.key]||null,lb=t.expected||t.key;
  el.innerHTML='<span class=step-name title="'+lb+'">'+lb+'</span><span class="step-coord'+(c?'':' pending')+'">'+(c?"["+c.join(",")+"]":"\u672a\u8bbe\u7f6e")+"</span>";
  el.onclick=function(){document.querySelectorAll(".step-item").forEach(function(x){x.classList.remove("active")});el.classList.add("active")};
  sl.appendChild(el)
 })
}
function gc(){if(s.x1==null||!s.img)return null;
 var ix1=(Math.min(s.x1,s.x2)-s.ox)/s.scale,iy1=(Math.min(s.y1,s.y2)-s.oy)/s.scale;
 var ix2=(Math.max(s.x1,s.x2)-s.ox)/s.scale,iy2=(Math.max(s.y1,s.y2)-s.oy)/s.scale;
 return{x:Math.round(ix1),y:Math.round(iy1),w:Math.round(ix2-ix1),h:Math.round(iy2-iy1)}}
function ud(){var g=gc();if(!g){d("roiText").textContent="-";d("cc").textContent="[x, y, w, h]";d("x1").textContent="-";d("y1").textContent="-";d("x2").textContent="-";d("y2").textContent="-";return}
 var t="["+g.x+", "+g.y+", "+g.w+", "+g.h+"]";d("roiText").textContent=t;d("cc").textContent=t;d("x1").textContent=g.x;d("y1").textContent=g.y;d("x2").textContent=g.x+g.w;d("y2").textContent=g.y+g.h}
function copyCoord(){var g=gc();if(!g)return;navigator.clipboard.writeText("["+g.x+", "+g.y+", "+g.w+", "+g.h+"]")}
function confirmCoord(){
 var a=document.querySelector(".step-item.active");if(!a){alert("\u8bf7\u5148\u5728\u53f3\u4fa7\u5217\u8868\u4e2d\u70b9\u51fb\u9009\u62e9\u5bf9\u5e94\u6b65\u9aa4");return}
 var g=gc();if(!g)return;
 var it=Array.from(document.querySelectorAll(".step-item")),i=it.indexOf(a),t=STEPS[i];
 s.coords[t.key]=[g.x,g.y,g.w,g.h];renderSteps();
 var n=it[i+1];if(n){n.classList.add("active");a.classList.remove("active")}
}
function resetSelection(){s.x1=null;s.y1=null;s.x2=null;s.y2=null;ud();r()}
function exportJSON(){
 var o=JSON.parse(JSON.stringify(PIPELINE));
 STEPS.forEach(function(t){if(s.coords[t.key])setRoi(o,t.key,s.coords[t.key])});
 var j=JSON.stringify(o,null,2);d("exportArea").value=j;return j
}
function copyExport(){navigator.clipboard.writeText(exportJSON())}
function setRoi(obj,key,roi){
 if(obj[key]!==undefined){
  if(obj[key].recognition && obj[key].recognition.param && obj[key].recognition.param.roi!==undefined){
    obj[key].recognition.param.roi=roi;return true
  }
  if(obj[key].roi!==undefined){obj[key].roi=roi;return true}
  if(obj[key].post_wait_freezes && obj[key].post_wait_freezes.target!==undefined){
    obj[key].post_wait_freezes.target=roi;return true
  }
  return true
 }
 for(var k in obj){if(obj[k]&&typeof obj[k]==="object"&&!Array.isArray(obj[k])){if(setRoi(obj[k],key,roi))return true}}
 return false
}
window.addEventListener("DOMContentLoaded",init)
</script></body></html>'''

def find_all_roi_tasks(task):
    """Recursively find all ROI-like arrays in a task dict"""
    results = []
    if not isinstance(task, dict): return results
    # Check direct roi
    if "roi" in task and isinstance(task["roi"], list) and len(task["roi"])==4:
        results.append(("roi", task["roi"]))
    # Check recognition.param.roi
    if "recognition" in task and isinstance(task["recognition"], dict):
        rt = task["recognition"]
        if "param" in rt and isinstance(rt["param"], dict) and "roi" in rt["param"]:
            results.append(("recognition.param.roi", rt["param"]["roi"]))
        if "roi" in rt:
            results.append(("recognition.roi", rt["roi"]))
    # Check post_wait_freezes.target
    if "post_wait_freezes" in task and isinstance(task["post_wait_freezes"], dict):
        if "target" in task["post_wait_freezes"]:
            results.append(("post_wait_freezes.target", task["post_wait_freezes"]["target"]))
    return results

def extract_steps(data):
    steps = []
    for key, task in data.items():
        if not isinstance(task, dict): continue
        roi_list = find_all_roi_tasks(task)
        if len(roi_list) > 0:
            label = task.get("desc", "")
            if not label: label = key
            steps.append({"key": key, "expected": label, "has_roi": True})
        else:
            # Still add for reference even without ROI
            label = task.get("desc", "")
            if not label: label = key
            steps.append({"key": key, "expected": label, "has_roi": False})
    return steps

def find_first_roi(task):
    if not isinstance(task, dict): return None
    if "roi" in task and len(task["roi"])==4: return task["roi"]
    if "recognition" in task and isinstance(task["recognition"], dict):
        rt = task["recognition"]
        if "param" in rt and isinstance(rt["param"], dict) and "roi" in rt["param"]:
            return rt["param"]["roi"]
        if "roi" in rt:
            return rt["roi"]
    if "post_wait_freezes" in task and isinstance(task["post_wait_freezes"], dict):
        if "target" in task["post_wait_freezes"]:
            return task["post_wait_freezes"]["target"]
    return None

def get_initial_coords(data):
    coords = {}
    for key, task in data.items():
        if not isinstance(task, dict): continue
        roi = find_first_roi(task)
        if roi and len(roi)==4 and roi not in ([0,0,1,1],[0,0,0,0]):
            coords[key] = roi
    return coords

def generate_html(path, out=None):
    for enc in ["utf-8", "utf-8-sig", "gbk", "gb18030"]:
        try:
            with open(path, "r", encoding=enc) as f:
                data = json.load(f)
            break
        except:
            continue
    else:
        print("Error: Cannot read JSON"); sys.exit(1)

    steps = extract_steps(data)
    initial = get_initial_coords(data)

    if out is None:
        out = os.path.splitext(path)[0] + ".html"

    html = HTML_TPL
    html = html.replace("__PIPELINE_JSON__", json.dumps(data, ensure_ascii=False))
    html = html.replace("__STEPS_JSON__", json.dumps(steps, ensure_ascii=False))
    html = html.replace("__INITIAL_COORDS__", json.dumps(initial, ensure_ascii=False))

    with open(out, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Generated: {out}")
    print(f"  Steps: {len(steps)}, Existing coords: {len(initial)}")
    for s in steps:
        st = "set" if s["key"] in initial else "pending"
        print(f"    [{st}] {s['key']}  '{s.get('expected','')}'")

generate_html(r"C:\Users\10973\Documents\mobile_scripts\auto_mobilegame\DoroHelper-main\resource\pipeline\SimulationRoom\SimulationRoom.json")
