"""Refaz só a camada PDM (CRUS + RAN/REN/Rede Natura/áreas protegidas) por cima dos dados já calculados.

Uso: python so_pdm.py <pasta do ramo dados/portugal3d (com regioes/ e pdm/)>
Substitui pdm/ e acrescenta a 3.ª coluna (zona com PDM) aos índices das regiões.
"""
import json, os, shutil, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build as B

dst = sys.argv[1]
os.makedirs(B.W, exist_ok=True)
B.OUT = "out_pdm"
os.makedirs(B.OUT, exist_ok=True)
spP = B.Spool(os.path.join(B.W, "sp"))
B._SPP = spP
B.pdm([], spP)
novo = os.path.join(B.OUT, "pdm")
n = len(os.listdir(novo)) if os.path.isdir(novo) else 0
B.log("zonas com PDM:", n)
if n == 0:
    sys.exit("nenhuma zona de PDM gerada")
shutil.rmtree(os.path.join(dst, "pdm"), ignore_errors=True)
shutil.copytree(novo, os.path.join(dst, "pdm"))
ks = {f[2:-3] for f in os.listdir(novo)}
for r in os.listdir(os.path.join(dst, "regioes")):
    p = os.path.join(dst, "regioes", r, "index.js")
    if not os.path.exists(p):
        continue
    s = open(p).read()
    ti = json.loads(s[s.index("=") + 1:].rstrip().rstrip(";"))
    for k, v in ti["tiles"].items():
        v[:] = v[:2] + [1 if k in ks else 0]
    open(p, "w").write("window.__TI=" + json.dumps(ti, separators=(",", ":")) + ";")
B.log("índices atualizados")
