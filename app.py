import streamlit as st
import requests, time, sys
from threading import Lock
from PIL import Image, ImageOps
import folium
from streamlit_folium import st_folium

from pathlib import Path

MODEL_ID = 'surfaceai-v1'
MODEL_NAME = 'SurfaceAI'

def get_json(url, params, service, timeout=(4,12)):
    try:
        r = requests.get(url, params=params, headers={'User-Agent':'BikeRouteLuebeckEducationalPrototype/1.1','Accept':'application/json'}, timeout=timeout)
        r.raise_for_status()
    except requests.RequestException as e:
        raise ValueError(f'{service}: Netzwerkfehler ({e})') from e
    try:
        return r.json()
    except ValueError as e:
        raise ValueError(f'{service}: keine JSON-Antwort (HTTP {r.status_code}). Bitte später erneut versuchen.') from e

@st.cache_data(ttl=86400,show_spinner=False)
def locate(q):
    q=q.strip()
    if not q: raise ValueError('Bitte Start und Ziel eingeben.')
    query=q if 'lübeck' in q.lower() else q+', Lübeck, Deutschland'
    errors=[]
    try:
        data=get_json('https://photon.komoot.io/api/', {'q':query,'limit':5,'lat':53.867,'lon':10.687,'lang':'de'}, 'Photon')
        for f in data.get('features',[]):
            p=f.get('properties',{})
            if any('lübeck' in str(p.get(k,'')).lower() for k in ('city','county','district','name')):
                x,y=f['geometry']['coordinates'][:2]
                return [float(x),float(y)]
        errors.append('Photon: kein passender Treffer in Lübeck')
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        errors.append(str(e))
    try:
        data=get_json('https://nominatim.openstreetmap.org/search',{'q':query,'format':'jsonv2','limit':1,'countrycodes':'de'},'Nominatim')
        if data: return [float(data[0]['lon']),float(data[0]['lat'])]
        errors.append('Nominatim: Ort nicht gefunden')
    except (ValueError, KeyError, TypeError, AttributeError) as e:
        errors.append(str(e))
    raise ValueError('Adresssuche für '+q+': '+' | '.join(errors))

# Routenvergleich und Nachweis der Herkunft der Bewertungen
import math
import json
import hashlib
import logging
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

CENTER = (53.867, 10.687)
MATCH_M = 18.0
STEP_M = 20.0
MAX_RECORDS = 1000
GREEN, BLUE = "#37866b", "#367acb"

def local_xy(point):
    # Lokale equirektanguläre Näherung für Lübeck, in Metern.
    return (point[1] * 111320 * math.cos(math.radians(CENTER[0])), point[0] * 111320)

def distance(a, b):
    x,y=local_xy(a); u,v=local_xy(b)
    return math.hypot(x-u,y-v)

def route_samples(coords, step=STEP_M):
    """Gleich lange Intervalle, Mittelpunkt + tatsächliches Gewicht in Metern."""
    segments=[]
    total=0.0
    for a,b in zip(coords,coords[1:]):
        d=distance(a,b)
        if d>0:
            segments.append((total,total+d,a,b))
            total+=d
    if not segments: return []
    n=max(1,math.ceil(total/step))
    step=total/n
    result=[]
    j=0
    for i in range(n):
        pos=(i+0.5)*step
        while j<len(segments)-1 and segments[j][1]<pos: j+=1
        start,end,a,b=segments[j]
        f=(pos-start)/(end-start)
        result.append(((a[0]+f*(b[0]-a[0]),a[1]+f*(b[1]-a[1])),step))
    return result

def point_segment_distance(p,a,b):
    x,y=local_xy(p); ax,ay=local_xy(a); bx,by=local_xy(b)
    dx,dy=bx-ax,by-ay
    f=max(0.0,min(1.0,((x-ax)*dx+(y-ay)*dy)/(dx*dx+dy*dy))) if dx or dy else 0
    return math.hypot(x-ax-f*dx,y-ay-f*dy)

def overlap(a,b):
    # Vergleich der annähernd längengewichteten Mittelpunkte, ohne Netz-IDs.
    def local_set(r):
        return {tuple(round(v/15) for v in local_xy(p)) for p,_ in route_samples(r["coords"],10)}
    x,y=local_set(a),local_set(b)
    def fraction(u,v):
        return sum(any((i+di,j+dj) in v for di in (-1,0,1) for dj in (-1,0,1)) for i,j in u)/max(1,len(u))
    return max(fraction(x,y),fraction(y,x))

def osm_summary(messages, length_m):
    """BRouter WayTags/Distance: nur explizite Markierungen, fehlende Tags bleiben unbekannt."""
    out={"bike_pct":None,"surface_pct":None,"osm_coverage":0.0,"map_quality":0.5,
         "tags_ok":False}
    if not isinstance(messages,list) or len(messages)<2 or not isinstance(messages[0],list):
        return out
    try:
        ti=messages[0].index("WayTags"); di=messages[0].index("Distance")
    except ValueError:
        return out
    total=marked=surface_known=quality_sum=known_weight=0.0
    for row in messages[1:]:
        try:
            d=float(row[di])
            if not math.isfinite(d) or d<=0: continue
            tags=dict(tok.split("=",1) for tok in str(row[ti]).split() if "=" in tok)
        except (ValueError,TypeError,IndexError):
            continue
        total+=d
        hw=tags.get("highway","")
        cycle=[v for k,v in tags.items() if k in {"cycleway","cycleway:left","cycleway:right","cycleway:both"}]
        explicit=hw=="cycleway" or any(v in {"track","lane","opposite_lane","opposite_track"} for v in cycle)
        if explicit: marked+=d
        infra=1.0 if explicit else {"residential":.65,"living_street":.8,"service":.6,"unclassified":.48,"tertiary":.4,"secondary":.25,"primary":.12,"trunk":.05}.get(hw)
        smooth=tags.get("smoothness")
        surface=tags.get("surface")
        sq={"excellent":1,"good":.85,"intermediate":.62,"bad":.32,"very_bad":.15,"horrible":.05,"very_horrible":0,"impassable":0}.get(smooth)
        if sq is None:
            sq={"asphalt":.85,"concrete":.78,"paving_stones":.6,"compacted":.62,"fine_gravel":.52,"gravel":.35,"sett":.35,"cobblestone":.25,"unpaved":.3,"ground":.25,"sand":.1}.get(surface)
        if surface or smooth: surface_known+=d
        # Unbekannte Merkmale erhalten neutrale Rechenwerte, keine erfundenen Klassifikationen.
        quality_sum+=d*(.65*(infra if infra is not None else .5)+.35*(sq if sq is not None else .5))
        known_weight+=d*(.65*(infra is not None)+.35*(sq is not None))
    # Bei inkompletten oder inkompatiblen Message-Daten keine Prozentzahl vortäuschen.
    if not total or not length_m or not .80<=total/length_m<=1.20:
        return out
    out.update(bike_pct=100*marked/max(total,length_m),surface_pct=100*surface_known/max(total,length_m),
               osm_coverage=min(1,known_weight/max(total,length_m)),
               map_quality=max(0,min(1,(quality_sum+.5*max(0,length_m-total))/max(total,length_m))),tags_ok=True)
    return out

def route_section_kinds(messages,meters):
    if not isinstance(messages,list) or len(messages)<2:return []
    try:
        ti=messages[0].index("WayTags");di=messages[0].index("Distance")
    except (ValueError,AttributeError):return []
    items=[]; total=0
    for row in messages[1:]:
        try:
            d=float(row[di])
            if not math.isfinite(d) or d<=0:continue
            tags=dict(tok.split("=",1) for tok in str(row[ti]).split() if "=" in tok)
            total+=d;items.append((total,tags.get("highway","")))
        except (ValueError,TypeError,IndexError):continue
    if not total or not .8<=total/meters<=1.2:return []
    return [(v/total,k) for v,k in items]

class RoutingFailure(ValueError):
    def __init__(self,provider,reason,temporary=False,plain_retry=False):
        self.provider=provider
        self.reason=reason
        self.temporary=temporary
        self.plain_retry=plain_retry
        super().__init__(f"{provider}: {reason}")

def _routing_json(url,params,provider,timeout=(4,18)):
    # Report the actual HTTP/error category without logging addresses/coordinates.
    try:
        r=requests.get(url,params=params,timeout=timeout,headers={
            "User-Agent":"BikeRouteLuebeckEducationalPrototype/4.2",
            "Accept":"application/json"})
    except requests.Timeout as exc:
        raise RoutingFailure(provider,"Zeitüberschreitung",temporary=True) from exc
    except requests.RequestException as exc:
        raise RoutingFailure(provider,"Netzwerkverbindung fehlgeschlagen",temporary=True) from exc
    status=int(r.status_code)
    if status!=200:
        raise RoutingFailure(provider,f"HTTP {status}",temporary=status in (401,403,408,429) or status>=500,
                             plain_retry=status in (400,422))
    try:
        data=r.json()
    except ValueError as exc:
        raise RoutingFailure(provider,"keine JSON-Antwort",temporary=True) from exc
    if not isinstance(data,dict):
        raise RoutingFailure(provider,"unbekanntes Antwortformat",temporary=True)
    return data

def _validated_track(raw_coords,a,b,provider):
    try:
        coords=[[float(c[1]),float(c[0])] for c in raw_coords]
        if len(coords)<2 or not all(math.isfinite(lat) and math.isfinite(lon) and -90<=lat<=90 and -180<=lon<=180 for lat,lon in coords):
            raise ValueError()
    except (ValueError,TypeError,IndexError):
        raise RoutingFailure(provider,"ungültige Streckengeometrie")
    # Refuse wrong-city routes or implausibly distant snapping to the street graph.
    if distance(coords[0],(a[1],a[0]))>250 or distance(coords[-1],(b[1],b[0]))>250:
        raise RoutingFailure(provider,"Start oder Ziel liegt zu weit vom gefundenen Radwegenetz entfernt")
    return coords

def _request_route(profile,a,b,idx=0,nogos=(),with_hints=True):
    params={"profile":profile,"lonlats":"|".join(",".join(map(str,p)) for p in (a,b)),
                  "alternativeidx":idx,"format":"geojson"}
    if with_hints:params["timode"]=1
    if nogos:
        params["nogos"]="|".join(f"{lon:.6f},{lat:.6f},{radius}" for lat,lon,radius in nogos)
    data=_routing_json("https://brouter.de/brouter",params,"BRouter",timeout=(4,18))
    try:
        f=next((x for x in data.get("features",[]) if x.get("geometry",{}).get("type")=="LineString"),None)
        if f is None:raise RoutingFailure("BRouter","keine Fahrradroute geliefert",plain_retry=with_hints)
        p=f["properties"]
        coords=_validated_track(f["geometry"]["coordinates"],a,b,"BRouter")
        meters=float(p["track-length"]);seconds=float(p["total-time"])
        if not (math.isfinite(meters) and math.isfinite(seconds) and meters>0 and seconds>0):raise ValueError()
    except RoutingFailure:raise
    except (ValueError,KeyError,TypeError,IndexError,AttributeError) as exc:
        raise RoutingFailure("BRouter","unvollständige Routendaten",plain_retry=with_hints) from exc
    return dict(coords=coords,km=meters/1000,minutes=seconds/60,profile=profile,alternative=idx,
                osm=osm_summary(p.get("messages"),meters),section_kinds=route_section_kinds(p.get("messages"),meters),
                generated_by_ai=bool(nogos),voicehints=p.get("voicehints",[]) if with_hints else [],
                provider="BRouter",duration_source="Dienstschätzung")

@st.cache_data(ttl=3600,show_spinner=False)
def route(profile,a,b,idx=0,nogos=()):
    # Used for additional KI no-go route. Retain the same track when no hints.
    try:return _request_route(profile,a,b,idx,nogos)
    except RoutingFailure as exc:
        if exc.plain_retry:return _request_route(profile,a,b,idx,nogos,False)
        raise

@st.cache_resource(show_spinner=False)
def osrm_rate_limit():
    return Lock(),[0.0]

def osrm_hints(coords,legs):
    # Map maneuvers to ordered vertices of the exact route geometry.
    hints=[];cursor=0
    mapping={"straight":1,"left":2,"slight left":3,"sharp left":4,
             "right":5,"slight right":6,"sharp right":7,"uturn":15}
    for leg in legs:
        for step in leg.get("steps",[]):
            m=step.get("maneuver",{});typ=m.get("type","")
            if typ in ("depart","arrive","notification"):continue
            co=m.get("location")
            if not isinstance(co,list) or len(co)<2:continue
            try:p=(float(co[1]),float(co[0]))
            except (TypeError,ValueError):continue
            if not all(math.isfinite(v) for v in p):continue
            best=min(range(cursor,len(coords)),key=lambda i:distance(coords[i],p))
            if distance(coords[best],p)>12:continue
            cursor=best
            mod=m.get("modifier","")
            code=mapping.get(mod);exit_no=0
            if typ in ("roundabout","rotary","roundabout turn"):
                n=m.get("exit")
                if isinstance(n,int) and 1<=n<=12:code=13;exit_no=n
            elif typ=="fork":code=8 if "left" in mod else 9 if "right" in mod else 1
            if code is not None:hints.append([best,code,exit_no])
    return hints

@st.cache_data(ttl=900,show_spinner=False)
def osrm_bike_routes(a,b):
    # FOSSGIS public bike endpoint; one request for alternatives; no bulk traffic.
    lock,stamp=osrm_rate_limit()
    with lock:
        remain=1.1-(time.monotonic()-stamp[0])
        if remain>0:time.sleep(remain)
        stamp[0]=time.monotonic()
    coords_arg=";".join(f"{float(p[0]):.6f},{float(p[1]):.6f}" for p in (a,b))
    data=_routing_json("https://routing.openstreetmap.de/routed-bike/route/v1/driving/"+coords_arg,
        {"alternatives":"true","steps":"true","geometries":"geojson","overview":"full","generate_hints":"false","radiuses":"150;150"},"OSRM Fahrrad",timeout=(4,18))
    if data.get("code")!="Ok":
        if data.get("code") in ("NoRoute","NoSegment"):
            raise RoutingFailure("OSRM Fahrrad","kein Radweg zwischen den gefundenen Punkten")
        raise RoutingFailure("OSRM Fahrrad","keine verwendbare Routenantwort")
    result=[]
    for i,item in enumerate(data.get("routes",[])[:4]):
        try:
            legs=item["legs"]
            modes={step.get("mode") for leg in legs for step in leg.get("steps",[])}
            # Never substitute a car route for a bike route.
            if not modes or "driving" in modes or not ("cycling" in modes or "pushing bike" in modes):
                raise RoutingFailure("OSRM Fahrrad","Antwort enthält keine bestätigte Fahrradroute")
            coords=_validated_track(item["geometry"]["coordinates"],a,b,"OSRM Fahrrad")
            meters=float(item["distance"]);seconds=float(item["duration"])
            if not (math.isfinite(meters) and math.isfinite(seconds) and meters>0 and seconds>0):raise ValueError()
            duration_source="Dienstschätzung"
            # Some public profiles give implausibly short bike times. Use visible
            # 15 km/h estimate only in that case, never present it as provider time.
            if meters/seconds*3.6>30:
                seconds=meters/15000*3600;duration_source="Näherung bei 15 km/h"
            result.append(dict(coords=coords,km=meters/1000,minutes=seconds/60,profile="OSRM Fahrrad",
                alternative=i,osm=osm_summary(None,meters),section_kinds=[],generated_by_ai=False,
                voicehints=osrm_hints(coords,legs),provider="OSRM Fahrrad",duration_source=duration_source))
        except (ValueError,KeyError,TypeError,IndexError,AttributeError):continue
    if not result:raise RoutingFailure("OSRM Fahrrad","keine verwendbare Fahrradroute geliefert")
    return result

def _validate_endpoints(a,b):
    for p in (a,b):
        try:
            lon,lat=map(float,p)
            if not (53.65<=lat<=54.08 and 10.4<=lon<=11.05):
                raise ValueError()
        except (ValueError,TypeError):
            raise ValueError("Die Adresssuche hat einen Punkt außerhalb des Lübecker Suchgebiets geliefert. Bitte Stadt oder Postleitzahl ergänzen.")
    if distance((a[1],a[0]),(b[1],b[0]))<10:
        raise ValueError("Die Adresssuche hat Start und Ziel am selben Ort gefunden. Bitte die Adressen genauer eingeben.")

@st.cache_data(ttl=900,show_spinner=False)
def fetch_candidates(a,b):
    _validate_endpoints(a,b)
    routes=[];errors=[]
    def add(r):
        same=next((i for i,old in enumerate(routes) if r["coords"]==old["coords"]),None)
        if same is None:routes.append(r)
        elif r["minutes"]<routes[same]["minutes"]:routes[same]=r
    # Prefer new BRouter directions. A single legacy-format retry addresses
    # older server versions. Do not retry throttled/unreachable services.
    plain=False;unreachable=False
    for profile,idx in (("trekking",0),("fastbike",0),("trekking",1),("fastbike",1)):
        if idx==1 and len(routes)>=2 and overlap(routes[0],routes[1])<.75:break
        try:
            try:r=_request_route(profile,a,b,idx,(),not plain)
            except RoutingFailure as exc:
                if not plain and exc.plain_retry:
                    plain=True
                    time.sleep(.5)
                    r=_request_route(profile,a,b,idx,(),False)
                else:raise
            add(r)
        except RoutingFailure as exc:
            detail=f"BRouter ({profile}): {exc.reason}"
            if detail not in errors:errors.append(detail)
            logging.warning("%s",detail)
            if exc.temporary:
                unreachable=True
                break
        except Exception as exc:
            logging.warning("BRouter parser: %s",type(exc).__name__)
            errors.append("BRouter: interner Antwortfehler ("+type(exc).__name__+")")
            break
        time.sleep(.5)
    if not routes:
        try:
            for r in osrm_bike_routes(a,b):add(r)
            errors.append("BRouter nicht nutzbar. Ersatz-Routendienst OSRM Fahrrad wurde verwendet.")
        except RoutingFailure as exc:
            errors.append(str(exc))
        except Exception as exc:
            errors.append("OSRM Fahrrad: Antwortfehler ("+type(exc).__name__+")")
            logging.warning("OSRM parser: %s",type(exc).__name__)
    if not routes:
        raise ValueError("Keiner der beiden Fahrrad-Routendienste konnte eine Route liefern. "+" | ".join(dict.fromkeys(errors)))
    return routes,errors

def ai_summary(r, records):
    samples=route_samples(r["coords"])
    empty=dict(coverage=0.0,mean=None,count=0,estimated_m=0.0,rough_spots=0,
               auto_count=0,block_fraction=0.0,reliability=0.0,source_counts={})
    if not samples or not records:return empty
    geom=route_geometry(r);rid=geom["id"]
    nearby=[]; blocks=defaultdict(list)
    for row in records:
        point=(row["lat"],row["lon"])
        if "route_matches" in row:
            m=row["route_matches"].get(rid)
            if not m:continue
            along=m["along"]
        else:
            if not any(distance(point,p)<=MATCH_M+STEP_M for p,_ in samples):continue
            projected=project_on_route(point,geom)
            if projected is None or projected["distance"]>MATCH_M:continue
            along=projected["along"]
        nearby.append(row)
        fresh=max(.25,1-float(row.get("age",0))/10)
        blocks[int(along//AUTO_BLOCK_METERS)].append((row,fresh))
    if not nearby:return empty
    covered=weighted=0.0; used=set()
    for p,w in samples:
        best=None; best_d=MATCH_M
        for row in nearby:
            d=distance(p,(row["lat"],row["lon"]))
            if d<=best_d:best,best_d=row,d
        if best is not None:
            covered+=w;weighted+=w*best["score"];used.add(best["id"])
    total=sum(w for _,w in samples)
    # Represent each 100 m observation block once. Do not equate it with a measured full 100 m.
    block_values=[];fresh_values=[]
    for group in blocks.values():
        ws=sum(f for _,f in group)
        block_values.append(sum(row["score"]*f for row,f in group)/ws)
        fresh_values.append(max(f for _,f in group))
    block_total=max(1,math.ceil(geom["total"]/AUTO_BLOCK_METERS))
    fraction=min(1,len(blocks)/block_total)
    reliability=min(1,len(blocks)/6)*min(1,fraction/.35)*sum(fresh_values)/len(fresh_values)
    rough=[]
    for row in nearby:
        point=(row["lat"],row["lon"])
        if row["score"]<=.25 and all(distance(point,x)>50 for x in rough):rough.append(point)
    counts={}
    for row in nearby:
        src=row.get("source","Eigene Fotos")
        counts[src]=counts.get(src,0)+1
    return dict(coverage=covered/total if total else 0,mean=sum(block_values)/len(block_values),
                count=len(nearby),estimated_m=covered,rough_spots=len(rough),
                auto_count=sum("route_matches" in x for x in nearby),block_fraction=fraction,reliability=reliability,source_counts=counts)
def rank_routes(candidates,records):
    """KI kann die Wahl tatsächlich ändern, keine Belagsbewertung für unbekannte Abschnitte."""
    fastest=min(candidates,key=lambda r:r["minutes"])
    allowed=[r for r in candidates if r["minutes"]<=fastest["minutes"]*1.5+3]
    evaluated=[]
    for r in allowed:
        ai=ai_summary(r,records)
        time_score=min(1,fastest["minutes"]/r["minutes"])
        base=.8*r["osm"]["map_quality"]+.2*time_score
        # 65 % KI (nur nachgewiesene lokale Fotoabdeckung), 35 % Karten-/Zeitbewertung.
        # Nicht bewertete Strecke wird NEUTRAL eingesetzt, aber separat als unbekannt angezeigt.
        evidence=.5 if ai["mean"] is None else .5+ai["reliability"]*(ai["mean"]-.5)
        # Zusätzlich bekannte schlechte Belagspunkte meiden. Eine unbewertete
        # Alternative ist damit nicht automatisch gut: sie bleibt unbekannt.
        rough_penalty=min(.12,.04*ai["rough_spots"])
        score=max(0,.35*base+.65*evidence-rough_penalty)
        evaluated.append(dict(r,ai=ai,base=base,score=score))
    ordered=sorted(evaluated,key=lambda r:(-r["score"],r["minutes"]))
    base_best=max(evaluated,key=lambda r:(r["base"],-r["minutes"]))
    best=ordered[0]
    fast=min(evaluated,key=lambda r:r["minutes"])
    changed=(best["coords"]!=base_best["coords"])
    has_ai=any(r["ai"]["count"]>0 for r in evaluated)
    # Beste Route darf auch die schnellste sein. Nicht künstlich eine schlechtere Route empfehlen.
    best_label=("KI-Ausweichroute · Empfehlung" if best.get("generated_by_ai") else "Empfehlung · KI + Karte") if has_ai else "Empfehlung · Kartendaten"
    if best["coords"]==fast["coords"]:
        result=[dict(best,label=best_label+" + schnellste",color=GREEN)]
        other=next((r for r in ordered[1:] if overlap(r,best)<.85),None)
        if other: result.append(dict(other,label="Weitere Route",color=BLUE))
    elif overlap(best,fast)>=.85:
        # Kleine echte Abweichungen können durch KI begründet sein, deshalb beide behalten.
        result=[dict(best,label=best_label,color=GREEN),dict(fast,label="Schnellste gefundene Route",color=BLUE)]
    else:
        result=[dict(best,label=best_label,color=GREEN),dict(fast,label="Schnellste gefundene Route",color=BLUE)]
    return result,dict(has_ai=has_ai,changed=changed,base_profile=base_best["profile"],
                       candidates=len(candidates),compared=len(evaluated),
                       comparison=[{"Profil":r["profile"],"Minuten":round(r["minutes"],1),
                                    "km":round(r["km"],2),"KI-Fotos":r["ai"]["count"],
                                    "Fotopunkt-Nähe (%)":round(r["ai"]["coverage"]*100,1),
                                    "Stichprobenfelder (%)":round(r["ai"]["block_fraction"]*100,1),
                                    "Kartenwert (ohne KI)":round((.35*r["base"]+.325)*100,1),
                                    "Wert mit KI":round(r["score"]*100,1),
                                    "Auswahl":"Empfehlung" if r["coords"]==best["coords"] else ("Schnellste" if r["coords"]==fast["coords"] else "Alternative")}
                                   for r in ordered])

def gpx_bytes(r):
    root=ET.Element("gpx",{"version":"1.1","creator":"Bike Route Lübeck","xmlns":"http://www.topografix.com/GPX/1/1"})
    trk=ET.SubElement(root,"trk");ET.SubElement(trk,"name").text="Bike Route Lübeck – "+r.get("label","Route")
    seg=ET.SubElement(trk,"trkseg")
    for lat,lon in r["coords"]:
        ET.SubElement(seg,"trkpt",{"lat":f"{lat:.8f}","lon":f"{lon:.8f}"})
    return ET.tostring(root,encoding="utf-8",xml_declaration=True)

def validate_records(payload):
    if not isinstance(payload,dict) or payload.get("model")!=MODEL_ID or payload.get("schema")!=1:
        raise ValueError("Bewertungsdatei passt nicht zu dieser KI-Version.")
    rows=payload.get("records")
    if not isinstance(rows,list) or len(rows)>MAX_RECORDS:
        raise ValueError("Ungültige Bewertungsdatei (maximal 1000 Einträge).")
    clean=[]
    for r in rows:
        try:
            lat,lon,score=float(r["lat"]),float(r["lon"]),float(r["score"])
            # Nur Datensätze im Lübecker Stadtgebiet/Umgebung; keine beliebigen Standortarchive.
            if not (53.65<=lat<=54.08 and 10.4<=lon<=11.05 and 0<=score<=1):
                raise ValueError("Ungültige Position oder Bewertung.")
            ident=str(r["id"])
            if len(ident)!=64 or any(c not in "0123456789abcdef" for c in ident):
                raise ValueError("Ungültige Foto-ID.")
            clean.append({"id":ident,"lat":lat,"lon":lon,"score":score,
                          "label":str(r["label"])[:60],"date":str(r.get("date",""))[:32]})
        except (TypeError,KeyError,ValueError) as e:
            raise ValueError("Ein Eintrag in der Bewertungsdatei ist ungültig.") from e
    return list({r["id"]:r for r in clean}.values())

def export_records(records):
    return json.dumps({"schema":1,"model":MODEL_ID,"records":records},ensure_ascii=False,indent=2).encode("utf-8")

@st.cache_resource(show_spinner=False)
def model():
    from huggingface_hub import snapshot_download
    import torch
    torch.set_num_threads(2)
    repo='SurfaceAI/models-moved'
    folder=snapshot_download(repo,allow_patterns=['Models.py','v1/*'])
    sys.path.insert(0,folder)
    from Models import ModelInterface
    return ModelInterface(config=dict(model_root=folder,hf_model_repo=repo,models=dict(surface_type='v1/surface_type_v1.pt',road_type='v1/road_type_v1.pt',surface_quality={x:f'v1/surface_quality_{x}_v1.pt' for x in ['asphalt','concrete','paving_stones','sett','unpaved']}),gpu_kernel=0,transform_surface=dict(resize=384,crop='lower_middle_half'),transform_road_type=dict(resize=384,crop='lower_half'))),Lock()


def predict(im):
    interface,lock=model()
    with lock: result=interface.batch_classifications([im],['upload'])[0]
    quality=str(result[5]).strip()
    q=quality.lower().replace(" ","_").replace("-","_")
    levels={"excellent":("Sehr gut",1.0,5),"good":("Gut",.75,4),
            "intermediate":("Mittel",.5,3),"bad":("Schlecht",.25,2),"very_bad":("Sehr schlecht",0,1)}
    label,score,stars=levels.get(q,(quality,None,None))
    road=str(result[1]);material=str(result[3])
    # Keine verwertbare Straßenbewertung aus einem expliziten Nicht-Straßenbild.
    road_norm=road.lower().replace(" ","_").replace("-","_")
    if any(x in road_norm for x in ("no_street","no_focus","no_road","not_street","not_road")):
        score=None
    return dict(label=label,score=score,stars=stars,road=road,material=material)

def show_prediction(pred):
    st.subheader("KI-Bewertung")
    st.metric(pred["label"],f'{pred["stars"]}/5' if pred["stars"] is not None else "Unbekannt")
    st.write("Wegeart:",pred["road"])
    st.write("Material:",pred["material"])
    st.caption("SurfaceAI-Qualitätsklasse; eigene Umrechnung für den Routenvergleich, kein Sicherheitswert.")

# Automatische Straßensuche: offene KartaView-Bilder (kein Zugangsschlüssel nötig);
# optional Mapillary über einen autorisierten, serverseitig konfigurierten Token.
from collections import defaultdict, deque
from urllib.parse import urlparse, urljoin
import io
import os

AUTO_RADIUS = 320
AUTO_MAX_SEARCH = 14
AUTO_MAX_SEQUENCE = 8
AUTO_MAX_PHOTOS = 28
AUTO_MAX_AGE_YEARS = 8
AUTO_BLOCK_METERS = 100
AUTO_MAX_BYTES = 8 * 1024 * 1024
AUTO_TIMEOUT = 6

class ImageryError(Exception):
    pass

class ImageryLimit(ImageryError):
    pass

@st.cache_resource(show_spinner=False)
def imagery_quota():
    # Anbieter nennt 100 öffentliche API-Anfragen pro Stunde. Reserviere Spielraum.
    return Lock(), deque()

def reserve_request():
    lock, stamps = imagery_quota()
    with lock:
        now = time.monotonic()
        while stamps and now-stamps[0]>=3600:
            stamps.popleft()
        if len(stamps)>=85:
            raise ImageryLimit("Öffentliches Bilderlimit dieses Servers erreicht. Später erneut versuchen.")
        stamps.append(now)

def imagery_get_json(url, params, headers=None, keyless=True):
    if keyless: reserve_request()
    h={"User-Agent":"BikeRouteLuebeckEducationalPrototype/3.0","Accept":"application/json"}
    if headers: h.update(headers)
    try:
        # Keine automatische Weiterleitung eines API-Tokens.
        r=requests.get(url,params=params,headers=h,timeout=(4,AUTO_TIMEOUT),allow_redirects=False)
        if r.status_code==429:
            raise ImageryLimit("Bildanbieter meldet ein Anfragelimit.")
        if r.status_code!=200:
            raise ImageryError(f"Bildanbieter HTTP {r.status_code}.")
        return r.json()
    except ImageryError:
        raise
    except Exception as e:
        # Keine URLs/Tokens oder ungefilterten Servermeldungen in Benutzerfehlern.
        logging.warning("Bildanbieter: %s",type(e).__name__)
        raise ImageryError("Bildanbieter antwortet nicht mit verwendbaren Daten ("+type(e).__name__+").") from e

def kv_rows(data):
    if not isinstance(data,dict):
        raise ImageryError("Unbekanntes KartaView-Antwortformat.")
    status=data.get("status",{})
    code=str(status.get("apiCode",""))
    if code not in ("600","200"):
        if code=="429" or str(status.get("httpCode"))=="429":
            raise ImageryLimit("KartaView-Anfragelimit erreicht.")
        raise ImageryError("KartaView-API meldet einen Fehler ("+code[:8]+").")
    result=data.get("result")
    if not isinstance(result,dict) or not isinstance(result.get("data"),list):
        raise ImageryError("KartaView lieferte keine auswertbare Fotoliste.")
    return result["data"]

@st.cache_data(ttl=86400,max_entries=400,show_spinner=False)
def kv_nearby(lat,lon):
    data=imagery_get_json("https://api.kartaview.org/2.0/photo/",
                  {"lat":lat,"lng":lon,"radius":AUTO_RADIUS,"zoomLevel":18,"itemsPerPage":150})
    return kv_rows(data)

@st.cache_data(ttl=86400,max_entries=250,show_spinner=False)
def kv_sequence(sequence,page):
    if not str(sequence).isdigit():
        raise ImageryError("Ungültige Bildsequenz.")
    data=imagery_get_json(f"https://api.kartaview.org/2.0/sequence/{sequence}/photos",
                          {"itemsPerPage":150,"page":int(page)})
    return kv_rows(data)

def mapillary_token():
    # Nur optional. Niemals Schlüssel in GitHub oder im Browser-Frontend hinterlegen.
    token=os.environ.get("MAPILLARY_ACCESS_TOKEN","")
    if not token:
        try: token=st.secrets.get("MAPILLARY_ACCESS_TOKEN","")
        except Exception: token=""
    return str(token).strip()

@st.cache_data(ttl=21600,max_entries=300,show_spinner=False)
def mly_nearby(lat,lon,token):
    dlat=AUTO_RADIUS/111320
    dlon=AUTO_RADIUS/(111320*math.cos(math.radians(lat)))
    bbox=f"{lon-dlon:.6f},{lat-dlat:.6f},{lon+dlon:.6f},{lat+dlat:.6f}"
    data=imagery_get_json("https://graph.mapillary.com/images",
        {"bbox":bbox,"fields":"id,computed_geometry,geometry,computed_compass_angle,compass_angle,captured_at,is_pano,thumb_1024_url,creator","limit":200,"is_pano":"false"},
        headers={"Authorization":"OAuth "+token},keyless=False)
    if not isinstance(data,dict) or not isinstance(data.get("data"),list):
        raise ImageryError("Mapillary-Bildzugriff nicht verfügbar.")
    return data["data"]

def scalar(value):
    try:
        x=float(value)
        return x if math.isfinite(x) else None
    except (ValueError,TypeError):
        return None

def parse_capture(value):
    try:
        if isinstance(value,(int,float)) or (isinstance(value,str) and value.isdigit()):
            return datetime.fromtimestamp(float(value)/1000,tz=timezone.utc)
        d=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)
    except (ValueError,TypeError,OverflowError,OSError):
        return None

def photo_meta(row,provider,now=None):
    """Normalisiert nur öffentlich nutzbare, gerichtete, datierte Straßenfotos."""
    if not isinstance(row,dict): return None
    now=now or datetime.now(timezone.utc)
    if provider=="KartaView":
        if str(row.get("visibility","public")).lower()!="public": return None
        if str(row.get("status","active")).lower()!="active": return None
        if str(row.get("autoImgProcessingStatus","FINISHED")).upper()!="FINISHED": return None
        if str(row.get("projection","PLANE")).upper() not in ("PLANE","NONE"): return None
        lat,lon=scalar(row.get("lat")),scalar(row.get("lng"))
        heading=scalar(row.get("heading"))
        gps=scalar(row.get("gpsAccuracy"))
        capture=parse_capture(row.get("shotDate"))
        # CDN-URLs sind die aktuelle, veröffentlichte Bildquelle. Keine Originaldateien.
        url=row.get("imageLthUrl") or row.get("imageProcUrl") or row.get("fileurlLTh") or row.get("fileurlProc")
        fallback=row.get("imageProcUrl") or row.get("fileurlProc")
        seq=str(row.get("sequenceId",""))
        idx=scalar(row.get("sequenceIndex"))
        creator=row.get("user") or {}
        creator=creator.get("username","") if isinstance(creator,dict) else ""
        photo_link="https://kartaview.org/details/"+seq+"/"+str(int(idx or 0)) if seq.isdigit() else "https://kartaview.org/"
    else:
        if row.get("is_pano") is True or str(row.get("is_pano")).lower() in ("true","1"): return None
        geo=row.get("computed_geometry") or row.get("geometry") or {}
        co=geo.get("coordinates",[]) if isinstance(geo,dict) else []
        if not isinstance(co,(list,tuple)) or len(co)<2: return None
        lon,lat=scalar(co[0]),scalar(co[1])
        heading=scalar(row.get("computed_compass_angle"))
        if heading is None: heading=scalar(row.get("compass_angle"))
        gps=None; capture=parse_capture(row.get("captured_at"))
        url=row.get("thumb_1024_url");fallback=None
        seq="";idx=None
        creator=row.get("creator") or {}
        creator=creator.get("username","") if isinstance(creator,dict) else ""
        photo_link="https://www.mapillary.com/app/?pKey="+str(row.get("id",""))
    ident=str(row.get("id",""))
    if not ident.isdigit() or lat is None or lon is None or heading is None or not isinstance(url,str) or capture is None:
        return None
    if not (53.65<=lat<=54.08 and 10.4<=lon<=11.05): return None
    age=(now-capture).total_seconds()/(365.25*86400)
    if age<-.1 or age>AUTO_MAX_AGE_YEARS or (gps is not None and gps>22): return None
    if not safe_image_url(url,provider): return None
    return dict(id=ident,source=provider,lat=lat,lon=lon,heading=heading%360,gps=gps,
                capture=capture.date().isoformat(),age=max(0,age),url=url,sequence=seq,sequence_index=idx,
                creator=str(creator)[:100],link=photo_link,fallback=fallback if isinstance(fallback,str) and safe_image_url(fallback,provider) else None)

def safe_image_url(url,provider):
    try:
        p=urlparse(url)
        if p.scheme!="https" or not p.hostname or p.username or p.password or p.port not in (None,443): return False
        host=p.hostname.lower()
        if provider=="KartaView":
            return host=="cdn.kartaview.org" or host.endswith(".kartaview.org") or host=="api.openstreetcam.org" or (host.startswith("storage") and host.endswith(".openstreetcam.org"))
        return host=="images.mapillary.com" or host.endswith(".mapillary.com") or host.endswith(".fbcdn.net")
    except (ValueError,TypeError):
        return False

def download_street_image(url,provider):
    # Begrenzte Bildgröße und nur bekannte, verschlüsselte CDN-Hosts. Keine Speicherung.
    for _ in range(3):
        if not safe_image_url(url,provider): raise ImageryError("Nicht zugelassener Bildhost.")
        try:
            with requests.get(url,headers={"User-Agent":"BikeRouteLuebeckEducationalPrototype/3.0","Accept":"image/*"},
                              timeout=(4,AUTO_TIMEOUT),stream=True,allow_redirects=False) as r:
                if r.status_code==429: raise ImageryLimit("Bildanbieter meldet ein Anfragelimit.")
                if r.is_redirect:
                    url=urljoin(url,r.headers.get("Location",""));continue
                if r.status_code!=200 or not r.headers.get("Content-Type","").lower().startswith("image/"):
                    raise ImageryError("Straßenbild konnte nicht geladen werden.")
                size=scalar(r.headers.get("Content-Length"))
                if size is not None and size>AUTO_MAX_BYTES: raise ImageryError("Straßenbild zu groß.")
                data=bytearray()
                for chunk in r.iter_content(64*1024):
                    data.extend(chunk)
                    if len(data)>AUTO_MAX_BYTES: raise ImageryError("Straßenbild zu groß.")
            im=Image.open(io.BytesIO(data))
            if im.width*im.height>25000000 or min(im.size)<200:
                raise ImageryError("Bildauflösung für die KI ungeeignet.")
            # Nur die Rasterdaten werden ausgewertet; keine Gesichts-/Personenerkennung.
            return prepare_image(im)
        except ImageryError: raise
        except Exception as e: raise ImageryError("Straßenbild konnte nicht verarbeitet werden.") from e
    raise ImageryError("Zu viele Bildweiterleitungen.")

def route_key(r):
    return hashlib.sha256(json.dumps([[round(p[0],6),round(p[1],6)] for p in r["coords"]],separators=(",",":")).encode()).hexdigest()[:20]

def route_geometry(r):
    coords=r["coords"]; xy=[local_xy(p) for p in coords]; seg=[];total=0
    for i,(a,b) in enumerate(zip(xy,xy[1:])):
        dx,dy=b[0]-a[0],b[1]-a[1]
        d=math.hypot(dx,dy)
        if d<.01:continue
        bearing=math.degrees(math.atan2(dx,dy))%360
        seg.append((a,dx,dy,d,total,bearing,i))
        total+=d
    return {"id":route_key(r),"r":r,"segments":seg,"total":total}

def orientation_diff(a,b):
    # Die Oberflächenqualität gilt in beiden Richtungen; Querbilder passen nicht.
    return abs(((a-b+90)%180)-90)

def project_on_route(point,geom):
    x,y=local_xy(point);best=None
    for a,dx,dy,d,start,bearing,i in geom["segments"]:
        f=max(0,min(1,((x-a[0])*dx+(y-a[1])*dy)/(d*d)))
        px,py=a[0]+f*dx,a[1]+f*dy
        dist=math.hypot(x-px,y-py)
        if best is None or dist<best["distance"]:
            best={"distance":dist,"along":start+f*d,"bearing":bearing,"xy":(px,py)}
    return best

def section_kind(r,along,total):
    if not total: return ""
    # BRouter-Messages liefern kumulativ geordnete WayTags und Segmentlängen.
    position=along/total
    for end,kind in r.get("section_kinds",[]):
        if position<=end+1e-8: return kind
    return ""

def match_street_photo(meta,geoms):
    matches=[]
    for g in geoms:
        p=project_on_route((meta["lat"],meta["lon"]),g)
        if p is None:continue
        # Unbekannte GPS-Genauigkeit ist kein Beweis für Präzision.
        limit=12 if meta.get("gps") and meta["gps"]<=10 else 9
        if p["distance"]<=limit and orientation_diff(meta["heading"],p["bearing"])<=48:
            p.update(route=g["id"],kind=section_kind(g["r"],p["along"],g["total"]))
            matches.append(p)
    if not matches:return {}
    matches.sort(key=lambda m:m["distance"])
    best=matches[0]
    shared={}
    for m in matches:
        separation=math.hypot(m["xy"][0]-best["xy"][0],m["xy"][1]-best["xy"][1])
        same_corridor=separation<=3.5 and orientation_diff(m["bearing"],best["bearing"])<=18
        # Two parallel but distinct roads with nearly equal distance: no safe attribution.
        if not same_corridor and m["distance"]-best["distance"]<4:
            return {}
        if same_corridor or m is best:
            shared[m["route"]]={"along":m["along"],"distance":m["distance"],"kind":m["kind"]}
    return shared

def search_centers(routes,max_count=AUTO_MAX_SEARCH):
    # Route points across all feasible alternatives; greedy cover, no citywide bulk download.
    points=[]
    for r in routes:
        for p,w in route_samples(r["coords"],220):
            if all(distance(p,q)>100 for q in points):points.append(p)
    pending=list(points);chosen=[]
    while pending and len(chosen)<max_count:
        p=max(pending,key=lambda q:sum(distance(q,x)<=AUTO_RADIUS*.82 for x in pending))
        chosen.append((round(p[0],5),round(p[1],5)))
        pending=[q for q in pending if distance(p,q)>AUTO_RADIUS*.82]
    return chosen

def choose_photo_order(photos,geoms,limit=AUTO_MAX_PHOTOS):
    # Fairly cover multiple routes and spread samples rather than selecting one dense sequence.
    available=list(photos);selected=[];covered=defaultdict(set)
    per_route=defaultdict(list)
    for p in available:
        for rid,m in p["matches"].items():per_route[rid].append((p,m))
    ids=[g["id"] for g in geoms]
    used=set()
    while len(selected)<limit:
        progress=False
        for rid in ids:
            options=[]
            for p,m in per_route[rid]:
                key=(p["source"],p["id"]);block=int(m["along"]//AUTO_BLOCK_METERS)
                if key in used or block in covered[rid]:continue
                spread=min((abs(block-k) for k in covered[rid]),default=3)
                # Reuse shared samples, prefer recent and closely aligned images.
                fresh=max(0,1-p["age"]/AUTO_MAX_AGE_YEARS)
                new=sum(int(v["along"]//AUTO_BLOCK_METERS) not in covered[k] for k,v in p["matches"].items())
                options.append((min(spread,7)*.30+fresh*.6-m["distance"]*.035+new*.08,p))
            if not options:continue
            p=max(options,key=lambda o:o[0])[1]
            used.add((p["source"],p["id"]));selected.append(p)
            for k,v in p["matches"].items():covered[k].add(int(v["along"]//AUTO_BLOCK_METERS))
            progress=True
            if len(selected)>=limit:break
        if not progress:break
    return selected

@st.cache_data(ttl=7*86400,max_entries=1200,show_spinner=False)
def cached_street_prediction(provider,photo_id,capture,_url,model_version,_fallback=None):
    # Cache only the model output, not the image. Token/URLs never displayed or persisted.
    try:im=download_street_image(_url,provider)
    except ImageryLimit:raise
    except ImageryError:
        if not _fallback or _fallback==_url:raise
        im=download_street_image(_fallback,provider)
    return predict(im)

def accepted_model_matches(pred,matches):
    # SurfaceAI also identifies the depicted road type; reject obvious cycleway mismatch.
    road=str(pred.get("road","")).strip().lower().replace(" ","_").replace("-","_")
    result={}
    for rid,m in matches.items():
        kind=m.get("kind","")
        if kind=="cycleway" and road in ("road","street","car_road","footway","sidewalk"):continue
        if kind in ("primary","secondary","tertiary","residential","service") and road in ("footway","sidewalk"):continue
        result[rid]=m
    return result

def analyze_automatic(candidates,a=None,b=None,progress=None,deep=False):
    fastest=min(candidates,key=lambda r:r["minutes"])
    allowed=[r for r in candidates if r["minutes"]<=fastest["minutes"]*1.5+3]
    geoms=[route_geometry(r) for r in allowed]
    centers=search_centers(allowed,AUTO_MAX_SEARCH if deep else 8)
    seq_limit=AUTO_MAX_SEQUENCE if deep else 4
    photo_limit=AUTO_MAX_PHOTOS if deep else 12
    search_budget=65 if deep else 23
    sequence_budget=75 if deep else 32
    model_budget=160 if deep else 70
    report={"searches":0,"metadata":0,"matched":0,"classified":0,"rejected":0,"errors":[],
            "old_or_unsuitable":0,"photo_errors":0,"providers":[],"token_configured":False,"ki_detour":False,"avoided_points":0,"mode":"gründlich" if deep else "schnell","eligible":0,"seconds":0,"failure_stage":""}
    raw={};matched={};sequences={}
    start=time.monotonic()
    def say(p,msg):
        if progress: progress(max(0,min(1,p)),msg)
    def accept_rows(rows,provider):
        report["metadata"]+=len(rows)
        for row in rows:
            m=photo_meta(row,provider)
            if m is None: report["old_or_unsuitable"]+=1;continue
            key=(provider,m["id"])
            if key in raw:continue
            raw[key]=m;report["eligible"]+=1
            matches=match_street_photo(m,geoms)
            if matches:
                m["matches"]=matches;matched[key]=m
            # Expand a few recently recorded nearby sequences (bounded metadata only).
            if provider=="KartaView" and m["sequence"].isdigit() and m["sequence_index"] is not None:
                # A page near the discovered frame, not the start of a long drive.
                page=max(1,int(m["sequence_index"])//150+1)
                seq_key=(m["sequence"],page)
                if matches or any(distance((m["lat"],m["lon"]),c)<=AUTO_RADIUS for c in centers):
                    sequences[seq_key]=min(sequences.get(seq_key,100),m["age"]-(1 if matches else 0))
    consecutive=0
    for i,(lat,lon) in enumerate(centers):
        say(.05+.30*i/max(1,len(centers)),f"Straßenbilder suchen · {i+1}/{len(centers)}")
        if time.monotonic()-start>search_budget:
            report["errors"].append("Zeitbudget für die Bildsuche erreicht.");break
        try:
            rows=kv_nearby(lat,lon);report["searches"]+=1
            if "KartaView" not in report["providers"]: report["providers"].append("KartaView")
            accept_rows(rows,"KartaView");consecutive=0
        except ImageryLimit as e:
            report["errors"].append(str(e));break
        except ImageryError as e:
            consecutive+=1
            if consecutive>=2:
                report["errors"].append("KartaView derzeit nicht erreichbar: "+str(e));break
    for i,((seq,page),_) in enumerate(sorted(sequences.items(),key=lambda x:x[1])[:seq_limit]):
        if time.monotonic()-start>sequence_budget:break
        say(.35+.10*i/max(1,min(len(sequences),seq_limit)),"Passende Bildserien prüfen …")
        try:
            rows=kv_sequence(seq,page);accept_rows(rows,"KartaView")
        except ImageryLimit as e:report["errors"].append(str(e));break
        except ImageryError:continue
    token=mapillary_token()
    report["token_configured"]=bool(token)
    if token:
        # Ergänzt KartaView nur, wenn der Projektbetreiber bereits berechtigten Bildzugriff hat.
        # Nicht mehr als 8 kleine Abfragen pro Suche, keine Vollstadt-Extraktion.
        consecutive=0
        for i,(lat,lon) in enumerate(centers[:(8 if deep else 3)]):
            if time.monotonic()-start>sequence_budget+(15 if deep else 6):break
            say(.45+.08*i/max(1,min(len(centers),8)),"Weitere offene Straßenbilder bei Mapillary prüfen …")
            try:
                rows=mly_nearby(lat,lon,token);consecutive=0
                if "Mapillary" not in report["providers"]:report["providers"].append("Mapillary")
                if rows and not any(r.get("thumb_1024_url") for r in rows):
                    report["errors"].append("Mapillary liefert keine freigegebenen Bild-URLs; KartaView bleibt verfügbar.");break
                accept_rows(rows,"Mapillary")
            except ImageryLimit as e:report["errors"].append(str(e));break
            except ImageryError as e:
                consecutive+=1
                if consecutive>=2:report["errors"].append("Mapillary-Bildzugriff nicht verfügbar.");break
    report["matched"]=len(matched)
    predictions={};attempted=set()
    def classify(selected,low,high):
        consecutive_errors=0
        for i,m in enumerate(selected):
            key=(m["source"],m["id"])
            if key in attempted:continue
            if time.monotonic()-start>model_budget:
                report["errors"].append("Zeitbudget erreicht; vorhandene KI-Bewertungen werden verwendet.");break
            say(low+(high-low)*i/max(1,len(selected)),f"{MODEL_NAME}: Bild {i+1}/{len(selected)} analysieren …")
            attempted.add(key)
            try:
                pred=cached_street_prediction(m["source"],m["id"],m["capture"],m["url"],MODEL_ID+"-automatic-v2",m.get("fallback"))
                consecutive_errors=0
                if pred.get("score") is None:
                    report["rejected"]+=1;continue
                score=float(pred["score"])
                if not math.isfinite(score) or not 0<=score<=1:
                    report["rejected"]+=1;continue
                if not accepted_model_matches(pred,m["matches"]):
                    report["rejected"]+=1;continue
                predictions[key]=pred
            except ImageryLimit as e:
                report["errors"].append(str(e));break
            except ImageryError:
                report["photo_errors"]+=1;consecutive_errors+=1
                if consecutive_errors>=3:
                    report["errors"].append("Mehrere Straßenbilder nicht abrufbar; übrige Auswertung beendet.");break
            except Exception as exc:
                logging.exception("KI-Bildauswertung fehlgeschlagen")
                report["model_error"]=type(exc).__name__
                report["errors"].append(f"{MODEL_NAME}: Modellfehler ({type(exc).__name__}). Details in den Streamlit-Logs.")
                return False
        return True

    def records_now():
        results=[]
        for key,pred in predictions.items():
            m=raw[key]
            matches=accepted_model_matches(pred,m.get("matches",{}))
            if not matches:continue
            rid=hashlib.sha256((m["source"]+":"+m["id"]).encode()).hexdigest()
            results.append(dict(id=rid,lat=m["lat"],lon=m["lon"],score=float(pred["score"]),label=str(pred["label"]),
                                date=m["capture"],source=m["source"],photo_id=m["id"],link=m["link"],
                                creator=m["creator"],age=m["age"],route_matches=matches,
                                confidence=pred.get("confidence"),road=pred.get("road"),material=pred.get("material")))
        return results

    selected=choose_photo_order(matched.values(),geoms,photo_limit)
    model_ok=classify(selected,.54,.87)
    records=records_now()
    # The AI can also GENERATE a new route: re-query BRouter avoiding up to 3
    # actually photographed rough locations, then independently compare that route.
    # No bad locations are invented; do not force detours or block endpoints.
    if model_ok and records and a is not None and b is not None and any(r.get("provider","BRouter")=="BRouter" for r in candidates) and time.monotonic()-start<model_budget-12:
        bad=[]
        fastest_id=route_key(fastest)
        bad_rows=sorted([row for row in records if row["score"]<=.25],
                        key=lambda r:(fastest_id not in r["route_matches"],r["score"],r["age"]))
        for row in bad_rows:
            p=(row["lat"],row["lon"])
            if min(distance(p,(a[1],a[0])),distance(p,(b[1],b[0])))<60:continue
            if any(distance(p,(q[0],q[1]))<55 for q in bad):continue
            bad.append((p[0],p[1],12))
            if len(bad)>=3:break
        if bad:
            say(.88,"KI sucht eine Ausweichroute um schlecht bewertete Belagsstellen …")
            try:
                extra=route("trekking",a,b,0,tuple(bad))
                if extra["minutes"]<=fastest["minutes"]*1.5+3 and all(extra["coords"]!=r["coords"] for r in candidates):
                    # Only accept a route that genuinely avoids at least one local rough point.
                    if any(min(point_segment_distance((lat,lon),x,y) for x,y in zip(extra["coords"],extra["coords"][1:]))>radius
                           for lat,lon,radius in bad):
                        candidates=list(candidates)+[extra];geoms.append(route_geometry(extra))
                        report["ki_detour"]=True;report["avoided_points"]=len(bad)
                        # Re-match previously discovered images (both old and new corridors).
                        matched.clear()
                        for key,m in raw.items():
                            m["matches"]=match_street_photo(m,geoms)
                            if m["matches"]:matched[key]=m
                        # A few new queries only along genuinely new parts, still bounded.
                        new_centers=[p for p in search_centers([extra],6) if all(distance(p,c)>AUTO_RADIUS*.65 for c in centers)][: (3 if deep else 1)]
                        for lat,lon in new_centers:
                            if time.monotonic()-start>model_budget-7:break
                            try:
                                rows=kv_nearby(lat,lon);report["searches"]+=1;accept_rows(rows,"KartaView")
                            except ImageryError:break
                        extras=choose_photo_order([m for k,m in matched.items() if k not in attempted and route_key(extra) in m["matches"]],geoms,8 if deep else 3)
                        classify(extras,.90,.98)
                        records=records_now()
            except Exception:
                report["errors"].append("Keine zusätzliche passende KI-Ausweichroute berechenbar; vorhandene Strecken bleiben erhalten.")
    report["matched"]=len(matched)
    report["classified"]=len(records)
    report["attempted"]=len(attempted)
    report["seconds"]=round(time.monotonic()-start,1)
    if not records:
        if report.get("model_error"):report["failure_stage"]="KI-Modell konnte nicht ausgeführt werden."
        elif not report["metadata"]:report["failure_stage"]="Bildanbieter lieferte keine Fotos oder war nicht erreichbar."
        elif not report["eligible"]:report["failure_stage"]="Fotos gefunden, aber zu alt, ohne geeignete Metadaten oder nicht nutzbar."
        elif not report["matched"]:report["failure_stage"]="Bilder vorhanden, aber nicht eindeutig den berechneten Wegen zuzuordnen."
        elif not attempted:report["failure_stage"]="Zeitbudget vor erster Bildauswertung erreicht."
        elif report["photo_errors"]:report["failure_stage"]="Fotos konnten nicht vollständig heruntergeladen oder verarbeitet werden."
        else:report["failure_stage"]="Modell lieferte keine ausreichend verwertbare Bewertung."
    say(1.0,f"{len(records)} verwertbare KI-Bewertungen")
    return candidates,records,report


NAV_TEMPLATE = '<!DOCTYPE html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">\n<link rel="stylesheet" href="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.css">\n<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css">\n<style>\n*{box-sizing:border-box}html,body{margin:0;padding:0;background:#f8f5ed;color:#142d40;font-family:system-ui,-apple-system,sans-serif}\n#nav{border:1px solid #d5e0dc;border-radius:20px;overflow:hidden;background:#fff;box-shadow:0 6px 20px #142d400a}\n#announcement{background:#17664f;color:#fff;display:flex;align-items:center;gap:14px;padding:18px 17px;min-height:110px}\n#turnIcon{font-weight:800;font-size:48px;line-height:1;width:54px;text-align:center;flex:none}\n#turnDistance{font-size:30px;font-weight:800;line-height:1.13}\n#turnText{font-size:17px;font-weight:650;margin-top:3px;line-height:1.2}\n#navStatus{font-size:12px;line-height:1.28;margin-top:6px;color:#e3f2e9}\n.map-wrap{position:relative}#map{height:365px;background:#dcebf2}\n.map-chip{position:absolute;z-index:500;top:10px;left:10px;pointer-events:none;background:#fff;color:#142d40;font-size:12px;font-weight:700;border-radius:20px;padding:7px 10px;box-shadow:0 2px 6px #0002}\n#controls{display:flex;flex-wrap:wrap;gap:7px;padding:10px;background:#f4f8f5}\nbutton{color:#142d40;background:white;font:600 13px system-ui;border:1px solid #c9d9d3;border-radius:11px;padding:10px;cursor:pointer;min-height:40px}\nbutton:active{background:#e2eee5}button#gps{background:#17664f;color:white;border:0;flex:1;min-width:106px}\n#metrics{display:flex;align-items:center;padding:11px 15px;justify-content:space-between;gap:10px}#remain,#eta{font-size:20px;font-weight:750}.label{font-size:11px;color:#52666e;display:block}\n#progressTrack{height:4px;background:#d9e7df}#progress{height:4px;background:#37866b;width:0%;transition:width .3s}\n#voiceWrap{font-size:12px;color:#334d58;display:flex;gap:5px;align-items:center;padding:0 12px 9px}\n.gps-dot{border:2px solid white;color:white;width:34px;height:34px;display:grid;place-items:center;box-shadow:0 2px 7px #0005;background:#176fd0;border-radius:50%;font-size:23px}\n.gps-dot.no-heading{font-size:0}.gps-dot.no-heading:after{content:"";height:11px;width:11px;background:white;border-radius:50%}\n@media(min-width:570px){#map{height:395px}}\n[hidden]{display:none!important}\n</style></head>\n<body><main id="nav">\n<header id="announcement" aria-live="polite">\n<span id="turnIcon" aria-hidden="true">↗</span><div><div id="turnDistance">Vorschau</div><div id="turnText">Gewählte Route ist bereit</div><div id="navStatus">GPS starten, um den eigenen Standort zu sehen.</div></div>\n</header>\n<div class="map-wrap"><div id="map"></div><span class="map-chip" id="mapType">Karte wird geladen</span></div>\n<div id="controls"><button id="gps">GPS starten</button><button id="follow">● Standort folgen</button><button id="overview">Übersicht</button><button id="perspective">2D</button><button id="preview">Vorschau</button><button id="nextPreview" hidden>Nächster Hinweis</button></div>\n<div id="metrics"><div><span class="label">Verbleibend</span><span id="remain">–</span></div><div><span class="label">Geschätzte Restzeit</span><span id="eta">–</span></div></div>\n<label id="voiceWrap"><input id="voice" type="checkbox"> Optionale Sprachausgabe</label>\n<div id="progressTrack"><div id="progress"></div></div></main>\n<script src="https://unpkg.com/maplibre-gl@4.7.1/dist/maplibre-gl.js"></script>\n<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"></script>\n<script>window.BIKE_NAV=__NAV_DATA__;</script>\n<script>/* Client-side fixed-track navigation, no position uploaded to the app. */\n(function(root){\n  const rad=Math.PI/180, cos=Math.cos(53.867*rad);\n  const xy=p=>[p[1]*111320*cos,p[0]*111320];\n  const clamp=(n,a,b)=>Math.max(a,Math.min(b,n));\n  const dist=(a,b)=>Math.hypot(a[0]-b[0],a[1]-b[1]);\n  const bearing=(a,b)=>(Math.atan2(b[0]-a[0],b[1]-a[1])/rad+360)%360;\n  const delta=(a,b)=>((b-a+540)%360)-180;\n  function geometry(path){\n    const pts=path.map(xy),cum=[0];\n    for(let i=1;i<pts.length;i++)cum.push(cum[i-1]+dist(pts[i],pts[i-1]));\n    return {path,pts,cum,total:cum[cum.length-1]};\n  }\n  function at(g,m){\n    m=clamp(m,0,g.total);\n    let i=0;while(i<g.cum.length-2&&g.cum[i+1]<m)i++;\n    const f=(m-g.cum[i])/Math.max(.0001,g.cum[i+1]-g.cum[i]),a=g.pts[i],b=g.pts[i+1];\n    return [a[0]+f*(b[0]-a[0]),a[1]+f*(b[1]-a[1])];\n  }\n  function point(g,m){const p=at(g,m);return [p[1]/111320,p[0]/(111320*cos)];}\n  function project(g,p,prev=null){\n    const q=xy(p),best=[];\n    for(let i=0;i<g.pts.length-1;i++){\n      const a=g.pts[i],b=g.pts[i+1],dx=b[0]-a[0],dy=b[1]-a[1],den=dx*dx+dy*dy;\n      if(den<.000001)continue;\n      const t=clamp(((q[0]-a[0])*dx+(q[1]-a[1])*dy)/den,0,1);\n      best.push({distance:Math.hypot(q[0]-a[0]-t*dx,q[1]-a[1]-t*dy),along:g.cum[i]+t*Math.sqrt(den),heading:bearing(a,b)});\n    }\n    best.sort((a,b)=>a.distance-b.distance);if(!best.length)return null;\n    // At crossings prefer the nearby previous track position, not a distant loop.\n    if(Number.isFinite(prev)){\n      const near=best.filter(x=>x.distance<=best[0].distance+6);\n      near.sort((a,b)=>Math.abs(a.along-prev)-Math.abs(b.along-prev));\n      return near[0];\n    }\n    return best[0];\n  }\n  function turns(g,hints){\n    const options=[];\n    function candidate(pos,source,exit=0,rawAngle=null){\n      if(pos<12||g.total-pos<10)return;\n      const a=at(g,pos-16),b=at(g,pos),c=at(g,pos+16);\n      const angle=delta(bearing(a,b),bearing(b,c));\n      if(exit>0&&exit<=12){options.push({pos,angle,source,exit,icon:"⤴",text:"Kreisverkehr · "+exit+". Ausfahrt"});return;}\n      if(Math.abs(angle)<28)return;\n      const sharp=Math.abs(angle)>=135,side=angle>0?"rechts":"links";\n      options.push({pos,angle,source,icon:sharp?"↶":(angle>0?"↱":"↰"),text:sharp?"Starke Richtungsänderung":(Math.abs(angle)<55?"Leicht "+side:side[0].toUpperCase()+side.slice(1)+" abbiegen")});\n    }\n    // BRouter GeoJSON / timode=1 native maneuver codes.\n    // These are tied to the exact returned track, rather than calculating a new route.\n    const native={1:["↑","Geradeaus weiter"],2:["↰","Links abbiegen"],3:["↖","Leicht links"],4:["↰","Scharf links"],5:["↱","Rechts abbiegen"],6:["↗","Leicht rechts"],7:["↱","Scharf rechts"],8:["↖","Links halten"],9:["↗","Rechts halten"],10:["↶","Wenden"],11:["↷","Wenden"],15:["↶","Wenden"],17:["↖","Links abfahren"],18:["↗","Rechts abfahren"]};\n    if(Array.isArray(hints))for(const h of hints){\n      if(!Array.isArray(h)||!Number.isInteger(h[0])||h[0]<0||h[0]>=g.cum.length)continue;\n      const pos=g.cum[h[0]], code=h[1], exit=Math.abs(h[2]);\n      if(pos<3||g.total-pos<3)continue;\n      if((code===13||code===14)&&Number.isInteger(exit)&&exit>0&&exit<=12){\n        options.push({pos,angle:0,source:"BRouter",exit,icon:"⤴",text:"Kreisverkehr · "+exit+". Ausfahrt"});\n      }else if(native[code]){\n        options.push({pos,angle:0,source:"BRouter",icon:native[code][0],text:native[code][1]});\n      }else if(code!==100){\n        candidate(pos,"Streckenverlauf");\n      }\n    }\n    // Older routing responses may contain no turn instructions. Derive approximate\n    // direction changes from the actual polyline, not a separate route.\n    if(!options.length)for(let i=1;i<g.cum.length-1;i++)candidate(g.cum[i],"Streckenverlauf");\n    options.sort((a,b)=>a.pos-b.pos);\n    const out=[];\n    for(const t of options){\n      const last=out[out.length-1];\n      if(last&&t.pos-last.pos<24&&t.source==="Streckenverlauf"&&last.source==="Streckenverlauf"){\n        if(Math.abs(t.angle)>Math.abs(last.angle))out[out.length-1]=t;\n      }else out.push(t);\n    }\n    out.push({pos:g.total,icon:"⚑",text:"Ziel erreicht / Ziel voraus",source:"Ziel"});\n    return out;\n  }\n  function state(g,p,accuracy,previous,steps){\n    const hit=project(g,p,previous);\n    if(!hit||!Number.isFinite(accuracy)||accuracy>45)return {kind:"inaccurate"};\n    if(hit.distance>Math.max(35,accuracy+20))return {kind:"off",distance:hit.distance};\n    const remaining=Math.max(0,g.total-hit.along);\n    // Only mark arrival when user is close to the terminal point, not just a loop.\n    if(remaining<15&&dist(xy(p),g.pts[g.pts.length-1])<Math.max(15,accuracy))\n      return {kind:"arrived",along:hit.along,remaining:0,heading:hit.heading};\n    const next=steps.find(t=>t.pos>=hit.along-5)||steps[steps.length-1];\n    return {kind:"on",along:hit.along,remaining,heading:hit.heading,next,until:Math.max(0,next.pos-hit.along)};\n  }\n  root.NavCore={xy,dist,bearing,delta,geometry,at,point,project,turns,state};\n})(typeof globalThis!=="undefined"?globalThis:this);\n</script>\n<script>(function(){\n  const cfg=window.BIKE_NAV, N=window.NavCore, g=N.geometry(cfg.path), steps=N.turns(g,cfg.hints), $=id=>document.getElementById(id);\n  const path=cfg.path, ll=path.map(p=>[p[1],p[0]]);\n  const line={type:"Feature",geometry:{type:"LineString",coordinates:ll},properties:{}};\n  const fmt=m=>m>=1000?(m/1000).toFixed(1).replace(".",",")+" km":Math.max(0,Math.round(m/10)*10)+" m";\n  let adapter=null,watch=null,follow=true,overview=false,latest=null,previous=null,heading=null,lastPoint=null,spoken=null,lastPreview=0;\n  let bearingKnown=false, perspective=true,started=false;\n  const announce=$("announcement"), icon=$("turnIcon"), distance=$("turnDistance"), text=$("turnText"), subtitle=$("navStatus"), remain=$("remain"), eta=$("eta"), bar=$("progress");\n  function cue(symbol,dist,caption,detail){icon.textContent=symbol;distance.textContent=dist;text.textContent=caption;subtitle.textContent=detail;}\n  function stats(m){remain.textContent=fmt(m);eta.textContent="ca. "+Math.max(0,Math.ceil(cfg.minutes*m/Math.max(1,g.total)))+" min";bar.style.width=(100*(1-m/Math.max(1,g.total)))+"%";}\n  function speak(cue,distm){\n    // Optional short audible hint. No speech by default; no automatic rerouting.\n    if(!$("voice").checked||!window.speechSynthesis||!window.SpeechSynthesisUtterance||cue.source==="Ziel")return;\n    if(distm>100)return;\n    const stage=distm<=25?"jetzt":"bald",key=String(cue.pos)+":"+stage;\n    if(spoken===key)return;spoken=key;\n    const utter=new SpeechSynthesisUtterance((stage==="jetzt"?"Jetzt: ":"In "+Math.max(10,Math.round(distm/10)*10)+" Metern: ")+cue.text);utter.lang="de-DE";\n    try{window.speechSynthesis.cancel();window.speechSynthesis.speak(utter);}catch(_){}\n  }\n  function bounds(){return [[Math.min(...ll.map(p=>p[0])),Math.min(...ll.map(p=>p[1]))],[Math.max(...ll.map(p=>p[0])),Math.max(...ll.map(p=>p[1]))]];}\n  function locationEl(){const el=document.createElement("div");el.className="gps-dot";el.textContent="▲";return el;}\n  function makeMapLibre(){\n    if(!window.maplibregl)throw Error("MapLibre nicht geladen");\n    const earth={version:8,sources:{osm:{type:"raster",tiles:["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],tileSize:256,maxzoom:19,attribution:\'© <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap-Mitwirkende</a>\'}},layers:[{id:"streets",type:"raster",source:"osm"}]};\n    const map=new maplibregl.Map({container:"map",style:earth,center:ll[0],zoom:15,attributionControl:true,maxZoom:19});\n    let marker=null,loaded=false;\n    map.addControl(new maplibregl.NavigationControl({visualizePitch:true}),"top-right");\n    function fit(){map.fitBounds(bounds(),{padding:42,pitch:0,bearing:0,duration:350,maxZoom:17});}\n    map.on("load",()=>{\n      loaded=true;map.addSource("track",{type:"geojson",data:line});\n      map.addLayer({id:"outline",type:"line",source:"track",layout:{"line-join":"round","line-cap":"round"},paint:{"line-color":"#fff","line-width":12}});\n      map.addLayer({id:"route",type:"line",source:"track",layout:{"line-join":"round","line-cap":"round"},paint:{"line-color":"#16805d","line-width":7}});\n      new maplibregl.Marker({color:"#236b43"}).setLngLat(ll[0]).addTo(map);\n      new maplibregl.Marker({color:"#b9483d"}).setLngLat(ll[ll.length-1]).addTo(map);\n      if(latest&&follow&&!overview)showLive();else if(!started)fit();\n    });\n    map.on("dragstart",e=>{if(e.originalEvent){follow=false;overview=false;setButtons();}});\n    return {name:"3D-Karte",tilt:true,fit,\n      move(p,head,tilt,center,isReal){\n        const p2=[p[1],p[0]];\n        if(isReal){\n          if(!marker)marker=new maplibregl.Marker({element:locationEl(),rotationAlignment:"map"}).setLngLat(p2).addTo(map);\n          marker.setLngLat(p2).setRotation(Number.isFinite(head)?head:0);\n          marker.getElement().classList.toggle("no-heading",!bearingKnown);\n        }\n        if(center&&loaded)map.easeTo({center:p2,zoom:17.2,bearing:tilt&&Number.isFinite(head)?head:0,pitch:tilt?48:0,duration:350});\n      },\n      remove(){if(marker){marker.remove();marker=null;}}\n    };\n  }\n  function makeLeaflet(){\n    if(!window.L)throw Error("Karte konnte nicht geladen werden");\n    const map=L.map("map",{zoomControl:true}).setView(path[0],15);\n    L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",{maxZoom:19,attribution:\'© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap-Mitwirkende</a>\'}).addTo(map);\n    L.polyline(path,{color:"#fff",weight:11}).addTo(map);L.polyline(path,{color:"#16805d",weight:7}).addTo(map);\n    L.circleMarker(path[0],{radius:6,color:"#fff",fillColor:"#236b43",fillOpacity:1}).addTo(map);L.circleMarker(path[path.length-1],{radius:7,color:"#fff",fillColor:"#b9483d",fillOpacity:1}).addTo(map);\n    let mark=null;function fit(){map.fitBounds(L.latLngBounds(path),{padding:[26,26],maxZoom:17});}fit();\n    map.on("dragstart",()=>{follow=false;overview=false;setButtons();});\n    return {name:"2D-Karte",tilt:false,fit,move(p,head,tilt,center,isReal){\n      if(isReal){\n        const a=Number.isFinite(head)&&bearingKnown?Math.round(head):0;\n        const html=\'<div class="gps-dot \'+(bearingKnown?\'\':\'no-heading\')+\'" style="transform:rotate(\'+a+\'deg)">▲</div>\';\n        const ico=L.divIcon({className:"gps-wrap",html,iconSize:[34,34],iconAnchor:[17,17]});\n        if(!mark)mark=L.marker(p,{icon:ico}).addTo(map);else mark.setLatLng(p).setIcon(ico);\n      }\n      if(center)map.setView(p,17,{animate:false});\n    },remove(){if(mark){map.removeLayer(mark);mark=null;}}};\n  }\n  try{adapter=makeMapLibre();}catch(e){try{$("map").replaceChildren();adapter=makeLeaflet();perspective=false;}catch(e2){$("map").textContent="Karte nicht verfügbar. Verwende den GPX-Track.";}}\n  $("perspective").hidden=!adapter||!adapter.tilt;\n  $("mapType").textContent=adapter?adapter.name:"Karte nicht verfügbar";\n  function setButtons(){$("follow").textContent=follow&&!overview?"● Standort folgen":"◎ Zentrieren";$("perspective").textContent=perspective?"2D":"3D";}\n  function showLive(){\n    if(!adapter||!latest)return;\n    adapter.move(latest.p,heading,perspective&&adapter.tilt,follow&&!overview&&latest.accuracy<=60,true);\n  }\n  function update(pos){\n    if(watch===null)return;\n    const c=pos.coords,p=[c.latitude,c.longitude],accur=Number(c.accuracy);\n    if(!p.every(Number.isFinite)||!Number.isFinite(accur))return;\n    started=true;$("nextPreview").hidden=true;latest={p,accuracy:accur};\n    const st=N.state(g,p,accur,previous,steps);\n    if(Number.isFinite(c.heading)&&c.speed>=.7){heading=c.heading;bearingKnown=true;}\n    else if(accur<=30&&lastPoint&&N.dist(N.xy(lastPoint),N.xy(p))>=Math.max(8,accur*.65)){heading=N.bearing(N.xy(lastPoint),N.xy(p));bearingKnown=true;}\n    if(accur<=30&&(!lastPoint||N.dist(N.xy(lastPoint),N.xy(p))>=Math.max(8,accur*.65)))lastPoint=p;\n    if(!bearingKnown&&(st.kind==="on"||st.kind==="arrived"))heading=st.heading;\n    showLive();\n    let detail="GPS ±"+Math.round(accur)+" m · "+(bearingKnown?"Fahrtrichtung":"Richtung aus Streckenverlauf")+(follow&&!overview?" · folgt":" · Karte frei");\n    if(st.kind==="inaccurate"){cue("◎","GPS ungenau","Warte auf genaueren Standort",detail);return;}\n    if(st.kind==="off"){cue("!","Ca. "+fmt(st.distance),"Vom gewählten Track entfernt",detail+" · Keine Neuberechnung");return;}\n    previous=st.along;stats(st.remaining);\n    if(st.kind==="arrived"){cue("⚑","Ziel","Du bist am Ziel",detail);return;}\n    const next=st.next, label=next.source==="Ziel"?"Ziel voraus":next.text;\n    cue(next.icon,st.until<=15?"Jetzt":fmt(st.until),label,detail+(next.source==="Streckenverlauf"?" · geschätzt":""));\n    speak(next,st.until);\n  }\n  function fail(err){\n    if(watch!==null&&navigator.geolocation)navigator.geolocation.clearWatch(watch);\n    watch=null;$("gps").textContent="GPS starten";started=false;\n    const detail=err&&err.code===1?"Standortzugriff verweigert oder vom Browser blockiert. Standortfreigabe in Safari prüfen.":err&&err.code===3?"Kein GPS-Signal innerhalb der Wartezeit.":"Standort ist gerade nicht verfügbar.";\n    cue("◎","GPS aus",detail,"Die Strecke bleibt sichtbar; GPX-Export ist möglich.");\n  }\n  function stop(){\n    if(watch!==null&&navigator.geolocation)navigator.geolocation.clearWatch(watch);\n    watch=null;$("nextPreview").hidden=true;latest=null;previous=null;heading=null;lastPoint=null;bearingKnown=false;started=false;spoken=null;\n    if(window.speechSynthesis)window.speechSynthesis.cancel();\n    if(adapter){adapter.remove();adapter.fit();}\n    $("gps").textContent="GPS starten";cue("↗","Vorschau","Gewählte Route ansehen","Navigation ist noch nicht gestartet.");stats(g.total);\n  }\n  $("gps").onclick=()=>{\n    if(watch!==null){stop();return;}\n    if(!navigator.geolocation){fail({});return;}\n    follow=true;overview=false;$("nextPreview").hidden=true;setButtons();\n    cue("◎","GPS startet","Standortfreigabe bestätigen","Bitte im Stillstand bedienen.");\n    $("gps").textContent="GPS stoppen";\n    try{watch=navigator.geolocation.watchPosition(update,fail,{enableHighAccuracy:true,maximumAge:2000,timeout:18000});}catch(e){fail(e);}\n  };\n  $("follow").onclick=()=>{follow=true;overview=false;setButtons();if(latest)showLive();else cue("◎","GPS aus","GPS starten, um dir zu folgen","Streckenübersicht bleibt sichtbar.");};\n  $("overview").onclick=()=>{follow=false;overview=true;setButtons();if(adapter)adapter.fit();};\n  $("perspective").onclick=()=>{perspective=!perspective;setButtons();if(latest)showLive();else if(adapter)preview(lastPreview);};\n  function preview(m){\n    lastPreview=m;$("nextPreview").hidden=false;const p=N.point(g,m),next=steps.find(x=>x.pos>=m)||steps[steps.length-1],head=N.bearing(N.at(g,Math.max(0,m-3)),N.at(g,Math.min(g.total,m+20)));\n    if(adapter)adapter.move(p,head,perspective&&adapter.tilt,true,false);\n    cue(next.icon,fmt(Math.max(0,next.pos-m)),next.source==="Ziel"?(g.total-m<10?"Ziel":"Ziel voraus"):next.text,"Streckenvorschau · kein Live-Standort");stats(g.total-m);$("nextPreview").hidden=g.total-m<10;\n  }\n  $("preview").onclick=()=>{if(watch!==null){stop();}if(adapter)preview(0);};\n  $("nextPreview").onclick=()=>{if(watch!==null)return;const next=steps.find(x=>x.pos>lastPreview+25);preview(next?Math.max(0,next.pos-12):g.total);};\n  window.addEventListener("pagehide",()=>{if(watch!==null&&navigator.geolocation)navigator.geolocation.clearWatch(watch);if(window.speechSynthesis)window.speechSynthesis.cancel();});\n  if(!window.speechSynthesis)$("voiceWrap").hidden=true;\n  stats(g.total);setButtons();\n})();\n</script>\n</body></html>\n'
def navigation_html(r):
    # Only numeric coordinate values and numeric BRouter instruction data are
    # embedded in trusted HTML. Do not include an address or arbitrary text.
    hints=[]
    for h in r.get("voicehints",[]) or []:
        if isinstance(h,(list,tuple)) and len(h)>=3:
            try:hints.append([int(h[0]),int(h[1]),int(h[2])])
            except (TypeError,ValueError,OverflowError):continue
    data=json.dumps(dict(path=r["coords"],minutes=r["minutes"],hints=hints),
                    allow_nan=False,separators=(",",":")).replace("<","\\u003c")
    return NAV_TEMPLATE.replace("__NAV_DATA__",data)

def render_live_navigation(r):
    html=navigation_html(r)
    if hasattr(st,"iframe"):
        st.iframe(html,width="stretch",height=720,alt="Live-Navigation der ausgewählten Fahrradroute")
    else:
        import streamlit.components.v1 as components
        components.html(html,height=720,scrolling=True)

def go(page):
    st.session_state.page=page

def swap():
    st.session_state.origin,st.session_state.destination=st.session_state.destination,st.session_state.origin

def remember_input():
    # Separate dauerhafte Werte von Widgets: Streamlit entfernt Widget-Zustand beim Seitenwechsel.
    st.session_state.origin=st.session_state.origin_input
    st.session_state.destination=st.session_state.destination_input
    st.session_state.preference=st.session_state.preference_input

def swap_inputs():
    st.session_state.origin_input,st.session_state.destination_input=st.session_state.destination_input,st.session_state.origin_input
    remember_input()

def refresh_ranking():
    if st.session_state.candidates:
        routes,meta=rank_routes(st.session_state.candidates,st.session_state.records+st.session_state.auto_records)
        st.session_state.routes=routes
        st.session_state.ranking=meta
        st.session_state.selected=(min(range(len(routes)),key=lambda i:routes[i]["minutes"])
                                   if st.session_state.preference=="Schnell" else 0)

def add_records(rows):
    merged={r["id"]:r for r in st.session_state.records}
    for r in rows: merged[r["id"]]=r
    if len(merged)>MAX_RECORDS: raise ValueError("Maximal 1000 Bewertungen pro Sammlung.")
    st.session_state.records=list(merged.values())
    refresh_ranking()

def decode_image(data):
    import io
    im=Image.open(io.BytesIO(data))
    if im.width*im.height>25000000: raise ValueError("Bild zu groß.")
    return im

def get_gps(im):
    try:
        g=im.getexif().get_ifd(34853)
        def number(triple):
            d,m,s=map(float,triple);return d+m/60+s/3600
        lat,lon=number(g[2]),number(g[4])
        if g[1] in ("S",b"S"): lat=-lat
        if g[3] in ("W",b"W"): lon=-lon
        if 53.65<=lat<=54.08 and 10.4<=lon<=11.05: return lat,lon
    except (AttributeError,KeyError,TypeError,ValueError,ZeroDivisionError):
        pass
    return None

def prepare_image(im):
    im=ImageOps.exif_transpose(im).convert("RGB")
    im.thumbnail((1800,1800))
    return im

def make_record(digest,point,pred):
    if pred["score"] is None: raise ValueError("Für dieses Bild liegt keine ausreichend verwertbare KI-Bewertung vor.")
    lat,lon=map(float,point)
    return validate_records({"schema":1,"model":MODEL_ID,"records":[
        {"id":digest,"lat":lat,"lon":lon,"score":pred["score"],"label":pred["label"],
         "date":datetime.now(timezone.utc).isoformat(timespec="seconds")} ]})[0]

def make_map(routes,selected=0,nav=False,show_records=False):
    m=folium.Map(location=CENTER,zoom_start=13,control_scale=True)
    if routes:
        order=sorted(range(len(routes)),key=lambda i:i==selected)
        for i in order:
            r=routes[i]
            folium.PolyLine(r["coords"],color=r.get("color",GREEN),weight=7 if i==selected else 5,
                           opacity=.96 if i==selected else .70,
                           tooltip=r.get("label","Route")).add_to(m)
        path=[p for r in routes for p in r["coords"]]
        m.fit_bounds(path,padding=(24,24))
        r=routes[selected]
        for point,label,color in ((r["coords"][0],"Start","green"),(r["coords"][-1],"Ziel","red")):
            folium.Marker(point,tooltip=label,icon=folium.Icon(color=color)).add_to(m)
    if show_records:
        for row in st.session_state.records+st.session_state.auto_records:
            color=GREEN if row["score"]>=.7 else ("#d29336" if row["score"]>=.4 else "#b74b4b")
            folium.CircleMarker([row["lat"],row["lon"]],radius=5,color=color,fill=True,
                                fill_color=color,fill_opacity=.85,tooltip="Bewerteter Fotopunkt").add_to(m)
    return m

def route_stats(r):
    c1,c2=st.columns(2)
    c1.metric("Fahrzeit",f'{r["minutes"]:.0f} min')
    c2.metric("Entfernung",f'{r["km"]:.1f} km')
    st.caption("Routendienst: "+r.get("provider","BRouter")+" · Zeit: "+r.get("duration_source","Schätzung"))
    osm=r["osm"]; ai=r["ai"]
    if osm["tags_ok"]:
        st.write(f'🚲 **{osm["bike_pct"]:.0f} %** laut OSM als Radweg/-spur markiert')
        st.caption("Anteil expliziter Kartentags; keine Prüfung der Vollständigkeit oder Fahrtrichtung.")
    else:
        st.caption("Radweganteil: keine ausreichend vollständigen Kartendaten.")
    st.write(f'📷 **{ai["count"]}** zugeordnete KI-Fotos')
    if ai["auto_count"]:
        st.caption("Automatisch aus öffentlichen Straßenbildern: "+", ".join(f"{n} × {src}" for src,n in ai["source_counts"].items()))
    if ai["mean"] is None:
        st.caption("KI-Belag: unbekannt – keine passenden auswertbaren Fotos.")
    else:
        st.write(f'Belagsbewertung an Fotopunkten: **{ai["mean"]*100:.0f}/100**')
        st.progress(float(ai["block_fraction"]),text=f'{ai["block_fraction"]*100:.0f} % der 100-m-Stichprobenfelder mit Foto')
        st.caption(f'Nur {ai["coverage"]*100:.1f} % der Streckenlinie in unmittelbarer Nähe bewerteter Fotos (ca. 18 m). Kein vollständiger Belagsnachweis.')
    if ai["rough_spots"]:
        st.caption(f'{ai["rough_spots"]} räumlich getrennte, KI-bewertete schlechte Belagspunkte; zusätzliche Abwertung.')
    st.caption(f'Auswahlwert: {r["score"]*100:.1f}/100 (relativer Komfort-Score, kein Sicherheitswert).')

def reset_nav():
    st.session_state.navigation=None
    go("Karte")

def begin_nav():
    # Kopie der tatsächlich gewählten Route. Keine Neuberechnung durch fremde Dienste.
    import copy
    st.session_state.navigation=copy.deepcopy(st.session_state.routes[st.session_state.selected])
    go("Navigation")

def import_repository_records():
    f=Path(__file__).resolve().parent/"streckenbewertungen.json"
    if f.is_file() and f.stat().st_size<=1000000:
        try: return validate_records(json.loads(f.read_text(encoding="utf-8")))
        except Exception: return []
    return []

st.set_page_config(page_title="Bike Route Lübeck",page_icon="🚲",layout="centered")
st.markdown("""<style>
:root{color-scheme:light}.stApp{background:#f8f5ed;color:#142d40}
.block-container{max-width:760px;padding-top:5rem;padding-bottom:5rem}
h1,h2,h3,p,label{color:#142d40!important}
[data-testid="stAlert"] [data-testid="stAlertContainer"],[data-testid="stAlert"] div[role="alert"]{background:#eef3ec!important;color:#163b2b!important;border:1px solid #cbd9ce;border-radius:12px}
[data-testid="stAlert"] p,[data-testid="stAlert"] span,[data-testid="stAlert"] svg{color:#163b2b!important}
[data-testid="stExpander"] details,[data-testid="stExpander"] summary{background:#fff!important;color:#142d40!important;border-color:#cbd9ce!important}
[data-testid="stExpander"] summary svg{color:#142d40!important}
[data-testid="stMetricLabel"],[data-testid="stMetricValue"]{color:#142d40!important}
[data-testid="stRadio"] label,[data-testid="stCheckbox"] label{color:#142d40!important}
[data-testid="stCaptionContainer"] p{color:#45606b!important}
.notice-card{background:#eef3ec;border:1px solid #c6d9cd;border-radius:14px;padding:12px 15px;margin-bottom:8px;color:#163b2b}
.notice-card.warn{background:#fff1d8;border-color:#e6c88e;color:#614819}
.notice-card p{color:inherit!important;margin:5px 0 0}

[data-testid="stHeader"]{background:#f8f5ed}
.stButton button,.stLinkButton a,.stDownloadButton button{border-radius:16px;min-height:48px;width:100%;font-weight:650;border:1px solid #cbdad5;background:#fff;color:#142d40}
.stButton button[kind="primary"]{background:#37866b;color:white;border:0}
.stButton button[kind="primary"] p{color:white!important}
[data-testid="stVerticalBlockBorderWrapper"]{background:white;border:1px solid #dce5df;border-radius:22px;box-shadow:0 5px 18px #142d400a;padding:8px}
[data-testid="stTextInput"] input{background:#f3f7f5;color:#142d40;border-radius:12px}
[data-testid="stMetric"]{background:#e2eee5;border-radius:16px;padding:14px}
iframe{border-radius:20px}.brand{font-size:clamp(18px,4vw,26px);font-weight:800;line-height:1.35;letter-spacing:1.5px;color:#142d40;margin:0 0 16px;overflow-wrap:anywhere}
.hero{background:#dcebf2;border-radius:24px;overflow:hidden;padding:0;margin-bottom:16px}.hero svg{display:block;width:100%;height:auto}
.intro{padding:18px 22px;background:#fff;border-radius:20px;margin-bottom:16px}.intro h1{font-size:30px;margin:0;padding:0}.intro p{margin:6px 0 0}
.feature{background:#dcebf2;border-radius:18px;padding:18px;margin:12px 0;color:#142d40}.feature strong{display:block;font-size:19px;margin-bottom:5px}
.stProgress [role="progressbar"]>div{background:#37866b}
</style>""",unsafe_allow_html=True)
st.markdown('<div class="brand">🚲 BIKE ROUTE · LÜBECK</div>',unsafe_allow_html=True)

for k,v in dict(page="Start",origin="Lübeck Holstentor",destination="Kanalstraße",
                preference="Fahrradfreundlich",routes=[],candidates=[],selected=0,route_errors=[],
                ranking={},navigation=None,scan_result=None,auto_records=[],auto_report={}).items():
    if k not in st.session_state: st.session_state[k]=v
if "records" not in st.session_state: st.session_state.records=import_repository_records()
if st.session_state.routes and "block_fraction" not in st.session_state.routes[0].get("ai",{}):
    st.session_state.routes=[]
    st.session_state.candidates=[]
    st.session_state.navigation=None
    st.session_state.page="Start"

page=st.session_state.page
if page=="Start":
    st.markdown('''<div class="hero"><svg viewBox="0 0 600 220" xmlns="http://www.w3.org/2000/svg"><rect width="600" height="220" fill="#dcebf2"/><circle cx="490" cy="49" r="32" fill="#e7b76a"/><path d="M0 164 Q100 112 210 166 T600 151 V220 H0Z" fill="#b7d3b7"/><g stroke="#142d40" stroke-width="2"><path d="M185 185V85H245V185Z M355 185V85H415V185Z" fill="#af705b"/><path d="M175 85L215 14 255 85Z M345 85L385 14 425 85Z" fill="#527c77"/><path d="M245 185V90H260V75H275V60H290V45H310V60H325V75H340V90H355V185Z" fill="#bd8068"/><path d="M280 185V148Q300 118 320 148V185" fill="#526e73"/><path d="M203 105h24v15h-24z M203 137h24v15h-24z M373 105h24v15h-24z M373 137h24v15h-24z" fill="#f8f5ed"/></g><path d="M0 207Q150 185 300 208T600 199" stroke="#f8f5ed" stroke-width="12" fill="none"/><g stroke="#142d40" stroke-width="3" fill="none"><circle cx="65" cy="183" r="18"/><circle cx="121" cy="183" r="18"/><path d="M65 183L84 151 102 183H65L96 157 121 183 110 147H123M76 151H91"/></g></svg></div><div class="intro"><h1>Moin, Lübeck!</h1><p>Entdecke deine Stadt auf zwei Rädern.</p></div>''',unsafe_allow_html=True)
    st.subheader("Wohin geht’s?")
    for k in ("origin","destination","preference"):
        if k+"_input" not in st.session_state: st.session_state[k+"_input"]=st.session_state[k]
    with st.container(border=True):
        st.text_input("◉ Start",key="origin_input")
        st.button("⇅ Start und Ziel tauschen",on_click=swap_inputs)
        st.text_input("📍 Ziel",key="destination_input")
        st.radio("Route bevorzugen",["Fahrradfreundlich","Schnell"],horizontal=True,key="preference_input")
        mode=st.radio("KI-Suche",["Schnell","Gründlich"],horizontal=True,
                      help="Schnell: kleinere Bildstichprobe. Gründlich: mehr Bildabfragen und länger auf KI-Ergebnisse warten.")
        if st.button("➤ Route finden",type="primary"):
            remember_input()
            try:
                with st.spinner("Fahrradrouten werden berechnet …"):
                    a=locate(st.session_state.origin);time.sleep(1.1);b=locate(st.session_state.destination)
                    candidates,errors=fetch_candidates(a,b)
                bar=st.progress(0.0,text="Automatische KI-Auswertung startet …")
                try:
                    candidates,auto_records,report=analyze_automatic(candidates,a,b,progress=lambda p,t:bar.progress(float(p),text=t),deep=(mode=="Gründlich"))
                except Exception as exc:
                    logging.exception("Automatische KI-Auswertung fehlgeschlagen")
                    # Robust fallback: no fake AI data; the real routes remain selectable.
                    auto_records=[];report={"classified":0,"errors":["Automatische Bildauswertung: "+type(exc).__name__],"metadata":0,"matched":0,"failure_stage":"Interner Fehler; Details in den Streamlit-Logs."}
                st.session_state.route_endpoints=(a,b)
                st.session_state.candidates=candidates
                st.session_state.auto_records=auto_records
                st.session_state.auto_report=report
                st.session_state.route_errors=errors
                st.session_state.navigation=None
                refresh_ranking()
                go("Karte");st.rerun()
            except Exception as e:
                st.error(f"Routenplanung fehlgeschlagen: {e}")
    st.markdown('<div class="feature"><strong>Dein Weg. Deine KI.</strong>Die KI sucht und bewertet verfügbare Straßenbilder automatisch, sobald du eine Route planst.</div>',unsafe_allow_html=True)
    st.caption("Start und Ziel werden an Adress- und Routendienste gesendet (BRouter, bei Ausfall OSRM/FOSSGIS). GPS für die Navigation bleibt lokal im Browser.")
    st.caption("KartaView: keine Zugangsdaten oder Foto-Uploads erforderlich. Die Suche prüft Stichproben entlang der Route und kann beim ersten Start etwas dauern.")
    st.button("Eigenes Foto scannen (optional)",on_click=go,args=("KI-Scan",))

elif page=="Karte":
    st.title("Deine Fahrradroute")
    routes=st.session_state.routes
    if not routes:
        st.info("Wähle zuerst Start und Ziel.")
        st.button("Zur Routenplanung",on_click=go,args=("Start",))
    else:
        import html as html_escape
        meta=st.session_state.ranking
        report=st.session_state.auto_report
        if any(r.get("provider")=="OSRM Fahrrad" for r in routes):
            st.markdown("**Ersatz-Routing aktiv:** OSRM / FOSSGIS · © [OpenStreetMap-Mitwirkende](https://www.openstreetmap.org/copyright) · [Kartenfehler melden](https://www.openstreetmap.org/fixthemap)")
            st.caption("Die KI bewertet die verfügbaren Alternativen wie bisher. Ohne BRouter steht das gezielte Umfahren einzelner KI-Belagspunkte nicht zur Verfügung.")
        if not meta.get("has_ai"):
            st.markdown('<div class="notice-card warn"><strong>Keine KI-Bewertung für diese Strecke</strong><p>Die Routen wurden nur anhand von Kartendaten und Fahrzeit verglichen.</p></div>',unsafe_allow_html=True)
        elif meta.get("changed"):
            st.markdown('<div class="notice-card"><strong>KI hat die Empfehlung verändert</strong><p>Die Fotobewertungen wurden für die Routenwahl berücksichtigt.</p></div>',unsafe_allow_html=True)
        else:
            st.markdown('<div class="notice-card"><strong>KI-Bewertungen berücksichtigt</strong><p>Die Empfehlung bleibt dieselbe wie bei der Kartenbewertung.</p></div>',unsafe_allow_html=True)
        if report.get("ki_detour"):
            st.success("Die KI hat eine zusätzliche Ausweichroute um schlecht bewertete Belagsstellen berechnen lassen.")
        # Core diagnostics always visible, not hidden behind a tappable expander.
        with st.container(border=True):
            st.markdown("**Automatische Bildanalyse**")
            c1,c2,c3=st.columns(3)
            c1.metric("Gefunden",int(report.get("metadata",0)))
            c2.metric("Passend",int(report.get("matched",0)))
            c3.metric("KI-bewertet",int(report.get("classified",0)))
            st.caption(f'{MODEL_NAME} · {report.get("mode","automatisch")} · KI-Suche: {report.get("seconds","–")} s')
            if report.get("failure_stage"):
                st.write("**Grund:** "+str(report["failure_stage"]))
            if report.get("metadata",0):
                st.caption(f'{report.get("eligible",0)} unterschiedliche geeignete Bildkandidaten · {report.get("old_or_unsuitable",0)} ungeeignete/alte Treffer (einschließlich Mehrfachtreffer) · {report.get("attempted",0)} KI-Auswertungsversuche.')
            for err in list(dict.fromkeys(st.session_state.route_errors+report.get("errors",[]))):
                st.markdown('<div class="notice-card warn">'+html_escape.escape(str(err))+'</div>',unsafe_allow_html=True)
            if st.session_state.get("route_endpoints") and st.button("Gründlichere KI-Suche",key="deep_search"):
                a,b=st.session_state.route_endpoints
                bar=st.progress(0.0,text="Gründliche Bildsuche …")
                try:
                    candidates,auto_records,newreport=analyze_automatic(st.session_state.candidates,a,b,progress=lambda p,t:bar.progress(float(p),text=t),deep=True)
                    if auto_records or not st.session_state.auto_records:
                        st.session_state.candidates=candidates
                        st.session_state.auto_records=auto_records
                        st.session_state.auto_report=newreport
                        refresh_ranking()
                    else:st.session_state.auto_report["errors"].append("Gründliche Suche ergab keine zusätzlichen Bewertungen; vorhandene bleiben erhalten.")
                    st.rerun()
                except Exception as exc:
                    logging.exception("Gründliche Bildsuche fehlgeschlagen")
                    st.error("Gründliche Suche nicht abgeschlossen: "+type(exc).__name__)
        with st.expander("Bildquellen und Aufnahmedaten",expanded=False):
            if st.session_state.auto_records:
                st.write("Bildquellen und Aufnahmedaten")
                sources=sorted(set(r["source"] for r in st.session_state.auto_records))
                if "KartaView" in sources: st.caption("© Grab and KartaView Contributors · KartaView · CC BY-SA 4.0")
                if "Mapillary" in sources: st.caption("Mapillary-Mitwirkende · Mapillary · CC BY-SA 4.0")
                st.markdown("[Lizenz CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/)")
                for row in st.session_state.auto_records[:36]:
                    st.write(f'{row["source"]} · {row["date"]} · {row["label"]} · [Quellbild]({row["link"]})')
                    if row.get("creator"): st.text("Foto: "+row["creator"])
        if len(routes)==1: st.caption("Keine ausreichend unterschiedliche Alternative unter den gefundenen Strecken.")
        else: st.caption(f"Grün = Empfehlung · Blau = Vergleich · ca. {overlap(*routes)*100:.0f} % geometrische Überlappung.")
        selected=st.session_state.selected
        show=st.checkbox("KI-Fotopunkte auf der Karte",value=True)
        st_folium(make_map(routes,selected,show_records=show),height=420,use_container_width=True,returned_objects=[],key=f"overview_{selected}_{show}")
        for i,r in enumerate(routes):
            with st.container(border=True):
                st.markdown(f'<div style="width:100%;height:5px;border-radius:9px;background:{r["color"]}"></div>',unsafe_allow_html=True)
                st.button(r["label"],key=f"route_{i}",type="primary" if i==selected else "secondary",
                          on_click=lambda j=i:st.session_state.update(selected=j))
                route_stats(r)
        r=routes[selected]
        st.button("➤ Navigation starten",type="primary",on_click=begin_nav)
        st.download_button("Gewählte Strecke als GPX speichern",gpx_bytes(r),"bike-route-luebeck.gpx","application/gpx+xml")
        st.button("Eigenes Straßenbild bewerten (optional)",on_click=go,args=("KI-Scan",))
        with st.expander("Wie wird entschieden?"):
            st.write(f'{meta.get("compared",0)} von {meta.get("candidates",0)} gefundenen Routen verglichen (starke Umwege werden ausgeschlossen).')
            st.write("65 % KI-Belag (gewichtet nach Anzahl, Verteilung und Alter der Fotostichproben), 28 % Kartendaten, 7 % Fahrzeit. Zusätzlich werden schlechte Belagspunkte abgewertet (maximal 12 Punkte). Bei fehlenden Fotos wird ein neutraler Rechenwert verwendet, nicht eine erfundene Belagsqualität. Sind keine passenden Fotos vorhanden, entscheiden ausschließlich Karten- und Zeitwerte.")
            if meta.get("comparison"):
                st.table(meta["comparison"])
            st.caption("Die Auswahl ist eine eigene Heuristik. Automatische Bilder müssen zur Position und Kamerarichtung passen; mehrdeutige Zuordnungen werden übersprungen. Stichproben sind keine flächendeckende Belagskontrolle. Radwege parallel zur Straße können trotz Filter anders beschaffen sein. Die Route ist keine Sicherheitsgarantie.")

elif page=="Navigation":
    r=st.session_state.navigation
    st.title("Navigation")
    if r is None:
        st.info("Wähle zuerst eine Route.")
        st.button("Zur Karte",on_click=go,args=("Karte",))
    else:
        st.success(f'Fest ausgewählte Strecke: {r["label"]}')
        st.caption("Die Route ist fixiert. Kein Google Maps und keine automatische Neuberechnung.")
        if r.get("provider")=="OSRM Fahrrad":st.markdown("Routing: OSRM / FOSSGIS · © [OpenStreetMap-Mitwirkende](https://www.openstreetmap.org/copyright) · [Kartenfehler melden](https://www.openstreetmap.org/fixthemap)")
        render_live_navigation(r)
        st.write(f'Geplante Strecke: **{r["km"]:.1f} km** · ca. **{r["minutes"]:.0f} min**')
        st.caption("GPS starten und die Standortfreigabe bestätigen. Die Karte folgt deinem Standort, dreht sich bei bekannter Fahrtrichtung und zeigt geschätzte Abbiegehinweise. Die 3D-Ansicht ist eine geneigte Karte, keine Live-Straßenkamera. Bei fehlendem GPS kannst du die Vorschau oder GPX verwenden. Abbiegehinweise sind nicht vollständig; Verkehrszeichen beachten, nur im Stillstand bedienen. Kein Hintergrundbetrieb.")
        st.download_button("Exakten Streckentrack (GPX) speichern",gpx_bytes(r),"bike-route-luebeck.gpx","application/gpx+xml")
        st.button("Navigation beenden",on_click=reset_nav,type="primary")

elif page=="KI-Scan":
    st.title("KI-Radwegscanner")
    st.caption(f"Modell: {MODEL_NAME}. Die automatische Routensuche benötigt keinen Upload. Eigene Fotos sind optional; nur im Stillstand fotografieren.")
    tab1,tab2,tab3=st.tabs(["Einzelfoto (optional)","Fotos mit GPS (optional)","Eigene Bewertungen"])
    with tab1:
        mode=st.radio("Bildquelle",["Foto hochladen","Kamera"],horizontal=True)
        file=st.file_uploader("Straßenbild auswählen",type=["jpg","jpeg","png"]) if mode=="Foto hochladen" else st.camera_input("Straßenbild aufnehmen")
        if file:
            try:
                data=file.getvalue(); digest=hashlib.sha256(data).hexdigest()
                raw=decode_image(data); exif=get_gps(raw); im=prepare_image(raw)
                st.image(im,use_container_width=True)
                if st.button("Bild analysieren",type="primary"):
                    with st.spinner(f"{MODEL_NAME} analysiert das Bild …"):
                        pred=predict(im)
                        st.session_state.scan_result={"id":digest,"pred":pred}
                scan=st.session_state.scan_result
                if scan and scan["id"]==digest:
                    pred=scan["pred"]
                    with st.container(border=True):
                        show_prediction(pred)
                    if pred["score"] is None:
                        st.warning("Die KI-Bewertung kann für dieses Bild nicht zuverlässig in die Routenwahl übernommen werden.")
                    else:
                        st.subheader("Foto einem Straßenabschnitt zuordnen")
                        st.caption("Wähle den Punkt, an dem das Foto tatsächlich aufgenommen wurde – nicht den aktuellen Standort, falls du woanders bist.")
                        source=st.radio("Position",["Kartenpunkt auswählen"]+(["GPS aus Foto verwenden"] if exif else []),key="scan_location_mode")
                        point=None
                        if source=="GPS aus Foto verwenden" and exif:
                            point=exif
                            st.caption("GPS aus den Bildinformationen. Bitte prüfe, ob es der richtige öffentliche Straßenabschnitt ist.")
                            m=folium.Map(location=point,zoom_start=17)
                            folium.Marker(point,tooltip="Fotoposition").add_to(m)
                            st_folium(m,height=230,use_container_width=True,returned_objects=[],key="exif_"+digest[:12])
                        else:
                            m=make_map(st.session_state.routes,st.session_state.selected,show_records=True)
                            if exif and not st.session_state.routes: m.location=list(exif);m.options["zoom"]=17
                            click=st_folium(m,height=310,use_container_width=True,returned_objects=["last_clicked"],key="pin_"+digest[:12])
                            if click and click.get("last_clicked"):
                                point=(click["last_clicked"]["lat"],click["last_clicked"]["lng"])
                                st.caption("Kartenpunkt gewählt.")
                            else: st.info("Tippe auf die tatsächliche Fotoposition auf der Karte.")
                        confirmed=st.checkbox("Das Foto zeigt den öffentlichen Weg an dieser Position. Keine private Adresse speichern.",key="confirm_"+digest[:12])
                        if st.button("KI-Bewertung für Routen speichern",disabled=not (point and confirmed),type="primary"):
                            add_records([make_record(digest,point,pred)])
                            st.success("Gespeichert. Vorhandene Routen wurden mit der neuen Bewertung neu verglichen.")
            except Exception as e:
                st.error(f"Bildanalyse oder Speicherung fehlgeschlagen: {e}")
    with tab2:
        st.subheader("Mehrere Straßenfotos automatisch zuordnen")
        st.caption("Lade bis zu 20 deiner öffentlichen Straßenfotos mit GPS-Metadaten hoch. Das Modell bewertet jedes Bild; Fotos ohne GPS werden übersprungen.")
        batch=st.file_uploader("GPS-Straßenfotos",type=["jpg","jpeg","png"],accept_multiple_files=True,key="batch_photos")
        consent=st.checkbox("Das sind Fotos öffentlicher Straßen/Radwege; die gespeicherten GPS-Punkte dürfen für die Routenauswahl verwendet werden.",key="batch_consent")
        if st.button("Fotos analysieren und speichern",disabled=not(batch and consent)):
            if len(batch)>20:
                st.error("Bitte höchstens 20 Fotos auf einmal auswählen.")
            else:
                rows=[]; skipped=0; failed=0
                bar=st.progress(0.0,text="Analysiere Fotos …")
                for i,f in enumerate(batch):
                    try:
                        data=f.getvalue(); raw=decode_image(data); point=get_gps(raw)
                        if point is None: skipped+=1
                        else:
                            pred=predict(prepare_image(raw))
                            if pred["score"] is None: skipped+=1
                            else: rows.append(make_record(hashlib.sha256(data).hexdigest(),point,pred))
                    except Exception: failed+=1
                    bar.progress((i+1)/len(batch),text=f"{i+1} von {len(batch)} Fotos")
                try:
                    if rows: add_records(rows)
                    st.write(f"**{len(rows)}** übernommen · {skipped} ohne GPS/verwertbare Bewertung · {failed} Analysefehler")
                    if failed: st.caption("Teste ein betroffenes Foto im Einzelfoto-Scanner für die genaue Fehlermeldung.")
                except ValueError as e: st.error(str(e))
    with tab3:
        st.subheader("Deine KI-Fotopunkte")
        st.write(f"**{len(st.session_state.records)}** gespeicherte Bewertungen")
        st.caption("Nur Position, Modellbewertung, Foto-Prüfsumme und Bewertungsdatum werden in der Sitzung gespeichert. Kein Fotoarchiv. Ohne Export gehen neue Bewertungen beim Serverneustart verloren.")
        if st.session_state.records:
            m=make_map([],show_records=True)
            m.fit_bounds([[r["lat"],r["lon"]] for r in st.session_state.records])
            st_folium(m,height=300,use_container_width=True,returned_objects=[],key="collection_map")
            st.download_button("Bewertungen sichern",export_records(st.session_state.records),"streckenbewertungen.json","application/json")
        imported=st.file_uploader("Eigene frühere Bewertungsdatei wieder laden",type=["json"],key="import_records")
        if st.button("Bewertungen importieren",disabled=imported is None):
            try:
                if imported.size>1000000: raise ValueError("Datei zu groß.")
                add_records(validate_records(json.loads(imported.getvalue())))
                st.success("Bewertungen importiert und Routen neu verglichen.")
            except Exception as e: st.error(str(e))
        with st.expander("Sammlung dauerhaft für diese App bereitstellen"):
            st.write("Lade die exportierte streckenbewertungen.json nur dann in dein GitHub-Repository, wenn alle enthaltenen Punkte öffentlich sein dürfen. Beim nächsten Start lädt die App diese Modellbewertungen automatisch. Die Dateien der beiden Modelle sind nicht austauschbar.")
        clear=st.checkbox("Sammlung in dieser Sitzung löschen",key="clear_records")
        if st.button("Sammlung leeren",disabled=not clear):
            st.session_state.records=[];refresh_ranking();st.rerun()
        st.button("Zum aktualisierten Routenvergleich",on_click=go,args=("Karte",))

st.divider()
for col,(label,target) in zip(st.columns(3),[("⌂ Start","Start"),("▤ Karte","Karte"),("◎ KI-Scan","KI-Scan")]):
    col.button(label,key="nav_"+target,on_click=go,args=(target,),type="primary" if page==target else "secondary")
