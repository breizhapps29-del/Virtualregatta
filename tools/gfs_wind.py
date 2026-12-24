#!/usr/bin/env python3
"""Vent GFS 0,25° de la NOAA, découpé pour l'appli de routage.

Lancé par .github/workflows/wind.yml. Cherche la dernière prévision GFS complète (jusqu'à 384 h) sur le
dépôt public de la NOAA (AWS), télécharge seulement le vent à 10 m (UGRD/VGRD) de chaque échéance, et écrit :

  <run>/c1.bin.gz          grille à 1° sur toute la zone, échéances 0-120 h (chaque heure) puis 123-384 h (toutes les 3 h)
  <run>/f/<lat>_<lon>.bin.gz  tuiles de 10° x 10° à 0,25° (41 x 41 points), échéances 0-120 h, chaque heure
  manifest.json            description des fichiers et heure de la prévision

Deux zones, tirées du même téléchargement : l'Atlantique à la racine de la branche, et la mer de Tasman (Sydney-Hobart)
dans le dossier aus/ (même format, son propre manifest.json).

Valeurs : entiers 16 bits petit-boutiste, en dixièmes de nœud, ordre [échéance][u puis v][latitude croissante][longitude croissante].
u et v sont les composantes du vent vers lequel il souffle (convention météo des fichiers GRIB : u vers l'est, v vers le nord).

Usage : gfs_wind.py manifeste_precedent.json dossier_de_sortie
"""
import concurrent.futures as cf
import datetime as dt
import gzip
import json
import os
import shutil
import sys
import tempfile
import time

import numpy as np
import pygrib
import requests

BASE = 'https://noaa-gfs-bdp-pds.s3.amazonaws.com'
KN = 1.943844
LAT0, LAT1, LON0, LON1 = -70, 70, -85, 25          # Atlantique : Transat, Route du Rhum, retour du Jules Verne
# Zones publiées : (dossier, lat0, lat1, lon0, lon1). Bornes multiples de 10 (tuiles de 10°).
AREAS = [('', LAT0, LAT1, LON0, LON1), ('aus', -50, -30, 140, 160)]   # aus : Sydney-Hobart (mer de Tasman, détroit de Bass)
HOURS = list(range(0, 121)) + list(range(123, 385, 3))
FINE_H = 120                                       # tuiles fines : 0 à 120 h (5 jours)
TILE = 10

S = requests.Session()


def url(run, fh, idx=False):
    d, h = run.strftime('%Y%m%d'), run.strftime('%H')
    return f'{BASE}/gfs.{d}/{h}/atmos/gfs.t{h}z.pgrb2.0p25.f{fh:03d}' + ('.idx' if idx else '')


def get(u, **kw):
    for k in range(5):
        try:
            r = S.get(u, timeout=60, **kw)
            if r.status_code == 200 or r.status_code == 206:
                return r
            if r.status_code == 404:
                return None
        except requests.RequestException:
            pass
        time.sleep(2 + 3 * k)
    raise RuntimeError('échec du téléchargement : ' + u)


def latest_run():
    now = dt.datetime.now(dt.timezone.utc)
    r0 = now.replace(minute=0, second=0, microsecond=0, hour=now.hour // 6 * 6)
    for k in range(6):
        run = r0 - dt.timedelta(hours=6 * k)
        r = S.head(url(run, 384, True), timeout=30)
        if r.status_code == 200:
            return run
    raise RuntimeError('aucune prévision GFS complète trouvée')


def ranges(run, fh):
    r = get(url(run, fh, True))
    if r is None:
        raise RuntimeError(f'index absent pour f{fh:03d}')
    lines = [l.split(':') for l in r.text.strip().split('\n')]
    out = {}
    for i, l in enumerate(lines):
        if len(l) > 4 and ((l[3] in ('UGRD', 'VGRD') and l[4] == '10 m above ground') or (l[3] == 'PRMSL' and l[4] == 'mean sea level')):
            a = int(l[1])
            b = int(lines[i + 1][1]) - 1 if i + 1 < len(lines) else ''
            out[l[3]] = f'bytes={a}-{b}'
    if 'UGRD' not in out or 'VGRD' not in out:
        raise RuntimeError(f'vent à 10 m introuvable dans f{fh:03d}')
    return out


def idx(la0, la1, lo0, lo1):
    lats = np.arange(la0, la1 + 1e-9, 0.25)
    lons = np.arange(lo0, lo1 + 1e-9, 0.25)
    return np.round((90 - lats) / 0.25).astype(int), np.round((lons % 360) / 0.25).astype(int) % 1440


IDX = [idx(*a[1:]) for a in AREAS]


def field(run, fh, var, rg, scale=KN * 10):
    r = get(url(run, fh), headers={'Range': rg})
    with tempfile.NamedTemporaryFile(suffix='.grb2', delete=False) as f:
        f.write(r.content)
        name = f.name
    try:
        g = pygrib.open(name)
        m = g.message(1)
        a = np.asarray(m.values, dtype=np.float32)
        g.close()
    finally:
        os.unlink(name)
    if a.shape != (721, 1440):
        raise RuntimeError(f'grille inattendue {a.shape} pour {var} f{fh:03d}')
    return [np.clip(np.round(a[np.ix_(I, J)] * scale), -32767, 32767).astype('<i2') for I, J in IDX]


def one(run, fh):
    rg = ranges(run, fh)
    p = None
    # Pression au niveau de la mer (isobares de la carte), en dixièmes d'hPa, toutes les 3 h ; facultative.
    if fh % 3 == 0 and 'PRMSL' in rg:
        try:
            p = field(run, fh, 'PRMSL', rg['PRMSL'], 0.1)
        except Exception as e:
            print('pression absente', fh, e)
    return fh, field(run, fh, 'UGRD', rg['UGRD']), field(run, fh, 'VGRD', rg['VGRD']), p


def main():
    prev_path, out = sys.argv[1], sys.argv[2]
    try:
        prev = json.load(open(prev_path))
    except Exception:
        prev = {}
    run = latest_run()
    rid = run.strftime('%Y%m%d%H')
    gh_out = os.environ.get('GITHUB_OUTPUT')
    # Republier aussi quand une zone récente n'a pas encore son manifeste (première publication de la zone).
    missing = [a[0] for a in AREAS[1:] if not os.path.exists(os.path.join(out, a[0], 'manifest.json'))]
    if prev.get('id') == rid and not os.environ.get('FORCE') and not missing:
        print('Prévision', rid, 'déjà publiée.')
        if gh_out:
            open(gh_out, 'a').write('new=false\n')
        return
    print('Prévision', rid)
    PH = [h for h in HOURS if h % 3 == 0]
    data = [np.zeros((len(HOURS), 2, len(I), len(J)), dtype='<i2') for I, J in IDX]
    pres = [np.zeros((len(PH), len(I), len(J)), dtype='<i2') for I, J in IDX]
    pres_ok = True
    t = time.time()
    with cf.ThreadPoolExecutor(8) as ex:
        for fh, u, v, p in ex.map(lambda h: one(run, h), HOURS):
            k = HOURS.index(fh)
            for z in range(len(AREAS)):
                data[z][k, 0], data[z][k, 1] = u[z], v[z]
            if fh % 3 == 0:
                if p is None:
                    pres_ok = False
                else:
                    for z in range(len(AREAS)):
                        pres[z][PH.index(fh)] = p[z]
    print(f'{len(HOURS)} échéances en {time.time() - t:.0f} s')
    for z, (sub, la0, la1, lo0, lo1) in enumerate(AREAS):
        zout = os.path.join(out, sub) if sub else out
        os.makedirs(zout, exist_ok=True)
        zprev = prev
        if sub:
            try:
                zprev = json.load(open(os.path.join(zout, 'manifest.json')))
            except Exception:
                zprev = {}
        publish(run, rid, zout, zprev, data[z], pres[z] if pres_ok else None, PH, la0, la1, lo0, lo1)
    if gh_out:
        open(gh_out, 'a').write('new=true\n')


def publish(run, rid, out, prev, data, pres, PH, LAT0, LAT1, LON0, LON1):
    pres_ok = pres is not None
    base = os.path.join(out, rid)
    os.makedirs(os.path.join(base, 'f'), exist_ok=True)
    coarse = data[:, :, ::4, ::4]
    with gzip.open(os.path.join(base, 'c1.bin.gz'), 'wb', compresslevel=6) as f:
        f.write(np.ascontiguousarray(coarse).tobytes())
    nf = FINE_H + 1
    n = TILE * 4 + 1
    tiles = []
    for la in range(LAT0, LAT1, TILE):
        for lo in range(LON0, LON1, TILE):
            i0, j0 = (la - LAT0) * 4, (lo - LON0) * 4
            blk = data[:nf, :, i0:i0 + n, j0:j0 + n]
            with gzip.open(os.path.join(base, 'f', f'{la}_{lo}.bin.gz'), 'wb', compresslevel=6) as f:
                f.write(np.ascontiguousarray(blk).tobytes())
            tiles.append(f'{la}_{lo}')
    # Grille à 0,5° sur toute la prévision (16 jours), en tuiles de 10° : pour la fin de route, au-delà des 5 jours à 0,25°.
    os.makedirs(os.path.join(base, 'h'), exist_ok=True)
    half = data[:, :, ::2, ::2]
    nh = TILE * 2 + 1
    for la in range(LAT0, LAT1, TILE):
        for lo in range(LON0, LON1, TILE):
            i0, j0 = (la - LAT0) * 2, (lo - LON0) * 2
            blk = half[:, :, i0:i0 + nh, j0:j0 + nh]
            with gzip.open(os.path.join(base, 'h', f'{la}_{lo}.bin.gz'), 'wb', compresslevel=6) as f:
                f.write(np.ascontiguousarray(blk).tobytes())
    if pres_ok:
        with gzip.open(os.path.join(base, 'p1.bin.gz'), 'wb', compresslevel=6) as f:
            f.write(np.ascontiguousarray(pres[:, ::4, ::4]).tobytes())
    man = {
        'id': rid, 'run': run.strftime('%Y-%m-%dT%H:%MZ'), 't0': int(run.timestamp() * 1000),
        'made': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%MZ'), 'scale': 0.1,
        'coarse': {'file': rid + '/c1.bin.gz', 'd': 1, 'lat0': LAT0, 'lon0': LON0, 'nLat': coarse.shape[2], 'nLon': coarse.shape[3], 'hours': HOURS},
        'fine': {'dir': rid + '/f/', 'd': 0.25, 'tile': TILE, 'n': n, 'lat0': LAT0, 'lat1': LAT1, 'lon0': LON0, 'lon1': LON1, 'hours': FINE_H + 1},
        'far': {'dir': rid + '/h/', 'd': 0.5, 'tile': TILE, 'n': TILE * 2 + 1, 'lat0': LAT0, 'lat1': LAT1, 'lon0': LON0, 'lon1': LON1},
    }
    if pres_ok:
        man['pres'] = {'file': rid + '/p1.bin.gz', 'd': 1, 'lat0': LAT0, 'lon0': LON0, 'nLat': coarse.shape[2], 'nLon': coarse.shape[3], 'hours': PH, 'scale': 0.1}
    # On garde aussi la prévision précédente : le jeu ne passe à la nouvelle que 6 h après son heure de départ (à 0 h, 6 h, 12 h, 18 h UTC).
    keep = [rid]
    # Prévision précédente : celle du dernier passage, ou, si on republie la même, l'autre que gardait le manifeste.
    others = [prev.get('id')] + [r.get('id') for r in prev.get('runs', [])]
    pid = next((x for x in others if x and x != rid and os.path.isdir(os.path.join(out, x))), None)
    if pid:
        keep.append(pid)
    for dname in os.listdir(out):
        if len(dname) == 10 and dname.isdigit() and dname not in keep:
            shutil.rmtree(os.path.join(out, dname))
    runs = [{k: man[k] for k in ('id', 't0', 'coarse', 'fine', 'far', 'pres') if k in man}]
    for r in prev.get('runs', []) + [prev]:
        if pid and r.get('id') == pid and len(runs) < 2:
            runs.append({k: r[k] for k in ('id', 't0', 'coarse', 'fine', 'far', 'pres') if k in r})
    man['runs'] = runs
    json.dump(man, open(os.path.join(out, 'manifest.json'), 'w'))
    size = sum(os.path.getsize(os.path.join(dp, f)) for dp, _, fs in os.walk(out) for f in fs)
    print(f'{out} : {len(tiles)} tuiles, {size / 1e6:.1f} Mo au total')


if __name__ == '__main__':
    main()
