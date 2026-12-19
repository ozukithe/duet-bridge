"""Duet Studio Bridge: lets Claude Duet talk to Roblox Studio.

Claude Duet (custom connector, MCP)  ->  this program  ->  Studio plugin (polls it)
Run on your PC:  python bridge.py   (Python 3.9+, no extra packages)
Or host it online (e.g. Render): set BRIDGE_TOKEN to a long secret; PORT is set by the host.
"""
import json, os, secrets, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "8765"))
HOST = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
HERE = os.path.dirname(os.path.abspath(__file__))
TOKEN_FILE = os.path.join(HERE, "token.txt")
if os.environ.get("BRIDGE_TOKEN"):
    TOKEN = os.environ["BRIDGE_TOKEN"]
elif os.path.exists(TOKEN_FILE):
    TOKEN = open(TOKEN_FILE).read().strip()
else:
    TOKEN = secrets.token_urlsafe(24)
    open(TOKEN_FILE, "w").write(TOKEN)

lock = threading.Condition()
queue = []          # commands waiting for the plugin
results = {}        # id -> result dict
last_poll = [0.0]   # when the plugin last checked in
cam = {"studio": None, "studio_fov": 70, "studio_t": 0.0, "viewer": None, "viewer_t": 0.0}

TOOLS = [
    {"name": "run_luau",
     "description": "Run Luau code in Roblox Studio edit mode, as a plugin (can create/change parts, scripts, anything in game). print() output and the returned value come back. Changes can be undone with Ctrl+Z.",
     "inputSchema": {"type": "object", "properties": {"code": {"type": "string", "description": "Luau code to run"}}, "required": ["code"]}},
    {"name": "get_tree",
     "description": "List the instances under a path in the open place, e.g. 'Workspace' or 'ServerScriptService/Systems'. Returns names and classes.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "depth": {"type": "integer", "description": "levels to go down, default 2"}}, "required": ["path"]}},
    {"name": "read_script",
     "description": "Read the source of a script at a path like 'ServerScriptService/Main'.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
    {"name": "write_script",
     "description": "Create or replace a Script, LocalScript or ModuleScript at a path like 'ServerScriptService/Haki/HakiServer'. Missing folders are created.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}, "className": {"type": "string", "enum": ["Script", "LocalScript", "ModuleScript"]}, "source": {"type": "string"}}, "required": ["path", "className", "source"]}},
    {"name": "look",
     "description": "See what Studio's camera is looking at: camera position and direction, the current selection, and the parts on screen (name, class, position, size, color, material), nearest first.",
     "inputSchema": {"type": "object", "properties": {"max_parts": {"type": "integer", "description": "default 60"}}}},
    {"name": "get_properties",
     "description": "Read common properties of an instance at a path, like Position, Size, Color, Material, Anchored, Transparency, plus its attributes.",
     "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
]


def send_to_plugin(tool, args, timeout=90):
    cid = uuid.uuid4().hex
    with lock:
        queue.append({"id": cid, "tool": tool, "args": args})
        lock.notify_all()
        end = time.time() + timeout
        while cid not in results:
            left = end - time.time()
            if left <= 0:
                try:
                    queue.remove(next(c for c in queue if c["id"] == cid))
                except StopIteration:
                    pass
                connected = time.time() - last_poll[0] < 40
                return {"ok": False, "error": "Studio did not answer in time." if connected else
                        "Studio plugin is not connected. Open Studio and press Connect in the Duet Bridge panel."}
            lock.wait(left)
        return results.pop(cid)


def handle_mcp(msg):
    method, mid = msg.get("method"), msg.get("id")
    if mid is None:
        return None  # notification
    if method == "initialize":
        ver = msg.get("params", {}).get("protocolVersion", "2025-03-26")
        res = {"protocolVersion": ver, "capabilities": {"tools": {}},
               "serverInfo": {"name": "duet-studio-bridge", "version": "1.0"}}
    elif method == "tools/list":
        res = {"tools": TOOLS}
    elif method == "tools/call":
        p = msg.get("params", {})
        r = send_to_plugin(p.get("name"), p.get("arguments") or {})
        text = r.get("output") if r.get("ok") else ("Error: " + str(r.get("error")))
        res = {"content": [{"type": "text", "text": text or "(no output)"}], "isError": not r.get("ok")}
    elif method == "ping":
        res = {}
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}}
    return {"jsonrpc": "2.0", "id": mid, "result": res}


SCENE_LUA = r"""
local cam = workspace.CurrentCamera
local o = {}
local cf = cam.CFrame
table.insert(o, string.format("CAM,%.2f,%.2f,%.2f,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f,%.4f,%.1f", cf.X,cf.Y,cf.Z, cf.XVector.X,cf.XVector.Y,cf.XVector.Z, cf.YVector.X,cf.YVector.Y,cf.YVector.Z, cf.ZVector.X,cf.ZVector.Y,cf.ZVector.Z, cam.FieldOfView))
for _, p in ipairs(workspace:GetDescendants()) do
  if p:IsA("BasePart") and not p:IsA("Terrain") and p.Transparency < 0.95 and not p:IsDescendantOf(cam) then
    local c = p.CFrame
    local col = p.Color
    table.insert(o, string.format("%.1f,%.1f,%.1f,%.3f,%.3f,%.3f,%.3f,%.3f,%.3f,%.3f,%.3f,%.3f,%.1f,%.1f,%.1f,%d,%d,%d,%.2f,%s", c.X,c.Y,c.Z, c.XVector.X,c.XVector.Y,c.XVector.Z, c.YVector.X,c.YVector.Y,c.YVector.Z, c.ZVector.X,c.ZVector.Y,c.ZVector.Z, p.Size.X,p.Size.Y,p.Size.Z, col.R*255,col.G*255,col.B*255, p.Transparency, p.Name:gsub("[,;]", "")))
  end
end
return table.concat(o, ";")
"""

VIEWER_HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>Studio viewer</title>
<style>body{margin:0;overflow:hidden;font-family:sans-serif}#bar{position:fixed;top:10px;left:10px;background:#000a;color:#fff;padding:8px 12px;border-radius:8px;font-size:14px}
button{margin-left:8px;padding:4px 10px}#tip{position:fixed;bottom:10px;left:10px;background:#000a;color:#fff;padding:6px 10px;border-radius:6px;font-size:13px;display:none}</style>
<script type="importmap">{"imports":{"three":"https://unpkg.com/three@0.160.0/build/three.module.js","three/addons/":"https://unpkg.com/three@0.160.0/examples/jsm/"}}</script>
</head><body><div id="bar"><span id="status">Loading from Studio...</span><button id="refresh">Refresh</button><button id="studiocam">Studio camera</button></div><div id="tip"></div>
<script type="module">
import * as THREE from 'three';
import {OrbitControls} from 'three/addons/controls/OrbitControls.js';
const renderer=new THREE.WebGLRenderer({antialias:true});renderer.setPixelRatio(devicePixelRatio);renderer.setSize(innerWidth,innerHeight);document.body.appendChild(renderer.domElement);
const scene=new THREE.Scene();scene.background=new THREE.Color(0x87b8e8);scene.fog=new THREE.Fog(0xafcde8,800,4000);
const camera=new THREE.PerspectiveCamera(70,innerWidth/innerHeight,0.5,8000);
scene.add(new THREE.HemisphereLight(0xffffff,0x556655,1.2));const sun=new THREE.DirectionalLight(0xffffff,1.6);sun.position.set(0.35,0.85,0.4);scene.add(sun);
const controls=new OrbitControls(camera,renderer.domElement);controls.enableDamping=true;controls.screenSpacePanning=true;
let groups=[],names=[],studioCam=null;const box=new THREE.BoxGeometry(1,1,1);
function setStudioCam(){if(!studioCam)return;const c=studioCam;camera.fov=c[12];camera.updateProjectionMatrix();camera.position.set(c[0],c[1],c[2]);
 const t=new THREE.Vector3(c[0]-c[9]*100,c[1]-c[10]*100,c[2]-c[11]*100);controls.target.copy(t);controls.update();}
async function load(){document.getElementById('status').textContent='Loading from Studio...';
 const res=await fetch(location.pathname.replace(/\/$/,'')+'/scene');const txt=await res.text();
 if(!res.ok){document.getElementById('status').textContent=txt;return;}
 groups.forEach(g=>{scene.remove(g);g.dispose()});groups=[];names=[];
 const recs=txt.split(';');const first=!studioCam;studioCam=recs[0].split(',').slice(1).map(Number);
 const op=[],tr=[];for(let i=1;i<recs.length;i++){const v=recs[i].split(',');if(v.length<20)continue;const n=v.slice(0,19).map(Number);(n[18]>0.05?tr:op).push([n,v[19]]);}
 const m=new THREE.Matrix4(),s=new THREE.Matrix4(),col=new THREE.Color();
 for(const [list,transp] of [[op,false],[tr,true]]){if(!list.length)continue;
  const mat=new THREE.MeshLambertMaterial({transparent:transp,opacity:transp?0.6:1,depthWrite:!transp});
  const mesh=new THREE.InstancedMesh(box,mat,list.length);
  list.forEach(([n,name],i)=>{m.set(n[3],n[6],n[9],n[0], n[4],n[7],n[10],n[1], n[5],n[8],n[11],n[2], 0,0,0,1);s.makeScale(n[12],n[13],n[14]);m.multiply(s);mesh.setMatrixAt(i,m);col.setRGB(n[15]/255,n[16]/255,n[17]/255,THREE.SRGBColorSpace);mesh.setColorAt(i,col);});
  mesh.userData.names=list.map(x=>x[1]);scene.add(mesh);groups.push(mesh);}
 document.getElementById('status').textContent=(op.length+tr.length)+' parts';if(first)setStudioCam();}
document.getElementById('refresh').onclick=load;document.getElementById('studiocam').onclick=setStudioCam;
const ray=new THREE.Raycaster(),ptr=new THREE.Vector2(),tip=document.getElementById('tip');
renderer.domElement.addEventListener('dblclick',e=>{ptr.set(e.clientX/innerWidth*2-1,-(e.clientY/innerHeight)*2+1);ray.setFromCamera(ptr,camera);
 const h=ray.intersectObjects(groups)[0];if(h){tip.style.display='block';tip.textContent=h.object.userData.names[h.instanceId];controls.target.copy(h.point);}});
addEventListener('resize',()=>{camera.aspect=innerWidth/innerHeight;camera.updateProjectionMatrix();renderer.setSize(innerWidth,innerHeight)});
let dragging=false,lastSent=null,lastStudioT=0,applying=false;const syncBtn=document.createElement('button');let sync=true;syncBtn.textContent='Linked camera: on';document.getElementById('bar').appendChild(syncBtn);
syncBtn.onclick=()=>{sync=!sync;syncBtn.textContent='Linked camera: '+(sync?'on':'off')};
controls.addEventListener('start',()=>dragging=true);controls.addEventListener('end',()=>dragging=false);
function camArr(){camera.updateMatrixWorld();const e=camera.matrixWorld.elements;return [e[12],e[13],e[14],e[0],e[1],e[2],e[4],e[5],e[6],e[8],e[9],e[10]];}
function differs(a,b){if(!a||!b)return true;for(let i=0;i<12;i++){if(Math.abs(a[i]-b[i])>(i<3?0.05:0.0005))return true}return false}
async function syncCam(){if(sync&&studioCam){const c=camArr();const changed=differs(c,lastSent);
 try{const r=await fetch(location.pathname.replace(/\/$/,'')+'/cam',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({cf:c,changed:changed&&!applying})});
  if(changed)lastSent=c;applying=false;const d=await r.json();
  if(d.studio&&d.t>lastStudioT&&!dragging){lastStudioT=d.t;const v=d.studio;const dist=Math.max(10,camera.position.distanceTo(controls.target));
   camera.position.set(v[0],v[1],v[2]);controls.target.set(v[0]-v[9]*dist,v[1]-v[10]*dist,v[2]-v[11]*dist);
   if(d.fov){camera.fov=d.fov;camera.updateProjectionMatrix()}controls.update();lastSent=camArr();applying=true;}
 }catch(e){}}setTimeout(syncCam,200);}
syncCam();
(function loop(){requestAnimationFrame(loop);controls.update();renderer.render(scene,camera)})();load();
</script></body></html>"""


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj=None):
        body = b"" if obj is None else json.dumps(obj).encode()
        self.send_response(code)
        if obj is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _raw(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"null")

    def do_GET(self):
        if self.path == f"/plugin/{TOKEN}/poll":
            last_poll[0] = time.time()
            with lock:
                end = time.time() + 20
                while not queue and time.time() < end:
                    lock.wait(end - time.time())
                cmd = queue.pop(0) if queue else None
            return self._send(200, {"command": cmd})
        if self.path == "/":
            return self._send(200, {"status": "Duet Studio Bridge running"})
        if self.path.rstrip("/") == f"/view/{TOKEN}":
            return self._raw(200, VIEWER_HTML.encode(), "text/html; charset=utf-8")
        if self.path == f"/view/{TOKEN}/scene":
            r = send_to_plugin("run_luau", {"code": SCENE_LUA}, timeout=120)
            if not r.get("ok"):
                return self._raw(503, str(r.get("error")).encode(), "text/plain")
            out = r.get("output") or ""
            i = out.find("Returned: ")
            return self._raw(200, out[i + 10:].encode() if i >= 0 else out.encode(), "text/plain")
        self._send(405 if self.path == f"/mcp/{TOKEN}" else 404, {"error": "not found"})

    def do_POST(self):
        if self.path == f"/plugin/{TOKEN}/cam":
            b = self._body() or {}
            if b.get("changed") or cam["studio"] is None:
                cam["studio"], cam["studio_fov"], cam["studio_t"] = b.get("cf"), b.get("fov", 70), time.time()
            newer = cam["viewer_t"] > cam["studio_t"]
            return self._send(200, {"viewer": cam["viewer"] if newer else None, "t": cam["viewer_t"]})
        if self.path == f"/view/{TOKEN}/cam":
            b = self._body() or {}
            if b.get("changed"):
                cam["viewer"], cam["viewer_t"] = b.get("cf"), time.time()
            newer = cam["studio_t"] > cam["viewer_t"]
            return self._send(200, {"studio": cam["studio"] if newer else None, "fov": cam["studio_fov"], "t": cam["studio_t"]})
        if self.path == f"/plugin/{TOKEN}/result":
            r = self._body()
            with lock:
                results[r["id"]] = r
                lock.notify_all()
            return self._send(200, {"ok": True})
        if self.path == f"/mcp/{TOKEN}":
            msg = self._body()
            if isinstance(msg, list):
                out = [x for x in (handle_mcp(m) for m in msg) if x]
                return self._send(200, out) if out else self._send(202)
            out = handle_mcp(msg)
            return self._send(200, out) if out else self._send(202)
        self._send(404, {"error": "not found"})

    def do_DELETE(self):
        self._send(200, {})

    def do_HEAD(self):
        self.send_response(200 if self.path == "/" or self.path == f"/mcp/{TOKEN}" else 404)
        self.end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.end_headers()


if __name__ == "__main__":
    print("Duet Studio Bridge is running on port", PORT)
    print("Plugin token (paste into the Studio plugin):", TOKEN)
    print("Connector path (add to your tunnel URL):  /mcp/" + TOKEN)
    print("Keep this window open while you work.")
    ThreadingHTTPServer((HOST, PORT), H).serve_forever()
