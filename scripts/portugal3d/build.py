"""Portugal 3D ConstruPilot: dados de todo o continente no formato da maquete de Braga.

Saída (pasta out/):
  zonas/t_<i>_<j>.js   edifícios por mosaico de 4 km (OSM + Microsoft, sem duplicados)
  zonas/c_<i>_<j>.js   ruas, linha férrea, rios, água e jardins por mosaico
  pdm/p_<i>_<j>.js     CRUS (classificação/qualificação do solo dos PDM), RAN e REN por mosaico
  regioes/<slug>/index.js   índice dos mosaicos do distrito (mesma grelha nacional)
  regioes/<slug>/dem.js     altimetria do distrito (Copernicus DEM GLO-30, reamostrado)
  regioes/<slug>/lugares.js concelhos, freguesias e localidades (CAOP + OSM)
  regioes.js           lista dos distritos com centro e limites

Coordenadas: PT-TM06/ETRS89 (EPSG:3763), inteiros em decímetros relativos à origem da grelha.
"""
import argparse, base64, csv, gzip, io, json, math, os, re, shutil, subprocess, sys, time, unicodedata
import urllib.parse, urllib.request
from collections import defaultdict

import numpy as np
from pyproj import Transformer
from shapely import make_valid
from shapely.geometry import shape, box, Polygon, MultiPolygon, LineString, MultiLineString, GeometryCollection, Point
from shapely.strtree import STRtree

UA = {"User-Agent": "ConstruPilot-Portugal3D/1.0 (+https://construpilot.pt)"}
DGT = "https://ogcapi.dgterritorio.gov.pt"
# grelha nacional alinhada com a grelha da maquete de Braga (ox=-60000, oy=180000, 4 km)
OX, OY, TS = -132000.0, -312000.0, 4000.0
W = "work"
OUT = "out"
T = Transformer.from_crs("EPSG:4326", "EPSG:3763", always_xy=True)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def get(url, timeout=180, tries=12):  # noqa: C901
    for k in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:
            if k == tries - 1:
                raise
            espera = min(120, 5 * 2 ** min(k, 5))
            ra = getattr(e, "headers", None) and e.headers.get("Retry-After")
            if ra and str(ra).isdigit():
                espera = max(espera, int(ra))
            if k < 2 or k % 4 == 0:
                log("  repetir em %ds" % espera, url[:110], repr(e)[:80])
            time.sleep(espera)


def sh(cmd, tentativas=6):
    """Corre um comando; os downloads (curl) repetem-se com pausa, porque os servidores da DGT falham por momentos."""
    log("$", cmd[:200])
    n = tentativas if cmd.lstrip().startswith("curl") else 1
    for k in range(n):
        r = subprocess.run(cmd, shell=True)
        if r.returncode == 0:
            return
        if k < n - 1:
            log("  falhou (código %d), nova tentativa em %ds" % (r.returncode, 60 * (k + 1)))
            time.sleep(60 * (k + 1))
    raise subprocess.CalledProcessError(r.returncode, cmd)


def slug(s):
    s = "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn").lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def q(v):
    return int(round(v))


def enc_xy(xs, ys):
    o = []
    for x, y in zip(xs, ys):
        o.append(q((x - OX) * 10))
        o.append(q((y - OY) * 10))
    return o


def enc_ring(coords):
    xs, ys = zip(*[(c[0], c[1]) for c in coords])
    return enc_xy(xs, ys)


def tkey(x, y):
    return "%d_%d" % (math.floor((x - OX) / TS), math.floor((y - OY) / TS))


def tbox(k):
    i, j = map(int, k.split("_"))
    return box(OX + i * TS, OY + j * TS, OX + (i + 1) * TS, OY + (j + 1) * TS)


def tkeys_bounds(b):
    i0, j0 = math.floor((b[0] - OX) / TS), math.floor((b[1] - OY) / TS)
    i1, j1 = math.floor((b[2] - OX) / TS), math.floor((b[3] - OY) / TS)
    for i in range(i0, i1 + 1):
        for j in range(j0, j1 + 1):
            yield "%d_%d" % (i, j)


def proj_geom(g):
    """GeoJSON (lon/lat) -> shapely em EPSG:3763."""
    def pc(c):
        a = np.asarray(c, dtype=float)
        if a.ndim == 1:
            x, y = T.transform(a[0], a[1])
            return [x, y]
        x, y = T.transform(a[:, 0], a[:, 1])
        return np.column_stack([x, y]).tolist()
    t = g["type"]
    if t == "Point":
        return Point(pc(g["coordinates"]))
    if t == "LineString":
        return LineString(pc(g["coordinates"]))
    if t == "MultiLineString":
        return MultiLineString([pc(l) for l in g["coordinates"]])
    if t == "Polygon":
        return Polygon(pc(g["coordinates"][0]), [pc(r) for r in g["coordinates"][1:]])
    if t == "MultiPolygon":
        return MultiPolygon([(pc(p[0]), [pc(r) for r in p[1:]]) for p in g["coordinates"]])
    return None


def polys(g):
    if g is None or g.is_empty:
        return []
    if isinstance(g, Polygon):
        return [g]
    if isinstance(g, (MultiPolygon, GeometryCollection)):
        o = []
        for p in g.geoms:
            o += polys(p)
        return o
    return []


def lines(g):
    if g is None or g.is_empty:
        return []
    if isinstance(g, LineString):
        return [g]
    if isinstance(g, (MultiLineString, GeometryCollection)):
        o = []
        for p in g.geoms:
            o += lines(p)
        return o
    return []


class Spool:
    """Acumula registos por mosaico e despeja em ficheiros jsonl."""

    def __init__(self, pasta, limite=300000):
        self.pasta = pasta
        os.makedirs(pasta, exist_ok=True)
        self.buf = defaultdict(list)
        self.n = 0
        self.lim = limite

    def add(self, k, rec):
        self.buf[k].append(rec)
        self.n += 1
        if self.n >= self.lim:
            self.flush()

    def flush(self):
        for k, recs in self.buf.items():
            with open(os.path.join(self.pasta, k + ".jsonl"), "a", encoding="utf-8") as f:
                for r in recs:
                    f.write(json.dumps(r, separators=(",", ":"), ensure_ascii=False) + "\n")
        self.buf.clear()
        self.n = 0

    def ler(self, k):
        p = os.path.join(self.pasta, k + ".jsonl")
        if not os.path.exists(p):
            return []
        with open(p, encoding="utf-8") as f:
            return [json.loads(l) for l in f]

    def chaves(self):
        return {f[:-6] for f in os.listdir(self.pasta) if f.endswith(".jsonl")}


# ---------------------------------------------------------------- OSM
ROAD = {"motorway": [8, 0], "trunk": [7, 0], "primary": [5.5, 0], "secondary": [4.5, 0], "tertiary": [3.8, 1], "residential": [3, 1],
        "unclassified": [3, 1], "living_street": [2.6, 1], "pedestrian": [2.6, 2], "motorway_link": [3.5, 0], "trunk_link": [3.5, 0],
        "primary_link": [3, 0], "service": [1.8, 1], "secondary_link": [3, 0], "tertiary_link": [2.6, 1], "road": [2.5, 1], "busway": [3, 1],
        "track": [1.4, 2], "footway": [1, 2], "path": [0.8, 2], "steps": [1, 2], "cycleway": [1, 2], "bridleway": [0.8, 2]}
KEEP = ["name", "building", "building:levels", "height", "amenity", "shop", "addr:street", "addr:housenumber", "start_date", "building:use"]
PLACES = {"city": 0, "town": 1, "village": 2, "hamlet": 3, "suburb": 2, "quarter": 3, "neighbourhood": 3, "isolated_dwelling": 4, "locality": 4}


def osm(spB, spC, lug, pbf=None):
    pbf = pbf or os.path.join(W, "portugal.osm.pbf")
    if not os.path.exists(pbf):
        sh("curl -sSfL --retry 5 -o %s https://download.geofabrik.de/europe/portugal-latest.osm.pbf" % pbf)
    flt = os.path.join(W, "f.osm.pbf")
    sh("osmium tags-filter -O -o %s %s nwr/building w/highway w/railway w/waterway nwr/natural=water nwr/leisure=park,garden,pitch,playground nwr/landuse=grass,recreation_ground n/place" % (flt, pbf))
    nb = nc = 0
    proc = subprocess.Popen(["osmium", "export", "-f", "geojsonseq", "--add-unique-id=type_id", "-o", "-", flt], stdout=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1 << 20)
    with proc.stdout as f:
        for ln in f:
            ln = ln.lstrip("\x1e").strip()
            if not ln:
                continue
            try:
                ft = json.loads(ln)
            except Exception:
                continue
            p = ft.get("properties") or {}
            gid = str(ft.get("id", ""))
            idt = {"n": "node/", "w": "way/", "r": "relation/", "a": "area/"}.get(gid[:1], "") + gid[1:]
            g = ft.get("geometry")
            if not g:
                continue
            try:
                if p.get("place") in PLACES and g["type"] == "Point" and p.get("name"):
                    x, y = T.transform(*g["coordinates"])
                    lug.append({"n": p["name"], "k": p["place"], "x": round(x), "y": round(y)})
                    continue
                if p.get("tunnel") in ("yes", "building_passage", "culvert"):
                    continue
                if p.get("building") and g["type"] in ("Polygon", "MultiPolygon"):
                    G = proj_geom(g)
                    tags = {k: str(p[k]) for k in KEEP if k in p}
                    for n, pg in enumerate(polys(G)):
                        if pg.area < 4:
                            continue
                        c = pg.representative_point()
                        rec = {"i": idt + ("#%d" % n if n else ""), "t": tags, "r": enc_ring(pg.exterior.coords)}
                        if pg.interiors:
                            rec["o"] = [enc_ring(r.coords) for r in pg.interiors]
                        spB.add(tkey(c.x, c.y), rec)
                        nb += 1
                    continue
                hw, rw, ww = p.get("highway"), p.get("railway"), p.get("waterway")
                kind = None
                if rw in ("rail", "light_rail") and g["type"] in ("LineString", "MultiLineString"):
                    kind = ("r", 1.6, 3)
                elif hw in ROAD and g["type"] in ("LineString", "MultiLineString"):
                    kind = ("r", ROAD[hw][0], ROAD[hw][1])
                elif ww in ("river", "stream", "canal") and g["type"] in ("LineString", "MultiLineString"):
                    kind = ("l", 6 if ww == "river" else 3 if ww == "canal" else 2, 0)
                if kind:
                    G = proj_geom(g).simplify(0.8)
                    for k in tkeys_bounds(G.bounds):
                        for L in lines(G.intersection(tbox(k))):
                            xs, ys = L.xy
                            if len(xs) < 2:
                                continue
                            rec = {"p": enc_xy(xs, ys), "w": kind[1]}
                            if kind[0] == "r":
                                rec["c"] = kind[2]
                                if p.get("bridge") == "yes":
                                    rec["b"] = 1
                            spC.add(k, [kind[0], rec])
                            nc += 1
                    continue
                if g["type"] in ("Polygon", "MultiPolygon") and (p.get("natural") == "water" or p.get("leisure") or p.get("landuse")):
                    G = make_valid(proj_geom(g)).simplify(1.0)
                    wat = 1 if p.get("natural") == "water" else 0
                    for k in tkeys_bounds(G.bounds):
                        for pg in polys(G.intersection(tbox(k))):
                            if pg.area < 50:
                                continue
                            spC.add(k, ["g", {"r": enc_ring(pg.exterior.coords), "k": wat}])
                            nc += 1
            except Exception as e:
                continue
    proc.wait()
    spB.flush()
    spC.flush()
    log("OSM: edifícios", nb, "elementos de contexto", nc, "lugares", len(lug))


# ---------------------------------------------------------------- Microsoft
def microsoft(spM, filtro=None, pais="Portugal"):
    txt = get("https://minedbuildings.z5.web.core.windows.net/global-buildings/dataset-links.csv", 600).decode()
    rows = [r for r in csv.DictReader(io.StringIO(txt)) if r["Location"] == pais and (filtro is None or filtro(r["QuadKey"]))]
    log("Microsoft: %d ficheiros" % len(rows))
    n = 0
    for k, r in enumerate(rows):
        raw = get(r["Url"], 900)
        txt = gzip.decompress(raw).decode() if raw[:2] == b"\x1f\x8b" else raw.decode()
        for ln in txt.splitlines():
            if not ln.strip():
                continue
            try:
                ft = json.loads(ln)
                g = ft["geometry"]
                if g["type"] != "Polygon":
                    continue
                pg = proj_geom(g)
                if pg.area < 6:
                    continue
                c = pg.representative_point()
                h = (ft.get("properties") or {}).get("height", -1)
                rec = {"r": enc_ring(pg.exterior.coords)}
                if h and h > 0:
                    rec["h"] = round(float(h), 1)
                spM.add(tkey(c.x, c.y), rec)
                n += 1
            except Exception:
                continue
        if k % 10 == 0:
            log("  MS %d/%d (%d edifícios)" % (k + 1, len(rows), n))
    spM.flush()
    log("Microsoft: %d edifícios" % n)


def dec_ring(a):
    return [(OX + a[i] / 10, OY + a[i + 1] / 10) for i in range(0, len(a), 2)]


_SPP = None


def spP_chaves():
    return _SPP.chaves() if _SPP else set()


def montar_edificios(spB, spM, spC, chaves_ctx, extra=None):
    """Junta os edifícios OSM (base) com fontes extra, por ordem, sem duplicados:
    extra (ex.: Catastro, prefixo 'ct') e depois Microsoft ('ms'). Sem 'extra' o resultado é igual ao de antes."""
    os.makedirs(os.path.join(OUT, "zonas"), exist_ok=True)
    idx = {}
    total = dup = 0
    fontes = ([("ct", extra)] if extra is not None else []) + [("ms", spM)]
    ks = spB.chaves()
    for _, sp in fontes:
        ks = ks | sp.chaves()
    for k in sorted(ks):
        ob = spB.ler(k)
        for pref, sp in fontes:
            ms = sp.ler(k)
            if not ms:
                continue
            P = []
            for o in ob:
                try:
                    P.append(Polygon(dec_ring(o["r"])).buffer(0))
                except Exception:
                    pass
            tree = STRtree(P) if P else None
            for n, m in enumerate(ms):
                try:
                    mp = Polygon(dec_ring(m["r"])).buffer(0)
                except Exception:
                    continue
                if tree is not None:
                    hit = False
                    for ii in tree.query(mp):
                        inter = P[ii].intersection(mp).area
                        if inter > 0.2 * mp.area or inter > 0.5 * P[ii].area:
                            hit = True
                            break
                    if hit:
                        dup += 1
                        continue
                t = {"building": "yes"}
                if m.get("h"):
                    t["height"] = str(m["h"])
                if m.get("f"):
                    t["building:levels"] = str(m["f"])
                ob.append({"i": "%s/%s/%d" % (pref, k, n), "t": t, "r": m["r"]})
        if not ob:
            continue
        with open(os.path.join(OUT, "zonas", "t_%s.js" % k), "w", encoding="utf-8") as f:
            f.write('window.__tile("%s",%s);' % (k, json.dumps({"b": ob}, separators=(",", ":"), ensure_ascii=False)))
        total += len(ob)
        idx[k] = [len(ob), 0]
    for k in sorted(spC.chaves()):
        recs = spC.ler(k)
        d = {"r": [], "l": [], "g": []}
        for typ, rec in recs:
            d[typ].append(rec)
        with open(os.path.join(OUT, "zonas", "c_%s.js" % k), "w", encoding="utf-8") as f:
            f.write('window.__ctx("%s",%s);' % (k, json.dumps(d, separators=(",", ":"))))
        idx.setdefault(k, [0, 0])[1] = len(recs)
    for k in spP_chaves():
        idx.setdefault(k, [0, 0]).append(1) if len(idx.get(k, [0, 0])) == 2 else None
    log("Edifícios montados:", total, "duplicados removidos:", dup, "mosaicos:", len(idx))
    return idx


# ---------------------------------------------------------------- DGT (OGC API)
def colecoes():
    cols = json.loads(get(DGT + "/collections?f=json"))["collections"]
    return cols


def achar(cols, padroes, excluir=None):
    for pad in padroes:
        for c in cols:
            t = slug((c.get("title") or "") + " " + (c.get("id") or "")).replace("-", " ")
            if re.search(pad, t) and not (excluir and re.search(excluir, t)):
                return c["id"]
    return None


CACHE = os.environ.get("P3D_CACHE", "cache_dgt")


def itens(cid, bbox=None, workers=1):
    """Todos os elementos de uma coleção da OGC API da DGT, página a página (100), com cache em disco.

    A DGT limita os pedidos (429): um pedido de cada vez, pausa entre pedidos e espera longa quando
    recusa. As páginas ficam em cache (gzip) para a execução seguinte continuar onde parou."""
    pasta = os.path.join(CACHE, cid)
    os.makedirs(pasta, exist_ok=True)
    base = DGT + "/collections/%s/items?f=json&limit=100" % cid

    def pagina(o):
        f = os.path.join(pasta, "%07d.json.gz" % o)
        if os.path.exists(f):
            with gzip.open(f, "rt", encoding="utf-8") as h:
                return json.load(h)
        if os.environ.get("P3D_SO_CACHE"):
            return {"features": []}
        for k in range(60):
            try:
                raw = get(base + "&offset=%d" % o, 600, tries=1)
                break
            except Exception as e:
                cod = getattr(e, "code", None)
                if cod != 429 and k >= 3:
                    log("   ", cid, "offset", o, "SALTADA (a DGT não devolve esta página)", repr(e)[:60])
                    return {"features": []}
                esp = 300 if cod == 429 else min(120, 10 * (k + 1))
                if k % 3 == 0:
                    log("   ", cid, "offset", o, "espera %ds" % esp, repr(e)[:60])
                time.sleep(esp)
        else:
            raise RuntimeError("DGT recusou %s offset %d" % (cid, o))
        d = json.loads(raw)
        with gzip.open(f + ".tmp", "wt", encoding="utf-8") as h:
            json.dump(d, h)
        os.replace(f + ".tmp", f)
        time.sleep(float(os.environ.get("P3D_PAUSA", "1.2")))
        return d

    d0 = pagina(0)
    tot = d0.get("numberMatched") or 0
    for f in d0.get("features", []):
        yield f
    log("   ", cid, tot, "elementos,", max(1, (tot + 99) // 100), "páginas")
    for n, o in enumerate(range(100, tot, 100)):
        for f in pagina(o).get("features", []):
            yield f
        if n % 200 == 0:
            log("   ", cid, "página", n + 2)


def itens_seq(cid, d):
    lim = 100
    url = None
    nxt = [l["href"] for l in d.get("links", []) if l.get("rel") == "next"]
    url = nxt[0] if nxt else None
    n = 0
    while url:
        d = json.loads(get(url, 600))
        fs = d.get("features", [])
        for f in fs:
            yield f
        n += len(fs)
        nxt = [l["href"] for l in d.get("links", []) if l.get("rel") == "next"]
        url = nxt[0] if nxt and fs else None
        if n and n % 20000 < lim:
            log("   ", cid, n)


ROT = re.compile(r"categ|qualif|design|classe|class|subcat|tipo|uso|nome|descr", re.I)
MUN = re.compile(r"munic|concelho|dtmn|dicofre", re.I)


def rotulo(p):
    cand = [(k, v) for k, v in p.items() if isinstance(v, str) and 2 < len(v) < 160 and ROT.search(k) and not MUN.search(k)]
    # o rótulo mais detalhado (mais longo) costuma ser a categoria/subcategoria
    cand.sort(key=lambda kv: -len(kv[1]))
    return cand[0][1] if cand else ""


def municipio(p):
    for k, v in p.items():
        if isinstance(v, str) and MUN.search(k) and not re.fullmatch(r"\d+", v):
            return v
    return ""


MIN = {"de", "da", "do", "das", "dos", "e", "a", "o"}


def tc(s):
    if not s or not isinstance(s, str):
        return ""
    if s != s.upper():
        return s
    w = s.lower().split(" ")
    return " ".join(x if (i and x in MIN) else x[:1].upper() + x[1:] for i, x in enumerate(w))


def crus_nacional():
    """CRUS de todo o continente num só ficheiro oficial da DGT (sem limite de pedidos)."""
    import glob
    rar = os.path.join(W, "CRUS_NACIONAL_2025.rar")
    if not os.path.exists(rar):
        sh("curl -sSfL --retry 5 -o %s https://www.dgterritorio.gov.pt/download/CRUS/CRUS_NACIONAL_2025.rar" % rar)
    pasta = os.path.join(W, "crus")
    if not os.path.isdir(pasta):
        os.makedirs(pasta, exist_ok=True)
        if not shutil.which("7zz"):
            sh("curl -sSfL --retry 5 -o /tmp/7z.tar.xz https://github.com/ip7z/7zip/releases/download/24.09/7z2409-linux-x64.tar.xz && mkdir -p /tmp/7z && tar -xJf /tmp/7z.tar.xz -C /tmp/7z")
        z7 = shutil.which("7zz") or "/tmp/7z/7zz"
        sh("%s x -y -o%s %s > /dev/null" % (z7, pasta, rar))
        # o RAR pode conter ZIPs por região
        sh("find %s -name '*.zip' -exec unzip -o -q {} -d %s \\;" % (pasta, pasta))
    fs = glob.glob(pasta + "/**/*.gpkg", recursive=True) + glob.glob(pasta + "/**/*.shp", recursive=True) + glob.glob(pasta + "/**/*.gdb", recursive=True)
    if not fs:
        # o RAR pode trazer outro arquivo dentro (zip/rar/7z): extrair tudo uma vez mais e listar
        for arq in glob.glob(pasta + "/**/*.*", recursive=True):
            if re.search(r"\.(zip|rar|7z)$", arq, re.I):
                sh("%s x -y -o%s %s > /dev/null" % (shutil.which("7zz") or "/tmp/7z/7zz", os.path.dirname(arq), arq))
        fs = glob.glob(pasta + "/**/*.gpkg", recursive=True) + glob.glob(pasta + "/**/*.shp", recursive=True) + glob.glob(pasta + "/**/*.gdb", recursive=True)
    if not fs:
        log("CRUS conteúdo:", [os.path.relpath(x, pasta) for x in glob.glob(pasta + "/**/*", recursive=True)][:40])
        raise RuntimeError("CRUS: nenhum ficheiro extraído do RAR")
    log("CRUS ficheiros:", [os.path.basename(f) for f in fs][:10], len(fs))
    def campo(p, *pref):
        for pr in pref:
            for k, v in p.items():
                if k.lower().startswith(pr) and v not in (None, ""):
                    return str(v)
        return ""
    for src in fs:
        r = subprocess.run('ogrinfo -ro -json "%s"' % src, shell=True, capture_output=True, text=True)
        try:
            lays = [l["name"] for l in json.loads(r.stdout).get("layers", []) if l.get("geometryFields")]
        except Exception:
            r2 = subprocess.run('ogrinfo -ro "%s"' % src, shell=True, capture_output=True, text=True)
            lays = re.findall(r"^\d+:\s+(\S+)", r2.stdout, re.M)
            log("CRUS ogrinfo:", (r2.stdout + r2.stderr)[:600].replace("\n", " | "))
        log("CRUS camadas em", os.path.basename(src), ":", lays)
        lays = lays or [os.path.splitext(os.path.basename(src))[0]]
        for lay in lays:
            proc = subprocess.Popen(["ogr2ogr", "-f", "GeoJSONSeq", "-t_srs", "EPSG:4326", "/vsistdout/", src, lay], stdout=subprocess.PIPE, text=True, encoding="utf-8", errors="replace")
            for ln in proc.stdout:
                ln = ln.lstrip("\x1e").strip()
                if not ln:
                    continue
                try:
                    f = json.loads(ln)
                except Exception:
                    continue
                p = f.get("properties") or {}
                f["properties"] = {"municipio": campo(p, "municipio", "concelho", "munic"), "designacao_no_plano": campo(p, "designacao", "design"),
                                   "classe_2021": campo(p, "classe"), "categoria_2021": campo(p, "categoria", "categ"),
                                   "data_pub_origem": campo(p, "data_pub", "data"), "situacao_pdm": campo(p, "situacao", "situa")}
                yield f
            proc.wait()


def pdm(cols, spP):
    camadas = [("crus", "crus"), ("ran", "srup_ran"), ("ren", "srup_ren_areal"), ("zec", "srup_zec"), ("zpe", "srup_zpe"), ("ap", "srup_areas_protegidas")]
    log("PDM coleções:", camadas)
    ex = {}
    for tipo, cid in camadas:
        if not cid:
            continue
        n = 0
        try:
            fonte = crus_nacional() if cid == "crus" else itens(cid)
            for f in fonte:
                g = f.get("geometry")
                if not g or g["type"] not in ("Polygon", "MultiPolygon"):
                    continue
                p = f.get("properties") or {}
                if tipo not in ex:
                    ex[tipo] = p
                    log("  exemplo", tipo, json.dumps(p, ensure_ascii=False)[:700])
                try:
                    G = make_valid(proj_geom(g)).simplify(1.0)
                except Exception:
                    continue
                if tipo == "ren" and re.search(r"exclus", slug(p.get("tipologia") or "")):
                    continue  # áreas excluídas da REN não são REN
                if tipo == "crus":
                    meta = {"n": p.get("designacao_no_plano") or p.get("categoria_2021") or "", "k": p.get("categoria_2021") or "", "c": p.get("classe_2021") or "",
                            "m": tc(p.get("municipio")), "d": (p.get("data_pub_origem") or "")[:10], "s": p.get("situacao_pdm") or ""}
                else:
                    meta = {"n": p.get("designacao") or p.get("tipologia") or "", "k": p.get("tipologia") or "", "m": tc(p.get("municipio")),
                            "l": p.get("serv_lei") or "", "d": (p.get("serv_data") or "")[:10], "u": p.get("serv_hiperligacao") or ""}
                meta = {a: b for a, b in meta.items() if b}
                if G.is_empty:
                    continue
                try:
                    for k in tkeys_bounds(G.bounds):
                        for pg in polys(G.intersection(tbox(k))):
                            if pg.area < 20:
                                continue
                            rec = dict(meta, y=tipo, h=[enc_ring(pg.exterior.coords)] + [enc_ring(r.coords) for r in pg.interiors])
                            spP.add(k, rec)
                except Exception as e:
                    log("  elemento ignorado", tipo, repr(e)[:80])
                    continue
                n += 1
        except Exception as e:
            log("ERRO PDM", tipo, repr(e)[:200])
        log("PDM", tipo, n, "polígonos")
    spP.flush()
    os.makedirs(os.path.join(OUT, "pdm"), exist_ok=True)
    for k in spP.chaves():
        recs = spP.ler(k)
        with open(os.path.join(OUT, "pdm", "p_%s.js" % k), "w", encoding="utf-8") as f:
            f.write('window.__pdmT("%s",%s);' % (k, json.dumps({"p": recs}, separators=(",", ":"), ensure_ascii=False)))
    return ex


def caop(cols):
    """Distritos, concelhos e freguesias (CAOP 2025, GeoPackage oficial da DGT) em EPSG:3763."""
    import glob, zipfile
    res = {"distrito": [], "municipio": [], "freguesia": []}
    z = os.path.join(W, "caop_cont.zip")
    if not os.path.exists(z):
        try:
            sh("curl -sSfL --retry 5 -o %s https://geo2.dgterritorio.gov.pt/caop/CAOP_Continente_2025-gpkg.zip" % z, tentativas=2)
        except Exception as e:
            # o servidor geo2 da DGT recusa por vezes a ligação segura: usar a mesma CAOP pela OGC API (páginas em cache)
            log("CAOP: GeoPackage indisponível, a usar a OGC API da DGT", repr(e)[:80])
            for nivel, cid in (("distrito", "distritos"), ("municipio", "municipios"), ("freguesia", "freguesias")):
                for ft in itens(cid):
                    try:
                        res[nivel].append((ft.get("properties") or {}, make_valid(proj_geom(ft["geometry"]))))
                    except Exception:
                        pass
                log("CAOP", cid, nivel, len(res[nivel]))
            return res
    zipfile.ZipFile(z).extractall(os.path.join(W, "caop_cont"))
    for g in glob.glob(os.path.join(W, "caop_cont", "**", "*.gpkg"), recursive=True):
        r = subprocess.run('ogrinfo -ro -q "%s"' % g, shell=True, capture_output=True, text=True)
        for lay in re.findall(r"^\d+:\s+(\S+)", r.stdout, re.M):
            nivel = "freguesia" if re.search(r"fregues", lay, re.I) else "municipio" if re.search(r"munic|concelh", lay, re.I) else "distrito" if re.search(r"distrit", lay, re.I) else None
            if not nivel or res[nivel]:
                continue
            f = os.path.join(W, "caop_%s.geojson" % lay)
            subprocess.run('ogr2ogr -f GeoJSON -t_srs EPSG:4326 -lco RFC7946=YES "%s" "%s" "%s"' % (f, g, lay), shell=True)
            d = json.load(open(f, encoding="utf-8"))
            for ft in d["features"]:
                try:
                    res[nivel].append((ft["properties"], make_valid(proj_geom(ft["geometry"]))))
                except Exception:
                    pass
            log("CAOP", lay, nivel, len(res[nivel]), json.dumps(d["features"][0]["properties"], ensure_ascii=False)[:250] if d["features"] else "")
    return res


def nome(p, nivel):
    if p.get(nivel):
        return tc(p[nivel])
    pri = {"distrito": [r"^distrito$", r"distrito", r"nome"], "municipio": [r"^municipio$", r"^concelho$", r"munic", r"concelho", r"nome"],
           "freguesia": [r"^freguesia$", r"freguesia", r"nome"]}[nivel]
    for pat in pri:
        for k, v in p.items():
            if isinstance(v, str) and re.search(pat, slug(k).replace("-", "_")) and not re.fullmatch(r"[\d ]+", v):
                return v
    return ""


# ---------------------------------------------------------------- DEM
def dem_regiao(b, res, dst, crs="EPSG:3763"):
    import rasterio
    from rasterio.warp import reproject, Resampling
    from rasterio.transform import from_origin
    x0, y0, x1, y1 = b
    w, h = int(math.ceil((x1 - x0) / res)) + 1, int(math.ceil((y1 - y0) / res)) + 1
    arr = np.zeros((h, w), dtype=np.float32)
    tr = from_origin(x0, y1, res, res)
    lons, lats = Transformer.from_crs(crs, "EPSG:4326", always_xy=True).transform([x0, x1, x0, x1], [y0, y0, y1, y1])
    for la in range(int(math.floor(min(lats))), int(math.floor(max(lats))) + 1):
        for lo in range(int(math.floor(min(lons))), int(math.floor(max(lons))) + 1):
            nm = "Copernicus_DSM_COG_10_%s%02d_00_%s%03d_00_DEM" % ("N" if la >= 0 else "S", abs(la), "E" if lo >= 0 else "W", abs(lo))
            u = "/vsicurl/https://copernicus-dem-30m.s3.amazonaws.com/%s/%s.tif" % (nm, nm)
            try:
                with rasterio.open(u) as src:
                    tmp = np.full((h, w), np.nan, dtype=np.float32)
                    reproject(rasterio.band(src, 1), tmp, dst_transform=tr, dst_crs=crs, resampling=Resampling.average, dst_nodata=np.nan)
                    m = ~np.isnan(tmp)
                    arr[m] = tmp[m]
            except Exception as e:
                if "404" not in str(e) and "not recognized" not in str(e):
                    log("  DEM", nm, repr(e)[:120])
    a16 = np.clip(np.round(arr), -500, 3000).astype("<i2")
    with open(dst, "w") as f:
        f.write("window.__DEM=" + json.dumps({"x0": x0, "y1": y1, "res": res, "w": w, "h": h, "b64": base64.b64encode(a16.tobytes()).decode()}) + ";")
    return float(a16[a16 > 0].min()) if (a16 > 0).any() else 0.0


# ---------------------------------------------------------------- principal
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--todas", action="store_true")
    ap.add_argument("--so", default="", help="osm,ms,pdm,regioes")
    a = ap.parse_args()
    passos = set((a.so or "osm,ms,pdm,regioes").split(","))
    os.makedirs(W, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    spB, spM, spC, spP = Spool(os.path.join(W, "sb")), Spool(os.path.join(W, "sm")), Spool(os.path.join(W, "sc")), Spool(os.path.join(W, "sp"))
    lug = []
    global _SPP
    _SPP = spP
    try:
        cols = colecoes()
    except Exception as e:
        log("aviso: lista de coleções DGT indisponível", repr(e)[:80])
        cols = []
    ad = caop(cols)
    if "pdm" in passos:
        try:
            pdm(cols, spP)
        except Exception as e:
            log("ERRO PDM", repr(e))
    if "osm" in passos:
        osm(spB, spC, lug)
    if "ms" in passos:
        try:
            microsoft(spM)
        except Exception as e:
            log("ERRO Microsoft", repr(e))
    idx = montar_edificios(spB, spM, spC, None)
    # regiões = distritos do continente
    regs = []
    dist = ad.get("distrito") or []
    if not dist and ad.get("municipio"):
        # agrega concelhos por distrito se a CAOP só trouxer municípios
        grp = defaultdict(list)
        for p, G in ad["municipio"]:
            dn = nome(p, "distrito")
            if dn:
                grp[dn].append(G)
        from shapely.ops import unary_union
        dist = [({"distrito": k}, unary_union(v)) for k, v in grp.items()]
    mun = ad.get("municipio") or []
    fre = ad.get("freguesia") or []
    os.makedirs(os.path.join(OUT, "regioes"), exist_ok=True)
    for p, G in dist:
        dn = nome(p, "distrito") or nome(p, "municipio")
        if not dn or G.is_empty:
            continue
        sl = slug(dn)
        Gb = G.buffer(2000)
        b = [math.floor(v / 100) * 100 for v in Gb.bounds[:2]] + [math.ceil(v / 100) * 100 for v in Gb.bounds[2:]]
        pasta = os.path.join(OUT, "regioes", sl)
        os.makedirs(pasta, exist_ok=True)
        ks = {k: v for k, v in idx.items() if tbox(k).intersects(Gb)}
        nb = sum(v[0] for v in ks.values())
        area = (b[2] - b[0]) * (b[3] - b[1])
        res = 100.0 if area < 1.3e10 else 150.0
        base = dem_regiao(b, res, os.path.join(pasta, "dem.js"))
        # lugares
        L = {"conc": [], "freg": [], "loc": []}
        for pp, GG in mun:
            if GG.representative_point().within(G):
                c = GG.representative_point()
                L["conc"].append([nome(pp, "municipio"), round(c.x), round(c.y)])
        for pp, GG in fre:
            c = GG.representative_point()
            if c.within(G):
                L["freg"].append([nome(pp, "freguesia"), nome(pp, "municipio"), round(c.x), round(c.y)])
        for l in lug:
            if Gb.contains(Point(l["x"], l["y"])):
                L["loc"].append([l["n"], PLACES.get(l["k"], 4), l["x"], l["y"]])
        L["loc"].sort(key=lambda r: (r[1], r[0]))
        cap = [r for r in L["conc"] if slug(r[0]) == sl]
        cx, cy = (cap[0][1], cap[0][2]) if cap else (round(G.representative_point().x), round(G.representative_point().y))
        with open(os.path.join(pasta, "lugares.js"), "w", encoding="utf-8") as f:
            f.write("window.__LUG=" + json.dumps(L, ensure_ascii=False, separators=(",", ":")) + ";")
        with open(os.path.join(pasta, "index.js"), "w", encoding="utf-8") as f:
            f.write("window.__TI=" + json.dumps({"ox": OX, "oy": OY, "ts": TS, "nb": nb, "tiles": ks}, separators=(",", ":")) + ";")
        regs.append({"s": sl, "n": dn, "c": [cx, cy], "b": b, "nb": nb, "base": base, "nc": len(L["conc"]), "nf": len(L["freg"]), "nl": len(L["loc"])})
        log("Região", dn, "mosaicos", len(ks), "edifícios", nb, "concelhos", len(L["conc"]), "freguesias", len(L["freg"]), "localidades", len(L["loc"]))
    regs.sort(key=lambda r: r["n"])
    with open(os.path.join(OUT, "regioes.js"), "w", encoding="utf-8") as f:
        f.write("window.__REG=" + json.dumps({"ox": OX, "oy": OY, "ts": TS, "r": regs, "gerado": time.strftime("%Y-%m-%d")}, ensure_ascii=False) + ";")
    with open(os.path.join(OUT, "LEIA-ME.txt"), "w", encoding="utf-8") as f:
        f.write(__doc__ + "\nFONTES\n- OpenStreetMap (c) contribuidores, ODbL (edifícios, ruas, rios, lugares)\n- Microsoft Building Footprints, ODbL\n"
                "- Copernicus DEM GLO-30 (c) DLR/Airbus, ESA\n- DGT: CRUS, RAN, REN e CAOP via ogcapi.dgterritorio.gov.pt, CC BY 4.0\n")
    log("FIM regiões", len(regs))


if __name__ == "__main__":
    main()
