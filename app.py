from flask import Flask, request, jsonify, send_from_directory
from PIL import Image, ImageOps
from pathlib import Path
from functools import lru_cache
from threading import Lock
import sys
app = Flask(__name__, static_folder=None)
app.config['MAX_CONTENT_LENGTH'] = 10*1024*1024
ROOT=Path(__file__).parent
lock=Lock()
@lru_cache(maxsize=1)
def model():
    from huggingface_hub import snapshot_download
    repo='SurfaceAI/models-moved'
    folder=snapshot_download(repo, allow_patterns=['Models.py','v1/*'])
    sys.path.insert(0,folder)
    from Models import ModelInterface
    return ModelInterface(config=dict(model_root=folder,hf_model_repo=repo,models=dict(surface_type='v1/surface_type_v1.pt',road_type='v1/road_type_v1.pt',surface_quality={x:f'v1/surface_quality_{x}_v1.pt' for x in ['asphalt','concrete','paving_stones','sett','unpaved']}),gpu_kernel=0,transform_surface=dict(resize=384,crop='lower_middle_half'),transform_road_type=dict(resize=384,crop='lower_half')))
@app.get('/')
def home(): return send_from_directory(ROOT,'index.html')
@app.get('/<any(style.css,script.js):name>')
def static_files(name): return send_from_directory(ROOT,name)
@app.post('/api/scan')
def scan():
    try:
        im=Image.open(request.files['image'].stream)
        if im.width*im.height>25000000: raise ValueError('Bild zu groß')
        im=ImageOps.exif_transpose(im).convert('RGB')
        im.thumbnail((1800,1800))
    except Exception: return jsonify(error='Bitte ein gültiges Bild auswählen.'),400
    try:
        with lock: r=model().batch_classifications([im],['upload'])[0]
        return jsonify(road=str(r[1]), road_confidence=float(max(r[2])), surface=str(r[3]), surface_confidence=float(max(r[4])), quality=str(r[5]), raw_quality=float(r[6]) if r[6] is not None else None)
    except Exception:
        app.logger.exception('SurfaceAI inference failed')
        return jsonify(error='SurfaceAI konnte nicht ausgeführt werden. Serverprotokoll prüfen.'),503
if __name__=='__main__': app.run(port=8000)
