import streamlit as st
import requests, time, sys
from threading import Lock
from PIL import Image, ImageOps
import folium
from streamlit_folium import st_folium

st.set_page_config(page_title='Bike Route Lübeck', page_icon='🚲', layout='centered')
st.markdown('''<style>
:root {color-scheme:light} .stApp {background:#f8f5ed;color:#142d40} .block-container{max-width:760px;padding-top:5rem;padding-bottom:5rem} h1,h2,h3,p,label{color:#142d40!important} [data-testid="stHeader"]{background:#f8f5ed} .stButton button,.stLinkButton a{border-radius:16px;min-height:48px;width:100%;font-weight:650;border:1px solid #cbdad5;background:#fff;color:#142d40} .stButton button[kind="primary"]{background:#37866b;color:white;border:0} .stButton button[kind="primary"] p{color:white!important} [data-testid="stVerticalBlockBorderWrapper"]{background:white;border:1px solid #dce5df;border-radius:22px;box-shadow:0 5px 18px #142d400a;padding:8px} [data-testid="stTextInput"] input{background:#f3f7f5;color:#142d40;border-radius:12px} [data-testid="stMetric"]{background:#e2eee5;border-radius:16px;padding:14px} iframe{border-radius:20px} .brand{font-size:clamp(18px,4vw,26px);font-weight:800;line-height:1.35;letter-spacing:1.5px;color:#142d40;margin:0 0 16px;overflow-wrap:anywhere} .hero{background:#dcebf2;border-radius:24px;overflow:hidden;padding:0;margin-bottom:16px} .hero svg{display:block;width:100%;height:auto} .intro{padding:18px 22px;background:#fff;border-radius:20px;margin-bottom:16px} .intro h1{font-size:30px;margin:0;padding:0} .intro p{margin:6px 0 0} .feature{background:#dcebf2;border-radius:18px;padding:18px;margin:12px 0;color:#142d40} .feature strong{display:block;font-size:19px;margin-bottom:5px} .stProgress [role="progressbar"] > div{background:#37866b} </style>''',unsafe_allow_html=True)
st.markdown('<div class="brand">🚲 BIKE ROUTE · LÜBECK</div>',unsafe_allow_html=True)
for k,v in dict(page='Start',origin='Lübeck Holstentor',destination='Kanalstraße',preference='Fahrradfreundlich',routes=None,selected=0).items():
    if k not in st.session_state: st.session_state[k]=v

def go(page): st.session_state.page=page

def swap():
    st.session_state.origin,st.session_state.destination=st.session_state.destination,st.session_state.origin

def get_json(url, params, service):
    try:
        r = requests.get(url, params=params, headers={'User-Agent':'BikeRouteLuebeckEducationalPrototype/1.1','Accept':'application/json'}, timeout=35)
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

@st.cache_data(ttl=3600,show_spinner=False)
def route(profile,a,b,idx=0):
    data=get_json('https://brouter.de/brouter',{'profile':profile,'lonlats':'|'.join(','.join(map(str,p)) for p in (a,b)),'alternativeidx':idx,'format':'geojson'},'BRouter '+profile)
    f=data['features'][0]; p=f['properties']
    return dict(coords=[[c[1],c[0]] for c in f['geometry']['coordinates']],km=float(p['track-length'])/1000,minutes=float(p['total-time'])/60)


# Vergleich anhand gleichmaessig verteilter Punkte in einem lokalen Meternetz.
def route_cells(coords):
    import math
    cells=set()
    for a,b in zip(coords,coords[1:]):
        x,y=a[1]*66000,a[0]*111000
        dx,dy=(b[1]-a[1])*66000,(b[0]-a[0])*111000
        n=max(1,math.ceil(math.hypot(dx,dy)/8))
        for i in range(n+1):
            cells.add((round((x+dx*i/n)/15),round((y+dy*i/n)/15)))
    return cells

def overlap(a,b):
    x,y=route_cells(a['coords']),route_cells(b['coords'])
    def covered(u,v):
        return sum(any((i+di,j+dj) in v for di in (-1,0,1) for dj in (-1,0,1)) for i,j in u)/max(1,len(u))
    return max(covered(x,y),covered(y,x))

def compare_routes(a,b):
    candidates=[]; errors=[]
    for profile in ('trekking','fastbike'):
        for idx in (0,1,2):
            try:
                r=route(profile,a,b,idx)
                r.update(profile=profile,alternative=idx)
                candidates.append(r)
            except Exception as exc:
                if idx==0: errors.append(str(exc))
    if not candidates: raise ValueError(' | '.join(errors))
    fast=min(candidates,key=lambda r:r['minutes'])
    # Keine extremen Umwege erzwingen; trekking ist nur eine Profil-Praeferenz.
    options=[r for r in candidates if r['profile']=='trekking' and r['minutes']<=fast['minutes']*1.5+3 and overlap(r,fast)<0.85]
    if options:
        friendly=min(options,key=lambda r:r['alternative'])
        return [friendly,fast],['🚲 Fahrradfreundliches Profil','⚡ Schnellste gefundene Route'],errors
    return [fast],['⚡ Schnellste gefundene Route'],errors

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

page=st.session_state.page
if page=='Start':
    st.markdown('''<div class="hero"><svg viewBox="0 0 600 220" xmlns="http://www.w3.org/2000/svg"><rect width="600" height="220" fill="#dcebf2"/><circle cx="490" cy="49" r="32" fill="#e7b76a"/><path d="M0 164 Q100 112 210 166 T600 151 V220 H0Z" fill="#b7d3b7"/><g stroke="#142d40" stroke-width="2"><path d="M185 185V85H245V185Z M355 185V85H415V185Z" fill="#af705b"/><path d="M175 85L215 14 255 85Z M345 85L385 14 425 85Z" fill="#527c77"/><path d="M245 185V90H260V75H275V60H290V45H310V60H325V75H340V90H355V185Z" fill="#bd8068"/><path d="M280 185V148Q300 118 320 148V185" fill="#526e73"/><path d="M203 105h24v15h-24z M203 137h24v15h-24z M373 105h24v15h-24z M373 137h24v15h-24z" fill="#f8f5ed"/></g><path d="M0 207Q150 185 300 208T600 199" stroke="#f8f5ed" stroke-width="12" fill="none"/><g stroke="#142d40" stroke-width="3" fill="none"><circle cx="65" cy="183" r="18"/><circle cx="121" cy="183" r="18"/><path d="M65 183L84 151 102 183H65L96 157 121 183 110 147H123M76 151H91"/></g></svg></div><div class="intro"><h1>Moin, Lübeck!</h1><p>Entdecke deine Stadt auf zwei Rädern.</p></div>''',unsafe_allow_html=True)
    st.subheader('Wohin geht’s?')
    with st.container(border=True):
        st.text_input('◉ Start',key='origin');st.button('⇅ Start und Ziel tauschen',on_click=swap);st.text_input('📍 Ziel',key='destination')
    with st.container(border=True): st.radio('Route bevorzugen',['Fahrradfreundlich','Schnell'],horizontal=True,key='preference')
    if st.button('➤ Route finden',type='primary'):
        try:
            with st.spinner('Route wird berechnet …'):
                a=locate(st.session_state.origin);time.sleep(1.1);b=locate(st.session_state.destination)
                results,labels,errors=compare_routes(a,b)
                st.session_state.routes=results; st.session_state.route_labels=labels; st.session_state.route_errors=errors
                st.session_state.ends=[a,b];st.session_state.selected=int(len(results)==2 and st.session_state.preference=='Schnell');go('Karte');st.rerun()
        except Exception as e: st.error(f'Routenplanung fehlgeschlagen: {e}')
    st.markdown('<div class="feature"><strong>Dein Weg. Deine KI.</strong>Entdecke die Oberflächenqualität deines Radwegs mit dem KI-Modell SurfaceAI.</div>',unsafe_allow_html=True)
    st.button('KI-Scanner öffnen',on_click=go,args=('KI-Scan',))
elif page=='Karte':
    st.title('Deine Fahrradroute')
    st.caption('Vergleiche die verfügbaren Routen und entdecke deinen Weg.')
    for error in st.session_state.get('route_errors',[]): st.warning(error)
    m=folium.Map(location=[53.867,10.687],zoom_start=13)
    routes=st.session_state.routes
    if routes:
        selected=st.session_state.selected
        for i in sorted(range(len(routes)),key=lambda i:i==selected):
            r=routes[i]; color='#37866b' if r.get('profile')=='trekking' and len(routes)>1 and i==0 else '#367acb'
            folium.PolyLine(r['coords'],color=color,weight=7 if i==selected else 5,opacity=0.95 if i==selected else 0.65,tooltip=st.session_state.route_labels[i]).add_to(m)
        m.fit_bounds([p for r in routes for p in r['coords']])
        for p,label in zip(st.session_state.ends,['Start','Ziel']): folium.Marker(p[::-1],tooltip=label).add_to(m)
    st_folium(m,height=420,use_container_width=True,returned_objects=[],key='map'+str(st.session_state.selected))
    if routes:
        if len(routes)==1: st.info('Keine ausreichend unterschiedliche, sinnvolle Trekking-Alternative gefunden.')
        else: st.caption(f'🟢 Trekking-Profil · 🔵 Schnellste Route · ca. {overlap(*routes)*100:.0f} % Überlappung (geometrische Schätzung)')
        for i,(r,label) in enumerate(zip(routes,st.session_state.get('route_labels',['🚲 Fahrradfreundliche Route','⚡ Zügige Fahrradroute']))):
            with st.container(border=True):
                st.button(label,key=f'route{i}',type='primary' if i==st.session_state.selected else 'secondary',on_click=lambda j=i:st.session_state.update(selected=j));c1,c2=st.columns(2); c1.metric('Fahrzeit',f"{r['minutes']:.0f} min"); c2.metric('Entfernung',f"{r['km']:.1f} km");st.caption('Profilbasierte Auswahl; Radweganteil und Belagsqualität nicht verifiziert.')
        a,b=st.session_state.ends
        st.link_button('➤ Navigation starten',f'https://www.google.com/maps/dir/?api=1&origin={a[1]},{a[0]}&destination={b[1]},{b[0]}&travelmode=bicycling');st.caption('Externe Navigation kann eine andere Route berechnen.')
    else: st.info('Wähle zuerst Start und Ziel.')
else:
    st.title('KI-Radwegscanner')
    st.markdown('<div class="feature"><strong>Wie gut ist dein Radweg?</strong>Wähle ein Straßenbild. SurfaceAI bewertet die Oberfläche in fünf Qualitätsstufen.</div>',unsafe_allow_html=True)
    mode=st.radio('Bildquelle',['Foto hochladen','Kamera'],horizontal=True)
    file=st.file_uploader('Straßenbild auswählen',type=['jpg','jpeg','png']) if mode=='Foto hochladen' else st.camera_input('Straßenbild aufnehmen')
    st.caption('Nur im Stillstand fotografieren. Möglichst keine erkennbaren Personen oder Kennzeichen aufnehmen.')
    if file:
        try:
            im=Image.open(file)
            if im.width*im.height>25000000: raise ValueError('Bild zu groß')
            im=ImageOps.exif_transpose(im).convert('RGB');im.thumbnail((1800,1800));st.image(im,use_container_width=True)
            if st.button('Bild analysieren',type='primary'):
                with st.spinner('SurfaceAI wird geladen und analysiert das Bild …'):
                    interface,lock=model()
                    with lock: result=interface.batch_classifications([im],['upload'])[0]
                    labels={'excellent':('Sehr gut',5),'good':('Gut',4),'intermediate':('Mittel',3),'bad':('Schlecht',2),'very_bad':('Sehr schlecht',1)}
                    quality=str(result[5]);label,score=labels.get(quality.lower(),(quality,None))
                    with st.container(border=True):
                        st.subheader('KI-Bewertung');st.metric(label,f'{score}/5' if score else '–/5');st.write('Wegeart:',str(result[1]));st.write('Material:',str(result[3]));st.caption('Eigene Bewertungsskala für den Belag, keine Sicherheitsbewertung.')
        except Exception as e: st.error('SurfaceAI oder Bildverarbeitung fehlgeschlagen.');st.exception(e)
    st.info('Die KI bewertet einzelne Bilder, nicht die Verkehrssicherheit oder die gesamte Route.')
st.divider()
for col,(label,target) in zip(st.columns(3),[('⌂ Start','Start'),('▤ Karte','Karte'),('◎ KI-Scan','KI-Scan')]):
    col.button(label,key='nav'+target,on_click=go,args=(target,),type='primary' if page==target else 'secondary')
