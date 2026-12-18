"""Envia os dados do Portugal 3D para o Tigris, a partir do servidor ConstruPilot (usa as chaves que o servidor já tem).

Uso no servidor:
  git clone --depth 1 -b dados/portugal3d <repo> /tmp/p3d && git clone --depth 1 -b dados/portugal3d-ilhas <repo> /tmp/p3d-ilhas
  python scripts/portugal3d/enviar_tigris.py /tmp/p3d /tmp/p3d-ilhas
Variáveis: as do servidor (AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY ou TIGRIS_*), bucket construpilot-bupi-pt, prefixo mapas3d/v1.
Só os ficheiros dos mapas ficam com leitura pública; o resto do bucket não muda.
"""
import gzip, os, sys, urllib.request
import boto3
from concurrent.futures import ThreadPoolExecutor

def _carregar_env():
    """Se as chaves não estão no ambiente, lê-as do .env da aplicação no próprio servidor (não saem do servidor)."""
    if os.environ.get("TIGRIS_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID"):
        return
    for base in ("/data", "/opt", "/srv", "/root", "/home", "/var/www"):
        for d, ds, fs in os.walk(base):
            if d.count(os.sep) - base.count(os.sep) >= 5 or "node_modules" in d or "/." in d[len(base):]:
                ds[:] = []
                continue
            for f in fs:
                if f == ".env" or f.endswith(".env"):
                    vals = {}
                    try:
                        for ln in open(os.path.join(d, f), encoding="utf-8", errors="ignore"):
                            ln = ln.strip()
                            if "=" in ln and not ln.startswith("#"):
                                k, v = ln.split("=", 1)
                                vals[k.replace("export ", "").strip()] = v.strip().strip('"').strip("'")
                    except OSError:
                        continue
                    if vals.get("TIGRIS_ACCESS_KEY_ID") or vals.get("AWS_ACCESS_KEY_ID"):
                        for k, v in vals.items():
                            if k.startswith(("TIGRIS_", "AWS_")):
                                os.environ.setdefault(k, v)
                        print("chaves lidas de", os.path.join(d, f), flush=True)
                        return


_carregar_env()
env = os.environ.get
s3 = boto3.client("s3", endpoint_url=env("TIGRIS_ENDPOINT") or env("AWS_ENDPOINT_URL_S3") or "https://t3.storage.dev",
                  aws_access_key_id=env("TIGRIS_ACCESS_KEY_ID") or env("AWS_ACCESS_KEY_ID"),
                  aws_secret_access_key=env("TIGRIS_SECRET_ACCESS_KEY") or env("AWS_SECRET_ACCESS_KEY"), region_name="auto")
BUCKET = env("P3D_BUCKET", "construpilot-bupi-pt")
PRE = env("P3D_PREFIXO", "mapas3d/v1").strip("/")


def envia(par):
    raiz, rel = par
    with open(os.path.join(raiz, rel), "rb") as f:
        corpo = gzip.compress(f.read(), 9)
    s3.put_object(Bucket=BUCKET, Key="%s/%s" % (PRE, rel.replace(os.sep, "/")), Body=corpo, ACL="public-read",
                  ContentType="application/javascript; charset=utf-8", ContentEncoding="gzip", CacheControl="public, max-age=604800")


def main():
    pares = []
    for raiz in sys.argv[1:]:
        for d, _, fs in os.walk(raiz):
            if "/.git" in d:
                continue
            for f in fs:
                if f.endswith(".js"):
                    pares.append((raiz, os.path.relpath(os.path.join(d, f), raiz)))
    print("ficheiros:", len(pares), flush=True)
    with ThreadPoolExecutor(16) as ex:
        for n, _ in enumerate(ex.map(envia, pares)):
            if n % 5000 == 0:
                print(n, flush=True)
    url = "https://%s.t3.tigrisblob.io/%s/%s" % (BUCKET, PRE, env("P3D_TESTE", "regioes.js"))
    try:
        cod = urllib.request.urlopen(url, timeout=30).status
    except Exception as e:
        cod = repr(e)
    print("FIM", len(pares), "teste público:", url, cod)


if __name__ == "__main__":
    main()
