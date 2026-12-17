# ConstruPilot — mapas abertos (Portugal 3D, Espanha 3D)

Tratamento de dados geográficos **abertos** para a maquete 3D do ConstruPilot. Não contém código da plataforma nem chaves.

- `scripts/portugal3d/build.py` — Portugal continental (CAOP 2025, CRUS, RAN, REN, Rede Natura, OSM, Microsoft, Copernicus)
- `scripts/portugal3d/build_ilhas.py` — Madeira e Açores (PTRA08-UTM)
- `scripts/portugal3d/build_es.py` — Espanha por comunidade autónoma (SIU, IGN, OSM, Microsoft, Copernicus)
- Os resultados ficam nos ramos `dados/*` deste repositório.

Fontes e licenças: OpenStreetMap © contribuidores (ODbL); Microsoft Building Footprints (ODbL); Copernicus DEM GLO-30 © DLR/Airbus, ESA;
DGT — CAOP, CRUS, SRUP (CC BY 4.0); Ministerio de Vivienda y Agenda Urbana — SIU; IGN — límites administrativos.
