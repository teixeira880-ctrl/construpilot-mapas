"""Portugal 3D: Regiões Autónomas (Madeira e Açores) no mesmo formato do continente.

Cada região tem a sua projeção oficial (PTRA08-UTM/ITRF93) e a sua grelha de 4 km. Os mosaicos
ficam dentro da pasta da região: out/regioes/<slug>/{index,dem,lugares}.js, zonas/, pdm/.
A lista das regiões vai para out/regioes-ilhas.js (o visualizador junta-a à do continente).

PDM: os Açores e a Madeira não estão na CRUS da DGT. Usam-se os serviços oficiais abertos
que respondem: PDM de Angra do Heroísmo e de Nordeste (INSPIRE), Parques Naturais de Ilha (IDE.A).
"""
import glob, json, math, os, re, subprocess, sys, time, zipfile
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build as B
from pyproj import Transformer
from shapely import make_valid
from shapely.geometry import Point, box, shape
from shapely.ops import unary_union

log = B.log
W = "work_ilhas"
B.W = W
OUT = "out"
REG = [
    # slug, nome, grupo, epsg, fuso UTM, bbox lon/lat, ilhas (para os textos)
    ("madeira", "Madeira e Porto Santo", "Madeira", 5016, 28, (-17.40, 32.35, -16.20, 33.15), "madeira"),
    ("acores-oriental", "Açores — São Miguel e Santa Maria", "Açores", 5015, 26, (-26.00, 36.85, -24.95, 37.95), "acores"),
    ("acores-central", "Açores — Terceira, Graciosa, São Jorge, Pico e Faial", "Açores", 5015, 26, (-28.90, 38.30, -26.95, 39.15), "acores"),
    ("acores-ocidental", "Açores — Flores e Corvo", "Açores", 5014, 25, (-31.35, 39.33, -30.95, 39.80), "acores"),
]
PDM_SRC = [
    # (tipo, nome do serviço, url WFS, padrão da camada)
    ("crus", "PDM de Angra do Heroísmo (INSPIRE)", "http://ciranda.cmah.pt/inspire/usosolo_pdm.map", r"ZoningElement"),
    ("crus", "PDM de Nordeste (INSPIRE)", "https://sigweb.cmnordeste.pt/geoserver/igi.inspire_lu_pdm/wfs", r"zon|ordena|categ|qualif"),
] + [("ap", "Parque Natural de Ilha", "https://visualizador-idea.ambiente.azores.gov.pt/postgresql/idea/public/pgpni_%s/cgi-bin/qgis_mapserv.fcgi" % i,
      r"parque.?natural|parquenatural") for i in ("smg", "sma", "ter", "gra", "sjo", "pic", "fai", "flo", "cor")]


def sh(c):
    log("$", c[:220])
    return subprocess.run(c, shell=True, check=False, capture_output=True, text=True)


def wfs_geojson(url, padrao, dst):
    """Descarrega as camadas que correspondem ao padrão para GeoJSON (EPSG:4326) com o ogr2ogr."""
    r = sh('ogrinfo -ro -q "WFS:%s"' % url)
    camadas = re.findall(r"^\d+:\s+(\S+)", r.stdout, re.M)
    alvo = [c for c in camadas if re.search(padrao, c, re.I)]
    log("  camadas", url[:80], len(camadas), "->", alvo[:6])
    out = []
    for n, c in enumerate(alvo[:6]):
        f = "%s_%d.geojson" % (dst, n)
        sh('ogr2ogr -f GeoJSON -t_srs EPSG:4326 -lco RFC7946=YES "%s" "WFS:%s" "%s"' % (f, url, c))
        if os.path.exists(f) and os.path.getsize(f) > 100:
            out.append((c, f))
    return out


def caop():
    """Concelhos e freguesias da CAOP 2025 (RAA e RAM), da DGT."""
    res = {"municipio": [], "freguesia": []}
    for reg in ("RAA", "RAM"):
        z = os.path.join(W, "caop_%s.zip" % reg)
        if not os.path.exists(z):
            sh("curl -sSfL --retry 5 -o %s https://geo2.dgterritorio.gov.pt/caop/CAOP_%s_2025-gpkg.zip" % (z, reg))
        try:
            zipfile.ZipFile(z).extractall(os.path.join(W, "caop_" + reg))
        except Exception as e:
            log("ERRO CAOP", reg, repr(e))
            continue
        for g in glob.glob(os.path.join(W, "caop_" + reg, "**", "*.gpkg"), recursive=True):
            r = sh('ogrinfo -ro -q "%s"' % g)
            for lay in re.findall(r"^\d+:\s+(\S+)", r.stdout, re.M):
                nivel = "freguesia" if re.search(r"fregues", lay, re.I) else "municipio" if re.search(r"munic|concelh", lay, re.I) else None
                if not nivel:
                    continue
                f = os.path.join(W, "%s_%s.geojson" % (reg, lay))
                sh('ogr2ogr -f GeoJSON -t_srs EPSG:4326 -lco RFC7946=YES "%s" "%s" "%s"' % (f, g, lay))
                try:
                    d = json.load(open(f, encoding="utf-8"))
                except Exception:
                    continue
                log("CAOP", reg, lay, nivel, len(d["features"]), json.dumps(d["features"][0]["properties"], ensure_ascii=False)[:300] if d["features"] else "")
                for ft in d["features"]:
                    try:
                        res[nivel].append((ft["properties"], shape(ft["geometry"])))
                    except Exception:
                        pass
    return res


def prop(p, *pads):
    for pad in pads:
        for k, v in p.items():
            if isinstance(v, str) and v.strip() and re.search(pad, k, re.I):
                return v.strip()
    return ""


def main():
    os.makedirs(W, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    pbfs = {"madeira": os.path.join(W, "portugal.osm.pbf"), "acores": os.path.join(W, "azores.osm.pbf")}
    sh("curl -sSfL --retry 5 -o %s https://download.geofabrik.de/europe/portugal-latest.osm.pbf" % pbfs["madeira"])
    sh("curl -sSfL --retry 5 -o %s https://download.geofabrik.de/europe/azores-latest.osm.pbf" % pbfs["acores"])
    ad = caop()
    # PDM e parques (lon/lat), descarregados uma vez
    fontes = []
    for tipo, nome, url, pad in PDM_SRC:
        try:
            for c, f in wfs_geojson(url, pad, os.path.join(W, "pdm_%d" % len(fontes))):
                d = json.load(open(f, encoding="utf-8"))
                if d["features"]:
                    log("  exemplo", nome, c, json.dumps(d["features"][0]["properties"], ensure_ascii=False)[:500])
                fontes.append((tipo, nome, d["features"]))
        except Exception as e:
            log("ERRO PDM", nome, repr(e)[:150])
    regs = []
    for sl, nm, grupo, epsg, fuso, bb, ilha in REG:
        log("=== Região", nm, "EPSG:%d" % epsg)
        T = Transformer.from_crs("EPSG:4326", "EPSG:%d" % epsg, always_xy=True)
        xs, ys = T.transform([bb[0], bb[2], bb[0], bb[2]], [bb[1], bb[1], bb[3], bb[3]])
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        B.T = T
        B.OX, B.OY = math.floor(x0 / 4000) * 4000 - 4000, math.floor(y0 / 4000) * 4000 - 4000
        pasta = os.path.join(OUT, "regioes", sl)
        B.OUT = pasta
        os.makedirs(pasta, exist_ok=True)
        wr = os.path.join(W, sl)
        spB, spM, spC, spP = B.Spool(wr + "/sb"), B.Spool(wr + "/sm"), B.Spool(wr + "/sc"), B.Spool(wr + "/sp")
        B._SPP = spP
        # OSM recortado à região
        rp = os.path.join(W, sl + ".osm.pbf")
        sh("osmium extract -O -b %f,%f,%f,%f -o %s %s" % (bb[0], bb[1], bb[2], bb[3], rp, pbfs[ilha]))
        lug = []
        try:
            B.osm(spB, spC, lug, pbf=rp)
        except Exception as e:
            log("ERRO OSM", sl, repr(e))
        # Microsoft (só os quadkeys desta região)
        def qk(q, bb=bb):
            x = y = 0
            for c in q:
                x, y = x * 2 + (int(c) & 1), y * 2 + (int(c) >> 1)
            n = 2 ** len(q)
            lo0, lo1 = x / n * 360 - 180, (x + 1) / n * 360 - 180
            la1 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
            la0 = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
            return lo1 > bb[0] and lo0 < bb[2] and la1 > bb[1] and la0 < bb[3]
        try:
            B.microsoft(spM, filtro=qk)
        except Exception as e:
            log("ERRO Microsoft", sl, repr(e))
        # PDM / parques
        rb = box(*bb)
        nP = 0
        for tipo, nome, feats in fontes:
            for ft in feats:
                g = ft.get("geometry")
                if not g or g["type"] not in ("Polygon", "MultiPolygon"):
                    continue
                try:
                    Gll = shape(g)
                    if not Gll.intersects(rb):
                        continue
                    G = make_valid(B.proj_geom(g)).simplify(1.0)
                except Exception:
                    continue
                p = ft.get("properties") or {}
                if tipo == "crus":
                    meta = {"n": prop(p, r"specific|design|nome|categ|qualif|class", r"name"), "k": prop(p, r"categ|hilucs|qualif"),
                            "c": prop(p, r"classe|regulation|regime"), "m": prop(p, r"munic|concelho"), "f": nome}
                else:
                    meta = {"n": prop(p, r"design|nome|name|parque") or nome, "k": nome, "f": nome}
                meta = {a: b for a, b in meta.items() if b}
                for k in B.tkeys_bounds(G.bounds):
                    for pg in B.polys(G.intersection(B.tbox(k))):
                        if pg.area < 20:
                            continue
                        spP.add(k, dict(meta, y=tipo, h=[B.enc_ring(pg.exterior.coords)] + [B.enc_ring(r.coords) for r in pg.interiors]))
                        nP += 1
        spP.flush()
        os.makedirs(os.path.join(pasta, "pdm"), exist_ok=True)
        for k in spP.chaves():
            with open(os.path.join(pasta, "pdm", "p_%s.js" % k), "w", encoding="utf-8") as f:
                f.write('window.__pdmT("%s",%s);' % (k, json.dumps({"p": spP.ler(k)}, separators=(",", ":"), ensure_ascii=False)))
        idx = B.montar_edificios(spB, spM, spC, None)
        nb = sum(v[0] for v in idx.values())
        # relevo
        b4 = [math.floor(x0 / 100) * 100, math.floor(y0 / 100) * 100, math.ceil(x1 / 100) * 100, math.ceil(y1 / 100) * 100]
        res = 100.0 if (b4[2] - b4[0]) * (b4[3] - b4[1]) < 1.3e10 else 150.0
        base = B.dem_regiao(b4, res, os.path.join(pasta, "dem.js"), crs="EPSG:%d" % epsg)
        # lugares
        L = {"conc": [], "freg": [], "loc": []}
        for nivel, chave in (("municipio", "conc"), ("freguesia", "freg")):
            vistos = set()
            for p, Gll in ad[nivel]:
                c = Gll.representative_point()
                if not rb.contains(c):
                    continue
                x, y = T.transform(c.x, c.y)
                nmf = B.tc(prop(p, r"^freguesia$", r"fregues") if nivel == "freguesia" else prop(p, r"^municipio$", r"munic", r"concelho"))
                if not nmf or (nmf, nivel) in vistos and nivel == "municipio":
                    continue
                vistos.add((nmf, nivel))
                if chave == "conc":
                    L["conc"].append([nmf, round(x), round(y)])
                else:
                    L["freg"].append([nmf, B.tc(prop(p, r"^municipio$", r"munic")), round(x), round(y)])
        for l in lug:
            L["loc"].append([l["n"], B.PLACES.get(l["k"], 4), l["x"], l["y"]])
        L["loc"].sort(key=lambda r: (r[1], r[0]))
        cap = {"madeira": "Funchal", "acores-oriental": "Ponta Delgada", "acores-central": "Angra do Heroísmo", "acores-ocidental": "Santa Cruz das Flores"}[sl]
        cc = [r for r in L["conc"] if B.slug(r[0]) == B.slug(cap)] or [r for r in L["loc"] if B.slug(r[0]) == B.slug(cap)]
        if cc:
            cx, cy = (cc[0][1], cc[0][2]) if len(cc[0]) == 3 else (cc[0][2], cc[0][3])
        else:
            cx, cy = round((x0 + x1) / 2), round((y0 + y1) / 2)
        with open(os.path.join(pasta, "lugares.js"), "w", encoding="utf-8") as f:
            f.write("window.__LUG=" + json.dumps(L, ensure_ascii=False, separators=(",", ":")) + ";")
        with open(os.path.join(pasta, "index.js"), "w", encoding="utf-8") as f:
            f.write("window.__TI=" + json.dumps({"ox": B.OX, "oy": B.OY, "ts": B.TS, "nb": nb, "tiles": idx}, separators=(",", ":")) + ";")
        pj = {"epsg": epsg, "nome": "PTRA08-UTM/ITRF93 fuso %d" % fuso, "lat0": 0, "lon0": -183 + 6 * fuso, "k0": 0.9996, "fe": 500000, "fn": 0}
        regs.append({"s": sl, "n": nm, "g": grupo, "c": [cx, cy], "b": b4, "nb": nb, "base": base, "pj": pj, "zb": "regioes/%s/" % sl,
                     "nc": len(L["conc"]), "nf": len(L["freg"]), "nl": len(L["loc"]), "npdm": nP})
        log("Região", nm, "edifícios", nb, "concelhos", len(L["conc"]), "freguesias", len(L["freg"]), "localidades", len(L["loc"]), "manchas PDM", nP)
    with open(os.path.join(OUT, "regioes-ilhas.js"), "w", encoding="utf-8") as f:
        f.write("(window.__REGS=window.__REGS||[]).push(" + json.dumps({"r": regs, "gerado": time.strftime("%Y-%m-%d")}, ensure_ascii=False) + ");")
    log("FIM ilhas", len(regs))


if __name__ == "__main__":
    main()
