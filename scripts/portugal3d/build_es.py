"""Espanha 3D (ConstruPilot): uma comunidade autónoma por execução, uma região por província.

Uso: python build_es.py <CodINE da comunidade autónoma, ex.: 11 para Galicia>
Saída: out/regioes/es-<provincia>/{index,dem,lugares}.js, zonas/, pdm/  e  out/regioes-es-<CA>.js

Fontes:
- Limites e nomes: IGN (EGRN), via serviço SIU do Ministerio de Vivienda y Agenda Urbana (ArcGIS REST)
- Classe do solo: SIU «Clases de suelo» (urbano, urbanizable, no urbanizable, sistemas generales)
- Edifícios: OpenStreetMap + Catastro INSPIRE (Dirección General del Catastro; não cobre Navarra nem País Basco)
  + Microsoft Building Footprints, sem duplicados; altura pelo n.º de pisos do Catastro; ruas, rios, lugares: OpenStreetMap
- Relevo: Copernicus DEM GLO-30
Projeção: ETRS89 / UTM 29, 30 ou 31 (EPSG:25829/25830/25831) conforme a província; Canárias REGCAN95 / UTM 28 (EPSG:4083).
"""
import json, math, os, re, sys, time, urllib.parse
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import build as B
from pyproj import Transformer
from shapely import make_valid
from shapely.geometry import Point, box, shape

log = B.log
W = "work_es"
B.W = W
OUT = "out"
SIU = "https://mapas.mitma.gob.es/arcgis/rest/services/SIU"
EGRN = SIU + "/ENTIDADES_TERRITORIALES_EGRN/MapServer"
GEOFABRIK = "https://download.geofabrik.de/europe/spain-latest.osm.pbf"
CANARIAS = {"35", "38"}


def arc(url, where="1=1", campos="*", geom=True, env=None, simpl=None):
    """Todos os elementos de uma camada ArcGIS REST, em GeoJSON lon/lat.
    Se o servidor devolver erro (página demasiado pesada), repete com páginas mais pequenas."""
    off, n = 0, 1000
    while True:
        q = {"where": where, "outFields": campos, "returnGeometry": "true" if geom else "false", "outSR": 4326,
             "f": "geojson", "resultOffset": off, "resultRecordCount": n}
        if simpl:
            q["maxAllowableOffset"] = simpl
        if env:
            q.update({"geometry": ",".join("%.5f" % v for v in env), "geometryType": "esriGeometryEnvelope", "inSR": 4326,
                      "spatialRel": "esriSpatialRelIntersects"})
        txt = B.get(url + "/query?" + urllib.parse.urlencode(q), 600)
        try:
            d = json.loads(txt)
            if "error" in d:
                raise ValueError(str(d["error"])[:200])
        except ValueError as e:
            if n > 25:
                n = max(25, n // 4)
                log("ArcGIS: resposta inválida, página reduzida para", n, "-", str(e)[:120], repr(txt[:80]))
                time.sleep(5)
                continue
            raise
        fs = d.get("features", [])
        for f in fs:
            yield f
        if not fs or (len(fs) < n and not d.get("exceededTransferLimit")):
            break
        off += len(fs)


def epsg_prov(cod, lon):
    if cod in CANARIAS:
        return 4083, "REGCAN95 / UTM 28", -15
    z = 29 if lon < -6 else 31 if lon >= 0 else 30
    return 25800 + z, "ETRS89 / UTM %d" % z, -183 + 6 * z


def estado(classe, nucleo=False):
    """(e, u) a partir da classe do SIU: e 0=verde 1=amarelo 2=vermelho; u=1 solo urbano.
    Suelo urbano consolidado: verde; urbano no consolidado e urbanizable: amarelo (precisam de urbanização/planeamento);
    no urbanizable: amarelo, vermelho se protegido; núcleo rural: verde."""
    c = B.slug(classe)
    if "no-urbanizable" in c or "rustico" in c:
        return (2 if "protegid" in c or "especial" in c else 1), 0
    if nucleo or "nucleo-rural" in c:
        return 0, 1
    if "urbano" in c and "urbanizable" not in c:
        return (1 if "no-consolidado" in c else 0), 1
    return 1, 0  # urbanizable, sistemas generales e outros


# ---------------------------------------------------------------- Catastro INSPIRE (edifícios oficiais)
CAT = "https://www.catastro.hacienda.gob.es/INSPIRE/buildings/"
_CAT_ZIPS = None
SEM_CATASTRO = {"31", "01", "20", "48"}  # Navarra e País Basco têm cadastro próprio


def catastro_zips():
    """Lista {código catastral do município (5 dígitos): url do zip} a partir dos feeds ATOM oficiais.
    Só fica em memória quando a lista veio completa (um feed que falhou volta a ser pedido)."""
    global _CAT_ZIPS
    if _CAT_ZIPS is not None:
        return _CAT_ZIPS
    zs, falhou = {}, False
    top = None
    for i in range(5):
        try:
            top = B.get(CAT + "ES.SDGC.BU.atom.xml", 300).decode("utf-8", "ignore")
            break
        except Exception as e:
            log("Catastro: índice falhou, nova tentativa", repr(e)[:100])
            time.sleep(30 * (i + 1))
    if top is None:
        raise RuntimeError("índice do Catastro indisponível")
    feeds = sorted(set(re.findall(r'href="(https?://[^"]+/ES\.SDGC\.bu\.atom_\d+\.xml)"', top, re.I)))
    log("Catastro: %d feeds territoriais" % len(feeds))
    for u in feeds:
        t = None
        for i in range(4):
            try:
                t = B.get(u.replace("http://", "https://"), 300).decode("utf-8", "ignore")
                break
            except Exception as e:
                log("Catastro: feed falhou", u, repr(e)[:100])
                time.sleep(20 * (i + 1))
        if t is None:
            falhou = True
            continue
        for z in set(re.findall(r'href="(https?://[^"]+/A\.ES\.SDGC\.BU\.(\d{5})\.zip)"', t, re.I)):
            zs[z[1]] = urllib.parse.quote(z[0].replace("http://", "https://"), safe=":/%")  # nomes com espaços
    log("Catastro: %d municípios" % len(zs))
    if not falhou:
        _CAT_ZIPS = zs
    return zs


def _cat_mun(cod, url, pasta):
    """Edifícios de um município: [(geometria GeoJSON lon/lat, pisos)]."""
    import subprocess, zipfile
    zp = os.path.join(pasta, cod + ".zip")
    for i in range(4):
        try:
            with open(zp, "wb") as f:
                f.write(B.get(url, 600, tries=3))
            zipfile.ZipFile(zp).namelist()
            break
        except Exception:
            time.sleep(10 * (i + 1))
    else:
        return []
    nomes = zipfile.ZipFile(zp).namelist()
    bg = [n for n in nomes if n.lower().endswith(".building.gml")]
    pg = [n for n in nomes if n.lower().endswith(".buildingpart.gml")]
    if not bg:
        return []
    import csv as _csv, io as _io
    pisos = {}
    if pg:
        r = subprocess.run(["ogr2ogr", "-f", "CSV", "/vsistdout/", "/vsizip/%s/%s" % (zp, pg[0])], capture_output=True, text=True)
        rd = _csv.DictReader(_io.StringIO(r.stdout))
        for row in rd:
            lid = next((v for kk, v in row.items() if kk and kk.lower().endswith("localid")), "") or ""
            fl = next((v for kk, v in row.items() if kk and kk.lower() == "numberoffloorsaboveground"), "") or ""
            if fl.strip().isdigit():
                b = lid.split("_")[0]
                pisos[b] = max(pisos.get(b, 0), int(fl))
    r = subprocess.run(["ogr2ogr", "-f", "GeoJSONSeq", "-t_srs", "EPSG:4326", "/vsistdout/", "/vsizip/%s/%s" % (zp, bg[0])],
                       capture_output=True, text=True)
    if not r.stdout.strip():
        log("Catastro %s: GML sem edifícios" % cod, r.stderr[-200:])
    os.remove(zp)
    out = []
    for ln in r.stdout.splitlines():
        ln = ln.strip("\x1e").strip()
        if not ln:
            continue
        try:
            ft = json.loads(ln)
        except ValueError:
            continue
        pr = ft.get("properties") or {}
        lid = str(next((v for kk, v in pr.items() if kk.lower().endswith("localid")), "") or "")
        out.append((ft.get("geometry"), pisos.get(lid, 0)))
    return out


def catastro(spK, cod_prov, Gll=None):
    """Edifícios oficiais do Catastro da província para o spool spK (mesmo formato do Microsoft)."""
    if cod_prov in SEM_CATASTRO:
        log("Catastro: província %s fora do Catastro comum (cadastro foral)" % cod_prov)
        return 0
    from concurrent.futures import ThreadPoolExecutor
    from shapely.geometry import shape as _shape
    from shapely.prepared import prep
    dentro = prep(Gll.buffer(0.005)) if Gll is not None else None  # só edifícios dentro da província
    fora = 0
    zs = {c: u for c, u in catastro_zips().items() if c.startswith(cod_prov)}
    pasta = os.path.join(W, "cat")
    os.makedirs(pasta, exist_ok=True)
    log("Catastro: província %s, %d municípios" % (cod_prov, len(zs)))
    n = falhas = 0
    with ThreadPoolExecutor(6) as ex:
        for k, res in enumerate(ex.map(lambda cu: _cat_mun(cu[0], cu[1], pasta), sorted(zs.items()))):
            if not res:
                falhas += 1
            for g, fl in res:
                if not g or g.get("type") not in ("Polygon", "MultiPolygon"):
                    continue
                if dentro is not None:
                    try:
                        if not dentro.contains(_shape(g).representative_point()):
                            fora += 1
                            continue
                    except Exception:
                        continue
                try:
                    G = make_valid(B.proj_geom(g))
                except Exception:
                    continue
                for pg in B.polys(G):
                    if pg.area < 6:
                        continue
                    c = pg.representative_point()
                    rec = {"r": B.enc_ring(pg.exterior.coords)}
                    if fl > 0:
                        rec["h"] = round(fl * 3.0, 1)
                        rec["f"] = fl
                    spK.add(B.tkey(c.x, c.y), rec)
                    n += 1
            if k % 25 == 0:
                log("  Catastro %d/%d municípios (%d edifícios)" % (k + 1, len(zs), n))
    spK.flush()
    log("Catastro: %d edifícios, %d municípios sem dados, %d fora da província" % (n, falhas, fora))
    return n


def main():
    ca = sys.argv[1].zfill(2)
    os.makedirs(W, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    cas = {f["properties"]["CodINE"]: f for f in arc(EGRN + "/1", campos="NAMEUNIT,CodINE", simpl=0.0005)}
    if ca not in cas:
        sys.exit("comunidade %s não encontrada: %s" % (ca, sorted(cas)))
    Gca = make_valid(shape(cas[ca]["geometry"]))
    nome_ca = cas[ca]["properties"]["NAMEUNIT"]
    log("Comunidade", ca, nome_ca)
    provs = [f for f in arc(EGRN + "/2", campos="NAMEUNIT,CodINE", env=Gca.bounds, simpl=0.0005) if make_valid(shape(f["geometry"])).representative_point().within(Gca.buffer(0.01))]
    muns = list(arc(EGRN + "/4", campos="NAMEUNIT,CodINE", env=Gca.bounds, simpl=0.0002))
    nome_mun = {m["properties"]["CodINE"]: m["properties"]["NAMEUNIT"] for m in muns}
    log("províncias", [p["properties"]["NAMEUNIT"] for p in provs], "municípios", len(muns))
    # OSM da comunidade
    canarias = ca in CANARIAS or ca == "05"
    pronto = os.path.join("osm", "canary.osm.pbf" if canarias else "spain.osm.pbf")  # descarregado uma vez pelo job 'osm'
    if os.path.exists(pronto) and os.path.getsize(pronto) > 1000000:
        pbf = pronto
        log("OSM já descarregado:", pronto, os.path.getsize(pronto) // 1000000, "MB")
    else:
        pbf = os.path.join(W, "spain.osm.pbf")
        B.sh("curl -sSfL --retry 5 -o %s %s" % (pbf, "https://download.geofabrik.de/africa/canary-islands-latest.osm.pbf" if canarias else GEOFABRIK))
    siu = list(arc(SIU + "/CLASES_DE_SUELO/MapServer/0", campos="ProvINE,ClaseSuelo,NuclRural,FechaBaja", env=Gca.bounds))
    log("SIU clases de suelo:", len(siu))
    regs = []
    for pf in provs:
        cod, nm = pf["properties"]["CodINE"], pf["properties"]["NAMEUNIT"]
        Gll = make_valid(shape(pf["geometry"]))
        bb = Gll.bounds
        epsg, crsn, lon0 = epsg_prov(cod, Gll.representative_point().x)
        sl = "es-" + B.slug(nm)
        T = Transformer.from_crs("EPSG:4326", "EPSG:%d" % epsg, always_xy=True)
        xs, ys = T.transform([bb[0], bb[2], bb[0], bb[2]], [bb[1], bb[1], bb[3], bb[3]])
        x0, y0, x1, y1 = min(xs) - 2000, min(ys) - 2000, max(xs) + 2000, max(ys) + 2000
        B.T = T
        B.OX, B.OY = math.floor(x0 / 4000) * 4000, math.floor(y0 / 4000) * 4000
        pasta = os.path.join(OUT, "regioes", sl)
        B.OUT = pasta
        os.makedirs(pasta, exist_ok=True)
        wr = os.path.join(W, sl)
        spB, spM, spC, spP = B.Spool(wr + "/sb"), B.Spool(wr + "/sm"), B.Spool(wr + "/sc"), B.Spool(wr + "/sp")
        spK = B.Spool(wr + "/sk")
        B._SPP = spP
        log("=== Província", nm, cod, "EPSG:%d" % epsg)
        rp = os.path.join(W, sl + ".osm.pbf")
        B.sh("osmium extract -O -b %f,%f,%f,%f -o %s %s" % (bb[0] - .02, bb[1] - .02, bb[2] + .02, bb[3] + .02, rp, pbf))
        lug = []
        B.osm(spB, spC, lug, pbf=rp)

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
            catastro(spK, cod, Gll)
        except Exception as e:
            log("ERRO Catastro", repr(e)[:150])
        try:
            B.microsoft(spM, filtro=qk, pais="Spain")
        except Exception as e:
            log("ERRO Microsoft", repr(e)[:150])
        # SIU desta província (código INE do município começa pelo da província)
        nP = 0
        for f in siu:
            p = f.get("properties") or {}
            mun = str(p.get("ProvINE") or "")
            if not mun.startswith(cod) or str(p.get("FechaBaja") or "99999999") != "99999999":
                continue
            g = f.get("geometry")
            if not g or g["type"] not in ("Polygon", "MultiPolygon"):
                continue
            try:
                G = make_valid(B.proj_geom(g)).simplify(1.0)
            except Exception:
                continue
            classe = (p.get("ClaseSuelo") or "").strip()
            e, u = estado(classe)
            if str(p.get("NuclRural")) == "1":
                classe += " (núcleo rural)"
                e, u = 0, 1
            meta = {"n": classe.capitalize(), "c": "SIU", "m": nome_mun.get(mun, mun), "e": e, "u": u, "f": "SIU — Ministerio de Vivienda y Agenda Urbana"}
            for k in B.tkeys_bounds(G.bounds):
                for pg in B.polys(G.intersection(B.tbox(k))):
                    if pg.area < 20:
                        continue
                    spP.add(k, dict(meta, y="crus", h=[B.enc_ring(pg.exterior.coords)] + [B.enc_ring(r.coords) for r in pg.interiors]))
                    nP += 1
        spP.flush()
        os.makedirs(os.path.join(pasta, "pdm"), exist_ok=True)
        for k in spP.chaves():
            with open(os.path.join(pasta, "pdm", "p_%s.js" % k), "w", encoding="utf-8") as fo:
                fo.write('window.__pdmT("%s",%s);' % (k, json.dumps({"p": spP.ler(k)}, separators=(",", ":"), ensure_ascii=False)))
        idx = B.montar_edificios(spB, spM, spC, None, extra=spK)
        nb = sum(v[0] for v in idx.values())
        b4 = [math.floor(x0 / 100) * 100, math.floor(y0 / 100) * 100, math.ceil(x1 / 100) * 100, math.ceil(y1 / 100) * 100]
        res = 100.0 if (b4[2] - b4[0]) * (b4[3] - b4[1]) < 1.3e10 else 150.0
        base = B.dem_regiao(b4, res, os.path.join(pasta, "dem.js"), crs="EPSG:%d" % epsg)
        L = {"conc": [], "freg": [], "loc": []}
        for m in muns:
            c = m["properties"]["CodINE"]
            if not str(c).startswith(cod):
                continue
            pt = make_valid(shape(m["geometry"])).representative_point()
            x, y = T.transform(pt.x, pt.y)
            L["conc"].append([m["properties"]["NAMEUNIT"], round(x), round(y)])
        for l in lug:
            L["loc"].append([l["n"], B.PLACES.get(l["k"], 4), l["x"], l["y"]])
        L["loc"].sort(key=lambda r: (r[1], r[0]))
        cap = [r for r in L["loc"] if r[1] <= 1 and B.slug(r[0]) == B.slug(nm.split("/")[0])] or [r for r in L["loc"] if r[1] == 0]
        cx, cy = (cap[0][2], cap[0][3]) if cap else (round((x0 + x1) / 2), round((y0 + y1) / 2))
        with open(os.path.join(pasta, "lugares.js"), "w", encoding="utf-8") as fo:
            fo.write("window.__LUG=" + json.dumps(L, ensure_ascii=False, separators=(",", ":")) + ";")
        with open(os.path.join(pasta, "index.js"), "w", encoding="utf-8") as fo:
            fo.write("window.__TI=" + json.dumps({"ox": B.OX, "oy": B.OY, "ts": B.TS, "nb": nb, "tiles": idx}, separators=(",", ":")) + ";")
        pj = {"epsg": epsg, "nome": crsn, "lat0": 0, "lon0": lon0, "k0": 0.9996, "fe": 500000, "fn": 0}
        regs.append({"s": sl, "n": nm, "g": "Espanha — " + nome_ca, "c": [cx, cy], "b": b4, "nb": nb, "base": base, "pj": pj, "zb": "regioes/%s/" % sl,
                     "nc": len(L["conc"]), "nl": len(L["loc"]), "npdm": nP})
        log("Província", nm, "edifícios", nb, "municípios", len(L["conc"]), "localidades", len(L["loc"]), "manchas SIU", nP)
        import shutil
        shutil.rmtree(wr, ignore_errors=True)
        os.remove(rp)
    with open(os.path.join(OUT, "regioes-es-%s.js" % ca), "w", encoding="utf-8") as fo:
        fo.write("(window.__REGS=window.__REGS||[]).push(" + json.dumps({"r": regs, "ca": nome_ca, "gerado": time.strftime("%Y-%m-%d")}, ensure_ascii=False) + ");")
    log("FIM", nome_ca, len(regs))


if __name__ == "__main__":
    main()
